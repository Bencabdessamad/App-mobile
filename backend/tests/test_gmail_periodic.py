"""J3c-3: the periodic synchronisation loop (fake clock via an injected sleep, fake Gmail: no real call)."""
import asyncio
import logging

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.gmail import periodic
from app.gmail.periodic import (
    delay_seconds,
    run_periodic,
    start_periodic,
    stop_periodic,
)
from app.models import GmailSyncRun
from app.services.gmail_sync_service import SyncRefused

from .fakes_gmail import FakeGmail
from .fakes_google import FakeGoogle
from .sync_api_helpers import api_client, spin
from .sync_helpers import World, add_inbox
from .test_gmail_sync_lifecycle import (  # noqa: F401  (fixture)
    alive_sync_tasks,
    gmail_application,
)

MIN = 60.0
STATUS = "/api/v1/gmail/status"


class Stop(BaseException):
    """Ends a loop under test (not an Exception: the loop must not swallow it)."""


def drive(world: World, ticks: int, between=None) -> list[float]:
    """Run the loop through `ticks` sleeps; `between(n)` runs before sleep number n (n >= 2). Returns the delays."""
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) > ticks:
            raise Stop
        if between is not None and len(delays) >= 2:
            between(len(delays))

    async def scenario():
        try:
            await run_periodic(world.settings, world.service, world.factory, sleep)
        except Stop:
            pass

    asyncio.run(scenario())
    return delays[:-1] if len(delays) > ticks else delays


def runs(world: World) -> list[GmailSyncRun]:
    with world.db() as db:
        return list(db.query(GmailSyncRun).order_by(GmailSyncRun.created_at))


def fail_next(fake: FakeGmail, n: int = 1) -> None:
    fake.queue("get:m0", *[(503, {"error": {"message": "x"}})] * (4 * n))  # 1 + 3 retries per run


# ------------------------------------------------------------------------------------------ configuration
def base(**kw):
    return Settings(_env_file=None, **kw)


def test_configuration_defaults_bounds_and_dependency():
    s = base()
    assert s.gmail_sync_periodic_enabled is False and s.gmail_sync_interval_minutes == 30
    for ok in (10, 1440):
        assert base(gmail_sync_interval_minutes=ok).gmail_sync_interval_minutes == ok
    for bad in (9, 0, -5, 1441):
        with pytest.raises(ValidationError):
            base(gmail_sync_interval_minutes=bad)
    with pytest.raises(ValidationError, match="GMAIL_SYNC_PERIODIC_ENABLED=true requires GMAIL_ENABLED"):
        base(gmail_sync_periodic_enabled=True)


def test_disabled_by_default_no_task_is_created(world: World):
    async def scenario():
        return start_periodic(world.settings, world.service, world.factory)

    assert asyncio.run(scenario()) is None


def test_delay_formula_doubles_and_caps_at_six_hours_or_the_interval():
    assert [delay_seconds(30, n) / MIN for n in range(7)] == [30, 60, 120, 240, 360, 360, 360]
    assert delay_seconds(1440, 0) / MIN == 1440 and delay_seconds(1440, 3) / MIN == 1440  # never below the interval
    assert delay_seconds(10, 99) / MIN == 360


