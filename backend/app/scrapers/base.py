from typing import Protocol

from ..models import Job


class JobScraper(Protocol):
    name: str

    def fetch(self, keyword: str) -> list[Job]: ...
