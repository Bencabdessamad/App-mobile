from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.deps import get_connector_registry, get_session_factory
from app.api.router import api_router
from app.api.routes import health
from app.core.config import get_settings
from app.core.exceptions import ConflictError, InvalidRequestError, NotFoundError
from app.profile import ProfileError, ProfileNotFoundError
from app.scheduler import start_scheduler, stop_scheduler
from app.services.discovery_service import DiscoveryService


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = DiscoveryService(get_session_factory(), get_connector_registry(), settings)
        scheduler = start_scheduler(settings, service.run_scheduled)  # non-blocking
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            stop_scheduler(scheduler)

    app = FastAPI(
        title=settings.app_name, version=settings.app_version, debug=settings.debug,
        lifespan=lifespan,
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
    app.include_router(api_router, prefix=settings.api_prefix)
    return app


app = create_app()
