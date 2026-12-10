"""Defensive parser of one Gmail ``messages.get(format=full)`` resource (J3a).

Pure functions: no database, no network, no logging, no side effect. That is what allows the sync service to run
the parsing in a worker thread (``asyncio.to_thread``) and simply discard the result if the run is cancelled.

What is kept: identity, addresses, subject, labels, attachment *descriptions* (name / MIME type / size) and a
plain-text preview. What is never kept: raw message, HTML, snippet, routing headers, attachment content. HTML is
only converted to text; it is never rendered, never fetched, no link is followed.
"""
import base64
import binascii
import codecs
import contextlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.header import decode_header, make_header
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from typing import Any

MAX_DEPTH = 10
MAX_PARTS = 200
MAX_ATTACHMENTS = 50
MAX_RECIPIENTS = 20
MAX_LABELS = 100
MAX_HTML_CHARS = 500_000
_CHUNK = 64_000

_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
_HISTORY_ID = re.compile(r"^[0-9]{1,32}$")
_LABEL = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ADDRESS = re.compile(r"^[^@\s<>,;\"'()\[\]\\]{1,64}@[^@\s<>,;\"'()\[\]\\]{1,255}$")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class ParsedMessage:
    gmail_message_id: str
    thread_id: str | None
    history_id: str | None
    received_at: datetime
    sender: str
    sender_name: str | None
    reply_to: str | None
    subject: str
    recipients: list[str]
    rfc_message_id: str | None
    in_reply_to: str | None
    references_header: str | None
    label_ids: list[str]
    direction: str  # "inbound" | "outbound"
    status: str  # "unread" | "read": derived from the UNREAD label only
    has_attachments: bool
    attachments: list[dict[str, Any]]
    body_preview: str | None


@dataclass(frozen=True)
class MessageSkip:
    """A message that is deliberately not stored. ``reason`` is a fixed code, never content."""

    reason: str  # "malformed" | "too_large"


# ----------------------------------------------------------------------------------------------------- text
def clean_text(value: str, *, keep_newlines: bool = False) -> str:
    """Remove control characters (and line breaks unless asked) so a header can never smuggle structure."""
    out = []
    for ch in value:
        cat = unicodedata.category(ch)
        if ch in ("\n", "\t") and keep_newlines:
            out.append(ch)
        elif cat in ("Cc", "Cs", "Co", "Cn") or ch in ("\u2028", "\u2029", "\ufeff", "\u200b"):
            out.append(" " if ch in ("\n", "\r", "\t", "\u2028", "\u2029") else "")
        else:
            out.append(ch)
    return "".join(out)


