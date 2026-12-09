from fastapi import APIRouter

from .routes import applications, jobs

api_router = APIRouter()
api_router.include_router(jobs.router)
api_router.include_router(applications.router)
