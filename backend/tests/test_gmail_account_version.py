"""Account version = the exact encrypted envelope. A stale run can never write, rotate or downgrade (J3a)."""
import asyncio

import pytest
from sqlalchemy import event, text

from app.gmail.client import AccountChanged
from app.services.gmail_sync_service import AccountBinding, SyncClosed

from .fakes_gmail import BASE_MS, REFRESH, ROTATED, FakeGmail, make_message
from .sync_helpers import World, add_inbox

RECONNECT_TOKEN = "1//0gFAKE-RECONNECTED-refresh-sentinel"


def run(coro):
    return asyncio.run(coro)


def test_every_encryption_of_the_same_token_gives_a_distinct_envelope(world: World):
    assert len({world.cipher.encrypt(REFRESH) for _ in range(20)}) == 20
    assert world.connect() and world.reconnect(REFRESH) != world.cipher.encrypt(REFRESH)


# ---------------------------------------------------------------------------------------- rotation unit
def test_the_binding_adopts_a_rotation_only_after_the_commit(world: World):
    world.connect()
    acc = world.account()
    binding = AccountBinding(acc.id, acc.refresh_token_encrypted)

    def boom(conn):
        raise RuntimeError("commit failed")

    event.listen(world.engine, "commit", boom)
    with pytest.raises(RuntimeError):
        world.service._rotate(binding, ROTATED)
    event.remove(world.engine, "commit", boom)
    assert binding.version == acc.refresh_token_encrypted  # NOT adopted
    assert world.stored_token() == REFRESH  # nothing persisted either

    world.service._rotate(binding, ROTATED)
    assert binding.version == world.account().refresh_token_encrypted != acc.refresh_token_encrypted
    assert world.stored_token() == ROTATED


def test_a_rotation_is_refused_after_a_reconnection_and_never_overwrites_the_new_token(world: World):
    world.connect()
    acc = world.account()
    binding = AccountBinding(acc.id, acc.refresh_token_encrypted)
    new_envelope = world.reconnect(RECONNECT_TOKEN)
    with pytest.raises(AccountChanged):
        world.service._rotate(binding, ROTATED)
    assert world.stored_token() == RECONNECT_TOKEN and world.account().refresh_token_encrypted == new_envelope
    assert binding.version == acc.refresh_token_encrypted


def test_a_rotation_is_refused_when_the_account_is_not_connected(world: World):
    world.connect(status="needs_reauth")
    acc = world.account()
    with pytest.raises(AccountChanged):
        world.service._rotate(AccountBinding(acc.id, acc.refresh_token_encrypted), ROTATED)


def test_the_guard_refuses_any_batch_when_closing_and_runs_no_statement(world: World):
    world.connect()
    acc = world.account()
    seen: list[str] = []
    event.listen(world.engine, "before_cursor_execute", lambda c, cur, st, p, ctx, m: seen.append(st))
    world.service._closing = True
    with pytest.raises(SyncClosed):
        world.service._guarded(AccountBinding(acc.id, acc.refresh_token_encrypted), lambda db: None)
    with pytest.raises(SyncClosed):
        world.service._rotate(AccountBinding(acc.id, acc.refresh_token_encrypted), ROTATED)
    assert seen == []


def test_the_guard_matches_status_and_exact_version(world: World):
    world.connect()
    acc = world.account()
    good = AccountBinding(acc.id, acc.refresh_token_encrypted)
    assert world.service._guarded(good, lambda db: "ok") == "ok"
    with pytest.raises(AccountChanged):
        world.service._guarded(AccountBinding(acc.id, acc.refresh_token_encrypted + "x"), lambda db: "no")
    world.reconnect()
    with pytest.raises(AccountChanged):
        world.service._guarded(good, lambda db: "no")  # stale version
    with world.db() as db:
        db.execute(text("UPDATE gmail_accounts SET status='needs_reauth'"))
        db.commit()
    now = world.account()
    with pytest.raises(AccountChanged):
        world.service._guarded(AccountBinding(now.id, now.refresh_token_encrypted), lambda db: "no")
    assert world.engine.pool.checkedout() == 0  # the session is closed on every path


# ------------------------------------------------------------------------------------ run-level races
def test_a_rotation_in_the_middle_of_a_run_keeps_the_following_batches_valid(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_batch_size=1, gmail_sync_concurrency=1)
    world.connect()
    add_inbox(fake_gmail, 4)
    fake_gmail.queue("get:m2", (401, {}))  # forces a 2nd refresh after m0, m1 were written with the OLD version
    fake_gmail.on_request = lambda r, k: (fake_gmail.token_json.update({"refresh_token": ROTATED})
                                          if k == "token" and len(fake_gmail.calls("token")) == 2 else None)
    row = run(world.sync())
    assert row.status == "completed" and len(world.emails()) == 4
    assert world.stored_token() == ROTATED


