"""Gmail API client (J3a): GET-only, retries, token refresh, rotation, content-free errors."""
import asyncio
import logging

import httpx
import pytest

from app.core.config import Settings
from app.gmail.client import AccountChanged, GmailApiClient, GmailApiError

from .fakes_gmail import ACCESS, REFRESH, ROTATED, FakeGmail, make_message

CLIENT_ID = "fake-client.apps.googleusercontent.com"
CLIENT_SECRET_VALUE = "GOCSPX-fake-client-secret-VALUE"


def settings(**kw) -> Settings:
    return Settings(
        _env_file=None, gmail_oauth_client_id=CLIENT_ID, gmail_oauth_client_secret=CLIENT_SECRET_VALUE,
        gmail_sync_retry_base_seconds=1.0, gmail_sync_retry_max_seconds=30, **kw,
    )


class Env:
    def __init__(self, **kw):
        self.fake = FakeGmail()
        self.sleeps: list[float] = []
        self.rotations: list[str] = []
        self.settings = settings(**kw)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def client(self, **kw) -> GmailApiClient:
        async def on_rotation(token: str) -> None:
            self.rotations.append(token)

        return GmailApiClient(self.settings, REFRESH, on_rotation=kw.pop("on_rotation", on_rotation),
                              transport=self.fake.transport(), sleep=self.sleep, jitter=lambda: 1.0, **kw)


def run(coro):
    return asyncio.run(coro)


async def with_client(env: Env, fn, **kw):
    client = env.client(**kw)
    try:
        return await fn(client)
    finally:
        await client.aclose()


def test_get_message_uses_get_and_bearer_and_refreshes_once():
    env = Env()
    env.fake.add(make_message("m1"))

    async def go(c):
        await c.get_message("m1")
        await c.get_message("m1")

    run(with_client(env, go))
    assert env.fake.token_calls == 1  # access token cached
    methods = {(r.method, r.url.host) for r in env.fake.requests}
    assert methods == {("POST", "oauth2.googleapis.com"), ("GET", "gmail.googleapis.com")}
    gets = env.fake.calls("get:")
    assert gets[0].headers["authorization"] == f"Bearer {ACCESS}-1"
    token_req = env.fake.calls("token")[0]
    assert b"grant_type=refresh_token" in token_req.content and b"scope" not in token_req.content
    assert env.fake.unexpected == []


def test_pagination_of_list_messages():
    env = Env()
    for i in range(5):
        env.fake.add(make_message(f"m{i}", internal_ms=2_000_000_000_000 + i))

    async def go(c):
        ids, token = [], None
        while True:
            page = await c.list_messages(label_id="INBOX", query="after:1", max_results=2, page_token=token)
            ids += page.ids
            token = page.next_page_token
            if not token:
                return ids

    assert run(with_client(env, go)) == ["m4", "m3", "m2", "m1", "m0"]
    assert len(env.fake.calls("list")) == 3


@pytest.mark.parametrize("status,code", [(503, "google_unavailable"), (429, "rate_limited")])
def test_transient_statuses_are_retried_with_backoff_then_succeed(status, code):
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.queue("get:m1", (status, {}), (status, {}))

    async def go(c):
        return await c.get_message("m1")

    assert run(with_client(env, go))["id"] == "m1"
    assert env.sleeps == [1.0, 2.0]  # base 1s doubling; jitter fixed at 1.0 -> factor 1.0
    assert len(env.fake.calls("get:m1")) == 3


def test_retries_are_bounded_and_end_with_a_fixed_code():
    env = Env(gmail_sync_max_retries=2)
    env.fake.queue("get:m1", *[(503, {"error": "secret-body"})] * 5)

    async def go(c):
        await c.get_message("m1")

    with pytest.raises(GmailApiError) as exc:
        run(with_client(env, go))
    assert str(exc.value) == "google_unavailable" == exc.value.code
    assert len(env.fake.calls("get:m1")) == 3 and len(env.sleeps) == 2
    assert "secret-body" not in repr(exc.value) and exc.value.__cause__ is None


