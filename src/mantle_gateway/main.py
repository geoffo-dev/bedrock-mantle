"""FastAPI application factory.

Run with:  uvicorn --factory mantle_gateway.main:create_app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .admin.api import build_router as build_admin_router
from .admin.oidc import Oidc, check_settings
from .admin.portal import build_router as build_portal_router
from .auth import CredentialsError, TokenProvider
from .catalog import Catalog
from .config import ModelsFile, Settings, load_models_file
from .routes import chat, embeddings, models, passthrough
from .security import Security, SecurityFile, load_security_file
from .security.context import request_id_var
from .security.middleware import ApiCors, SecurityMiddleware
from .translate.common import TranslationError
from .translate.embeddings import EmbeddingError
from .upstream import Upstream, UpstreamError, openai_error

log = logging.getLogger("mantle_gateway")

_HTTP_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    429: "rate_limit_error",
}


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False)


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    minter=None,
    models_file: ModelsFile | None = None,
    security_file: SecurityFile | None = None,
    limiter=None,
    redis=None,
    oidc_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    settings = settings or Settings()
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s", force=True
    )
    if settings.log_format == "json":
        for handler in logging.getLogger().handlers:
            handler.setFormatter(_JsonFormatter())
    if settings.log_level.upper() != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per upstream call is noise
    models_file = models_file if models_file is not None else load_models_file(settings)
    security = Security(
        settings,
        security_file if security_file is not None else load_security_file(settings),
        limiter,
        redis,
    )
    security.currency = models_file.currency
    security.priced = any(m.price is not None for m in models_file.models)
    if settings.web_ui:
        check_settings(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout, connect=15.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
            transport=transport,
        )
        tokens = TokenProvider(settings, minter)
        upstream = Upstream(settings, client, tokens)
        app.state.upstream = upstream
        security.attach_upstream(upstream)
        if settings.web_ui:
            # A separate client: sign-in must not go through a test/mock transport's Bedrock auth, and
            # redirects from the identity provider are never followed.
            app.state.oidc = Oidc(settings, oidc_client or client)
        if security.keys:
            await security.keys.refresh()
        background = asyncio.create_task(security.background()) if security.keys or security.usage else None
        app.state.catalog = Catalog(settings, models_file, upstream)
        if not settings.api_keys and not settings.allow_no_auth:
            log.warning("API_KEY is not set: every /v1 request will be rejected until it is configured")
        log.info(
            "Mantle gateway %s ready: mantle=%s runtime=%s bedrock-auth=%s discovery=%s",
            __version__,
            settings.mantle_url,
            settings.runtime_url,
            tokens.mode,
            app.state.catalog.discovery_enabled,
        )
        log.info(
            "Security controls: named-keys=%s limits=%s(%s) dlp=%s guardrail=%s audit=%s metrics=%s ui=%s/%s",
            len(security.identity.named),
            security.identity.any_limits,
            type(security.limiter).__name__,
            security.dlp is not None,
            security.guardrail is not None,
            "content" if security.capture else security.audit is not None,
            security.metrics is not None,
            settings.admin_ui_enabled,
            settings.self_service_enabled,
        )
        try:
            yield
        finally:
            if background:
                background.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await background
            await security.aclose()
            await client.aclose()

    app = FastAPI(
        title="Mantle Gateway", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.state.settings = settings
    app.state.security = security
    app.add_middleware(SecurityMiddleware, security=security, max_body_bytes=settings.max_body_bytes)
    if settings.cors_origins:
        app.add_middleware(ApiCors, origins=settings.cors_origins)  # outermost: also covers refusals

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        err_type = _HTTP_ERROR_TYPES.get(exc.status_code, "api_error")
        return JSONResponse(
            status_code=exc.status_code,
            content=openai_error(str(exc.detail), err_type),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content=openai_error(str(exc), "invalid_request_error"))

    @app.exception_handler(UpstreamError)
    async def upstream_error(request: Request, exc: UpstreamError):
        log.warning("Upstream error %s: %s", exc.status_code, exc.message)
        request.state.ctx.error = exc.err_type
        return exc.to_response()

    @app.exception_handler(TranslationError)
    @app.exception_handler(EmbeddingError)
    async def bad_request(_: Request, exc: Exception):
        return JSONResponse(status_code=400, content=openai_error(str(exc), "invalid_request_error"))

    @app.exception_handler(CredentialsError)
    async def credentials_error(_: Request, exc: CredentialsError):
        log.error("%s", exc)
        return JSONResponse(status_code=500, content=openai_error(str(exc), "credentials_error"))

    @app.get("/health", include_in_schema=False)
    async def health():
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request):
        if security.metrics is None:
            raise StarletteHTTPException(status_code=404, detail="Not Found")
        if settings.metrics_token:
            auth = request.headers.get("authorization", "")
            presented = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not hmac.compare_digest(presented.encode(), settings.metrics_token.encode()):
                raise StarletteHTTPException(status_code=401, detail="Invalid or missing metrics token")
        return Response(security.metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get("/", include_in_schema=False)
    async def root():
        return {"name": "mantle-gateway", "version": __version__, "openai_base_url": "/v1"}

    for router in (models.router, chat.router, embeddings.router, passthrough.router):
        app.include_router(router)
    if settings.admin_ui_enabled:
        app.include_router(build_admin_router(settings, security))
    if settings.self_service_enabled:
        app.include_router(build_portal_router(settings, security))
    return app
