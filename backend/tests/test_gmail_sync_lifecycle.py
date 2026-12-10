"""J3b: startup (lock, THEN orphan sweep) and shutdown (release the lock only after a REALLY clean stop).

Every interleaving is decided by the test (gates and explicit awaits), never by timing.
"""
import asyncio
import logging
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from app.api.deps import set_gmail_sync_service
from app.gmail import lifecycle, single_worker
from app.gmail.lifecycle import start_gmail, stop_gmail
from app.gmail.single_worker import SingleWorkerError, SingleWorkerGuard
from app.main import create_app
from app.models import GmailSyncRun
from app.services.gmail_sync_service import ActiveRun, SyncRefused

from .fakes_gmail import FakeGmail
from .sync_api_helpers import BASE, api_client, poll_until_done, post, spin
from .sync_helpers import World, add_inbox


def run(coro):
    return asyncio.run(coro)


class SpyGuard:
    def __init__(self, events: list[str] | None = None, fail: bool = False) -> None:
        self.events = events if events is not None else []
        self.fail = fail

    def acquire(self) -> None:
        self.events.append("acquire")
        if self.fail:
            raise SingleWorkerError("held elsewhere")

    def release(self) -> None:
        self.events.append("release")

    @property
    def released(self) -> bool:
        return "release" in self.events


def seed_runs(world: World) -> dict[str, str]:
    ids = {}
    with world.db() as db:
        for status in ("pending", "running", "completed", "failed", "partial"):
            row = GmailSyncRun(mode="full", trigger="manual", status=status,
                               finished_at=None if status in ("pending", "running") else datetime(2026, 5, 1, tzinfo=UTC))
            db.add(row)
            db.flush()
            ids[status] = str(row.id)
        db.commit()
    return ids


def statuses(world: World) -> dict[str, tuple[str, str | None]]:
    return {str(r.id): (r.status, r.error_code) for r in world.runs()}


def alive_sync_tasks() -> list[str]:
    return [t.get_name() for t in asyncio.all_tasks() if t.get_name().startswith("gmail-sync-") and not t.done()]


# ===================================================================================== startup
def test_startup_takes_the_lock_first_then_sweeps_only_the_dead_runs(world: World, fake_gmail: FakeGmail):
    ids = seed_runs(world)
    events: list[str] = []
    guard = SpyGuard(events)
    real_sweep = world.service.sweep_orphans
    world.service.sweep_orphans = lambda: (events.append("sweep"), real_sweep())[1]  # type: ignore[method-assign]
    start_gmail(guard, world.service)
    assert events == ["acquire", "sweep"]
    after = statuses(world)
    assert after[ids["pending"]] == ("failed", "interrupted") and after[ids["running"]] == ("failed", "interrupted")
    assert after[ids["completed"]] == ("completed", None) and after[ids["partial"]] == ("partial", None)
    assert after[ids["failed"]] == ("failed", None)
    swept = [r for r in world.runs() if r.error_code == "interrupted"]
    assert len(swept) == 2 and all(r.finished_at is not None and r.error_detail for r in swept)


def test_startup_does_not_sweep_when_the_lock_is_held_by_another_process(world: World, tmp_path):
    """The live run of the other process must not be marked interrupted by a process that cannot even start."""
    ids = seed_runs(world)
    other = SingleWorkerGuard(tmp_path / "w.lock")
    other.acquire()
    try:
        with pytest.raises(SingleWorkerError):
            start_gmail(SingleWorkerGuard(tmp_path / "w.lock"), world.service)
    finally:
        other.release()
    assert statuses(world)[ids["running"]] == ("running", None) and statuses(world)[ids["pending"]] == ("pending", None)


def test_startup_propagates_a_lock_failure_before_touching_anything(world: World):
    ids = seed_runs(world)
    events: list[str] = []
    with pytest.raises(SingleWorkerError):
        start_gmail(SpyGuard(events, fail=True), world.service)
    assert events == ["acquire"] and statuses(world)[ids["running"]] == ("running", None)


def test_a_failing_sweep_is_logged_without_detail_and_does_not_stop_startup(world: World, caplog):
    def boom() -> int:
        raise OperationalError("SELECT secret-sql", {"p": "SECRET-PARAM"}, Exception("no such table: SECRET-TABLE"))

    world.service.sweep_orphans = boom  # type: ignore[method-assign]
    guard = SpyGuard()
    with caplog.at_level(logging.ERROR):
        start_gmail(guard, world.service)
    assert guard.events == ["acquire"] and "sweep failed" in caplog.text and "OperationalError" in caplog.text
    assert "SECRET" not in caplog.text