def test_retry_after_is_honoured_and_capped():
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.queue("get:m1", (429, {}, {"Retry-After": "7"}), (429, {}, {"Retry-After": "9999"}))
    run(with_client(env, lambda c: c.get_message("m1")))
    assert env.sleeps == [7.0, 30.0]


def test_rate_limit_403_is_retried_but_other_403_is_not():
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.queue("get:m1", (403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}))
    assert run(with_client(env, lambda c: c.get_message("m1")))["id"] == "m1"
    assert len(env.sleeps) == 1

    env2 = Env()
    env2.fake.queue("get:m1", (403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}))
    with pytest.raises(GmailApiError) as exc:
        run(with_client(env2, lambda c: c.get_message("m1")))
    assert exc.value.code == "api_forbidden" and env2.sleeps == []


@pytest.mark.parametrize("exc,code", [
    (httpx.ReadTimeout("x"), "timeout"), (httpx.ConnectError("x"), "network_error"),
])
def test_network_errors_are_retried_then_reported(exc, code):
    env = Env(gmail_sync_max_retries=1)
    env.fake.queue("get:m1", exc, exc)
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("m1")))
    assert e.value.code == code and len(env.sleeps) == 1


def test_404_maps_to_not_found_and_history_expired_without_retry():
    env = Env()
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("missing")))
    assert e.value.code == "not_found" and env.sleeps == []
    env.fake.history_expired = True
    with pytest.raises(GmailApiError) as e2:
        run(with_client(env, lambda c: c.list_history("1")))
    assert e2.value.code == "history_expired"


def test_401_triggers_one_refresh_and_one_replay():
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.queue("get:m1", (401, {"error": "expired"}))
    assert run(with_client(env, lambda c: c.get_message("m1")))["id"] == "m1"
    assert env.fake.token_calls == 2 and env.sleeps == []
    assert env.fake.calls("get:m1")[1].headers["authorization"].endswith("-2")


def test_persistent_401_does_not_loop():
    env = Env()
    env.fake.queue("get:m1", (401, {}), (401, {}), (401, {}))
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("m1")))
    assert e.value.code == "api_forbidden" and env.fake.token_calls == 2


def test_expired_access_token_is_renewed():
    env = Env()
    env.fake.add(make_message("m1"))
    now = [0.0]

    async def go(c):
        await c.get_message("m1")
        now[0] += 10_000
        await c.get_message("m1")

    run(with_client(env, go, clock=lambda: now[0]))
    assert env.fake.token_calls == 2


def test_invalid_grant_is_reported_and_never_retried():
    env = Env()
    env.fake.queue("token", (400, {"error": "invalid_grant", "error_description": "Token has been revoked"}))
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("m1")))
    assert e.value.code == "invalid_grant" and env.sleeps == [] and env.fake.calls("get:") == []
    assert "revoked" not in repr(e.value)


@pytest.mark.parametrize("status,body,code", [
    (400, {"error": "invalid_client"}, "client_misconfigured"),
    (401, {"error": "unauthorized_client"}, "client_misconfigured"),
    (400, {"error": "something_else"}, "google_error"),
])
def test_other_token_errors(status, body, code):
    env = Env()
    env.fake.queue("token", (status, body))
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("m1")))
    assert e.value.code == code and env.sleeps == []


def test_token_endpoint_5xx_is_retried_4xx_is_not():
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.queue("token", (503, {}), (429, {}))
    assert run(with_client(env, lambda c: c.get_message("m1")))["id"] == "m1"
    assert len(env.sleeps) == 2


def test_broader_scope_is_refused():
    env = Env()
    env.fake.token_json = {"scope": f"{'https://www.googleapis.com/auth/gmail.readonly'} https://mail.google.com/"}
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("m1")))
    assert e.value.code == "scope_mismatch" and env.fake.calls("get:") == []


def test_rotation_is_handed_to_the_caller_before_the_new_access_token_is_used():
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.token_json = {"refresh_token": ROTATED}
    order: list[str] = []

    async def on_rotation(token: str) -> None:
        order.append(f"rotated:{token == ROTATED}")
        assert env.fake.calls("get:") == []  # nothing was fetched with the new access token yet

    env.fake.on_request = lambda r, k: order.append(k) if k.startswith("get:") else None
    run(with_client(env, lambda c: c.get_message("m1"), on_rotation=on_rotation))
    assert order == ["rotated:True", "get:m1"]


