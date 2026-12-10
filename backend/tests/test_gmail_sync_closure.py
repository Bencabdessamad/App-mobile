"""J3b: once the service is shut down it is closed FOR GOOD - no run and no exclusive operation (disconnection) can
start, a refusal happens before any revocation / purge and touches no lock of another operation.

No timing anywhere: every interleaving is decided by Events; ``spin`` only yields to the loop (zero delay).
"""
import asyncio
import random
from pathlib import Path

import httpx
import pytest

from app.gmail.lifecycle import stop_gmail
from app.gmail.single_worker import SingleWorkerGuard
from app.services.gmail_sync_service import ServiceClosedError, SyncRefused

from .fakes_gmail import REFRESH, FakeGmail
from .fakes_google import FakeGoogle
from .sync_api_helpers import api_client, post, spin
from .sync_helpers import World, add_inbox
from .test_gmail_sync_lifecycle import SpyGuard, alive_sync_tasks

DISCONNECT = "/api/v1/gmail/disconnect"


def run(coro):
    async def checked():
        result = await coro
        assert alive_sync_tasks() == []  # no task of the service survives the scenario
        return result

    return asyncio.run(checked())


def assert_quiet(world: World) -> None:
    """No leaked task, session or lock, and every flag back to rest (the service stays closed)."""
    s = world.service
    assert s.active_run_id is None and s.connections_in_use() == 0
    assert not s._maintenance.locked() and not s._admission.locked() and s._closing is False
    assert world.engine.pool.checkedout() == 0


class Held:
    """An exclusive operation (a disconnection) that holds the maintenance lock until released."""

    def __init__(self, world: World) -> None:
        self.world, self.entered, self.release = world, asyncio.Event(), asyncio.Event()
        self.finished = False
        self.task = asyncio.create_task(self._body())

    async def _body(self) -> None:
        async with self.world.service.exclusive(timeout=5):
            self.entered.set()
            await self.release.wait()
            self.finished = True  # the work of the operation, done in full


class Attempt:
    """An exclusive operation whose body must never run once the service is closed."""

    def __init__(self, world: World) -> None:
        self.body_ran = False
        self.world = world
        self.task = asyncio.create_task(self._body())

    async def _body(self) -> None:
        async with self.world.service.exclusive(timeout=5):
            self.body_ran = True


async def refused(attempt: Attempt) -> bool:
    with pytest.raises(ServiceClosedError):
        await asyncio.wait_for(attempt.task, 5)
    return not attempt.body_ran


# ---------------------------------------------------------------------------- after a clean shutdown
def test_an_exclusive_operation_after_a_clean_shutdown_is_refused_before_its_body(world: World):
    async def scenario():
        assert await world.service.shutdown(1) is True
        results = [await refused(Attempt(world)) for _ in range(3)]  # repeated attempts: always the same refusal
        with pytest.raises(SyncRefused):
            await world.service.start_run()  # and no run either
        return results

    assert run(scenario()) == [True, True, True]
    assert_quiet(world)