def _normalise_body(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = clean_text(text, keep_newlines=True)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _decode_header_value(value: str) -> str:
    try:
        decoded = str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - any malformed encoded-word: keep the raw text
        decoded = value
    return clean_text(decoded).strip()


# ----------------------------------------------------------------------------------------------- html -> text
_SKIPPED = frozenset({"script", "style", "head", "title", "template", "noscript", "svg", "object", "iframe"})
_BLOCKS = frozenset({
    "p", "div", "br", "tr", "li", "ul", "ol", "table", "blockquote", "section", "article", "header", "footer",
    "hr", "h1", "h2", "h3", "h4", "h5", "h6", "pre",
})


class _Enough(Exception):
    pass


class _HtmlToText(HTMLParser):
    def __init__(self, limit: int) -> None:
        super().__init__(convert_charrefs=True)
        self._limit = limit
        self._skip = 0
        self._size = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIPPED:
            self._skip += 1
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self.parts.append(data)
        self._size += len(data)
        if self._size > self._limit:
            raise _Enough


def html_to_text(html: str, limit: int) -> str:
    """Visible text of an HTML fragment. Bounded input, bounded output, never raises."""
    parser = _HtmlToText(limit * 2)
    html = html[:MAX_HTML_CHARS]
    with contextlib.suppress(_Enough, Exception):  # tolerant: whatever was gathered so far is used
        for i in range(0, len(html), _CHUNK):
            parser.feed(html[i:i + _CHUNK])
        parser.close()
    return "".join(parser.parts)


# --------------------------------------------------------------------------------------------- MIME parts
def _headers(part: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    raw = part.get("headers")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("value"), str):
                out.setdefault(item["name"].lower(), item["value"])
    return out


def _charset(content_type: str | None) -> str:
    match = re.search(r"charset\s*=\s*\"?([A-Za-z0-9._:-]+)", content_type or "", re.IGNORECASE)
    if match:
        try:
            return codecs.lookup(match.group(1)).name
        except LookupError:
            pass
    return "utf-8"


def _decode_body(part: dict[str, Any], max_bytes: int) -> str | None:
    body = part.get("body")
    if not isinstance(body, dict):
        return None
    data, size = body.get("data"), body.get("size")
    if not isinstance(data, str) or not data:
        return None
    if isinstance(size, int) and size > max_bytes:
        return None
    if len(data) > (max_bytes * 4) // 3 + 8:  # size is only a claim: the payload itself is checked too
        return None
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(raw) > max_bytes:
        return None
    return raw.decode(_charset(_headers(part).get("content-type")), errors="replace")


def _is_attachment(part: dict[str, Any], headers: dict[str, str]) -> bool:
    body = part.get("body")
    has_id = isinstance(body, dict) and bool(body.get("attachmentId"))
    disposition = headers.get("content-disposition", "").strip().lower()
    return bool(part.get("filename")) or has_id or disposition.startswith("attachment")


def _walk(payload: Any, max_bytes: int) -> tuple[str | None, str | None, list[dict[str, Any]], bool]:
    """(first text/plain, first text/html, attachment descriptions, any attachment) of a payload tree."""
    plain: str | None = None
    html: str | None = None
    attachments: list[dict[str, Any]] = []
    any_attachment = False
    stack: list[tuple[Any, int]] = [(payload, 0)]
    seen = 0
    while stack:
        part, depth = stack.pop()
        if not isinstance(part, dict):
            continue
        seen += 1
        if seen > MAX_PARTS:
            break
        headers = _headers(part)
        mime = part.get("mimeType") if isinstance(part.get("mimeType"), str) else ""
        mime = mime.lower()
        if _is_attachment(part, headers):
            any_attachment = True
            if len(attachments) < MAX_ATTACHMENTS:
                body = part.get("body") if isinstance(part.get("body"), dict) else {}
                size = body.get("size")
                name = part.get("filename")
                attachments.append({
                    "filename": clean_text(name)[:255] if isinstance(name, str) else None,
                    "mime_type": clean_text(mime)[:100] or None,
                    "size": size if isinstance(size, int) and size >= 0 else None,
                })
            continue  # attachment content is never decoded, even when Gmail inlines it
        if mime.startswith("multipart/"):
            children = part.get("parts")
            if isinstance(children, list) and depth < MAX_DEPTH:
                stack.extend((child, depth + 1) for child in reversed(children))
        elif mime == "text/plain" and plain is None:
            plain = _decode_body(part, max_bytes)
        elif mime == "text/html" and html is None:
            html = _decode_body(part, max_bytes)
    return plain, html, attachments, any_attachment


# ----------------------------------------------------------------------------------------------- the parser
def _address(value: str | None) -> tuple[str | None, str | None]:
    """(lower-case address, display name) of a From/Reply-To header; address None when unusable."""
    if not value:
        return None, None
    name, addr = parseaddr(clean_text(value))
    addr = addr.strip().lower()
    if len(addr) > 320 or not _ADDRESS.fullmatch(addr):
        return None, None
    return addr, (_decode_header_value(name)[:255] or None)


def parse_message(raw: object, *, preview_chars: int, max_bytes: int) -> ParsedMessage | MessageSkip:
    """Parse one Gmail message resource; returns a ``MessageSkip`` (fixed code) when it must not be stored."""
    if not isinstance(raw, dict):
        return MessageSkip("malformed")
    message_id = raw.get("id")
    if not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id):
        return MessageSkip("malformed")
    estimate = raw.get("sizeEstimate")
    if isinstance(estimate, int) and estimate > max_bytes:
        return MessageSkip("too_large")
    internal = raw.get("internalDate")
    if not isinstance(internal, str) or not internal.isdigit() or len(internal) > 15:
        return MessageSkip("malformed")
    try:
        received_at = _EPOCH + timedelta(milliseconds=int(internal))
    except OverflowError:
        return MessageSkip("malformed")
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        return MessageSkip("malformed")
    headers = _headers(payload)
    sender, sender_name = _address(headers.get("from"))
    if sender is None:
        return MessageSkip("malformed")
    reply_to, _ = _address(headers.get("reply-to"))

    labels: list[str] = []
    raw_labels = raw.get("labelIds")
    if isinstance(raw_labels, list):
        labels = [x for x in raw_labels if isinstance(x, str) and _LABEL.fullmatch(x)][:MAX_LABELS]

    recipients: list[str] = []
    for _, addr in getaddresses([clean_text(headers.get(k, "")) for k in ("to", "cc")]):
        addr = addr.strip().lower()
        if _ADDRESS.fullmatch(addr) and addr not in recipients:
            recipients.append(addr)
    recipients = recipients[:MAX_RECIPIENTS]

    plain, html, attachments, any_attachment = _walk(payload, max_bytes)
    text = _normalise_body(plain) if plain and plain.strip() else ""
    if not text and html:
        text = _normalise_body(html_to_text(html, preview_chars))
    thread_id = raw.get("threadId")
    history_id = raw.get("historyId")

    def header(name: str, limit: int) -> str | None:
        value = headers.get(name)
        return (clean_text(value).strip()[:limit] or None) if value else None

    return ParsedMessage(
        gmail_message_id=message_id,
        thread_id=thread_id if isinstance(thread_id, str) and _MESSAGE_ID.fullmatch(thread_id) else None,
        history_id=history_id if isinstance(history_id, str) and _HISTORY_ID.fullmatch(history_id) else None,
        received_at=received_at,
        sender=sender,
        sender_name=sender_name,
        reply_to=reply_to,
        subject=_decode_header_value(headers.get("subject", ""))[:998],
        recipients=recipients,
        rfc_message_id=header("message-id", 998),
        in_reply_to=header("in-reply-to", 998),
        references_header=header("references", 2000),
        label_ids=labels,
        direction="outbound" if "SENT" in labels else "inbound",
        status="unread" if "UNREAD" in labels else "read",
        has_attachments=any_attachment,
        attachments=attachments,
        body_preview=text[:preview_chars] or None,
    )
