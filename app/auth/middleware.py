"""CSRF origin check and access control for every request.

- Unsafe methods failing the origin check -> 403 (before anything else).
- Allowlisted paths (/login, /setup, /static/*, /healthz) pass through.
- While no password is set, everything else redirects to /setup.
- Unauthenticated: /api/* -> 401 JSON; htmx -> 401 + HX-Redirect; pages -> 303 to
  ``/login?next=<path+query>``. All Location headers are relative.
- Authenticated: ``request.state.session`` holds the ``Session``.
- ``/mcp`` (the AI-agent endpoint) takes no cookie: a Bearer access token from the OAuth login
  (app/auth/oauth.py). The OAuth endpoints and /.well-known/* skip the origin check and the
  session: agents call them directly, and the MCP SDK authenticates them.
"""

from contextlib import closing
from urllib.parse import urlencode, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint

from app.auth import csrf, oauth, passwords, sessions
from app.config import Settings
from app.db.connection import connect

ALLOWLIST = frozenset({"/login", "/setup", "/healthz"})
ALLOWLIST_PREFIXES = ("/static/",)


def is_allowlisted(path: str) -> bool:
    return path in ALLOWLIST or path.startswith(ALLOWLIST_PREFIXES)


def login_url(next_path: str | None) -> str:
    if not next_path or next_path == "/":
        return "/login"
    return "/login?" + urlencode({"next": next_path})


def _next_for(request: Request) -> str:
    if csrf.is_htmx(request):
        # For htmx, return to the page the user is on, not the partial's URL.
        current = request.headers.get("hx-current-url")
        if not current:
            return "/"
        parts = urlsplit(current)
        return parts.path + (f"?{parts.query}" if parts.query else "")
    query = request.url.query
    return request.url.path + (f"?{query}" if query else "")


def deny(request: Request, target: str) -> Response:
    """Response for a request that may not proceed; ``target`` is a relative URL."""
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "authentication required"}, status_code=401)
    if csrf.is_htmx(request):
        return Response(status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def _authenticate(request: Request, token: str | None) -> tuple[bool, sessions.Session | None]:
    settings: Settings = request.app.state.settings
    with closing(connect(settings.db_path)) as conn:
        if not request.app.state.password_set:
            # Cached once seen: a password is never unset while the app runs.
            request.app.state.password_set = passwords.has_password(conn)
            if not request.app.state.password_set:
                return False, None
        if not token:
            return True, None
        return True, sessions.load_session(
            conn, token, sessions.now(request), settings.session_days
        )


# The OAuth endpoints an agent calls itself (no browser, no Origin); the SDK authenticates them.
OAUTH_PATHS = frozenset({"/authorize", "/token", "/register"})


def bearer_token(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() or None if scheme.lower() == "bearer" else None


def _load_bearer(request: Request, token: str) -> sessions.Session | None:
    settings: Settings = request.app.state.settings
    with closing(connect(settings.db_path)) as conn:
        return sessions.load_session(conn, token, sessions.now(request), settings.session_days)


async def mcp_auth(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """``/mcp``: a Bearer access token (a session, from the OAuth login in app.auth.oauth)."""
    if request.app.state.oauth is None:
        return JSONResponse(
            {"detail": "the MCP endpoint needs an https PUBLIC_BASE_URL"}, status_code=503
        )
    # Agents send no Origin; a browser page must not reach this endpoint from another site.
    if "origin" in request.headers and not csrf.origin_allowed(request):
        return PlainTextResponse("Cross-origin request refused", status_code=403)
    token = bearer_token(request)
    if token is not None and await run_in_threadpool(_load_bearer, request, token) is not None:
        return await call_next(request)
    metadata = oauth.resource_metadata_url(request.app.state.settings)
    return JSONResponse(
        {"error": "invalid_token", "error_description": "sign in again"},
        status_code=401,
        headers={"WWW-Authenticate": f'Bearer resource_metadata="{metadata}"'},
    )


async def auth_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    path = request.url.path
    if path == oauth.MCP_PATH:
        return await mcp_auth(request, call_next)
    if path in OAUTH_PATHS or path.startswith("/.well-known/"):
        return await call_next(request)
    if request.method in csrf.UNSAFE_METHODS and not csrf.origin_allowed(request):
        return PlainTextResponse("Cross-origin request refused", status_code=403)
    if is_allowlisted(request.url.path):
        return await call_next(request)
    token = request.cookies.get(sessions.COOKIE_NAME)
    password_set, session = await run_in_threadpool(_authenticate, request, token)
    if not password_set:
        return deny(request, "/setup")
    if session is None or token is None:
        return deny(request, login_url(_next_for(request)))
    request.state.session = session
    response = await call_next(request)
    if session.refreshed:
        sessions.set_session_cookie(response, request, token)
    return response
