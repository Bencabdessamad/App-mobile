"""J3b: deterministic interleavings between the HTTP routes, the run task, the disconnection and the shutdown."""
import asyncio
import random
import uuid

import httpx
import pytest

from app.api.deps import get_google_oauth_client
from app.core.config import get_settings
from app.gmail.oauth import GoogleOAuthClient
from app.main import app
from app.services.gmail_data_service import purge_gmail_data
from app.services.gmail_sync_service import ActiveRun

from .fakes_gmail import FakeGmail
from .fakes_google import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from .sync_api_helpers import BASE, api_client, poll_until_done, post, spin
from .sync_helpers import World, add_inbox


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------------------------ start vs start
def test_simultaneous_starts_give_exactly_one_run(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        async with api_client(world) as c:
            results = await asyncio.gather(*[post(c) for _ in range(6)])
            fake_gmail.gates["profile"].set()
            ok = [r for r in results if r.status_code == 202]
            await poll_until_done(c, ok[0].json()["id"])
            return results

    results = run(scenario())
    codes = sorted(r.status_code for r in results)
    assert codes == [202] + [409] * 5 and len(world.runs()) == 1
    winner = next(r for r in results if r.status_code == 202).json()["id"]
    assert all(r.json() == {"detail": "sync_in_progress", "active_run_id": winner}
               for r in results if r.status_code == 409)
    assert world.count("emails") == 2


# ------------------------------------------------------------------------------ start vs disconnection
def test_a_start_during_a_disconnection_is_refused_then_accepted_afterwards(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def disconnection():
            async with world.service.exclusive(timeout=5):
                entered.set()
                await release.wait()

        async with api_client(world) as c:
            t = asyncio.create_task(disconnection())
            await entered.wait()
            during = await post(c)
            release.set()
            await t
            after = await post(c)
            await poll_until_done(c, after.json()["id"])
            return during, after

    during, after = run(scenario())
    assert during.status_code == 409 and during.json() == {"detail": "disconnect_in_progress"}
    assert after.status_code == 202 and len(world.runs()) == 1


def test_the_real_disconnect_route_cancels_the_run_and_purges_while_a_poller_watches(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect()
    add_inbox(fake_gmail, 3)

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
            await spin()
            assert (await c.get(f"{BASE}/runs/{run_id}")).json()["status"] == "running"
            seen: list[int] = []

            async def poller():
                while len(seen) < 400:
                    seen.append((await c.get(f"{BASE}/runs/{run_id}")).status_code)
                    if seen[-1] == 404:
                        return
                    await asyncio.sleep(0)

            polling = asyncio.create_task(poller())
            disconnected = await c.post("/api/v1/gmail/disconnect")
            await asyncio.wait_for(polling, 10)
            return run_id, disconnected, seen, await c.get(f"{BASE}/runs"), await post(c)

    _run_id, disconnected, seen, listing, again = run(scenario())
    assert disconnected.status_code == 200 and disconnected.json()["local_data_purged"] is True
    assert set(seen) <= {200, 404} and seen[-1] == 404  # never a 5xx; the purged run is simply gone
    assert listing.json() == {"items": [], "active_run_id": None}
    assert again.status_code == 409 and again.json() == {"detail": "not_connected"}
    assert world.count("gmail_accounts") == 0 and world.count("emails") == 0 and world.count("gmail_sync_runs") == 0
    assert len(google.calls("revoke")) == 1 and world.service.active_run_id is None
    assert world.engine.pool.checkedout() == 0


def test_the_real_disconnect_route_is_409_and_purges_nothing_when_the_run_will_not_stop(
    make_world, fake_gmail: FakeGmail, google: FakeGoogle, monkeypatch
):
    world = make_world(gmail_sync_cancel_wait_seconds=1)
    monkeypatch.setenv("GMAIL_ENABLED", "true")
    monkeypatch.setenv("GMAIL_TOKEN_ENCRYPTION_KEY", world.key)
    monkeypatch.setenv("GMAIL_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GMAIL_OAUTH_CLIENT_SECRET", CLIENT_SECRET)
    get_settings.cache_clear()
    app.dependency_overrides[get_google_oauth_client] = lambda: GoogleOAuthClient(
        get_settings(), transport=httpx.MockTransport(google)
    )
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        stop = asyncio.Event()

        async def stubborn():
            while not stop.is_set():
                try:
                    await asyncio.sleep(0.005)
                except asyncio.CancelledError:
                    continue

        task = asyncio.create_task(stubborn(), name="gmail-sync-stubborn")
        done = asyncio.Event()
        task.add_done_callback(lambda _t: done.set())
        await spin()
        world.service._active = ActiveRun(uuid.uuid4(), task, done)
        try:
            async with api_client(world) as c:
                refused = await c.post("/api/v1/gmail/disconnect")
                after = await post(c)  # the failed disconnection left the service open; the run is still there
        finally:
            stop.set()
            await task
            world.service._active = None
        return refused, after

    try:
        refused, after = run(scenario())
    finally:
        app.dependency_overrides.pop(get_google_oauth_client, None)
    assert refused.status_code == 409 and refused.json() == {"detail": "sync_still_running"}
    assert world.count("gmail_accounts") == 1 and google.calls("revoke") == []  # nothing revoked, nothing purged
    assert after.status_code == 409 and after.json()["detail"] == "sync_in_progress"


# ----------------------------------------------------------------------------------- request cancelled
def test_a_request_cancelled_while_waiting_for_admission_leaves_nothing_behind(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        async with api_client(world) as c:
            await world.service._admission.acquire()  # a disconnection is "between its two steps"
            request = asyncio.create_task(post(c))
            await spin(20)
            assert not request.done()
            request.cancel()
            with pytest.raises((asyncio.CancelledError, httpx.HTTPError)):
                await request
            world.service._admission.release()
            assert world.runs() == [] and world.service.active_run_id is None
            ok = await post(c)  # the service is intact
            await poll_until_done(c, ok.json()["id"])
            return ok

    assert run(scenario()).status_code == 202 and world.count("emails") == 1


def test_a_run_outlives_the_request_that_started_it_and_the_client(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
        # the HTTP client (the whole "connection") is gone; the run is not tied to it
        await spin()
        assert world.service.active_run_id is not None and str(world.service.active_run_id) == run_id
        fake_gmail.gates["list"].set()
        await world.service.wait_idle()
        return run_id

    run_id = run(scenario())
    assert world.run_row(uuid.UUID(run_id)).status == "completed" and world.count("emails") == 2


# ------------------------------------------------------------------- polling during the write batches
def test_polling_during_write_batches_never_errors_and_progress_never_goes_back(make_world, fake_gmail: FakeGmail):
    """Batches of 1 message = many SQLite write transactions on the loop thread while GETs read from worker threads."""
    world = make_world(gmail_sync_batch_size=1)
    world.connect()
    add_inbox(fake_gmail, 60)

    async def scenario():
        async with api_client(world) as c:
            run_id = (await post(c)).json()["id"]
            seen: list[tuple[int, int, str]] = []
            while True:
                r = await c.get(f"{BASE}/runs/{run_id}")
                assert r.status_code == 200, r.text
                d = r.json()
                seen.append((d["counts"]["fetched"], d["counts"]["created"], d["status"]))
                if d["status"] in ("completed", "failed", "partial"):
                    break
                await asyncio.sleep(0)
            listing = await c.get(f"{BASE}/runs")
            return seen, listing

    seen, listing = run(scenario())
    fetched = [s[0] for s in seen]
    assert fetched == sorted(fetched) and seen[-1] == (60, 60, "completed") and listing.status_code == 200
    assert world.engine.pool.checkedout() == 0


# ------------------------------------------------------------------------------------------ seeded fuzz
@pytest.mark.parametrize("seed", range(30))
def test_random_http_interleavings_keep_the_invariants(world: World, fake_gmail: FakeGmail, seed: int):
    rng = random.Random(seed)
    world.connect()
    add_inbox(fake_gmail, 6)
    bad: list[str] = []

    async def scenario():
        async with api_client(world) as c:
            ids: list[str] = []
            for step in range(40):
                op = rng.choice(["post", "post", "get", "list", "gate", "release", "disconnect", "spin", "spin"])
                if op == "post":
                    r = await post(c, rng.choice([None, {"mode": "full"}, {"max_messages": 3}]))
                    if r.status_code == 202:
                        ids.append(r.json()["id"])
                    elif r.status_code != 409:
                        bad.append(f"post {r.status_code}")
                elif op == "get" and ids:
                    r = await c.get(f"{BASE}/runs/{rng.choice(ids)}")
                    if r.status_code not in (200, 404):
                        bad.append(f"get {r.status_code}")
                elif op == "list":
                    r = await c.get(f"{BASE}/runs")
                    body = r.json()
                    live = [i for i in body["items"] if i["active"]]
                    if r.status_code != 200 or len(live) > 1 or (live and live[0]["id"] != body["active_run_id"]):
                        bad.append(f"list {r.status_code}")
                elif op == "gate":
                    fake_gmail.gates.setdefault(rng.choice(["profile", "list", "get:m2"]), asyncio.Event())
                elif op == "release":
                    for g in list(fake_gmail.gates.values()):
                        g.set()
                    fake_gmail.gates.clear()
                elif op == "disconnect":
                    async with world.service.exclusive(timeout=5):
                        assert world.service.active_run_id is None
                        with world.db() as db:
                            purge_gmail_data(db)
                        world.connect()
                        ids.clear()
                else:
                    await spin()
            for g in list(fake_gmail.gates.values()):
                g.set()
            await world.service.wait_idle()
            final = await c.get(f"{BASE}/runs")
            return final

    final = run(scenario())
    assert bad == [] and final.status_code == 200 and final.json()["active_run_id"] is None
    assert all(i["status"] in ("completed", "failed", "partial") for i in final.json()["items"])
    assert world.engine.pool.checkedout() == 0 and world.service.active_run_id is None
