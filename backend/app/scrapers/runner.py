import logging

from .. import db
from ..config import get_settings
from .base import JobScraper
from .remotive import RemotiveScraper

log = logging.getLogger(__name__)

SCRAPERS: list[JobScraper] = [RemotiveScraper()]


def run_scrapers() -> int:
    total = 0
    for scraper in SCRAPERS:
        for keyword in get_settings().keywords:
            try:
                total += db.save_jobs(scraper.fetch(keyword))
            except Exception:  # one failing source/keyword must not stop the others
                log.exception("Scraper %s failed for %r", scraper.name, keyword)
    log.info("Scrape finished: %d new jobs", total)
    return total
