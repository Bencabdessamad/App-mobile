"""J3c-1: the read-only ``sync`` block of GET /gmail/status.

Never a Google call, never a synchronisation lock, never the cursor value, never a free-text error: the response is built
field by field from an allow-list. The Gmail side is always the FakeGmail / FakeGoogle MockTransports.
"""
import asyncio
import logging
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, text

from app.models import GmailSyncRun
from app.schemas.common import safe_code
from app.schemas.gmail import SyncRunBrief

from .fakes_gmail import FakeGmail
from .fakes_google import FakeGoogle
from .sync_api_helpers import api_client, poll_until_done, post, spin
from .sync_helpers import World, add_inbox

STATUS = "/api/v1/gmail/status"
CURSOR = "98765432101234"  # a recognisable cursor: it must never show up anywhere
SYNC_KEYS = {"last_sync_at", "last_success_at", "has_cursor", "cursor_updated_at", "active_run_id", "last_run",
             "periodic"}
TOP_KEYS = {"enabled", "configured", "state", "google_email", "granted_scopes", "connected_at", "token_updated_at",
            "last_error_code", "last_error_at", "reauth_required", "message", "pending_flow", "last_oauth_result",
            "redirect_uri", "sync"}
EMPTY_SYNC = {"last_sync_at": None, "last_success_at": None, "has_cursor": False, "cursor_updated_at": None,
              "active_run_id": None, "last_run": None,
              "periodic": {"enabled": False, "interval_minutes": None, "next_run_at": None}}


def run(coro):
    return asyncio.run(coro)


async def get_status(world: World) -> dict:
    async with api_client(world) as c:
        r = await c.get(STATUS)
        assert r.status_code == 200, r.text
        return r.json()


def set_cursor(world: World, cursor: str | None, at: datetime | None = None) -> None:
    with world.db() as db:
        db.execute(text("UPDATE gmail_accounts SET history_id=:h, history_id_updated_at=:t"),
                   {"h": cursor, "t": None if at is None else at.strftime("%Y-%m-%d %H:%M:%S.%f")})
        db.commit()


# ------------------------------------------------------------------------------- no account / disabled
def test_gmail_disabled_gives_a_coherent_empty_status(world: World, fake_gmail: FakeGmail):
    s = run(get_status(world))  # the default test environment has Gmail disabled
    assert (s["enabled"], s["configured"], s["state"]) == (False, False, "disconnected")
    assert set(s) == TOP_KEYS and s["sync"] == EMPTY_SYNC
    assert fake_gmail.requests == []


def test_enabled_but_no_account_gives_an_empty_sync_block(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                          real_disconnect):
    s = run(get_status(world))
    assert (s["enabled"], s["state"], s["google_email"]) == (True, "disconnected", None)
    assert s["sync"] == EMPTY_SYNC
    assert google.requests == [] and fake_gmail.requests == []


def test_runs_left_without_an_account_are_not_reported(world: World, google: FakeGoogle, real_disconnect):
    with world.db() as db:  # e.g. rows left behind: nothing to speak of without a connection
        db.add(GmailSyncRun(mode="full", trigger="manual", status="failed", error_code="timeout"))
        db.commit()
    assert run(get_status(world))["sync"] == EMPTY_SYNC


# ---------------------------------------------------------------------------------- connected accounts
def test_connected_without_a_cursor(world: World, google: FakeGoogle, real_disconnect):
    world.connect()
    s = run(get_status(world))
    assert s["state"] == "connected" and s["sync"] == EMPTY_SYNC  # nothing has run yet: no invention


def test_connected_with_a_cursor_exposes_its_presence_and_date_never_its_value(
    world: World, google: FakeGoogle, real_disconnect, caplog
):
    world.connect(history_id=CURSOR)
    at = datetime(2026, 5, 1, 9, 30, tzinfo=UTC)
    set_cursor(world, CURSOR, at)
    caplog.set_level(logging.DEBUG)

    async def scenario():
        async with api_client(world) as c:
            r = await c.get(STATUS)
            return r.status_code, r.text, r.json()

    code, body, s = run(scenario())
    assert code == 200 and s["sync"]["has_cursor"] is True and s["sync"]["cursor_updated_at"] == "2026-05-01T09:30:00Z"
    assert CURSOR not in body and CURSOR not in caplog.text and CURSOR not in str(s)
    assert google.requests == []