# --------------------------------------------------------------------------------- first tick, success, reset
def test_the_first_tick_is_deferred_and_a_run_is_scheduled(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    seen: list[int] = []

    async def sleep(delay: float) -> None:
        seen.append(len(runs(world)))  # the number of runs when each sleep begins
        if len(seen) > 2:
            raise Stop

    async def scenario():
        try:
            await run_periodic(world.settings, world.service, world.factory, sleep)
        except Stop:
            pass

    asyncio.run(scenario())
    rows = runs(world)
    assert [r.trigger for r in rows] == ["scheduled", "scheduled"] and all(r.status == "completed" for r in rows)
    assert seen == [0, 1, 2]


def test_a_success_keeps_the_plain_interval(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    assert drive(world, 3) == [30 * MIN] * 3


# ------------------------------------------------------------------------------------------------- backoff
def test_failures_double_the_delay_a_success_resets_it_and_partial_counts(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fail_next(fake_gmail, 3)  # runs 1-3 are partial (google_unavailable)

    delays = drive(world, 6)
    rows = runs(world)
    assert [r.status for r in rows] == ["partial", "partial", "partial", "completed", "completed", "completed"]
    assert [d / MIN for d in delays] == [30, 60, 120, 240, 30, 30]  # 3 failures -> x8 after the third, reset after OK


def test_the_backoff_is_capped_at_six_hours(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fail_next(fake_gmail, 7)
    assert [d / MIN for d in drive(world, 7)] == [30, 60, 120, 240, 360, 360, 360]


def test_a_cancelled_run_is_neutral_for_the_backoff(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fail_next(fake_gmail, 1)
    # tick 1 fails (x2 next); tick 2 is cancelled from outside (neutral: the counter stays), tick 3 succeeds
    started = {"n": 0}
    original = world.service.start_run

    async def start_run(*a, **kw):
        started["n"] += 1
        rid = await original(*a, **kw)
        if started["n"] == 2:
            world.service._active.task.cancel()  # a disconnection / shutdown stand-in
        return rid

    world.service.start_run = start_run
    delays = drive(world, 3)
    assert [r.error_code for r in runs(world)][:2] == ["google_unavailable", "cancelled"]
    assert [d / MIN for d in delays] == [30, 60, 60]


# ----------------------------------------------------------------------------------------- business refusals
@pytest.mark.parametrize("state", ["none", "needs_reauth"])
def test_refusals_never_reach_google_and_reset_the_backoff(world: World, fake_gmail: FakeGmail, state: str):
    if state != "none":
        world.connect(status=state)
    delays = drive(world, 3)
    assert delays == [30 * MIN] * 3 and fake_gmail.requests == [] and runs(world) == []


def test_waiting_for_the_user_clears_an_inherited_backoff(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fail_next(fake_gmail, 2)

    def between(n: int) -> None:
        if n == 4:  # after two failures (delay 120 min), the grant is revoked: the user must reconnect
            with world.db() as db:
                acc = world.account()
                acc = db.merge(acc)
                acc.status = "needs_reauth"
                db.commit()

    assert [d / MIN for d in drive(world, 5, between)] == [30, 60, 120, 30, 30]


def test_an_active_manual_run_skips_the_tick_without_touching_the_backoff(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fail_next(fake_gmail, 1)
    manual: dict[str, object] = {}

    async def scenario():
        delays: list[float] = []
        gate = asyncio.Event()

        async def sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 2:  # a manual run is in flight when the second tick fires
                fake_gmail.gates["list"] = gate
                manual["id"] = await world.service.start_run("full")
                await spin()
            elif len(delays) == 3:
                gate.set()
                await world.service.wait_idle()
            elif len(delays) > 3:
                raise Stop

        try:
            await run_periodic(world.settings, world.service, world.factory, sleep)
        except Stop:
            pass
        return delays

    delays = asyncio.run(scenario())
    # tick 1 failed (60 next); tick 2 was skipped (still 60, untouched); tick 3 ran and succeeded (reset)
    assert [d / MIN for d in delays] == [30, 60, 60, 30]
    triggers = sorted(r.trigger for r in runs(world))
    assert triggers == ["manual", "scheduled", "scheduled"]


# ------------------------------------------------------------------------------------ cancelling the loop
def test_cancelling_the_loop_never_cancels_an_admitted_run(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.gates["list"] = asyncio.Event()

    async def scenario():
        real = asyncio.sleep
        calls = {"n": 0}

        async def sleep(delay: float) -> None:
            calls["n"] += 1
            if calls["n"] > 1:
                await real(3600)

        task = asyncio.create_task(run_periodic(world.settings, world.service, world.factory, sleep))
        for _ in range(50):
            await spin()
            if world.service.active_run_id is not None:
                break
        run_id = world.service.active_run_id
        assert run_id is not None
        await stop_periodic(task)  # the loop is awaiting the run: it is cancelled, the run is not
        assert task.done() and world.service.active_run_id == run_id and alive_sync_tasks()
        fake_gmail.gates["list"].set()  # the run goes on to its natural end
        await world.service.wait_idle()
        assert alive_sync_tasks() == []
        return run_id

    run_id = asyncio.run(scenario())
    row = world.run_row(run_id)
    assert (row.status, row.error_code, row.trigger) == ("completed", None, "scheduled")


def test_an_unexpected_error_is_logged_by_type_and_counts_as_a_failure(world: World, caplog):
    caplog.set_level(logging.ERROR)
    world.connect()

    async def boom(*a, **kw):
        raise RuntimeError("secret-looking message ya29.TOKEN")

    world.service.start_run = boom
    assert [d / MIN for d in drive(world, 3)] == [30, 60, 120]
    assert "RuntimeError" in caplog.text and "ya29" not in caplog.text and "secret-looking" not in caplog.text


def test_gmail_disabled_ends_the_loop(world: World):
    async def refuse(*a, **kw):
        raise SyncRefused("gmail_disabled")

    world.service.start_run = refuse
    assert drive(world, 5) == [30 * MIN]  # one sleep, then the loop returned by itself


# --------------------------------------------------------------------------------------------- the lifespan
def test_the_lifespan_starts_the_loop_and_stops_it_before_the_service(
    world: World, fake_gmail: FakeGmail, gmail_application, monkeypatch  # noqa: F811
):
    from app import main as app_main

    monkeypatch.setenv("GMAIL_SYNC_PERIODIC_ENABLED", "true")
    monkeypatch.setenv("GMAIL_SYNC_INTERVAL_MINUTES", "10")
    get_settings.cache_clear()
    application = app_main.create_app()
    order: list[str] = []
    real_stop, real_stop_gmail = app_main.stop_periodic, app_main.stop_gmail

    async def stop_periodic_spy(task):
        order.append("loop-stop")
        assert task is not None and not task.done() and task.get_name() == "gmail-periodic-sync"
        await real_stop(task)
        assert task.done()

    async def stop_gmail_spy(guard, sync, grace=None):
        order.append("service-stop")
        return await real_stop_gmail(guard, sync, grace)

    monkeypatch.setattr(app_main, "stop_periodic", stop_periodic_spy)
    monkeypatch.setattr(app_main, "stop_gmail", stop_gmail_spy)
    world.connect()

    async def scenario():
        async with application.router.lifespan_context(application):
            await spin()
            assert fake_gmail.requests == [] and runs(world) == []  # nothing at startup
            assert any(t.get_name() == "gmail-periodic-sync" for t in asyncio.all_tasks())
        assert not any(t.get_name() == "gmail-periodic-sync" and not t.done() for t in asyncio.all_tasks())
        assert alive_sync_tasks() == []

    asyncio.run(scenario())
    assert order == ["loop-stop", "service-stop"]


def test_the_lifespan_without_the_setting_creates_no_loop(world: World, gmail_application):  # noqa: F811
    async def scenario():
        async with gmail_application.router.lifespan_context(gmail_application):
            assert not any(t.get_name() == "gmail-periodic-sync" for t in asyncio.all_tasks())

    asyncio.run(scenario())


# ------------------------------------------------------------------------------------------- the status block
@pytest.mark.parametrize(("flag", "interval", "expected"), [
    (None, None, {"enabled": False, "interval_minutes": None, "next_run_at": None}),
    ("true", "45", {"enabled": True, "interval_minutes": 45, "next_run_at": None}),
])
def test_the_status_periodic_block_follows_the_configuration(
    world: World, google: FakeGoogle, real_disconnect, monkeypatch, flag, interval, expected
):
    if flag:
        monkeypatch.setenv("GMAIL_SYNC_PERIODIC_ENABLED", flag)
        monkeypatch.setenv("GMAIL_SYNC_INTERVAL_MINUTES", interval)
        get_settings.cache_clear()
    world.connect()

    async def scenario():
        async with api_client(world) as c:
            return (await c.get(STATUS)).json()["sync"]["periodic"]

    assert asyncio.run(scenario()) == expected


def test_module_constants_match_the_decisions():
    assert periodic.BACKOFF_CAP_MINUTES == 360
    assert periodic.NEUTRAL_CODES == {"cancelled", "account_changed", "interrupted"}
