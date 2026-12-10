import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.deps import (
    get_connector_registry,
    get_gmail_sync_service,
    get_oauth_flow_store,
    get_session_factory,
)
from app.api.router import api_router
from app.api.routes import gmail_callback, health
from app.core.config import get_settings
from app.core.exceptions import ConflictError, InvalidRequestError, NotFoundError
from app.core.log_redaction import install_log_redaction
from app.gmail.lifecycle import start_gmail, stop_gmail
from app.gmail.periodic import start_periodic, stop_periodic
from app.gmail.single_worker import SingleWorkerGuard, check_worker_count
from app.profile import ProfileError, ProfileNotFoundError
from app.scheduler import start_scheduler, stop_scheduler
from app.services.discovery_service import DiscoveryService

log = logging.getLogger(__name__)


def _secret_values() -> list[str]:
    """Every configured secret, so that none can ever be written to a log verbatim."""
    s = get_settings()
    secrets = [
        v.get_secret_value()
        for v in (s.api_access_token, s.gmail_token_encryption_key, s.gmail_oauth_client_secret, s.ai_api_key)
        if v is not None
    ]
    return secrets + get_oauth_flow_store().secret_values()  # the live OAuth state and PKCE verifier too


def create_app() -> FastAPI:
    settings = get_settings()
    install_log_redaction(_secret_values)
    if settings.gmail_enabled:
        check_worker_count()  # explicit startup failure: the OAuth flow lives in this process's memory
        logging.getLogger("httpx").setLevel(logging.WARNING)  # no request line of the Google calls in the logs
    if settings.api_access_token is None:
        log.warning("API_ACCESS_TOKEN is not set: every private route answers 503 until it is configured")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        install_log_redaction(_secret_values)  # again: uvicorn configures its logging before the app starts
        service = DiscoveryService(get_session_factory(), get_connector_registry(), settings)
        guard = SingleWorkerGuard() if get_settings().gmail_enabled else None
        sync = None
        if guard is not None:
            sync = get_gmail_sync_service(get_session_factory())  # the same singleton the requests use
            start_gmail(guard, sync)  # lock first (raises SingleWorkerError if held elsewhere), THEN the orphan sweep
        scheduler = start_scheduler(settings, service.run_scheduled)  # non-blocking
        app.state.scheduler = scheduler
        periodic = start_periodic(settings, sync, get_session_factory()) if sync is not None else None
        try:
            yield
        finally:
            await stop_periodic(periodic)  # first: no new run can be admitted once the loop is gone
            stop_scheduler(scheduler)
            if guard is not None and sync is not None:
                await stop_gmail(guard, sync)  # releases the lock only after a really clean stop

    app = FastAPI(
        title=settings.app_name, version=settings.app_version, debug=settings.debug,
        lifespan=lifespan,
        # The API description is itself sensitive: interactive docs only in debug mode.
        docs_url="/docs" if settings.debug else None,
        redoc_url="/redoc" if settings.debug else None,
        openapi_url="/openapi.json" if settings.debug else None,
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(InvalidRequestError)
    async def _invalid_request(_: Request, exc: InvalidRequestError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(ProfileError)
    async def _profile_error(_: Request, exc: ProfileError) -> JSONResponse:
        status = 404 if isinstance(exc, ProfileNotFoundError) else 503
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    app.include_router(health.router)
    # The OAuth redirect target: public by necessity, guarded by loopback + single-use state + PKCE.
    app.include_router(gmail_callback.router, prefix=settings.api_prefix)
    app.include_router(api_router, prefix=settings.api_prefix)
    return app


app = create_app()
