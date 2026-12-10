"""J3b: the three protected routes (start -> 202, status, history), polling, refusals and the response allow-list."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.models import GmailSyncRun
from app.services.gmail_sync_service import RUN_ERROR_TEXT

from .fakes_gmail import FakeGmail
from .sync_api_helpers import BASE, api_client, poll_until_done, post, spin
from .sync_helpers import World, add_inbox


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------------------------------- start: 202
def test_start_answers_202_with_a_pending_run_then_polling_shows_it_complete(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 3)

    async def scenario():
        async with api_client(world) as c:
            r = await post(c)
            assert r.status_code == 202
            body = r.json()
            assert body["status"] == "pending" and body["active"] is True and body["mode"] == "full"
            assert body["trigger"] == "manual" and body["counts"]["created"] == 0
            assert r.headers["Location"] == f"{BASE}/runs/{body['id']}" and r.headers["Retry-After"] == "2"
            assert r.headers["Cache-Control"] == "no-store"
            done = await poll_until_done(c, body["id"])
            return body["id"], done

    run_id, done = run(scenario())
    assert done["status"] == "completed" and done["active"] is False and done["error_code"] is None
    assert done["counts"] == {"listed": 3, "fetched": 3, "created": 3, "updated": 0, "skipped_policy": 0,
                              "deleted": 0, "errors": 0}
    assert done["history_id_end"] == "5000" and done["duration_seconds"] is not None
    assert done["details"]["coverage"]["kind"] == "window" and done["details"]["coverage"]["label"] == "INBOX"
    assert done["details"]["requested_mode"] == "auto" and done["details"]["coverage"]["truncated_by_limit"] is False
    assert world.count("emails") == 3 and str(world.run_row(uuid.UUID(run_id)).id) == run_id


def test_polling_never_waits_for_the_run_and_shows_its_progress(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()  # the run is parked on a NETWORK call
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
            await spin()
            seen = []
            for _ in range(3):  # the GETs answer while the Gmail request is still in flight
                d = (await c.get(f"{BASE}/runs/{run_id}")).json()
                seen.append((d["status"], d["active"], d["counts"]["created"]))
            assert (await c.get(f"{BASE}/runs/{run_id}")).headers["Retry-After"] == "2"
            listing = (await c.get(f"{BASE}/runs")).json()
            assert listing["active_run_id"] == run_id and listing["items"][0]["status"] == "running"
            fake_gmail.gates["list"].set()
            done = await poll_until_done(c, run_id)
            assert "Retry-After" not in (await c.get(f"{BASE}/runs/{run_id}")).headers
            return seen, done

    seen, done = run(scenario())
    assert seen == [("running", True, 0)] * 3 and done["status"] == "completed" and done["counts"]["created"] == 2


def test_polling_during_an_open_write_transaction_still_answers(world: World, fake_gmail: FakeGmail):
    """A write transaction is open on the database (a batch in progress): readers are not blocked by it."""
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
            await poll_until_done(c, run_id)
            writer = world.engine.connect()
            writer.exec_driver_sql("BEGIN IMMEDIATE")  # the write lock is held
            try:
                r = await asyncio.wait_for(c.get(f"{BASE}/runs/{run_id}"), 10)
                listing = await asyncio.wait_for(c.get(f"{BASE}/runs"), 10)
            finally:
                writer.exec_driver_sql("ROLLBACK")
                writer.close()
            return r, listing

    r, listing = run(scenario())
    assert r.status_code == 200 and listing.status_code == 200


# --------------------------------------------------------------------------------------------- options
def test_mode_and_max_messages(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 5)

    async def scenario():
        async with api_client(world) as c:
            first = await poll_until_done(c, (await post(c, {"max_messages": 2})).json()["id"])
            second = await poll_until_done(c, (await post(c)).json()["id"])  # auto + a cursor now
            third = await poll_until_done(c, (await post(c, {"mode": "full"})).json()["id"])
            return first, second, third

    first, second, third = run(scenario())
    assert first["counts"]["created"] == 2 and first["details"]["coverage"]["truncated_by_limit"] is True
    assert second["mode"] == "incremental" and second["history_id_start"] == "5000"
    assert third["mode"] == "full" and third["details"]["requested_mode"] == "full"


@pytest.mark.parametrize("body", [
    {"mode": "incremental"}, {"mode": "weird"}, {"max_messages": 0}, {"max_messages": 2001}, {"max_messages": "x"},
    {"query": "from:boss"}, {"label": "SPAM"}, {"message_id": "m1"}, {"unknown": 1},
])
def test_invalid_bodies_are_rejected_before_any_run_exists(world: World, fake_gmail: FakeGmail, body: dict):
    world.connect()

    async def scenario():
        async with api_client(world) as c:
            return await post(c, body)

    assert run(scenario()).status_code == 422
    assert world.runs() == [] and fake_gmail.requests == []


# -------------------------------------------------------------------------------------------- refusals
@pytest.mark.parametrize(("setup", "status", "code"), [
    ("none", 409, "not_connected"),
    ("needs_reauth", 409, "needs_reauth"),
    ("scope", 409, "scope_mismatch"),
])
def test_refusals_are_409_and_leave_no_run_behind(world: World, fake_gmail: FakeGmail, setup: str, status: int, code: str):
    if setup == "needs_reauth":
        world.connect(status="needs_reauth")
    elif setup == "scope":
        world.connect(scopes=["https://www.googleapis.com/auth/gmail.modify"])

    async def scenario():
        async with api_client(world) as c:
            return await post(c)

    r = run(scenario())
    assert r.status_code == status and r.json() == {"detail": code} and r.headers["Cache-Control"] == "no-store"
    assert world.runs() == [] and fake_gmail.requests == []


def test_gmail_disabled_is_503(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_enabled=False)

    async def scenario():
        async with api_client(world) as c:
            return await post(c), await c.get(f"{BASE}/runs")

    r, listing = run(scenario())
    assert r.status_code == 503 and r.json() == {"detail": "gmail_disabled"}
    assert listing.status_code == 200 and listing.json() == {"items": [], "active_run_id": None}


def test_a_second_start_while_running_is_409_and_names_the_active_run(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        async with api_client(world) as c:
            first = (await post(c)).json()["id"]
            await spin()
            refused = await post(c)
            fake_gmail.gates["profile"].set()
            await poll_until_done(c, first)
            again = await post(c)
            return first, refused, again

    first, refused, again = run(scenario())
    assert refused.status_code == 409 and refused.json() == {"detail": "sync_in_progress", "active_run_id": first}
    assert again.status_code == 202 and again.json()["id"] != first
    assert len(world.runs()) == 2


def test_a_retry_after_a_lost_response_is_a_repeatable_deduplicated_run_not_an_idempotent_one(
    world: World, fake_gmail: FakeGmail
):
    """The documented contract: a second POST once the first run is over starts a NEW run; nothing is stored twice."""
    world.connect()
    add_inbox(fake_gmail, 3)

    async def scenario():
        async with api_client(world) as c:
            a = await poll_until_done(c, (await post(c)).json()["id"])
            b = await poll_until_done(c, (await post(c)).json()["id"])
            return a, b

    a, b = run(scenario())
    assert a["id"] != b["id"] and a["counts"]["created"] == 3 and b["counts"]["created"] == 0
    assert world.count("emails") == 3 and len(world.runs()) == 2


# ----------------------------------------------------------------------------------------- failed runs
def test_an_invalid_grant_run_is_reported_without_google_text(world: World, fake_gmail: FakeGmail):
    world.connect(history_id="100")
    fake_gmail.queue("token", (400, {"error": "invalid_grant", "error_description": "Token has been REVOKED-SENTINEL"}))

    async def scenario():
        async with api_client(world) as c:
            done = await poll_until_done(c, (await post(c)).json()["id"])
            refused = await post(c)
            return done, refused

    done, refused = run(scenario())
    assert done["status"] == "failed" and done["error_code"] == "invalid_grant"
    assert done["error_detail"] == RUN_ERROR_TEXT["invalid_grant"] and "REVOKED-SENTINEL" not in str(done)
    assert refused.status_code == 409 and refused.json() == {"detail": "needs_reauth"}


def test_a_transient_failure_is_partial_and_the_cursor_does_not_move(world: World, fake_gmail: FakeGmail):
    world.connect(history_id="100")
    add_inbox(fake_gmail, 1)
    fake_gmail.queue("get:m0", *[(503, {"error": {"message": "boom"}})] * 10)

    async def scenario():
        async with api_client(world) as c:
            return await poll_until_done(c, (await post(c, {"mode": "full"})).json()["id"])

    done = run(scenario())
    assert done["status"] == "partial" and done["history_id_end"] is None and done["counts"]["errors"] == 1
    assert world.account().history_id == "100"


# ------------------------------------------------------------------------------------------ status / 404
def test_unknown_and_malformed_run_ids(world: World, fake_gmail: FakeGmail):
    async def scenario():
        async with api_client(world) as c:
            return await c.get(f"{BASE}/runs/{uuid.uuid4()}"), await c.get(f"{BASE}/runs/not-a-uuid")

    missing, malformed = run(scenario())
    assert missing.status_code == 404 and missing.json() == {"detail": "sync_run_not_found"}
    assert malformed.status_code == 422


def test_history_is_newest_first_limited_and_filterable(world: World, fake_gmail: FakeGmail):
    base = datetime(2026, 5, 1, tzinfo=UTC)
    with world.db() as db:
        for i, st in enumerate(["completed", "failed", "completed", "partial", "completed"]):
            db.add(GmailSyncRun(mode="full", trigger="manual", status=st, created_at=base + timedelta(minutes=i)))
        db.commit()

    async def scenario():
        async with api_client(world) as c:
            return (await c.get(f"{BASE}/runs")).json(), (await c.get(f"{BASE}/runs?limit=2")).json(), \
                (await c.get(f"{BASE}/runs?status=completed")).json(), \
                [(await c.get(f"{BASE}/runs?limit={n}")).status_code for n in (0, 101)], \
                (await c.get(f"{BASE}/runs?status=bogus")).status_code

    everything, two, completed, bad_limits, bad_status = run(scenario())
    assert [i["status"] for i in everything["items"]] == ["completed", "partial", "completed", "failed", "completed"]
    assert len(two["items"]) == 2 and {i["status"] for i in completed["items"]} == {"completed"}
    assert len(completed["items"]) == 3 and everything["active_run_id"] is None
    assert bad_limits == [422, 422] and bad_status == 422
    assert all(set(i) == {"id", "mode", "trigger", "status", "active", "created_at", "started_at", "finished_at",
                          "duration_seconds", "counts", "error_code", "error_detail"} for i in everything["items"])


def test_a_pending_row_that_is_not_executing_is_visibly_not_active(world: World, fake_gmail: FakeGmail):
    with world.db() as db:
        row = GmailSyncRun(mode="full", trigger="manual", status="running")
        db.add(row)
        db.commit()
        rid = str(row.id)

    async def scenario():
        async with api_client(world) as c:
            return (await c.get(f"{BASE}/runs/{rid}")).json()

    d = run(scenario())
    assert d["status"] == "running" and d["active"] is False


# --------------------------------------------------------------------------------------- the allow-list
def test_stored_details_pass_through_a_closed_allow_list(world: World, fake_gmail: FakeGmail):
    with world.db() as db:
        row = GmailSyncRun(
            mode="full", trigger="manual", status="completed",
            error_code="rate_limited", error_detail="a free text that came from Google: SECRET-FROM-GOOGLE",
            details={"requested_mode": "auto", "malformed": 2, "subject": "SUBJECT-SECRET", "sender": "x@y.z",
                     "coverage": {"kind": "window", "label": "INBOX", "days": 30, "body": "BODY-SECRET"},
                     "nested": {"token": "ya29.SECRET"}},
        )
        bad = GmailSyncRun(mode="full", trigger="manual", status="failed", error_code="Bad Code!<script>",
                           details={"coverage": {"days": "thirty"}, "fallback": "SECRET-VALUE"})
        db.add_all([row, bad])
        db.commit()
        ids = (str(row.id), str(bad.id))

    async def scenario():
        async with api_client(world) as c:
            return [(await c.get(f"{BASE}/runs/{i}")).json() for i in ids]

    good, broken = run(scenario())
    assert good["details"] == {"requested_mode": "auto", "fallback": None, "malformed": 2, "too_large": None,
                               "vanished": None, "coverage": {"kind": "window", "label": "INBOX", "since": None,
                                                              "days": 30, "max_messages": None,
                                                              "truncated_by_limit": None}}
    assert good["error_code"] == "rate_limited" and good["error_detail"] is None  # not one of our own texts
    assert broken["details"] == {"requested_mode": None, "fallback": None, "coverage": None, "malformed": None,
                                 "too_large": None, "vanished": None} and broken["error_code"] is None
    blob = str(good) + str(broken)
    assert not any(s in blob for s in ("SECRET", "SUBJECT", "BODY", "ya29", "x@y.z"))
