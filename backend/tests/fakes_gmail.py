"""Scriptable stand-in for Gmail + Google's token endpoint (httpx.MockTransport). Never touches the network."""
import base64
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx

GMAIL_HOST = "gmail.googleapis.com"
API_ROOT = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DAY_MS = 86_400_000
BASE_MS = 1_760_000_000_000  # an arbitrary fixed "now" (ms)


def b64(text: str | bytes) -> str:
    raw = text.encode() if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def part(mime: str, text: str | bytes | None = None, *, filename: str = "", attachment_id: str | None = None,
         size: int | None = None, headers: list[tuple[str, str]] | None = None, parts: list[dict] | None = None,
         charset: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if text is not None:
        raw = text.encode(charset or "utf-8") if isinstance(text, str) else text
        body = {"size": len(raw) if size is None else size, "data": b64(raw)}
    elif size is not None:
        body = {"size": size}
    if attachment_id:
        body["attachmentId"] = attachment_id
    hs = [{"name": k, "value": v} for k, v in (headers or [])]
    if charset:
        hs.append({"name": "Content-Type", "value": f'{mime}; charset="{charset}"'})
    out: dict[str, Any] = {"mimeType": mime, "filename": filename, "headers": hs, "body": body}
    if parts is not None:
        out["parts"] = parts
    return out


def make_message(
    mid: str = "m1", *, thread: str | None = None, labels: list[str] | None = None,
    sender: str = "Jane Recruiter <jane@corp.example>", subject: str = "Interview invitation",
    text: str | None = "Hello,\nWe would like to meet you.", html: str | None = None,
    internal_ms: int = BASE_MS, history_id: str = "1000", to: str = "me@example.com", cc: str | None = None,
    attachments: list[dict] | None = None, extra_headers: list[tuple[str, str]] | None = None,
    reply_to: str | None = None, size_estimate: int | None = None, payload: Any = None,
) -> dict[str, Any]:
    alternatives = []
    if text is not None:
        alternatives.append(part("text/plain", text))
    if html is not None:
        alternatives.append(part("text/html", html))
    if payload is None:
        if len(alternatives) == 1 and not attachments:
            payload = alternatives[0]
        else:
            payload = part("multipart/alternative", parts=alternatives)
        if attachments:
            payload = part("multipart/mixed", parts=[payload, *attachments])
    hs = [("From", sender), ("To", to), ("Subject", subject), ("Message-ID", f"<{mid}@mail.example>")]
    if cc:
        hs.append(("Cc", cc))
    if reply_to:
        hs.append(("Reply-To", reply_to))
    hs.extend(extra_headers or [])
    payload["headers"] = [*payload.get("headers", []), *[{"name": k, "value": v} for k, v in hs]]
    out: dict[str, Any] = {
        "id": mid, "threadId": thread or f"t-{mid}", "labelIds": labels if labels is not None else ["INBOX", "UNREAD"],
        "historyId": history_id, "internalDate": str(internal_ms), "payload": payload,
        "sizeEstimate": size_estimate if size_estimate is not None else 2048,
    }
    return out


def attachment(name: str = "cv.pdf", mime: str = "application/pdf", size: int = 5000) -> dict[str, Any]:
    return part(mime, filename=name, attachment_id=f"att-{name}", size=size)


ACCESS = "ya29.FAKE-gmail-access-sentinel"
REFRESH = "1//0gFAKE-gmail-refresh-sentinel"
ROTATED = "1//0gFAKE-gmail-ROTATED-sentinel"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


class FakeGmail:
    """Gmail API + token endpoint. Anything outside {GET gmail users/me/*, POST oauth2 /token} is recorded."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.unexpected: list[str] = []
        self.messages: dict[str, dict[str, Any]] = {}
        self.profile_history_id = "5000"
        self.history_records: list[dict[str, Any]] = []
        self.history_current = "6000"
        self.history_expired = False
        self.script: dict[str, list[Any]] = {}  # key -> queue of (status, json, headers) | Exception
        self.gates: dict[str, Any] = {}  # key -> asyncio.Event awaited before answering
        self.token_calls = 0
        self.token_json: dict[str, Any] = {}
        self.token_status = 200
        self.on_request: Callable[[httpx.Request, str], None] | None = None

    # --- setup helpers
    def add(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.messages[msg["id"]] = msg
        return msg

    def queue(self, key: str, *responses: Any) -> None:
        self.script.setdefault(key, []).extend(responses)

    def calls(self, key_prefix: str) -> list[httpx.Request]:
        return [r for r in self.requests if self._key(r).startswith(key_prefix)]

    @staticmethod
    def _key(request: httpx.Request) -> str:
        if request.url.host != GMAIL_HOST:
            return "token"
        path = request.url.path.removeprefix("/gmail/v1/users/me")
        if path == "/profile":
            return "profile"
        if path == "/messages":
            return "list"
        if path.startswith("/messages/"):
            return "get:" + path.removeprefix("/messages/")
        if path == "/history":
            return "history"
        return "other:" + path

    # --- transport
    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = self._key(request)
        if self.on_request is not None:
            self.on_request(request, key)
        ok = (request.method == "POST" and key == "token" and str(request.url.copy_with(query=None)) == TOKEN_URL) \
            or (request.method == "GET" and request.url.host == GMAIL_HOST and not key.startswith("other:"))
        if not ok:
            self.unexpected.append(f"{request.method} {request.url.copy_with(query=None)}")
            return httpx.Response(500, json={"error": "unexpected"})
        gate = self.gates.get(key)
        if gate is not None:
            await gate.wait()
        queued = self.script.get(key)
        if queued:
            item = queued.pop(0)
            if isinstance(item, Exception):
                raise item
            if item is not None:
                status, body, *rest = item
                return httpx.Response(status, json=body, headers=rest[0] if rest else None)
        return self._answer(request, key)

    def _answer(self, request: httpx.Request, key: str) -> httpx.Response:
        q = parse_qs(request.url.query.decode())
        if key == "token":
            self.token_calls += 1
            body = {"access_token": f"{ACCESS}-{self.token_calls}", "expires_in": 3599, "scope": SCOPE,
                    "token_type": "Bearer", **self.token_json}
            return httpx.Response(self.token_status, json=body)
        if key == "profile":
            return httpx.Response(200, json={"emailAddress": "me@example.com", "historyId": self.profile_history_id})
        if key == "list":
            return self._list(q)
        if key.startswith("get:"):
            msg = self.messages.get(key[4:])
            if msg is None:
                return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})
            return httpx.Response(200, content=json.dumps(msg))
        if key == "history":
            return self._history(q)
        return httpx.Response(404, json={})

    def _list(self, q: dict[str, list[str]]) -> httpx.Response:
        label = q["labelIds"][0]
        after_ms = 0
        for token in q.get("q", [""])[0].split():
            if token.startswith("after:"):
                after_ms = int(token.removeprefix("after:")) * 1000
        rows = [m for m in self.messages.values()
                if label in m.get("labelIds", []) and not {"SPAM", "TRASH"} & set(m.get("labelIds", []))
                and int(m["internalDate"]) > after_ms]
        rows.sort(key=lambda m: (-int(m["internalDate"]), m["id"]))
        size = int(q["maxResults"][0])
        offset = int(q["pageToken"][0].removeprefix("p")) if "pageToken" in q else 0
        page = rows[offset:offset + size]
        body: dict[str, Any] = {"resultSizeEstimate": len(rows)}
        if page:
            body["messages"] = [{"id": m["id"], "threadId": m["threadId"]} for m in page]
        if offset + size < len(rows):
            body["nextPageToken"] = f"p{offset + size}"
        return httpx.Response(200, json=body)

    def _history(self, q: dict[str, list[str]]) -> httpx.Response:
        if self.history_expired:
            return httpx.Response(404, json={"error": {"code": 404, "message": "Requested entity was not found."}})
        start = int(q["startHistoryId"][0])
        rows = [r for r in self.history_records if int(r["id"]) > start]
        size = int(q["maxResults"][0])
        offset = int(q["pageToken"][0].removeprefix("h")) if "pageToken" in q else 0
        body: dict[str, Any] = {"historyId": self.history_current}
        if rows[offset:offset + size]:
            body["history"] = rows[offset:offset + size]
        if offset + size < len(rows):
            body["nextPageToken"] = f"h{offset + size}"
        return httpx.Response(200, json=body)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)
