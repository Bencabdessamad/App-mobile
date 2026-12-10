"""Admission, active-run registry, exclusive() and the disconnect hook (J3a). Deterministic: gates, never sleeps."""
import ast
import asyncio
import random
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.api.deps import get_gmail_sync_service
from app.gmail.oauth import GoogleOAuthClient, OAuthFlowStore
from app.models import GmailSyncRun
from app.services.gmail_connection_service import GmailConnectionService
from app.services.gmail_sync_service import SyncRefused, SyncStillRunningError

from .conftest import AUTH_HEADERS
from .fakes_gmail import FakeGmail, make_message
from .fakes_google import FakeGoogle
from .sync_helpers import World, add_inbox


def run(coro):
    return asyncio.run(coro)


async def spin() -> None:
    """Let every ready task advance (a few loop turns), without any timing dependency."""
    for _ in range(5):
        await asyncio.sleep(0)


def connection(world: World, google: FakeGoogle) -> GmailConnectionService:
    return GmailConnectionService(
        world.settings, OAuthFlowStore(), GoogleOAuthClient(world.settings, transport=httpx.MockTransport(google)),
        sync_guard=world.service,
    )


def write_log(world: World) -> list[str]:
    """Statements that modify Gmail tables, in execution order (a spy on the engine)."""
    log: list[str] = []

    @event.listens_for(world.engine, "before_cursor_execute")
    def spy(conn, cursor, statement, parameters, context, executemany):
        head = statement.lstrip().split(None, 3)
        if head[0].upper() in ("INSERT", "UPDATE", "DELETE") and any(
                t in statement for t in ("emails", "gmail_accounts", "gmail_sync_runs", "email_drafts")):
            log.append(" ".join(statement.split())[:60])

    return log


