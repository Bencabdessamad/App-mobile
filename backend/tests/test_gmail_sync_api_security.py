"""J3b security: authentication, no leak (responses, logs), no new capability, no network from the routes."""
import asyncio
import inspect
import logging
import re
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.main import app
from app.schemas import gmail_sync as schemas

from .fakes_gmail import ACCESS, REFRESH, ROTATED, FakeGmail, attachment, make_message
from .sync_api_helpers import AUTH, BASE, TOKEN, api_client, poll_until_done, post
from .sync_helpers import World

APP = Path(__file__).parent.parent / "app"
SUBJECT, BODY, SENDER = "SUBJECT-SENTINEL-offer", "BODY-SENTINEL-salary 98765", "sender-sentinel@secret-corp.example"


def run(coro):
    return asyncio.run(coro)


ENDPOINTS = [("POST", BASE), ("GET", f"{BASE}/runs"), ("GET", f"{BASE}/runs/00000000-0000-0000-0000-000000000001")]


# ------------------------------------------------------------------------------------ authentication
@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer wrong-token"}, {"Authorization": f"Basic {TOKEN}"}, {"Authorization": "Bearer"},
    {"Authorization": f"bearer  {TOKEN}x"}, {"X-Api-Token": TOKEN},
])
def test_every_route_answers_401_without_the_right_token_and_does_nothing(
    world: World, fake_gmail: FakeGmail, method: str, path: str, headers: dict
):
    world.connect()

    async def scenario():
        async with api_client(world, auth=False) as c:
            return await c.request(method, path, headers=headers)

    r = run(scenario())
    assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"
    assert world.runs() == [] and fake_gmail.requests == [] and world.service.active_run_id is None


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_the_token_is_never_read_from_the_url(world: World, method: str, path: str):
    async def scenario():
        async with api_client(world, auth=False) as c:
            return await c.request(method, path, params={"access_token": TOKEN, "token": TOKEN, "api_key": TOKEN})

    assert run(scenario()).status_code == 401


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_without_a_configured_token_every_route_fails_closed_with_503(
    world: World, fake_gmail: FakeGmail, monkeypatch, method: str, path: str
):
    world.connect()
    monkeypatch.delenv("API_ACCESS_TOKEN", raising=False)
    get_settings.cache_clear()

    async def scenario():
        async with api_client(world, auth=False) as c:
            return await c.request(method, path, headers=AUTH)

    assert run(scenario()).status_code == 503 and world.runs() == [] and fake_gmail.requests == []


@pytest.mark.parametrize(("method", "path"), [("PUT", BASE), ("DELETE", BASE), ("PATCH", BASE), ("GET", BASE),
                                              ("POST", f"{BASE}/runs"), ("DELETE", f"{BASE}/runs/{'0' * 8}-0000-0000-0000-{'0' * 12}"),
                                              ("PUT", f"{BASE}/runs")])
def test_other_methods_are_refused(world: World, method: str, path: str):
    async def scenario():
        async with api_client(world) as c:
            return await c.request(method, path)

    assert run(scenario()).status_code in (404, 405)


# ----------------------------------------------------------------------------------------- no leak
def test_no_mail_content_token_or_secret_in_any_response_log_or_run_row(world: World, fake_gmail: FakeGmail, caplog):
    world.connect()
    fake_gmail.add(make_message("msg-leak-1", subject=SUBJECT, sender=f"Boss <{SENDER}>", text=BODY,
                                attachments=[attachment("cv.pdf")]))
    secrets = [ACCESS, REFRESH, ROTATED, world.key, "GOCSPX-fake-client-secret-VALUE", TOKEN]
    fake_gmail.token_json = {"refresh_token": ROTATED}  # a rotation, the most delicate moment for the secrets
    caplog.set_level(logging.DEBUG)
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)  # as the lifespan does (app/main.py)

    async def scenario():
        async with api_client(world) as c:
            started = await post(c)
            done = await poll_until_done(c, started.json()["id"])
            listing = await c.get(f"{BASE}/runs")
            unknown = await c.get(f"{BASE}/runs/00000000-0000-0000-0000-00000000dead")
            refused = await post(c)  # a second one after completion is fine; collect its text as well
            await poll_until_done(c, refused.json()["id"])
            return [started.text, str(done), listing.text, unknown.text, refused.text,
                    str(dict(started.headers)), str(dict(listing.headers))]

    texts = run(scenario())
    with world.db() as db:
        from sqlalchemy import text
        rows = str(db.execute(text("SELECT * FROM gmail_sync_runs")).all())
    blob = "\n".join(texts) + "\n" + caplog.text + "\n" + rows
    for needle in [SUBJECT, BODY, SENDER, "msg-leak-1", "cv.pdf", *secrets]:
        assert needle not in blob, f"{needle!r} leaked"
    assert world.count("emails") == 1  # and the mail was really synchronised (the test is not vacuous)


