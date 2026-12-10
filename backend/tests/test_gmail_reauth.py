"""J3c-4: expiry / revocation / re-authorisation. Only a refused grant (invalid_grant) means needs_reauth; the data stays.

Google is always a fake: FakeGmail for the token refresh and the Gmail API, FakeGoogle for the OAuth consent flow.
"""
import asyncio
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text

from app.gmail.periodic import run_periodic
from app.services.gmail_connection_service import REAUTH_MESSAGE

from .fakes_gmail import REFRESH, FakeGmail
from .fakes_google import AUTH_CODE, REFRESH_TOKEN, FakeGoogle
from .sync_api_helpers import BASE, api_client, poll_until_done, post
from .sync_helpers import World, add_inbox

STATUS = "/api/v1/gmail/status"
START = "/api/v1/gmail/oauth/start"
CALLBACK = "/api/v1/gmail/oauth/callback"
SECRETS = ("ya29", "1//0g", "GOCSPX", "refresh_token", "access_token", "Bearer")


def run(coro):
    return asyncio.run(coro)


def counts(world: World) -> dict[str, int]:
    return {t: world.count(t) for t in ("emails", "email_drafts", "gmail_sync_runs", "gmail_accounts")}


def token_calls(fake: FakeGmail) -> int:
    return len(fake.calls("token"))


# ----------------------------------------------------------------------- only invalid_grant means needs_reauth
@pytest.mark.parametrize(("answers", "code"), [
    ([(503, {"error": "backend_error"})] * 4, "google_unavailable"),
    ([(429, {"error": "rate"})] * 4, "rate_limited"),
    ([httpx.ReadTimeout("t")] * 4, "timeout"),
    ([httpx.ConnectError("c")] * 4, "network_error"),
    ([(400, {"error": "invalid_client"})], "client_misconfigured"),
    ([(401, {"error": "unauthorized_client"})], "client_misconfigured"),
    ([(400, {"error": "invalid_request"})], "google_error"),
    ([(400, {"error": "temporarily_unavailable"})], "google_error"),
])
def test_a_temporary_or_configuration_error_never_flags_needs_reauth(
    world: World, fake_gmail: FakeGmail, answers: list, code: str
):
    world.connect(history_id="100")
    add_inbox(fake_gmail, 2)
    before = world.account().refresh_token_encrypted
    fake_gmail.queue("token", *answers)
    row = run(world.sync())
    assert row.status == "failed" and row.error_code == code
    acc = world.account()
    assert acc.status == "connected" and acc.refresh_token_encrypted == before and acc.history_id == "100"
    assert acc.last_error_code == code
    # the next attempt simply works: nothing was disabled
    again = run(world.sync())
    assert again.status == "completed" and world.account().status == "connected"