def test_a_disconnection_after_the_shutdown_revokes_and_purges_nothing(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect()
    add_inbox(fake_gmail, 2)
    guard = SpyGuard()

    async def scenario():
        await world.sync()
        before = (world.count("gmail_accounts"), world.count("emails"), world.count("gmail_sync_runs"))
        assert await stop_gmail(guard, world.service, 1) is True
        async with api_client(world) as c:
            return before, await c.post(DISCONNECT), await post(c)

    before, disconnect, start = run(scenario())
    assert disconnect.status_code == 503 and disconnect.json() == {"detail": "shutting_down"}
    assert start.status_code == 409 and start.json() == {"detail": "disconnect_in_progress"}  # contract unchanged
    assert google.calls("revoke") == [] and google.requests == []  # no Google call at all
    assert (world.count("gmail_accounts"), world.count("emails"), world.count("gmail_sync_runs")) == before
    assert world.stored_token() == "1//0gFAKE-gmail-refresh-sentinel" and guard.events == ["release"]
    assert_quiet(world)


# ----------------------------------------------------------------------------- during the shutdown
def test_an_exclusive_attempt_during_the_shutdown_is_refused_and_disturbs_nobody(world: World):
    async def scenario():
        held = Held(world)
        await held.entered.wait()
        stopper = asyncio.create_task(world.service.shutdown(10))
        await spin(20)
        assert not stopper.done()
        attempt = Attempt(world)
        assert await refused(attempt)  # refused at once: it does not even queue behind the running operation
        # the operation that was inside is untouched: its lock, its flag, its (unfinished) work
        assert world.service._maintenance.locked() and world.service._closing is True and not held.task.done()
        assert not held.finished and not stopper.done()
        held.release.set()
        await held.task
        return held.finished, await stopper

    assert run(scenario()) == (True, True)
    assert_quiet(world)


def test_an_exclusive_operation_queued_before_the_shutdown_is_refused_when_it_finally_gets_the_lock(world: World):
    async def scenario():
        held = Held(world)
        await held.entered.wait()
        queued = Attempt(world)  # waits for _maintenance, behind `held`
        await spin(20)
        assert not queued.task.done()
        stopper = asyncio.create_task(world.service.shutdown(10))  # queued AFTER `queued` on the same lock
        await spin(20)
        held.release.set()
        await held.task
        ok = await refused(queued)  # it got the lock first, saw the closure and did nothing
        return held.finished, ok, await stopper

    assert run(scenario()) == (True, True, True)
    assert_quiet(world)


def test_an_operation_that_started_before_the_shutdown_is_waited_for_until_its_real_end(world: World):
    guard = SpyGuard()

    async def scenario():
        held = Held(world)
        await held.entered.wait()
        stopper = asyncio.create_task(stop_gmail(guard, world.service, 10))
        await spin(30)
        assert not stopper.done() and not guard.released and not held.finished
        held.release.set()
        clean = await asyncio.wait_for(stopper, 5)
        assert held.finished and held.task.done() and held.task.exception() is None  # its work completed IN FULL
        return clean

    assert run(scenario()) is True and guard.events == ["release"]
    assert_quiet(world)


def test_the_real_disconnection_in_flight_is_completed_before_the_lock_is_released(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect, monkeypatch
):
    """The actual route, blocked INSIDE the Google revocation when the shutdown starts."""
    from app.api.deps import get_google_oauth_client
    from app.core.config import get_settings
    from app.gmail.oauth import REVOKE_URL, GoogleOAuthClient
    from app.main import app

    world.connect()
    add_inbox(fake_gmail, 2)
    reached, gate = asyncio.Event(), asyncio.Event()

    async def gated(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(REVOKE_URL):
            reached.set()
            await gate.wait()
        return google(request)

    app.dependency_overrides[get_google_oauth_client] = lambda: GoogleOAuthClient(
        get_settings(), transport=httpx.MockTransport(gated)
    )
    guard = SpyGuard()

    async def scenario():
        await world.sync()
        async with api_client(world) as c:
            disconnect = asyncio.create_task(c.post(DISCONNECT))
            await asyncio.wait_for(reached.wait(), 5)  # revoking at Google right now
            stopper = asyncio.create_task(stop_gmail(guard, world.service, 20))
            await spin(30)
            assert not stopper.done() and not guard.released  # the shutdown waits for the revocation + purge
            late = await c.post(DISCONNECT)  # a second disconnection attempt now: refused, nothing else disturbed
            assert late.status_code == 503 and late.json() == {"detail": "shutting_down"}
            assert not disconnect.done()
            gate.set()
            done = await asyncio.wait_for(disconnect, 10)
            return done, await asyncio.wait_for(stopper, 10)

    done, clean = run(scenario())
    assert done.status_code == 200 and done.json()["local_data_purged"] is True and clean is True
    assert len(google.calls("revoke")) == 1 and google.form(google.calls("revoke")[0]) == {"token": REFRESH}
    assert world.count("gmail_accounts") == 0 and world.count("emails") == 0
    assert guard.events == ["release"]  # released only after the disconnection really ended
    assert_quiet(world)


# ------------------------------------------------------------------- cancellation and repeated shutdowns
def test_a_cancelled_shutdown_keeps_the_door_closed_and_a_retry_is_safe(world: World):
    async def scenario():
        held = Held(world)
        await held.entered.wait()
        first = asyncio.create_task(world.service.shutdown(30))
        await spin(20)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        # coherent: still closed (no new exclusive, no run), the holder's lock is still ITS lock
        assert world.service._closed and world.service._maintenance.locked() and not held.task.done()
        assert await refused(Attempt(world))
        with pytest.raises(SyncRefused):
            await world.service.start_run()
        retry = asyncio.create_task(world.service.shutdown(30))  # safe retry
        await spin(20)
        assert not retry.done()
        held.release.set()
        await held.task
        return held.finished, await retry

    assert run(scenario()) == (True, True)
    assert_quiet(world)


def test_repeated_and_concurrent_shutdowns_are_safe(world: World):
    lock = Path(world.engine.url.database + ".lock")
    guard = SingleWorkerGuard(lock)  # the real guard: release must be idempotent

    async def scenario():
        guard.acquire()
        first = await world.service.shutdown(1)
        second = await world.service.shutdown(1)
        both = await asyncio.gather(stop_gmail(guard, world.service, 1), stop_gmail(guard, world.service, 1))
        return first, second, both

    first, second, both = run(scenario())
    assert (first, second, both) == (True, True, [True, True])
    SingleWorkerGuard(lock).acquire()  # the lock is free
    assert_quiet(world)


def test_a_shutdown_while_a_run_is_active_then_a_second_shutdown(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()
        run_id = await world.service.start_run()
        await spin()
        first = await world.service.shutdown(5)
        second = await world.service.shutdown(5)
        return run_id, first, second, await refused(Attempt(world))

    run_id, first, second, ok = run(scenario())
    assert (first, second, ok) == (True, True, True)
    assert world.run_row(run_id).error_code == "cancelled" and world.count("emails") == 0
    assert_quiet(world)


# -------------------------------------------------------------------- no deadlock, no leak (seeded fuzz)
@pytest.mark.parametrize("seed", range(40))
def test_random_interleavings_of_runs_exclusives_and_shutdowns_never_deadlock_or_leak(
    world: World, fake_gmail: FakeGmail, seed: int
):
    rng = random.Random(seed)
    world.connect()
    add_inbox(fake_gmail, 4)

    async def scenario():
        holders: list[Held] = []
        attempts: list[tuple[bool, Attempt]] = []  # (created after a clean shutdown?, attempt)
        shutdowns: list[asyncio.Task[bool]] = []
        clean_done = False
        for _ in range(40):
            op = rng.choice(["start", "gate", "release", "hold", "free", "attempt", "shutdown", "cancel", "spin", "spin"])
            if op == "start":
                try:
                    await world.service.start_run(rng.choice(["auto", "full"]))
                    assert not clean_done
                except SyncRefused:
                    pass
            elif op == "gate":
                fake_gmail.gates.setdefault(rng.choice(["profile", "list", "get:m1"]), asyncio.Event())
            elif op == "release":
                for g in list(fake_gmail.gates.values()):
                    g.set()
                fake_gmail.gates.clear()
            elif op == "hold":
                holders.append(Held(world))
            elif op == "free" and holders:
                holders.pop(rng.randrange(len(holders))).release.set()
            elif op == "attempt":
                attempts.append((clean_done, Attempt(world)))
            elif op == "shutdown":
                shutdowns.append(asyncio.create_task(world.service.shutdown(30)))
            elif op == "cancel" and shutdowns:
                shutdowns[rng.randrange(len(shutdowns))].cancel()
            else:
                await spin()
            clean_done = clean_done or any(t.done() and not t.cancelled() and t.exception() is None and t.result()
                                           for t in shutdowns)
        # unblock everything, then everything must finish: no deadlock
        for g in list(fake_gmail.gates.values()):
            g.set()
        fake_gmail.gates.clear()
        for h in holders:
            h.release.set()
        await asyncio.wait_for(asyncio.gather(*(h.task for h in holders), return_exceptions=True), 15)
        await asyncio.wait_for(asyncio.gather(*(a.task for _, a in attempts), return_exceptions=True), 15)
        await asyncio.wait_for(asyncio.gather(*shutdowns, return_exceptions=True), 15)
        assert await asyncio.wait_for(world.service.shutdown(10), 15) is True  # the final shutdown always completes
        return holders, attempts

    holders, attempts = run(scenario())
    for after_clean, attempt in attempts:
        if after_clean:  # created once a clean shutdown had completed: must have been refused, body never run
            assert attempt.body_ran is False and isinstance(attempt.task.exception(), ServiceClosedError)
        if attempt.task.exception() is not None:
            assert isinstance(attempt.task.exception(), ServiceClosedError) and attempt.body_ran is False
    for h in holders:  # a holder either ran its whole body, or was refused before it (closed meanwhile)
        if h.entered.is_set():
            assert h.finished and h.task.exception() is None
        else:
            assert isinstance(h.task.exception(), ServiceClosedError)
    assert_quiet(world)