# ----------------------------------------------------------------------------------- closed schemas
def test_response_models_expose_exactly_the_documented_fields():
    assert set(schemas.GmailSyncRunSummary.model_fields) == {
        "id", "mode", "trigger", "status", "active", "created_at", "started_at", "finished_at", "duration_seconds",
        "counts", "error_code", "error_detail"}
    assert set(schemas.GmailSyncRunRead.model_fields) == set(schemas.GmailSyncRunSummary.model_fields) | {
        "history_id_start", "history_id_end", "details"}
    assert set(schemas.SyncDetails.model_fields) == {
        "requested_mode", "fallback", "coverage", "malformed", "too_large", "vanished"}
    assert set(schemas.SyncCoverage.model_fields) == {
        "kind", "label", "since", "days", "max_messages", "truncated_by_limit"}
    assert set(schemas.GmailSyncRunList.model_fields) == {"items", "active_run_id"}
    assert schemas.SyncStartRequest.model_config["extra"] == "forbid"
    forbidden = re.compile(r"token|secret|subject|sender|body|preview|snippet|recipient|attachment|password|email", re.IGNORECASE)
    for model in (schemas.GmailSyncRunRead, schemas.SyncDetails, schemas.SyncCoverage, schemas.SyncCounts):
        assert not [f for f in model.model_fields if forbidden.search(f)]


# ----------------------------------------------------------------------------- no new capability
def test_the_routes_make_no_network_call_and_add_no_scope_or_capability():
    for path in (APP / "api" / "routes" / "gmail_sync.py", APP / "schemas" / "gmail_sync.py", APP / "gmail" / "lifecycle.py"):
        src = path.read_text()
        assert not re.search(r"\bimport (httpx|requests|aiohttp|urllib|socket|smtplib)|from (httpx|requests|aiohttp) ", src)
        assert not re.search(r"gmail\.(send|modify|compose|insert|labels)|googleapis|oauth2\.", src), path
    paths = app.openapi()["paths"]
    # J5a: the single, exact exception is the LOCAL read of a stored thread (GET only, no Gmail call, tested elsewhere).
    local_thread_read = "/api/v1/gmail/emails/thread/{thread_id}"
    assert set(paths[local_thread_read]) == {"get"}
    assert not [r for r in paths if r != local_thread_read
                and re.search(r"/(send|drafts?|messages?|labels?|threads?)\b", r)]


def test_the_openapi_description_stays_private_outside_debug(world: World):
    async def scenario():
        async with api_client(world, auth=False) as c:
            return [(await c.get(p)).status_code for p in ("/openapi.json", "/docs", "/redoc")]

    assert run(scenario()) == [404, 404, 404]


def test_the_start_route_cannot_steer_the_gmail_query(world: World, fake_gmail: FakeGmail):
    """Whatever the body says, only the fixed INBOX / date-window query is ever sent."""
    world.connect()
    fake_gmail.add(make_message("m0", subject="s"))

    async def scenario():
        async with api_client(world) as c:
            rejected = await post(c, {"query": "in:anywhere from:me", "labelIds": ["SPAM"], "max_messages": 1})
            ok = await post(c, {"max_messages": 1})
            await poll_until_done(c, ok.json()["id"])
            return rejected

    assert run(scenario()).status_code == 422
    listing = fake_gmail.calls("list")
    assert len(listing) == 1 and listing[0].url.params["labelIds"] == "INBOX"
    assert listing[0].url.params["q"].startswith("after:") and "anywhere" not in str(listing[0].url)
    assert all(r.method == "GET" or "oauth2" in r.url.host for r in fake_gmail.requests)


def test_the_sync_modules_import_cleanly_and_the_routes_are_synchronous_reads_or_a_single_start():
    from app.api.routes import gmail_sync as routes

    assert inspect.iscoroutinefunction(routes.start_sync)
    assert not inspect.iscoroutinefunction(routes.get_run) and not inspect.iscoroutinefunction(routes.list_runs)