def test_a_cursor_without_a_date_still_reports_presence_only(world: World, google: FakeGoogle, real_disconnect):
    world.connect(history_id=CURSOR)  # history_id_updated_at stays null
    sync = run(get_status(world))["sync"]
    assert sync["has_cursor"] is True and sync["cursor_updated_at"] is None


# ------------------------------------------------------------------------------------------ run states
def test_an_active_run_is_reported_then_the_last_success(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                         real_disconnect):
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.profile_history_id = CURSOR

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()  # parked on a network call
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
            await spin()
            during = (await c.get(STATUS)).json()["sync"]
            fake_gmail.gates["list"].set()
            await poll_until_done(c, run_id)
            after_r = await c.get(STATUS)
            return run_id, during, after_r.json()["sync"], after_r.text

    run_id, during, after, after_text = run(scenario())
    assert during["active_run_id"] == run_id and during["last_run"] == {
        "id": run_id, "status": "running", "finished_at": None, "error_code": None}
    assert during["has_cursor"] is False and during["last_success_at"] is None
    assert after["active_run_id"] is None and after["last_run"]["status"] == "completed"
    assert after["last_run"]["id"] == run_id and after["last_run"]["finished_at"] and after["last_run"]["error_code"] is None
    assert after["last_sync_at"] and after["last_success_at"] and after["has_cursor"] is True
    assert after["cursor_updated_at"] == after["last_success_at"]
    assert CURSOR not in after_text  # the cursor was really stored (cursor == fake profile id) and is not exposed
    assert world.account().history_id == CURSOR


def test_a_failed_last_run_and_needs_reauth(world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect):
    world.connect(history_id=CURSOR)
    set_cursor(world, CURSOR, datetime(2026, 5, 1, tzinfo=UTC))
    fake_gmail.queue("token", (400, {"error": "invalid_grant", "error_description": "REVOKED-SECRET-TEXT"}))

    async def scenario():
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
            await poll_until_done(c, run_id)
            r = await c.get(STATUS)
            return run_id, r.json(), r.text

    run_id, s, body = run(scenario())
    assert s["state"] == "needs_reauth" and s["last_error_code"] == "invalid_grant"
    assert s["sync"]["last_run"] == {"id": run_id, "status": "failed", "finished_at": s["sync"]["last_run"]["finished_at"],
                                     "error_code": "invalid_grant"}
    assert s["sync"]["last_run"]["finished_at"] and s["sync"]["last_sync_at"] and s["sync"]["last_success_at"] is None
    assert s["sync"]["has_cursor"] is True and s["sync"]["active_run_id"] is None  # the cursor is kept for the reconnect
    assert "REVOKED-SECRET-TEXT" not in body and CURSOR not in body


def test_needs_reauth_without_any_run(world: World, google: FakeGoogle, real_disconnect):
    world.connect(status="needs_reauth", history_id=CURSOR)
    s = run(get_status(world))
    assert s["state"] == "needs_reauth" and s["sync"]["has_cursor"] is True and s["sync"]["last_run"] is None


def test_a_partial_run_is_reported_as_the_last_run(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                   real_disconnect):
    world.connect(history_id=CURSOR)
    add_inbox(fake_gmail, 1)
    fake_gmail.queue("get:m0", *[(503, {"error": {"message": "SECRET-GOOGLE-TEXT"}})] * 10)

    async def scenario():
        async with api_client(world) as c:
            await poll_until_done(c, (await post(c, {"mode": "full"})).json()["id"])
            r = await c.get(STATUS)
            return r.json()["sync"], r.text

    sync, body = run(scenario())
    assert sync["last_run"]["status"] == "partial" and sync["last_run"]["error_code"] == "google_unavailable"
    assert sync["last_success_at"] is None and "SECRET-GOOGLE-TEXT" not in body


def test_last_run_is_the_most_recent_one(world: World, google: FakeGoogle, real_disconnect):
    world.connect()
    with world.db() as db:
        for i, st in enumerate(["completed", "failed", "partial"]):
            db.add(GmailSyncRun(mode="full", trigger="manual", status=st,
                                created_at=datetime(2026, 5, 1, 9, i, tzinfo=UTC)))
        db.commit()
    assert run(get_status(world))["sync"]["last_run"]["status"] == "partial"


