import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from . import db
from .config import get_settings
from .cv.generator import render_pdf
from .cv.selector import load_master_cv, tailor_cv
from .models import CVRequest, EmailOut, JobOut
from .scheduler import build_scheduler
from .scrapers.runner import run_scrapers
from .gmail.reader import sync_emails


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    db.init_db()
    scheduler = build_scheduler()
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)


app = FastAPI(title="App-mobile backend", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/jobs", response_model=list[JobOut])
def jobs(limit: int = 50) -> list[JobOut]:
    return db.list_jobs(limit)


@app.post("/jobs/scrape")
def scrape() -> dict[str, int]:
    return {"new_jobs": run_scrapers()}


@app.get("/emails", response_model=list[EmailOut])
def emails(limit: int = 50) -> list[EmailOut]:
    return db.list_emails(limit)


@app.post("/emails/sync")
def emails_sync() -> dict[str, int]:
    return {"new_emails": sync_emails()}


@app.post("/cv/generate")
def generate_cv(req: CVRequest) -> FileResponse:
    settings = get_settings()
    job_text = ""
    slug = "master"
    if req.job_id is not None:
        job = db.get_job(req.job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        job_text = f"{job.title} {job.description}"
        slug = f"job{job.id}-" + re.sub(r"[^a-z0-9]+", "-", job.company.lower()).strip("-")
    cv = tailor_cv(load_master_cv(settings.master_cv_path), req.keywords, job_text, req.variant)
    path = render_pdf(cv, settings.output_dir / f"cv-{slug}.pdf")
    return FileResponse(path, media_type="application/pdf", filename=path.name)
