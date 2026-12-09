from fastapi import APIRouter

from .routes import applications, discovery, jobs, profile, scoring

api_router = APIRouter()
api_router.include_router(jobs.router)
api_router.include_router(applications.router)
api_router.include_router(discovery.router)
api_router.include_router(scoring.router)
api_router.include_router(profile.router)
