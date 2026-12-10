"""Gmail sync service (J3a): full window sync, cursor rules, idempotence, partial failures, token handling."""
import asyncio

import pytest
from sqlalchemy import event, text

from app.services.gmail_sync_service import SyncRefused

from .fakes_gmail import BASE_MS, DAY_MS, ROTATED, FakeGmail, make_message
from .sync_helpers import NOW, World, add_inbox


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------------------------------- first sync
def test_first_sync_stores_inbox_messages_and_sets_the_cursor_only_when_completed(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 3)
    fake_gmail.add(make_message("sent1", labels=["SENT"], internal_ms=BASE_MS - 500))  # not INBOX: not listed
    fake_gmail.profile_history_id = "4242"
    row = run(world.sync())
    assert row.status == "completed" and row.mode == "full" and row.error_code is None
    assert (row.messages_listed, row.messages_fetched, row.messages_created) == (3, 3, 3)
    assert row.history_id_end == "4242" and row.finished_at is not None and row.started_at is not None
    acc = world.account()
    assert acc.history_id == "4242" and acc.last_success_at == NOW and acc.last_error_code is None
    assert set(world.emails()) == {"m0", "m1", "m2"}
    e = world.emails()["m0"]
    assert e.sender == "jane@corp.example" and e.status == "unread" and e.direction == "inbound"
    assert (e.category, e.classifier) == ("interview_invitation", "rules") and e.application_id is None  # J4: rules only
    assert e.match_status == "unmatched" and e.security_flags is None and e.synced_at == NOW
    assert e.received_at.tzinfo is not None and e.gmail_deleted_at is None