# ---------------------------------------------------------------------------------------------- admission
def test_two_simultaneous_starts_admit_exactly_one_run(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        results = await asyncio.gather(world.service.start_run(), world.service.start_run(), return_exceptions=True)
        refused = [r for r in results if isinstance(r, SyncRefused)]
        started = [r for r in results if not isinstance(r, Exception)]
        assert len(started) == 1 and len(refused) == 1 and refused[0].code == "sync_in_progress"
        assert world.service.active_run_id == started[0]
        fake_gmail.gates["profile"].set()
        await world.service.wait_idle()
        assert world.service.active_run_id is None
        return started[0]

    run_id = run(scenario())
    assert world.run_row(run_id).status == "completed" and len(world.runs()) == 1


def test_a_new_run_is_possible_after_each_kind_of_ending(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_max_retries=0)
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        fake_gmail.queue("profile", (503, {}))
        first = world.run_row(await world.service.start_run())
        await world.service.wait_idle()
        assert world.run_row(first.id).status == "failed" and world.service.active_run_id is None
        second_id = await world.service.start_run()
        await world.service.wait_idle()
        return world.run_row(second_id)

    assert run(scenario()).status == "completed"


def test_the_registry_is_released_even_if_the_run_blows_up_at_startup(world: World):
    world.connect()

    async def scenario():
        world.service._s = world.settings.model_copy(update={"gmail_token_encryption_key": None})
        run_id = await world.service.start_run()
        await world.service.wait_idle()
        return world.run_row(run_id)

    row = run(scenario())
    assert row.status == "failed" and row.error_code == "token_undecryptable"
    assert world.service.active_run_id is None and world.engine.pool.checkedout() == 0


# ----------------------------------------------------------------------------------- orphans / database
def test_orphan_pending_and_running_rows_never_block_new_runs(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    with world.db() as db:
        db.add_all([GmailSyncRun(mode="full", trigger="manual", status="running"),
                    GmailSyncRun(mode="full", trigger="manual", status="pending")])
        db.commit()
    row = run(world.sync())
    assert row.status == "completed"
    stale = [r for r in world.runs() if r.id != row.id]
    assert {r.status for r in stale} == {"failed"} and {r.error_code for r in stale} == {"interrupted"}
    assert all(r.finished_at is not None for r in stale)


def test_sweep_orphans_marks_dead_runs_and_ignores_the_live_one(world: World, fake_gmail: FakeGmail):
    world.connect()
    with world.db() as db:
        db.add(GmailSyncRun(mode="full", trigger="manual", status="running"))
        db.commit()
    assert world.service.sweep_orphans() == 1 and world.service.sweep_orphans() == 0

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        await world.service.start_run()
        await spin()
        assert world.service.sweep_orphans() == 0  # the live run is not an orphan
        await world.service.shutdown(1)

    run(scenario())
    assert world.service.active_run_id is None


# -------------------------------------------------------------------------------------------- exclusive
def test_exclusive_blocks_admission_and_releases_it_afterwards(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)

    async def scenario():
        async with world.service.exclusive():
            with pytest.raises(SyncRefused) as exc:
                await world.service.start_run()
            assert exc.value.code == "disconnect_in_progress"
        run_id = await world.service.start_run()
        await world.service.wait_idle()
        return run_id

    assert world.run_row(run(scenario())).status == "completed"


def test_exclusive_cancels_the_active_run_and_returns_only_after_its_real_end(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    log = write_log(world)

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()  # the run waits on the network, forever
        run_id = await world.service.start_run()
        await spin()
        assert world.service.active_run_id == run_id
        async with world.service.exclusive(timeout=5):
            assert world.service.active_run_id is None  # really gone, not merely asked to stop
            row = world.run_row(run_id)
            assert row.status == "failed" and row.error_code == "cancelled" and row.finished_at is not None
            mark = len(log)
            await spin()
            assert len(log) == mark  # nothing writes after exclusive() handed control back
        return run_id

    run_id = run(scenario())
    assert world.account().history_id is None and world.run_row(run_id).history_id_end is None


def test_a_run_cancelled_before_its_coroutine_ever_started_is_still_closed_properly(world: World):
    """Regression found by the fuzz: a task cancelled before its first step never runs its own `finally`."""
    world.connect()

    async def scenario():
        run_id = await world.service.start_run()  # the task exists but has not executed a single instruction
        assert world.service._active is not None and world.service._active.task.done() is False
        async with world.service.exclusive(timeout=2):
            assert world.service.active_run_id is None
        return run_id

    row = world.run_row(run(scenario()))
    assert row.status == "failed" and row.error_code == "cancelled" and row.finished_at is not None
    assert world.engine.pool.checkedout() == 0 and world.account().history_id is None


def test_exclusive_times_out_without_running_its_body_when_a_run_will_not_stop(world: World, fake_gmail: FakeGmail):
    world.connect()
    state = {"stop": False, "body": False}

    async def stubborn(ctx):
        while not state["stop"]:
            try:
                await asyncio.sleep(0.005)
            except asyncio.CancelledError:  # a buggy run that swallows the cancellation
                continue
        ctx.new_cursor = "1"

    world.service._full = stubborn  # type: ignore[method-assign]

    async def scenario():
        run_id = await world.service.start_run()
        await spin()
        with pytest.raises(SyncStillRunningError):
            async with world.service.exclusive(timeout=0.05):
                state["body"] = True  # must NEVER be reached: this is where the purge would happen
        assert state["body"] is False
        assert world.service.active_run_id == run_id and world.service._closing is False
        state["stop"] = True
        await world.service.wait_idle()

    run(scenario())


def test_shutdown_cancels_and_refuses_everything_afterwards(world: World, fake_gmail: FakeGmail):
    world.connect()

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        run_id = await world.service.start_run()
        await spin()
        await world.service.shutdown(5)
        with pytest.raises(SyncRefused):
            await world.service.start_run()
        return run_id

    row = world.run_row(run(scenario()))
    assert row.status == "failed" and row.error_code == "cancelled" and world.service.active_run_id is None


def test_concurrent_exclusives_are_serialised_and_do_not_deadlock(world: World, fake_gmail: FakeGmail):
    world.connect()
    order: list[str] = []

    async def holder(name: str):
        async with world.service.exclusive(timeout=2):
            order.append(f"{name}-in")
            await spin()
            order.append(f"{name}-out")

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        await world.service.start_run()
        await spin()
        await asyncio.wait_for(asyncio.gather(holder("a"), holder("b"), world.service.start_run(),
                                              return_exceptions=True), 10)

    run(scenario())
    assert order in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"])


# ---------------------------------------------------------------------------- disconnect (J2 + the hook)
def test_disconnect_stops_the_run_first_then_purges_and_nothing_is_written_after_the_purge(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle
):
    world.connect()
    add_inbox(fake_gmail, 3)
    log = write_log(world)

    async def scenario():
        fake_gmail.gates["profile"] = asyncio.Event()
        await world.service.start_run()
        await spin()
        with world.db() as db:
            outcome = await connection(world, google).disconnect(db)
        await spin()
        return outcome

    outcome = run(scenario())
    assert outcome.complete and outcome.local_data_purged and outcome.revocation == "revoked"
    assert (world.count("emails"), world.count("gmail_accounts"), world.count("gmail_sync_runs")) == (0, 0, 0)
    purge_at = max(i for i, s in enumerate(log) if s.startswith("DELETE FROM gmail_accounts"))
    assert log[purge_at + 1:] == []  # NO write of any kind after the purge
    assert len(google.calls("revoke")) == 1


def test_disconnect_in_the_middle_of_batches_resurrects_nothing(make_world, fake_gmail: FakeGmail, google: FakeGoogle):
    world = make_world(gmail_sync_batch_size=1, gmail_sync_concurrency=1)
    world.connect()
    add_inbox(fake_gmail, 6)
    log = write_log(world)

    async def scenario():
        fake_gmail.gates["get:m3"] = asyncio.Event()  # m0..m2 are written, then the run waits on the network
        await world.service.start_run()
        for _ in range(60):
            await asyncio.sleep(0)
            if len(world.emails()) >= 3:
                break
        assert len(world.emails()) == 3
        with world.db() as db:
            outcome = await connection(world, google).disconnect(db)
        await spin()
        return outcome

    assert run(scenario()).complete
    assert world.count("emails") == 0 and world.count("gmail_accounts") == 0
    assert not [s for s in log[max(i for i, s in enumerate(log) if s.startswith("DELETE FROM gmail_accounts")) + 1:]]


def test_disconnect_aborts_without_revoking_or_purging_when_the_run_will_not_stop(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle
):
    world.connect()
    add_inbox(fake_gmail, 1)
    run(world.sync())  # some data exists
    state = {"stop": False}

    async def stubborn(ctx):
        while not state["stop"]:
            try:
                await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                continue
        ctx.new_cursor = "1"

    world.service._full = stubborn  # type: ignore[method-assign]
    world.service._s = world.settings.model_copy(update={"gmail_sync_cancel_wait_seconds": 1})

    async def scenario():
        await world.service.start_run("full")
        await spin()
        conn = connection(world, google)
        conn._sync_guard = world.service
        world.service._s = world.settings.model_copy(update={"gmail_sync_cancel_wait_seconds": 1})
        original = world.service.exclusive
        world.service.exclusive = lambda timeout=None: original(0.05)  # type: ignore[method-assign]
        with world.db() as db, pytest.raises(SyncStillRunningError):
            await conn.disconnect(db)
        state["stop"] = True
        await world.service.wait_idle()

    run(scenario())
    assert google.calls("revoke") == []  # nothing was revoked
    assert world.count("emails") == 1 and world.count("gmail_accounts") == 1  # nothing was purged


def test_new_runs_are_refused_during_the_whole_disconnection(world: World, google: FakeGoogle):
    world.connect()
    seen: list[str] = []
    conn = connection(world, google)
    real = conn._disconnect

    async def probe(db):
        try:
            await world.service.start_run()
        except SyncRefused as exc:
            seen.append(exc.code)
        return await real(db)

    conn._disconnect = probe  # type: ignore[method-assign]

    async def scenario():
        with world.db() as db:
            await conn.disconnect(db)

    run(scenario())
    assert seen == ["disconnect_in_progress"]


def test_two_simultaneous_disconnects_are_serialised(world: World, fake_gmail: FakeGmail, google: FakeGoogle):
    world.connect()
    add_inbox(fake_gmail, 2)
    run(world.sync())

    async def scenario():
        with world.db() as d1, world.db() as d2:
            return await asyncio.gather(connection(world, google).disconnect(d1),
                                        connection(world, google).disconnect(d2))

    a, b = run(scenario())
    assert a.local_data_purged and b.local_data_purged
    assert sorted([a.purged.emails, b.purged.emails]) == [0, 2]  # the second one found nothing left to purge


def test_disconnect_without_a_guard_still_works_like_j2(world: World, google: FakeGoogle):
    world.connect()
    conn = connection(world, google)
    conn._sync_guard = None

    async def scenario():
        with world.db() as db:
            return await conn.disconnect(db)

    assert run(scenario()).local_data_purged


def test_the_disconnect_route_answers_409_and_does_nothing_when_a_run_cannot_be_stopped(
    google: FakeGoogle, gmail_app, db
):
    from app.main import app

    class StuckService:
        def exclusive(self, timeout=None):
            class Ctx:
                async def __aenter__(self):
                    raise SyncStillRunningError

                async def __aexit__(self, *a):
                    return False

            return Ctx()

    app.dependency_overrides[get_gmail_sync_service] = lambda: StuckService()
    api = TestClient(app, base_url="http://localhost:8000", headers=AUTH_HEADERS, client=("127.0.0.1", 50000))
    r = api.post("/api/v1/gmail/disconnect")
    assert r.status_code == 409 and r.json() == {"detail": "sync_still_running"}
    assert google.calls("revoke") == []


# ------------------------------------------------------------------------------- threads / sessions proof
def test_every_sql_statement_of_a_run_executes_in_the_event_loop_thread(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 8)
    threads: set[int] = set()
    event.listen(world.engine, "before_cursor_execute",
                 lambda c, cur, st, p, ctx, m: threads.add(threading.get_ident()))

    async def scenario():
        loop_thread = threading.get_ident()
        fake_gmail.history_records = []
        await world.sync()  # full: threads are used for parsing
        fake_gmail.add(make_message("n1", internal_ms=2_000_000_000_000))
        fake_gmail.history_records = [{"id": "5001", "messagesAdded": [{"message": {"id": "n1"}}]}]
        await world.sync()  # incremental
        return loop_thread

    loop_thread = run(scenario())
    assert threads == {loop_thread} and len(world.emails()) == 9


def test_only_the_pure_parser_may_run_in_a_thread_and_database_code_has_no_await():
    path = Path(__file__).parent.parent / "app" / "services" / "gmail_sync_service.py"
    tree = ast.parse(path.read_text())
    source = path.read_text()
    for banned in ("run_in_executor", "run_in_threadpool", "ThreadPool", "threading", "concurrent.futures"):
        assert banned not in source, banned
    thread_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "to_thread"]
    assert len(thread_calls) == 1 and ast.unparse(thread_calls[0].args[0]) == "self._parse_sync"
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            body = ast.unparse(node)
            assert "_factory" not in body and ".commit(" not in body and "Session" not in body, node.name
        if isinstance(node, ast.FunctionDef) and "_factory" in ast.unparse(node):
            assert not any(isinstance(n, ast.Await) for n in ast.walk(node)), node.name


def test_sessions_are_closed_after_failures_too(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_max_retries=0)
    world.connect()
    add_inbox(fake_gmail, 3)
    fake_gmail.queue("get:m1", (500, {}))
    fake_gmail.on_request = lambda r, k: world.reconnect() if k == "get:m2" else None
    run(world.sync())
    assert world.engine.pool.checkedout() == 0


# -------------------------------------------------------------------------------------------- seeded fuzz
@pytest.mark.parametrize("seed", range(40))
def test_random_interleavings_keep_the_invariants(make_world, fake_gmail: FakeGmail, google: FakeGoogle, seed: int):
    from app.services.gmail_data_service import purge_gmail_data

    rng = random.Random(seed)
    world = make_world(gmail_sync_batch_size=2, gmail_sync_concurrency=2)
    world.connect()
    add_inbox(fake_gmail, 8)
    active_peak = 0
    log = write_log(world)
    purged_at: list[int] = []

    async def scenario():
        nonlocal active_peak
        for step in range(40):
            op = rng.choice(["start", "start", "gate", "release", "reconnect", "disconnect", "spin", "spin"])
            if op == "start":
                try:
                    await world.service.start_run(rng.choice(["auto", "full"]))
                except SyncRefused:
                    pass
            elif op == "gate":
                fake_gmail.gates.setdefault(rng.choice(["profile", "list", "get:m3", "get:m5"]), asyncio.Event())
            elif op == "release":
                for g in list(fake_gmail.gates.values()):
                    g.set()
                fake_gmail.gates.clear()
            elif op == "reconnect" and world.account() is not None:
                world.reconnect(f"1//0gFAKE-fuzz-{seed}-{step}")
            elif op == "disconnect":
                async with world.service.exclusive(timeout=5):
                    assert world.service.active_run_id is None
                    with world.db() as db:
                        purge_gmail_data(db)
                    purged_at.append(len(log))
                    world.connect()  # a fresh connection (new account id, new envelope)
            else:
                await spin()
            active_peak = max(active_peak, 1 if world.service.active_run_id else 0)
        for g in list(fake_gmail.gates.values()):
            g.set()
        await world.service.wait_idle()

    run(scenario())
    acc = world.account()
    assert acc is not None and world.engine.pool.checkedout() == 0 and world.service.active_run_id is None
    live = [r for r in world.runs() if r.status in ("pending", "running")]
    assert live == []
    completed_cursors = {r.history_id_end for r in world.runs() if r.status == "completed"}
    assert acc.history_id is None or acc.history_id in completed_cursors | {"5000"}
    for r in world.runs():
        if r.status != "completed":
            assert r.history_id_end is None
    # a run only ever writes for the connection it started with: the stored token is the last one connected
    assert world.stored_token().startswith("1//0gFAKE-fuzz-") or world.stored_token() == "1//0gFAKE-gmail-refresh-sentinel"