# ------------------------------------------------------------------------------- strict allow-list
def test_the_exposed_keys_are_exactly_the_allowed_ones(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                       real_disconnect):
    world.connect(history_id=CURSOR)
    with world.db() as db:
        db.add(GmailSyncRun(mode="full", trigger="manual", status="completed", messages_created=7, history_id_end=CURSOR,
                            error_detail="a text", details={"subject": "SUBJECT-SENTINEL", "coverage": {"days": 30}}))
        db.commit()

    async def scenario():
        async with api_client(world) as c:
            r = await c.get(STATUS)
            return r.json(), r.text

    s, body = run(scenario())
    assert set(s) == TOP_KEYS and set(s["sync"]) == SYNC_KEYS
    assert set(s["sync"]["last_run"]) == {"id", "status", "finished_at", "error_code"}
    assert set(s["sync"]["periodic"]) == {"enabled", "interval_minutes", "next_run_at"}
    for leak in (CURSOR, "SUBJECT-SENTINEL", "a text", "messages_created", "counts", "details", "history_id"):
        assert leak not in body


def test_unsafe_stored_error_codes_are_dropped():
    assert safe_code("invalid_grant") == "invalid_grant" and safe_code("rate_limited") == "rate_limited"
    for bad in ("Bad Code!", "<script>", "ya29.TOKEN", "with space", "", "x" * 51, "1abc", "UPPER", "a-b"):
        assert safe_code(bad) is None, bad
    assert safe_code(None) is None
    brief = SyncRunBrief(id=uuid.uuid4(), status="failed", error_code="Some free text from Google")
    assert brief.error_code is None


def test_a_row_with_an_unsafe_code_is_served_with_a_null_code(world: World, google: FakeGoogle, real_disconnect):
    world.connect()
    with world.db() as db:
        db.add(GmailSyncRun(mode="full", trigger="manual", status="failed", error_code="Token ya29.SECRET expired"))
        db.commit()
    last = run(get_status(world))["sync"]["last_run"]
    assert last["status"] == "failed" and last["error_code"] is None


# -------------------------------------------------------------------------- read-only, no lock, no Google
def test_status_only_reads_the_database_and_never_calls_google(world: World, fake_gmail: FakeGmail,
                                                               google: FakeGoogle, real_disconnect):
    world.connect(history_id=CURSOR)
    statements: list[str] = []

    @event.listens_for(world.engine, "before_cursor_execute")
    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    async def scenario():
        async with api_client(world) as c:
            for _ in range(3):
                assert (await c.get(STATUS)).status_code == 200

    before = (world.count("gmail_accounts"), world.count("gmail_sync_runs"), world.count("emails"))
    run(scenario())
    statements = [s for s in statements if s != "PRAGMA"]
    assert statements and set(statements) == {"SELECT"}
    assert (world.count("gmail_accounts"), world.count("gmail_sync_runs"), world.count("emails")) == before
    assert google.requests == [] and fake_gmail.requests == []


def test_status_never_waits_for_a_synchronisation_lock(world: World, google: FakeGoogle, real_disconnect):
    world.connect()

    async def scenario():
        # an exclusive operation holds the maintenance lock, and the admission lock is held too
        entered, release = asyncio.Event(), asyncio.Event()

        async def disconnection():
            async with world.service.exclusive(timeout=5):
                entered.set()
                await release.wait()

        task = asyncio.create_task(disconnection())
        await entered.wait()
        await world.service._admission.acquire()
        try:
            async with api_client(world) as c:
                r = await asyncio.wait_for(c.get(STATUS), 5)
        finally:
            world.service._admission.release()
            release.set()
            await task
        # and after the service is closed for good
        assert await world.service.shutdown(2) is True
        async with api_client(world) as c:
            closed = await asyncio.wait_for(c.get(STATUS), 5)
        return r, closed

    r, closed = run(scenario())
    assert r.status_code == 200 and closed.status_code == 200 and closed.json()["state"] == "connected"
    assert world.engine.pool.checkedout() == 0


def test_status_after_a_disconnection_is_empty_again(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                     real_disconnect):
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        async with api_client(world) as c:
            await poll_until_done(c, (await post(c)).json()["id"])
            before = (await c.get(STATUS)).json()["sync"]
            assert (await c.post("/api/v1/gmail/disconnect")).status_code == 200
            return before, (await c.get(STATUS)).json()

    before, after = run(scenario())
    assert before["last_run"] is not None and before["has_cursor"] is True
    assert after["state"] == "disconnected" and after["sync"] == EMPTY_SYNC


@pytest.mark.parametrize("path", [STATUS])
def test_the_route_still_requires_the_api_token(world: World, path: str):
    async def scenario():
        async with api_client(world, auth=False) as c:
            return (await c.get(path)).status_code

    assert run(scenario()) == 401