def test_the_listing_is_inbox_only_with_a_30_day_window_and_no_category_exclusion(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fake_gmail.add(make_message("old", internal_ms=BASE_MS - 31 * DAY_MS))  # outside the window
    fake_gmail.add(make_message("edge", internal_ms=BASE_MS - 29 * DAY_MS))
    row = run(world.sync())
    assert set(world.emails()) == {"m0", "edge"}
    params = fake_gmail.calls("list")[0].url.params
    assert params["labelIds"] == "INBOX"
    expected_after = int(NOW.timestamp()) - 30 * 86400
    assert params["q"] == f"after:{expected_after}"  # no -category:promotions / -category:social
    cov = row.details["coverage"]
    assert cov["kind"] == "window" and cov["days"] == 30 and cov["max_messages"] == 200
    assert cov["truncated_by_limit"] is False and cov["label"] == "INBOX"


def test_the_message_limit_is_enforced_and_reported_honestly(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_initial_max_messages=3, gmail_sync_page_size=10)
    world.connect()
    add_inbox(fake_gmail, 5)
    row = run(world.sync())
    assert set(world.emails()) == {"m0", "m1", "m2"}  # the 3 newest only
    assert row.details["coverage"]["truncated_by_limit"] is True and row.details["coverage"]["max_messages"] == 3
    assert row.status == "completed"  # a bounded sync is a completed sync: coverage says what it covered
    assert fake_gmail.calls("list")[0].url.params["maxResults"] == "3"


def test_max_messages_argument_can_only_lower_the_configured_limit(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 5)
    row = run(world.sync(max_messages=2))
    assert row.messages_created == 2
    row2 = run(world.sync("full", max_messages=10_000))
    assert row2.details["coverage"]["max_messages"] == 200


def test_pagination_across_pages(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_page_size=10, gmail_sync_batch_size=7)
    world.connect()
    add_inbox(fake_gmail, 35)
    row = run(world.sync())
    assert row.messages_created == 35 and len(fake_gmail.calls("list")) == 4
    assert len(world.emails()) == 35


# ----------------------------------------------------------------------------------------- idempotence
def test_a_second_full_sync_creates_nothing_and_changes_nothing(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 4)
    run(world.sync())
    before = {k: (v.id, v.created_at, v.synced_at, v.body_preview) for k, v in world.emails().items()}
    gets_before = len(fake_gmail.calls("get:"))
    row = run(world.sync("full"))
    assert row.status == "completed" and row.messages_created == 0 and row.messages_updated == 0
    assert row.messages_listed == 4 and row.messages_fetched == 0  # known messages are not refetched
    assert len(fake_gmail.calls("get:")) == gets_before
    assert {k: (v.id, v.created_at, v.synced_at, v.body_preview) for k, v in world.emails().items()} == before
    assert world.count("emails") == 4


def test_duplicates_in_the_listing_are_stored_once(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.queue("list", (200, {"messages": [{"id": "m0"}, {"id": "m0"}, {"id": "m1"}]}))
    run(world.sync())
    assert world.count("emails") == 2 and len(fake_gmail.calls("get:m0")) == 1


def test_existing_business_data_is_never_touched_by_a_full_sync(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    run(world.sync())
    with world.db() as db:
        db.execute(text("UPDATE emails SET category='interview_invitation', classifier='rules', category_confidence=0.9, "
                        "status='processed', match_status='confirmed', extracted='{\"k\": 1}'"))
        db.commit()
    fake_gmail.messages["m0"]["labelIds"] = ["INBOX"]  # Gmail changed since: a full sync still leaves known rows alone
    run(world.sync("full"))
    e = world.emails()["m0"]
    assert (e.category, e.classifier, e.status, e.match_status, e.extracted) == (
        "interview_invitation", "rules", "processed", "confirmed", {"k": 1})
    assert e.label_ids == ["INBOX", "UNREAD"]


# ------------------------------------------------------------------------------------ policy / malformed
def test_malformed_and_oversized_messages_are_skipped_without_freezing_the_cursor(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 1)
    fake_gmail.add({"id": "bad1", "threadId": "t", "labelIds": ["INBOX"], "internalDate": "1760000000000",
                    "payload": {"headers": []}})  # no From
    fake_gmail.messages["bad1"]["internalDate"] = str(BASE_MS - 5)
    fake_gmail.add(make_message("huge", internal_ms=BASE_MS - 6, size_estimate=9_000_000))
    row = run(world.sync())
    assert row.status == "completed" and row.errors_count == 0 and row.messages_skipped_policy == 2
    assert row.details["malformed"] == 1 and row.details["too_large"] == 1
    assert set(world.emails()) == {"m0"} and world.account().history_id == fake_gmail.profile_history_id


def test_a_message_that_vanishes_between_list_and_fetch_is_counted_not_deleted(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.queue("get:m1", (404, {"error": {"code": 404}}))
    row = run(world.sync())
    assert row.status == "completed" and row.details["vanished"] == 1 and set(world.emails()) == {"m0"}


def test_previews_are_text_only_and_capped(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_preview_chars=200)
    world.connect()
    fake_gmail.add(make_message("h", text=None, html="<p>" + "word " * 500 + "</p><script>x()</script>"))
    run(world.sync())
    preview = world.emails()["h"].body_preview
    assert preview is not None and len(preview) == 200 and "<" not in preview and "x()" not in preview


# ---------------------------------------------------------------------------------------- partial failure
def test_a_partial_failure_never_advances_the_cursor_and_the_next_run_converges(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_max_retries=1)
    world.connect(history_id="100")
    add_inbox(fake_gmail, 3)
    fake_gmail.profile_history_id = "900"
    fake_gmail.queue("get:m1", (503, {}), (503, {}))
    row = run(world.sync("full"))
    assert row.status == "partial" and row.errors_count == 1 and row.error_code == "google_unavailable"
    assert row.history_id_end is None and world.account().history_id == "100"  # unchanged
    assert set(world.emails()) == {"m0", "m2"}
    row2 = run(world.sync("full"))
    assert row2.status == "completed" and row2.messages_created == 1 and world.account().history_id == "900"
    assert fake_gmail.calls("get:m0").__len__() == 1  # stored messages were not fetched again


def test_a_first_sync_that_fails_partially_leaves_no_cursor(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_max_retries=0)
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.queue("get:m0", (500, {}))
    row = run(world.sync())
    assert row.status == "partial" and world.account().history_id is None
    assert world.account().last_error_code == "google_unavailable"


def test_a_fatal_error_in_the_listing_fails_the_run_without_moving_the_cursor(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_max_retries=0)
    world.connect(history_id="100")
    fake_gmail.queue("list", (503, {}))
    row = run(world.sync("full"))
    assert row.status == "failed" and row.error_code == "google_unavailable" and world.account().history_id == "100"


def test_the_final_transaction_is_atomic_run_and_cursor_together(world: World, fake_gmail: FakeGmail):
    """If the cursor UPDATE fails, the run must not be left `completed`, and the cursor must stay untouched."""
    world.connect(history_id="100")
    add_inbox(fake_gmail, 1)
    fake_gmail.profile_history_id = "777"

    @event.listens_for(world.engine, "before_cursor_execute")
    def fail_on_cursor_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE gmail_accounts") and "history_id_updated_at" in statement:
            raise RuntimeError("simulated crash between the run update and the cursor update")

    row = run(world.sync("full"))
    assert row.status != "completed" and row.history_id_end is None
    assert world.account().history_id == "100" and world.account().last_success_at is None
    assert row.status == "failed" and row.error_code == "internal_error"


def test_deterministic_run_timeout_fails_without_moving_the_cursor(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_run_timeout_seconds=30)
    world.connect(history_id="100")
    add_inbox(fake_gmail, 1)

    async def scenario():
        fake_gmail.gates["list"] = asyncio.Event()  # never released
        service = world.service
        service._s = world.settings.model_copy(update={"gmail_sync_run_timeout_seconds": 0.05})
        run_id = await service.start_run("full")
        await service.wait_idle()
        return world.run_row(run_id)

    row = run(scenario())
    assert row.status == "failed" and row.error_code == "timeout" and world.account().history_id == "100"


# ---------------------------------------------------------------------------------------------- tokens
def test_invalid_grant_flags_needs_reauth_and_blocks_further_runs(world: World, fake_gmail: FakeGmail):
    world.connect(history_id="100")
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))
    fake_gmail.token_status = 200
    row = run(world.sync("full"))
    assert row.status == "failed" and row.error_code == "invalid_grant"
    acc = world.account()
    assert acc.status == "needs_reauth" and acc.last_error_code == "invalid_grant" and acc.history_id == "100"
    assert fake_gmail.calls("get:") == [] and fake_gmail.calls("list") == []

    async def again():
        with pytest.raises(SyncRefused) as exc:
            await world.service.start_run()
        return exc.value.code

    assert run(again()) == "needs_reauth"


def test_an_expired_access_token_is_renewed_transparently(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.queue("get:m0", (401, {"error": {"code": 401}}))
    row = run(world.sync())
    assert row.status == "completed" and fake_gmail.token_calls == 2


def test_a_rotated_refresh_token_is_persisted_before_use_and_adopted(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    fake_gmail.token_json = {"refresh_token": ROTATED}
    old_envelope = world.account().refresh_token_encrypted
    row = run(world.sync())
    assert row.status == "completed"  # the later guarded batches used the NEW version: they passed
    assert world.stored_token() == ROTATED and world.account().refresh_token_encrypted != old_envelope
    # the next run starts from the rotated token
    fake_gmail.token_json = {}
    run(world.sync("full"))
    assert b"1%2F%2F0gFAKE-gmail-ROTATED-sentinel" in fake_gmail.calls("token")[-1].content


def test_sync_is_refused_when_not_connected_disabled_or_scope_widened(make_world, fake_gmail: FakeGmail):
    world = make_world()

    async def code(w: World) -> str:
        with pytest.raises(SyncRefused) as exc:
            await w.service.start_run()
        return exc.value.code

    assert run(code(world)) == "not_connected"
    world.connect(scopes=["https://www.googleapis.com/auth/gmail.readonly", "https://mail.google.com/"])
    assert run(code(world)) == "scope_mismatch"
    assert fake_gmail.requests == []
    off = make_world(gmail_enabled=False)
    assert run(code(off)) == "gmail_disabled"


def test_every_request_is_a_get_on_gmail_or_the_token_post(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 3)
    run(world.sync())
    assert {(r.method, r.url.host) for r in fake_gmail.requests} <= {
        ("GET", "gmail.googleapis.com"), ("POST", "oauth2.googleapis.com")}
    assert [r.url.path for r in fake_gmail.requests if r.method == "POST"] == ["/token"]
    for r in fake_gmail.requests:
        if r.method == "GET":
            assert "send" not in r.url.path and "modify" not in r.url.path and "attachments" not in r.url.path


def test_the_run_leaves_no_session_or_connection_open(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 5)
    run(world.sync())
    assert world.engine.pool.checkedout() == 0
    assert world.service.active_run_id is None


# ------------------------------------------------------------------------------------------- J3c-2: trigger
def test_the_trigger_defaults_to_manual_and_scheduled_is_recorded(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_inbox(fake_gmail, 2)
    default = run(world.sync())
    scheduled = run(world.sync(trigger="scheduled"))
    explicit = run(world.sync(trigger="manual"))
    assert [r.trigger for r in (default, scheduled, explicit)] == ["manual", "scheduled", "manual"]
    assert default.status == scheduled.status == explicit.status == "completed"


@pytest.mark.parametrize("bad", ["", "MANUAL", "Scheduled", "cron", "manual ", None, 1])
def test_an_invalid_trigger_is_refused_before_anything_is_written(world: World, fake_gmail: FakeGmail, bad):
    world.connect()
    add_inbox(fake_gmail, 1)
    with pytest.raises(ValueError, match="invalid sync trigger"):
        run(world.service.start_run("full", trigger=bad))
    with world.db() as db:
        assert db.execute(text("SELECT COUNT(*) FROM gmail_sync_runs")).scalar_one() == 0
    assert run(world.sync()).status == "completed"  # nothing was left locked or active
