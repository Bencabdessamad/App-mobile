from apscheduler.schedulers.background import BackgroundScheduler

from .config import get_settings
from .gmail.reader import sync_emails
from .scrapers.runner import run_scrapers


def build_scheduler() -> BackgroundScheduler:
    s = get_settings()
    scheduler = BackgroundScheduler()
    scheduler.add_job(run_scrapers, "interval", minutes=s.scrape_interval_minutes, id="scrape")
    scheduler.add_job(sync_emails, "interval", minutes=s.gmail_interval_minutes, id="gmail")
    return scheduler
