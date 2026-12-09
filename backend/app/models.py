from pydantic import BaseModel


class Job(BaseModel):
    source: str
    external_id: str
    title: str
    company: str
    location: str = ""
    url: str
    description: str = ""
    published_at: str = ""


class JobOut(Job):
    id: int


class EmailMessage(BaseModel):
    gmail_id: str
    sender: str
    subject: str
    snippet: str
    received_at: str
    category: str


class EmailOut(EmailMessage):
    id: int


class CVRequest(BaseModel):
    job_id: int | None = None
    keywords: list[str] = []
    variant: str = "default"
