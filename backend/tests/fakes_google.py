"""A scriptable stand-in for the three Google endpoints J2 may call (served through httpx.MockTransport)."""
from typing import Any
from urllib.parse import parse_qs

import httpx

from app.gmail.oauth import PROFILE_URL, REVOKE_URL, SCOPE_READONLY, TOKEN_URL

CLIENT_ID = "test-client-id.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test-client-secret-0123456789"  # fake
ACCESS_TOKEN = "ya29.FAKE-access-token-sentinel-ACC"
REFRESH_TOKEN = "1//0gFAKE-refresh-token-sentinel-REF"
AUTH_CODE = "4/0AFAKE-authorization-code-sentinel-COD"
ALLOWED = {("POST", TOKEN_URL), ("POST", REVOKE_URL), ("GET", PROFILE_URL)}


class FakeGoogle:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.unexpected: list[str] = []
        self.token_status = 200
        self.token_json: Any = {
            "access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_in": 3599,
            "scope": SCOPE_READONLY, "token_type": "Bearer",
        }
        self.token_raw: bytes | None = None
        self.profile_status = 200
        self.profile_json: Any = {
            "emailAddress": "Me@Example.com", "messagesTotal": 4242, "threadsTotal": 99, "historyId": "777",
        }
        self.revoke_status = 200
        self.revoke_json: Any = {}
        self.raise_on: dict[str, Exception] = {}  # "token" | "profile" | "revoke"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url.copy_with(query=None))
        key = (request.method, url)
        if key not in ALLOWED:
            self.unexpected.append(f"{request.method} {request.url}")
            return httpx.Response(500, json={"error": "unexpected"})
        name = {TOKEN_URL: "token", REVOKE_URL: "revoke", PROFILE_URL: "profile"}[url]
        if name in self.raise_on:
            raise self.raise_on[name]
        if name == "token":
            if self.token_raw is not None:
                return httpx.Response(self.token_status, content=self.token_raw)
            return httpx.Response(self.token_status, json=self.token_json)
        if name == "profile":
            return httpx.Response(self.profile_status, json=self.profile_json)
        return httpx.Response(self.revoke_status, json=self.revoke_json)

    # ---- helpers for assertions
    def calls(self, name: str) -> list[httpx.Request]:
        urls = {"token": TOKEN_URL, "revoke": REVOKE_URL, "profile": PROFILE_URL}
        return [r for r in self.requests if str(r.url.copy_with(query=None)) == urls[name]]

    @staticmethod
    def form(request: httpx.Request) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