def test_rotation_refused_by_the_caller_aborts_without_using_the_token():
    env = Env()
    env.fake.token_json = {"refresh_token": ROTATED}

    async def refuse(token: str) -> None:
        raise AccountChanged

    with pytest.raises(AccountChanged):
        run(with_client(env, lambda c: c.get_message("m1"), on_rotation=refuse))
    assert env.fake.calls("get:") == []


def test_the_rotated_refresh_token_is_used_for_the_next_refresh():
    env = Env()
    env.fake.add(make_message("m1"))
    env.fake.token_json = {"refresh_token": ROTATED}
    now = [0.0]

    async def go(c):
        await c.get_message("m1")
        now[0] += 10_000
        await c.get_message("m1")

    run(with_client(env, go, clock=lambda: now[0]))
    assert b"1%2F%2F0gFAKE-gmail-ROTATED-sentinel" in env.fake.calls("token")[1].content


def test_response_size_is_capped():
    env = Env(gmail_sync_max_message_bytes=100_000)
    env.fake.add(make_message("big", text="x" * 400_000))
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("big")))
    assert e.value.code == "too_large"


@pytest.mark.parametrize("body", [[1, 2], "text"])
def test_non_object_json_is_invalid_response(body):
    env = Env()
    env.fake.queue("profile", (200, body))
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_profile_history_id()))
    assert e.value.code == "invalid_response"


def test_malformed_history_id_is_invalid_response():
    env = Env()
    env.fake.queue("profile", (200, {"historyId": "abc"}))
    with pytest.raises(GmailApiError):
        run(with_client(env, lambda c: c.get_profile_history_id()))


def test_history_request_shape_and_paging():
    env = Env(gmail_sync_page_size=10)
    env.fake.history_records = [{"id": str(100 + i), "messagesAdded": []} for i in range(25)]

    async def go(c):
        out, token, final = [], None, None
        while True:
            page = await c.list_history("99", token)
            out += page.records
            final = page.history_id
            token = page.next_page_token
            if not token:
                return out, final

    records, final = run(with_client(env, go))
    assert len(records) == 25 and final == "6000"
    q = env.fake.calls("history")[0].url.params
    assert q.get_list("historyTypes") == ["messageAdded", "messageDeleted", "labelAdded", "labelRemoved"]
    assert "labelId" not in q  # no label filter: archive / spam moves must stay visible


def test_request_allow_list_blocks_anything_but_get_gmail_and_post_token():
    env = Env()

    async def go(c):
        for method, url in [("POST", "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"),
                            ("DELETE", "https://gmail.googleapis.com/gmail/v1/users/me/messages/m1"),
                            ("GET", "https://evil.example/gmail/v1/users/me/messages"),
                            ("POST", "https://oauth2.googleapis.com/revoke"),
                            ("GET", "https://gmail.googleapis.com/gmail/v1/users/me/")]:
            if url.endswith("/"):
                continue
            with pytest.raises(RuntimeError):
                await c._http.request(method, url)

    run(with_client(env, go))
    assert env.fake.requests == []  # refused before leaving the client


def test_no_secret_in_logs_or_error_text(caplog):
    caplog.set_level(logging.DEBUG)
    env = Env(gmail_sync_max_retries=1)
    env.fake.queue("get:m1", (503, {"detail": "body-sentinel"}), (503, {"detail": "body-sentinel"}))
    env.fake.token_json = {"refresh_token": ROTATED}
    with pytest.raises(GmailApiError) as e:
        run(with_client(env, lambda c: c.get_message("m1")))
    text = caplog.text + repr(e.value) + str(e.value)
    for secret in (ACCESS, REFRESH, ROTATED, CLIENT_SECRET_VALUE, "body-sentinel"):
        assert secret not in text


def test_refresh_token_is_dropped_on_close():
    env = Env()
    c = env.client()
    run(c.aclose())
    assert c._refresh_token is None and c._access is None
