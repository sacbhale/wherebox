"""OAuth 2.1 for AI agents on ``/mcp``: an agent logs in once, like a browser, and gets a session.

The agent (an MCP client such as Claude Code) registers itself (``/register``), sends the user
to ``/authorize``, which leads to ``/oauth/consent``: a normal page, so the household login
comes first when there is no browser session. "Allow" redirects back to the agent with a
one-time code (PKCE-bound, 5 minutes) that ``/token`` exchanges for an access token.

The access token *is* a session (``sessions`` row): the same sliding expiry as a browser
session, deleted by ``set-password``. No ``expires_in`` and no refresh token are issued, so the
agent uses it until ``/mcp`` answers 401, then sends the user through the login again.
Pending consents and codes live in memory (one worker process); a restart only cancels a
login in progress. There is no revocation endpoint: changing the password signs every agent
(and browser) out.
"""

import secrets
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import RedirectResponse, Response
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import validate_issuer_url
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.concurrency import run_in_threadpool

from app.auth import sessions
from app.config import Settings
from app.db.connection import connect, write_tx
from app.db.timestamps import utc_iso, utcnow
from app.templating import templates

MAX_CLIENTS = 100  # registration needs no login: bound what it can store
CONSENT_TTL_S = 10 * 60
CODE_TTL_S = 5 * 60
MCP_PATH = "/mcp"


def issuer_url(settings: Settings) -> AnyHttpUrl | None:
    """The OAuth issuer (PUBLIC_BASE_URL), or None when OAuth is off: it requires https
    (or localhost), since tokens and the login travel over it."""
    url = AnyHttpUrl(settings.public_base_url.rstrip("/"))
    try:
        validate_issuer_url(url)
    except ValueError:
        return None
    return url


def resource_metadata_url(settings: Settings) -> str:
    return settings.public_base_url.rstrip("/") + "/.well-known/oauth-protected-resource" + MCP_PATH


# ---------------------------------------------------------------- client repository


def get_client(conn: sqlite3.Connection, client_id: str) -> OAuthClientInformationFull | None:
    sql = "SELECT info FROM oauth_clients WHERE client_id = ?"
    row = conn.execute(sql, (client_id,)).fetchone()
    return None if row is None else OAuthClientInformationFull.model_validate_json(row[0])


def add_client(conn: sqlite3.Connection, info: OAuthClientInformationFull) -> None:
    """Store a registration. Registration needs no login, so at most MAX_CLIENTS are kept:
    the oldest is dropped (its agent just registers again; its sessions are unaffected)."""
    with write_tx(conn):
        conn.execute(
            "DELETE FROM oauth_clients WHERE rowid NOT IN"
            " (SELECT rowid FROM oauth_clients ORDER BY rowid DESC LIMIT ?)",
            (MAX_CLIENTS - 1,),
        )
        conn.execute(
            "INSERT INTO oauth_clients (client_id, info, created_at) VALUES (?, ?, ?)",
            (info.client_id, info.model_dump_json(), utc_iso(utcnow())),
        )


# ---------------------------------------------------------------- provider


@dataclass(frozen=True)
class Consent:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    expires_at: float


class Provider:
    """The SDK's OAuthAuthorizationServerProvider, backed by sessions and oauth_clients."""

    def __init__(self, settings: Settings, clock: Callable[[], datetime] = utcnow) -> None:
        self.settings = settings
        self.clock = clock
        self.consents: dict[str, Consent] = {}
        self.codes: dict[str, AuthorizationCode] = {}

    def _db(self) -> closing[sqlite3.Connection]:
        return closing(connect(self.settings.db_path))

    def _prune(self) -> None:
        now = time.time()
        self.consents = {k: v for k, v in self.consents.items() if v.expires_at > now}
        self.codes = {k: v for k, v in self.codes.items() if v.expires_at > now}

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def load() -> OAuthClientInformationFull | None:
            with self._db() as conn:
                return get_client(conn, client_id)

        return await run_in_threadpool(load)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        def store() -> None:
            with self._db() as conn:
                add_client(conn, client_info)

        await run_in_threadpool(store)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        self._prune()
        request_id = secrets.token_urlsafe(32)
        self.consents[request_id] = Consent(client, params, time.time() + CONSENT_TTL_S)
        return f"/oauth/consent?request={request_id}"

    def approve(self, request_id: str) -> str | None:
        """The user allowed it: a one-time code; returns the agent's redirect URL."""
        self._prune()
        consent = self.consents.pop(request_id, None)
        if consent is None:
            return None
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=consent.params.scopes or [],
            expires_at=time.time() + CODE_TTL_S,
            client_id=consent.client.client_id or "",
            code_challenge=consent.params.code_challenge,
            redirect_uri=consent.params.redirect_uri,
            redirect_uri_provided_explicitly=consent.params.redirect_uri_provided_explicitly,
            resource=consent.params.resource,
        )
        return construct_redirect_uri(
            str(consent.params.redirect_uri), code=code, state=consent.params.state
        )

    def deny(self, request_id: str) -> str | None:
        consent = self.consents.pop(request_id, None)
        if consent is None:
            return None
        return construct_redirect_uri(
            str(consent.params.redirect_uri), error="access_denied", state=consent.params.state
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self.codes.get(authorization_code)
        return code if code is not None and code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:  # single use
            raise TokenError("invalid_grant", "authorization code already used")

        def create() -> str:
            with self._db() as conn:
                return sessions.create_session(conn, self.clock(), self.settings.session_days)

        return OAuthToken(access_token=await run_in_threadpool(create))

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        return None  # none are issued: an expired session means logging in again

    async def exchange_refresh_token(self, *args: object) -> OAuthToken:
        raise NotImplementedError  # unreachable: load_refresh_token never returns one


# ---------------------------------------------------------------- consent page (logged in)

router = APIRouter()
# async: the pending consents and codes are only touched on the event loop (no locking needed).


def _provider(request: Request) -> Provider:
    return request.app.state.oauth


@router.get("/oauth/consent")
async def consent_page(
    request: Request, request_id: Annotated[str, Query(alias="request")] = ""
) -> Response:
    consent = _provider(request).consents.get(request_id)
    if consent is None or consent.expires_at <= time.time():
        return templates.TemplateResponse(
            request,
            "oauth_consent.html",
            {"error": "This sign-in request has expired. Start again from your AI agent."},
            status_code=400,
        )
    return templates.TemplateResponse(
        request,
        "oauth_consent.html",
        {
            "request_id": request_id,
            "client_name": consent.client.client_name or "An AI agent",
            "redirect_host": urlsplit(str(consent.params.redirect_uri)).netloc,
        },
    )


@router.post("/oauth/consent")
async def consent_answer(
    request: Request,
    request_id: Annotated[str, Form(alias="request")] = "",
    allow: Annotated[str, Form()] = "",
) -> Response:
    provider = _provider(request)
    target = provider.approve(request_id) if allow == "yes" else provider.deny(request_id)
    if target is None:
        return RedirectResponse(f"/oauth/consent?request={request_id}", status_code=303)
    return RedirectResponse(target, status_code=303)
