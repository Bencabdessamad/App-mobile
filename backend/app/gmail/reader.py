import logging
from email.utils import parsedate_to_datetime
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .. import db
from ..config import get_settings
from ..models import EmailMessage

log = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

_CATEGORIES: list[tuple[str, tuple[str, ...]]] = [
    ("rejection", ("regret", "malheureusement", "unfortunately", "not selected", "ne donnerons pas suite")),
    ("interview", ("entretien", "interview", "rendez-vous", "call with")),
    ("application_received", ("accusé", "bien reçu", "received your application", "thank you for applying")),
]


def classify(subject: str, snippet: str) -> str:
    text = f"{subject} {snippet}".lower()
    for category, markers in _CATEGORIES:
        if any(m in text for m in markers):
            return category
    return "other"


def parse_message(msg: dict[str, Any]) -> EmailMessage:
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    subject = headers.get("subject", "")
    snippet = str(msg.get("snippet", ""))
    try:
        received = parsedate_to_datetime(headers["date"]).isoformat()
    except (KeyError, TypeError, ValueError):
        received = ""
    return EmailMessage(
        gmail_id=str(msg["id"]),
        sender=headers.get("from", ""),
        subject=subject,
        snippet=snippet,
        received_at=received,
        category=classify(subject, snippet),
    )


def _credentials() -> Credentials:
    s = get_settings()
    creds: Credentials | None = None
    if s.gmail_token_path.exists():
        creds = Credentials.from_authorized_user_file(str(s.gmail_token_path), SCOPES)  # type: ignore[no-untyped-call]
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())  # type: ignore[no-untyped-call]
    else:
        # Interactive, first run only: run `python -m app.gmail.reader` locally.
        flow = InstalledAppFlow.from_client_secrets_file(str(s.gmail_credentials_path), SCOPES)
        creds = flow.run_local_server(port=0)
    s.gmail_token_path.write_text(creds.to_json())
    return creds


def fetch_emails(max_results: int = 50) -> list[EmailMessage]:
    service = build("gmail", "v1", credentials=_credentials(), cache_discovery=False)
    listing = (
        service.users().messages()
        .list(userId="me", q=get_settings().gmail_query, maxResults=max_results)
        .execute()
    )
    out: list[EmailMessage] = []
    for ref in listing.get("messages", []):
        msg = (
            service.users().messages()
            .get(userId="me", id=ref["id"], format="metadata",
                 metadataHeaders=["From", "Subject", "Date"])
            .execute()
        )
        out.append(parse_message(msg))
    return out


def sync_emails() -> int:
    s = get_settings()
    if not s.gmail_token_path.exists():
        log.warning("Gmail not authorised yet; run `python -m app.gmail.reader` once.")
        return 0
    return db.save_emails(fetch_emails())


if __name__ == "__main__":
    db.init_db()
    print(f"{sync_emails()} new emails stored")
