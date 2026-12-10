from fastapi import APIRouter, Depends

from app.api.security import require_api_token

from .routes import (
    applications,
    discovery,
    gmail,
    gmail_emails,
    gmail_sync,
    jobs,
    profile,
    scoring,
)

# EVERY route registered on this router requires the personal API token. Public routes (/health) live elsewhere.
api_router = APIRouter(dependencies=[Depends(require_api_token)])
api_router.include_router(jobs.router)
api_router.include_router(applications.router)
api_router.include_router(discovery.router)
api_router.include_router(scoring.router)
api_router.include_router(profile.router)
api_router.include_router(gmail.router)
api_router.include_router(gmail_emails.router)
api_router.include_router(gmail_sync.router)