# ------------------------------------------------------------------------------------- invalid_grant: pausing
def test_invalid_grant_flags_needs_reauth_keeps_every_local_row_and_explains_itself(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect(history_id="100")
    add_inbox(fake_gmail, 3)
    first = run(world.sync("full"))
    assert first.status == "completed" and world.count("emails") == 3
    snapshot = counts(world)
    cursor = world.account().history_id
    fake_gmail.queue("token", (400, {"error": "invalid_grant", "error_description": "Token has been REVOKED-SENTINEL"}))
    # every run builds a new client, hence a new token refresh
    row = run(world.sync())
    assert (row.status, row.error_code) == ("failed", "invalid_grant")
    acc = world.account()
    assert acc.status == "needs_reauth" and acc.last_error_code == "invalid_grant" and acc.last_error_at is not None
    assert acc.history_id == cursor
    assert {k: v for k, v in counts(world).items() if k != "gmail_sync_runs"} == \
        {k: v for k, v in snapshot.items() if k != "gmail_sync_runs"}  # emails, drafts, account: untouched
    assert counts(world)["gmail_sync_runs"] == snapshot["gmail_sync_runs"] + 1  # the history grows, never shrinks

    async def scenario():
        async with api_client(world) as c:
            return (await c.get(STATUS)), await post(c), await c.get(f"{BASE}/runs/{row.id}")

    status, refused, detail = run(scenario())
    body = status.json()
    assert body["state"] == "needs_reauth" and body["reauth_required"] is True and body["message"] == REAUTH_MESSAGE
    assert body["last_error_code"] == "invalid_grant" and body["last_error_at"] is not None
    assert body["sync"]["has_cursor"] is True and body["sync"]["last_run"]["error_code"] == "invalid_grant"
    assert refused.status_code == 409 and refused.json() == {"detail": "needs_reauth"}
    assert detail.json()["error_code"] == "invalid_grant"
    everything = status.text + refused.text + detail.text
    assert "REVOKED-SENTINEL" not in everything and not any(s in everything for s in SECRETS)


def test_a_connected_account_reports_no_reauth_hint(world: World, google: FakeGoogle, real_disconnect):
    world.connect()

    async def scenario():
        async with api_client(world) as c:
            return (await c.get(STATUS)).json()

    body = run(scenario())
    assert body["reauth_required"] is False and body["message"] is None and body["last_error_at"] is None


def test_neither_manual_nor_periodic_sync_calls_google_while_reauth_is_needed(world: World, fake_gmail: FakeGmail,
                                                                               google: FakeGoogle, real_disconnect):
    world.connect(status="needs_reauth", history_id="100")
    add_inbox(fake_gmail, 1)
    ticks: list[float] = []

    class Stop(BaseException):
        pass

    async def sleep(delay: float) -> None:
        ticks.append(delay)
        if len(ticks) > 3:
            raise Stop

    async def scenario():
        async with api_client(world) as c:
            statuses = [(await post(c)).status_code for _ in range(2)]
            try:
                await run_periodic(world.settings, world.service, world.factory, sleep)
            except Stop:
                pass
            return statuses

    assert run(scenario()) == [409, 409]
    assert fake_gmail.requests == [] and token_calls(fake_gmail) == 0
    assert world.count("gmail_sync_runs") == 0


# ------------------------------------------------------------------------------------- re-authorisation
def test_reconnecting_resumes_manual_and_periodic_syncs_with_the_data_intact(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect(history_id="100")
    add_inbox(fake_gmail, 3)
    assert run(world.sync("full")).status == "completed" and world.count("emails") == 3
    cursor_before = world.account().history_id
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))
    assert run(world.sync()).error_code == "invalid_grant" and world.account().status == "needs_reauth"
    emails_before = world.count("emails")
    old_token = world.account().refresh_token_encrypted
    add_inbox(fake_gmail, 2, prefix="n")  # new mail arrived while Gmail was disconnected from us

    class Stop(BaseException):
        pass

    async def scenario():
        async with api_client(world) as c:
            started = (await c.post(START)).json()
            state = parse_qs(urlsplit(started["authorization_url"]).query)["state"][0]
            page = await c.get(CALLBACK, params={"state": state, "code": AUTH_CODE})
            assert page.status_code == 200
            status = (await c.get(STATUS)).json()
            manual = await poll_until_done(c, (await post(c, {"mode": "full"})).json()["id"])
            # the periodic loop works again too
            delays: list[float] = []

            async def sleep(delay: float) -> None:
                delays.append(delay)
                if len(delays) > 1:
                    raise Stop

            try:
                await run_periodic(world.settings, world.service, world.factory, sleep)
            except Stop:
                pass
            return status, manual, page.text

    status, manual, page_text = run(scenario())
    assert status["state"] == "connected" and status["reauth_required"] is False and status["message"] is None
    assert status["last_error_code"] is None and status["last_error_at"] is None
    acc = world.account()
    assert acc.status == "connected" and acc.refresh_token_encrypted != old_token and acc.last_error_code is None
    assert manual["status"] == "completed" and manual["error_code"] is None
    assert emails_before == 3 and world.count("emails") == 5 and world.count("gmail_accounts") == 1
    assert acc.history_id is not None and cursor_before is not None  # the cursor survived the whole episode
    triggers = sorted(r.trigger for r in _runs(world))
    assert triggers.count("scheduled") == 1 and triggers.count("manual") >= 2
    # the new grant, not the dead one, was used by the first sync after the reconnection
    forms = [parse_qs(r.content.decode()) for r in fake_gmail.calls("token")]
    assert forms[-1]["refresh_token"] == [REFRESH_TOKEN] and forms[-1]["refresh_token"] != [REFRESH]
    assert not any(s in page_text for s in SECRETS)


def _runs(world: World):
    from app.models import GmailSyncRun
    with world.db() as db:
        return list(db.query(GmailSyncRun))


def test_reconnecting_with_another_google_account_keeps_needs_reauth_and_the_data(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect(status="needs_reauth", history_id="100")
    add_inbox(fake_gmail, 2)
    google.profile_json = {**google.profile_json, "emailAddress": "someone.else@example.com"}
    snapshot = counts(world)

    async def scenario():
        async with api_client(world) as c:
            state = parse_qs(urlsplit((await c.post(START)).json()["authorization_url"]).query)["state"][0]
            await c.get(CALLBACK, params={"state": state, "code": AUTH_CODE})
            return (await c.get(STATUS)).json()

    status = run(scenario())
    assert status["state"] == "needs_reauth" and status["reauth_required"] is True
    assert status["last_oauth_result"]["code"] == "account_mismatch"
    assert counts(world) == snapshot and world.account().google_email == "me@example.com"


# ------------------------------------------------------------------------------------------ concurrency
def test_a_reconnection_during_the_failing_run_is_never_overwritten_by_needs_reauth(
    world: World, fake_gmail: FakeGmail
):
    """The run that sees invalid_grant must not flag a connection that was replaced meanwhile (version CAS)."""
    world.connect(history_id="100")
    add_inbox(fake_gmail, 1)
    gate = asyncio.Event()
    fake_gmail.gates["token"] = gate
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))

    async def scenario():
        run_id = await world.service.start_run("full")
        for _ in range(8):
            await asyncio.sleep(0)
        with world.db() as db:  # the user reconnects while the refresh is parked
            db.execute(text("UPDATE gmail_accounts SET refresh_token_encrypted = :v"),
                       {"v": world.cipher.encrypt("1//0gFAKE-NEW-grant")})
            db.commit()
        gate.set()
        await world.service.wait_idle()
        return run_id

    run_id = run(scenario())
    row = world.run_row(UUID(str(run_id)))
    acc = world.account()
    assert row.error_code == "account_changed" and acc.status == "connected" and acc.last_error_code is None