# ====================================================================== shutdown: the simple cases
def test_shutdown_of_an_idle_service_is_clean_and_releases_the_lock(world: World):
    guard = SpyGuard()

    async def scenario():
        clean = await stop_gmail(guard, world.service, 1)
        again = await stop_gmail(SpyGuard(), world.service, 1)  # idempotent
        with pytest.raises(SyncRefused):
            await world.service.start_run()
        return clean, again

    assert run(scenario()) == (True, True) and guard.events == ["release"]


def test_shutdown_cancels_the_active_run_and_waits_for_its_real_end(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    guard = SpyGuard()

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()
        run_id = await world.service.start_run()
        await spin()
        clean = await stop_gmail(guard, world.service, 5)
        return run_id, clean, alive_sync_tasks()

    run_id, clean, alive = run(scenario())
    row = world.run_row(run_id)
    assert clean is True and guard.events == ["release"] and alive == []
    assert (row.status, row.error_code, row.history_id_end) == ("failed", "cancelled", None) and row.finished_at
    assert world.service.active_run_id is None and world.engine.pool.checkedout() == 0
    assert world.service.connections_in_use() == 0 and world.account().history_id is None  # cursor untouched


# ============================ shutdown vs a disconnection that still holds the maintenance lock (required cases)
class Disconnection:
    """Stands for ``GmailConnectionService.disconnect``: it holds ``exclusive()`` (the maintenance lock) until released,
    i.e. while it revokes and purges - AFTER it has already ended the active run."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def _body(self) -> None:
        async with self.world.service.exclusive(timeout=5):
            self.entered.set()
            await self.release.wait()

    async def begin(self) -> None:
        self.task = asyncio.create_task(self._body())
        await asyncio.wait_for(self.entered.wait(), 5)

    async def finish(self) -> None:
        self.release.set()
        assert self.task is not None
        await self.task


def test_1_shutdown_during_a_disconnection_waits_for_it_before_releasing_the_lock(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    guard = SpyGuard()

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        run_id = await world.service.start_run()
        await spin()
        disc = Disconnection(world)
        await disc.begin()  # the run is over (cancelled), the disconnection is still "purging"
        assert world.service.active_run_id is None
        stopper = asyncio.create_task(stop_gmail(guard, world.service, 10))
        await spin(20)
        assert not stopper.done() and not guard.released  # NOT clean: maintenance still in progress
        await disc.finish()
        clean = await asyncio.wait_for(stopper, 5)
        return run_id, clean

    run_id, clean = run(scenario())
    assert clean is True and guard.events == ["release"]
    assert world.run_row(run_id).error_code == "cancelled" and world.service.connections_in_use() == 0


def test_2_and_3_a_timeout_during_the_disconnection_is_not_clean_and_keeps_the_lock(
    world: World, fake_gmail: FakeGmail, caplog
):
    guard = SpyGuard()
    disposed: list[bool] = []

    async def scenario():
        disc = Disconnection(world)
        await disc.begin()
        with caplog.at_level(logging.ERROR):
            clean = await stop_gmail(guard, world.service, 0.05)  # the disconnection is still running
        assert not guard.released  # (3) never released prematurely
        assert world.service._maintenance.locked()  # the disconnection still owns its lock: untouched by the timeout
        assert not disc.task.done()  # and it was not considered finished
        await disc.finish()
        later = await stop_gmail(guard, world.service, 5)  # once it REALLY ended, a new shutdown is clean
        return clean, later

    import sqlalchemy.engine as sa_engine
    original = sa_engine.Engine.dispose
    sa_engine.Engine.dispose = lambda self, *a, **k: disposed.append(True)  # type: ignore[method-assign]
    try:
        clean, later = run(scenario())
    finally:
        sa_engine.Engine.dispose = original  # type: ignore[method-assign]
    assert clean is False and later is True and guard.events == ["release"]  # released only by the second, clean one
    assert "shutdown incomplete" in caplog.text and "NOT clean" in caplog.text and "NOT released" in caplog.text
    assert disposed == []  # engine.dispose() is never called by the shutdown


def test_4_shutdown_after_the_disconnection_really_ended_is_clean_at_once(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    guard = SpyGuard()

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        await world.service.start_run()
        await spin()
        disc = Disconnection(world)
        await disc.begin()
        await disc.finish()
        return await asyncio.wait_for(stop_gmail(guard, world.service, 0.5), 5)

    assert run(scenario()) is True and guard.events == ["release"]


def test_5_cancelling_the_shutdown_while_it_waits_for_the_maintenance_lock(world: World, caplog):
    guard = SpyGuard()

    async def scenario():
        disc = Disconnection(world)
        await disc.begin()
        stopper = asyncio.create_task(stop_gmail(guard, world.service, 30))
        await spin(20)
        assert not stopper.done()
        stopper.cancel()
        with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
            await stopper
        # consistent state: no release, the disconnection still owns ITS lock, and is not finished
        assert not guard.released and world.service._maintenance.locked() and not disc.task.done()
        assert world.service._closed and world.service._admission.locked() is False
        await disc.finish()  # the disconnection ends normally, exactly once
        assert not world.service._maintenance.locked() and disc.task.done() and disc.task.exception() is None
        return await stop_gmail(guard, world.service, 5)  # a later shutdown works

    assert run(scenario()) is True and guard.events == ["release"] and "cancelled before completion" in caplog.text


def test_cancelling_the_shutdown_while_waiting_for_connections_or_for_the_run(world: World):
    guard = SpyGuard()

    async def scenario():
        held = world.engine.connect()  # a session someone forgot to close
        try:
            stopper = asyncio.create_task(stop_gmail(guard, world.service, 30))
            await spin(20)
            assert not stopper.done() and world.service.connections_in_use() == 1
            stopper.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopper
            assert not guard.released and not world.service._maintenance.locked()  # locks given back
            first_try = await stop_gmail(guard, world.service, 0.05)  # still not clean
        finally:
            held.close()
        return first_try, await stop_gmail(guard, world.service, 5)

    assert run(scenario()) == (False, True) and guard.events == ["release"]


def test_an_unresponsive_run_makes_the_shutdown_unclean_and_keeps_the_lock(world: World, caplog):
    guard = SpyGuard()

    async def scenario():
        stop = asyncio.Event()

        async def stubborn() -> None:  # swallows the cancellation: its "writes" could still happen
            while not stop.is_set():
                try:
                    await asyncio.sleep(0.005)
                except asyncio.CancelledError:
                    continue

        done = asyncio.Event()
        task = asyncio.create_task(stubborn(), name="gmail-sync-stubborn")
        task.add_done_callback(lambda _t: done.set())
        await spin()  # the task is really inside its loop before anyone cancels it
        world.service._active = ActiveRun(__import__("uuid").uuid4(), task, done)
        with caplog.at_level(logging.ERROR):
            clean = await stop_gmail(guard, world.service, 0.05)
        assert clean is False, clean
        assert not guard.released and not task.done()
        stop.set()
        await task
        world.service._active = None
        return clean, await stop_gmail(guard, world.service, 1)

    assert run(scenario()) == (False, True) and "shutdown incomplete" in caplog.text and guard.events == ["release"]


# ===================================================================== the real lifespan, end to end
@pytest.fixture()
def gmail_application(world: World, gmail_env, monkeypatch):
    """A fresh app (Gmail enabled by the environment) whose lifespan runs on the World's database and service."""
    from app import main as app_main

    monkeypatch.setattr(app_main, "get_session_factory", lambda: world.factory)
    set_gmail_sync_service(world.service)
    return create_app()


def test_lifespan_sweeps_after_the_lock_and_shuts_down_cleanly_with_a_run_in_flight(
    world: World, fake_gmail: FakeGmail, gmail_application, monkeypatch
):
    world.connect()
    add_inbox(fake_gmail, 2)
    ids = seed_runs(world)
    disposed: list[bool] = []
    monkeypatch.setattr(Engine, "dispose", lambda self, *a, **k: disposed.append(True))

    async def scenario():
        async with gmail_application.router.lifespan_context(gmail_application):
            assert statuses(world)[ids["running"]] == ("failed", "interrupted")  # swept at startup
            assert statuses(world)[ids["completed"]] == ("completed", None)
            fake_gmail.gates["list"] = asyncio.Event()
            async with api_client(world, application=gmail_application) as c:
                run_id = (await post(c)).json()["id"]
                await spin()
                assert (await c.get(f"{BASE}/runs/{run_id}")).json()["status"] == "running"
                # the single-worker lock is held while the app runs
                with pytest.raises(SingleWorkerError):
                    SingleWorkerGuard(single_worker.LOCK_PATH).acquire()
        # ---- after the lifespan: everything is over
        assert alive_sync_tasks() == [] and world.service.active_run_id is None
        SingleWorkerGuard(single_worker.LOCK_PATH).acquire()  # released: a new process could start
        return run_id

    run_id = run(scenario())
    row = world.run_row(__import__("uuid").UUID(run_id))
    assert (row.status, row.error_code) == ("failed", "cancelled") and world.engine.pool.checkedout() == 0
    assert disposed == []


def test_after_the_shutdown_no_new_run_can_start(world: World, fake_gmail: FakeGmail, gmail_application):
    world.connect()

    async def scenario():
        async with gmail_application.router.lifespan_context(gmail_application):
            pass
        async with api_client(world, application=gmail_application) as c:
            return await post(c)

    r = run(scenario())
    assert r.status_code == 409 and r.json() == {"detail": "disconnect_in_progress"} and world.runs() == []


def test_a_restart_recovers_and_the_next_run_resumes_from_the_last_completed_cursor(
    world: World, fake_gmail: FakeGmail, gmail_application
):
    world.connect()
    add_inbox(fake_gmail, 2)

    async def first_life():
        async with gmail_application.router.lifespan_context(gmail_application), \
                api_client(world, application=gmail_application) as c:
            done = await poll_until_done(c, (await post(c)).json()["id"])
            assert done["status"] == "completed"

    run(first_life())
    # the process "dies" mid-run: a row stays running, the cursor is the one of the last COMPLETED run
    with world.db() as db:
        db.add(GmailSyncRun(mode="incremental", trigger="manual", status="running", history_id_start="5000"))
        db.commit()
    cursor = world.account().history_id
    set_gmail_sync_service(None)
    from app import main as app_main  # a new process: new service on the same database
    from app.services.gmail_sync_service import GmailSyncService
    fresh = GmailSyncService(world.settings, world.factory, transport=fake_gmail.transport(), sleep=world.service._sleep,
                             clock=world.service._clock)
    world.service = fresh  # the API helper re-installs world.service: it must be the new process's service
    set_gmail_sync_service(fresh)
    second_app = create_app()
    assert app_main is not None

    async def second_life():
        async with second_app.router.lifespan_context(second_app):
            assert sorted(r.error_code or "-" for r in world.runs()) == ["-", "interrupted"]
            async with api_client(world, application=second_app) as c:
                listing = (await c.get(f"{BASE}/runs")).json()
                assert listing["active_run_id"] is None and "running" not in {i["status"] for i in listing["items"]}
                r = await post(c)
                assert r.status_code == 202, r.text
                return await poll_until_done(c, r.json()["id"])

    done = run(second_life())
    assert done["status"] == "completed" and done["mode"] == "incremental" and done["history_id_start"] == cursor


def test_two_lifespans_in_a_row_leave_nothing_behind(world: World, fake_gmail: FakeGmail, gmail_application):
    world.connect()

    async def scenario():
        for _ in range(2):
            async with gmail_application.router.lifespan_context(gmail_application):
                await spin()
            assert alive_sync_tasks() == []
        SingleWorkerGuard(single_worker.LOCK_PATH).acquire()

    run(scenario())
    assert world.engine.pool.checkedout() == 0


def test_gmail_disabled_wires_nothing_and_sweeps_nothing(world: World, monkeypatch):
    """Without Gmail the lifespan owns no lock and must not touch the runs table."""
    from app import main as app_main

    ids = seed_runs(world)
    monkeypatch.setattr(app_main, "get_session_factory", lambda: world.factory)
    app2 = create_app()  # GMAIL_ENABLED is unset by the autouse fixture

    async def scenario():
        async with app2.router.lifespan_context(app2):
            SingleWorkerGuard(single_worker.LOCK_PATH).acquire()  # no lock is held by the app

    run(scenario())
    assert statuses(world)[ids["running"]] == ("running", None)


def test_the_lifecycle_module_never_disposes_the_engine():
    import inspect

    assert "dispose" not in inspect.getsource(lifecycle).replace("engine.dispose()", "")
