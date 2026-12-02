"""App factory. Run with: uvicorn app.main:create_app --factory"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing

from fastapi import APIRouter, FastAPI, Request
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import AnyHttpUrl
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from app import mcp_server
from app.ai.registry import make_provider_for
from app.api.routes import router as api_router
from app.auth import oauth
from app.auth.middleware import auth_middleware
from app.auth.routes import init_auth
from app.auth.routes import router as auth_router
from app.auth.throttle import LoginThrottle
from app.capture.routes import router as capture_router
from app.capture.worker import Worker, reset_processing
from app.compare.routes import router as compare_router
from app.config import APP_NAME, Settings
from app.db.connection import connect
from app.db.migrate import migrate
from app.db.timestamps import utcnow
from app.inventory.review_routes import router as review_router
from app.inventory.routes import router as inventory_router
from app.settings_routes import router as settings_router
from app.static_assets import STATIC_DIR, VersionedStaticFiles

health = APIRouter()


@health.get("/healthz")
def healthz(request: Request) -> dict[str, str]:
    with closing(connect(request.app.state.settings.db_path)) as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok"}


class MCPEndpoint:
    """ASGI endpoint for /mcp (a class, so Starlette passes the raw ASGI call through)."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await scope["app"].state.mcp.handle_request(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    for directory in (
        settings.data_dir,
        settings.photos_dir,
        settings.backups_dir,
        settings.cache_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    with closing(connect(settings.db_path)) as conn:
        migrate(conn)
        init_auth(app, conn)
        reset_processing(conn)  # captures interrupted by the last shutdown are re-queued
    # The single capture worker thread; tests keep WORKER_AUTOSTART false and call run_once.
    if settings.worker_autostart:
        provider_for = make_provider_for(settings)
        # Comparisons always call OpenRouter models (the fake shares its script in tests).
        if settings.ai_provider in ("openrouter", "fake"):
            compare_provider_for = provider_for
        else:
            compare_provider_for = make_provider_for(settings, "openrouter")
        app.state.worker = Worker(
            settings,
            provider_for=provider_for,
            compare_provider_for=compare_provider_for,
            clock=lambda: app.state.clock(),
        )
        app.state.worker.start()
    # A manager runs once, and an app may start more than once (tests): a new one per start.
    # Stateless JSON: each MCP request stands alone (no server-side sessions).
    app.state.mcp = StreamableHTTPSessionManager(
        app=mcp_server.mcp._mcp_server, stateless=True, json_response=True
    )
    try:
        async with app.state.mcp.run():
            yield
    finally:
        if app.state.worker is not None:
            app.state.worker.stop()
            app.state.worker = None


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Feature routers are included here; middleware is added here too."""
    settings = settings or Settings()
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.clock = utcnow  # tests replace this to move session time
    app.state.throttle = LoginThrottle()
    app.state.password_set = False
    app.state.setup_token = None
    app.state.worker = None
    mcp_server.use_settings(settings)
    issuer = oauth.issuer_url(settings)
    app.state.oauth = (
        None if issuer is None else oauth.Provider(settings, lambda: app.state.clock())
    )
    app.middleware("http")(auth_middleware)
    app.mount("/static", VersionedStaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(health)
    app.include_router(auth_router)
    app.include_router(api_router)
    app.include_router(settings_router)
    app.include_router(inventory_router)
    app.include_router(capture_router)
    app.include_router(review_router)
    app.include_router(compare_router)
    app.router.routes.append(Route(oauth.MCP_PATH, MCPEndpoint()))
    if issuer is not None:  # OAuth for agents needs https (see app.auth.oauth.issuer_url)
        app.include_router(oauth.router)
        app.router.routes += create_auth_routes(
            app.state.oauth,
            issuer,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        )
        app.router.routes += create_protected_resource_routes(
            AnyHttpUrl(str(issuer).rstrip("/") + oauth.MCP_PATH), [issuer], resource_name=APP_NAME
        )
    return app