def test_a_reconnection_between_two_batches_stops_the_run_and_writes_nothing_more(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_batch_size=1, gmail_sync_concurrency=1)
    world.connect()
    add_inbox(fake_gmail, 4)
    fake_gmail.on_request = lambda r, k: world.reconnect(RECONNECT_TOKEN) if k == "get:m1" else None
    row = run(world.sync())
    assert row.status == "failed" and row.error_code == "account_changed"
    assert set(world.emails()) == {"m0"}  # m1's batch was refused by the guard: nothing after the change
    acc = world.account()
    assert acc.status == "connected" and acc.history_id is None and world.stored_token() == RECONNECT_TOKEN
    assert row.history_id_end is None


def test_a_rotation_racing_with_a_reconnection_is_dropped_and_the_new_token_survives(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_batch_size=1, gmail_sync_concurrency=1)
    world.connect()
    add_inbox(fake_gmail, 3)
    fake_gmail.queue("get:m1", (401, {}))

    def hook(request, key):
        if key == "token" and len(fake_gmail.calls("token")) == 2:
            world.reconnect(RECONNECT_TOKEN)  # the user reconnects while the run refreshes
            fake_gmail.token_json["refresh_token"] = ROTATED  # ...and Google answers with a rotated (old lineage) token

    fake_gmail.on_request = hook
    row = run(world.sync())
    assert row.status == "failed" and row.error_code == "account_changed"
    assert world.stored_token() == RECONNECT_TOKEN  # NEVER the rotated one
    assert world.account().status == "connected"


def test_an_old_run_failing_with_invalid_grant_cannot_downgrade_a_reconnected_account(world: World, fake_gmail: FakeGmail):
    world.connect()

    def hook(request, key):
        if key == "token":
            world.reconnect(RECONNECT_TOKEN)  # the reconnection lands while the old run is refreshing

    fake_gmail.on_request = hook
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))
    row = run(world.sync())
    acc = world.account()
    assert row.status == "failed" and row.error_code == "account_changed"
    assert acc.status == "connected" and acc.last_error_code is None and world.stored_token() == RECONNECT_TOKEN


def test_invalid_grant_without_any_reconnection_does_flag_needs_reauth(world: World, fake_gmail: FakeGmail):
    world.connect()
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))
    row = run(world.sync())
    assert row.error_code == "invalid_grant" and world.account().status == "needs_reauth"


def test_the_final_cursor_is_refused_if_the_connection_changed_before_it(world: World, fake_gmail: FakeGmail):
    world.connect(history_id="100")
    fake_gmail.profile_history_id = "900"
    fake_gmail.on_request = lambda r, k: world.reconnect(RECONNECT_TOKEN) if k == "list" else None
    row = run(world.sync("full"))  # nothing to fetch: the only write left is the final transaction
    assert row.status == "failed" and row.error_code == "account_changed" and row.history_id_end is None
    assert world.account().history_id == "100"


def test_a_purge_between_batches_cannot_be_followed_by_any_resurrected_row(make_world, fake_gmail: FakeGmail):
    from app.services.gmail_data_service import purge_gmail_data

    world = make_world(gmail_sync_batch_size=1, gmail_sync_concurrency=1)
    world.connect()
    add_inbox(fake_gmail, 4)

    def hook(request, key):
        if key == "get:m1":
            with world.db() as db:
                purge_gmail_data(db)

    fake_gmail.on_request = hook

    async def scenario():
        await world.service.start_run()
        await world.service.wait_idle()

    run(scenario())  # the run row itself was purged: there is nothing left to read back
    assert (world.count("emails"), world.count("gmail_accounts"), world.count("gmail_sync_runs")) == (0, 0, 0)
    assert world.service.active_run_id is None


def test_needs_reauth_set_elsewhere_stops_the_run(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_batch_size=1, gmail_sync_concurrency=1)
    world.connect()
    add_inbox(fake_gmail, 3)

    def hook(request, key):
        if key == "get:m1":
            with world.db() as db:
                db.execute(text("UPDATE gmail_accounts SET status='needs_reauth'"))
                db.commit()

    fake_gmail.on_request = hook
    row = run(world.sync())
    assert row.status == "failed" and row.error_code == "account_changed" and set(world.emails()) == {"m0"}


def test_unused_imports_guard():
    assert BASE_MS and make_message
