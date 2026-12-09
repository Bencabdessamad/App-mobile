from fastapi import APIRouter

from .routes import applications, discovery, jobs

api_router = APIRouter()
api_router.include_router(jobs.router)
api_router.include_router(applications.router)
api_router.include_router(discovery.router)
