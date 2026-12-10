"""Incremental sync (J3a): messagesAdded / messagesDeleted / labelsAdded / labelsRemoved, and what must NOT happen."""
import asyncio
from typing import Any

import pytest
from sqlalchemy import text

from .fakes_gmail import BASE_MS, FakeGmail, make_message
from .sync_helpers import World, add_inbox


def run(coro):
    return asyncio.run(coro)


def ref(mid: str, labels: list[str] | None = None) -> dict[str, Any]:
    return {"message": {"id": mid, "threadId": f"t-{mid}", "labelIds": labels or ["INBOX"]}}


def rec(hid: int, *, added=(), deleted=(), labels_added=None, labels_removed=None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": str(hid)}
    if added:
        out["messagesAdded"] = [ref(m) for m in added]
    if deleted:
        out["messagesDeleted"] = [ref(m) for m in deleted]
    if labels_added:
        out["labelsAdded"] = [{**ref(m), "labelIds": ls} for m, ls in labels_added.items()]
    if labels_removed:
        out["labelsRemoved"] = [{**ref(m), "labelIds": ls} for m, ls in labels_removed.items()]
    return out


@pytest.fixture()
def synced(world: World, fake_gmail: FakeGmail) -> World:
    """3 INBOX messages synced by a first full run; the cursor is 5000."""
    world.connect()
    add_inbox(fake_gmail, 3)
    assert run(world.sync()).status == "completed"
    assert world.account().history_id == "5000"
    fake_gmail.history_current = "5100"
    return world


def incremental(world: World, fake: FakeGmail, *records: dict[str, Any]):
    fake.history_records = list(records)
    return run(world.sync())


# ----------------------------------------------------------------------------------------- added / cursor
def test_incremental_fetches_only_new_messages_and_advances_the_cursor(synced: World, fake_gmail: FakeGmail):
    fake_gmail.add(make_message("new1", internal_ms=BASE_MS + 5000))
    row = incremental(synced, fake_gmail, rec(5001, added=["new1", "m0"]))  # m0 is already stored
    assert row.mode == "incremental" and row.status == "completed" and row.history_id_start == "5000"
    assert row.history_id_end == "5100" and synced.account().history_id == "5100"
    assert "new1" in synced.emails() and row.messages_created == 1
    assert [r.url.path for r in fake_gmail.calls("get:")][-1].endswith("/new1")
    assert len([r for r in fake_gmail.calls("get:m0")]) == 1  # not fetched a second time


def test_no_history_still_completes_and_moves_the_cursor(synced: World, fake_gmail: FakeGmail):
    row = incremental(synced, fake_gmail)
    assert row.status == "completed" and row.messages_listed == 0 and synced.account().history_id == "5100"


def test_replaying_the_same_history_is_idempotent(synced: World, fake_gmail: FakeGmail):
    fake_gmail.add(make_message("new1", internal_ms=BASE_MS + 5000))
    records = [rec(5001, added=["new1"]), rec(5002, labels_removed={"m1": ["UNREAD"]})]
    incremental(synced, fake_gmail, *records)
    snapshot = {k: (v.id, v.label_ids, v.status, v.synced_at) for k, v in synced.emails().items()}
    synced.set_cursor("5000")  # replay from the old cursor (e.g. after a partial failure)
    row = incremental(synced, fake_gmail, *records)
    assert row.status == "completed" and row.messages_created == 0
    assert {k: (v.id, v.label_ids, v.status, v.synced_at) for k, v in synced.emails().items()} == snapshot
    assert synced.count("emails") == 4


def test_a_new_message_outside_the_inbox_is_not_stored(synced: World, fake_gmail: FakeGmail):
    fake_gmail.add(make_message("spam1", labels=["SPAM"], internal_ms=BASE_MS + 10))
    fake_gmail.add(make_message("draft1", labels=["DRAFT"], internal_ms=BASE_MS + 11))
    row = incremental(synced, fake_gmail, rec(5001, added=["spam1", "draft1"]))
    assert "spam1" not in synced.emails() and "draft1" not in synced.emails()
    assert row.messages_skipped_policy == 2 and row.status == "completed"


def test_added_then_deleted_in_the_same_range_is_never_fetched(synced: World, fake_gmail: FakeGmail):
    row = incremental(synced, fake_gmail, rec(5001, added=["ghost"]), rec(5002, deleted=["ghost"]))
    assert fake_gmail.calls("get:ghost") == [] and row.status == "completed" and "ghost" not in synced.emails()


# -------------------------------------------------------------------------------- spam / trash / archive
@pytest.mark.parametrize("label", ["SPAM", "TRASH"])
def test_a_message_moved_to_spam_or_trash_is_kept_with_updated_labels(synced: World, fake_gmail: FakeGmail, label: str):
    before = synced.emails()["m1"]
    row = incremental(synced, fake_gmail, rec(5001, labels_added={"m1": [label]}, labels_removed={"m1": ["INBOX"]}))
    after = synced.emails()["m1"]
    assert row.status == "completed" and row.messages_deleted == 0 and row.messages_updated == 1
    assert label in after.label_ids and "INBOX" not in after.label_ids
    assert after.gmail_deleted_at is None  # NOT a tombstone
    assert (after.sender, after.subject, after.body_preview, after.thread_id, after.received_at) == (
        before.sender, before.subject, before.body_preview, before.thread_id, before.received_at)
    assert after.sender != "" and after.body_preview


def test_archiving_keeps_the_message_and_does_not_set_the_local_archived_status(synced: World, fake_gmail: FakeGmail):
    incremental(synced, fake_gmail, rec(5001, labels_removed={"m0": ["INBOX"]}))
    e = synced.emails()["m0"]
    assert "INBOX" not in e.label_ids and e.gmail_deleted_at is None and e.status == "unread"


def test_the_unread_label_is_stored_in_the_labels_and_never_drives_the_local_status(synced: World, fake_gmail: FakeGmail):
    incremental(synced, fake_gmail, rec(5001, labels_removed={"m0": ["UNREAD"]}))
    e = synced.emails()["m0"]
    assert "UNREAD" not in e.label_ids and e.status == "unread"  # Gmail's read state moved, the local one did not
    fake_gmail.history_current = "5200"
    incremental(synced, fake_gmail, rec(5101, labels_added={"m0": ["UNREAD"]}))
    e = synced.emails()["m0"]
    assert "UNREAD" in e.label_ids and e.status == "unread"


def test_the_users_local_processed_and_archived_statuses_are_never_overwritten(synced: World, fake_gmail: FakeGmail):
    with synced.db() as db:
        db.execute(text("UPDATE emails SET status='processed' WHERE gmail_message_id='m0'"))
        db.execute(text("UPDATE emails SET status='archived' WHERE gmail_message_id='m1'"))
        db.commit()
    incremental(synced, fake_gmail, rec(5001, labels_removed={"m0": ["UNREAD"], "m1": ["UNREAD"]}))
    emails = synced.emails()
    assert emails["m0"].status == "processed" and emails["m1"].status == "archived"
    assert "UNREAD" not in emails["m0"].label_ids  # the labels still follow Gmail


def test_label_events_are_applied_in_order(synced: World, fake_gmail: FakeGmail):
    incremental(synced, fake_gmail,
                rec(5001, labels_added={"m0": ["STARRED"]}), rec(5002, labels_removed={"m0": ["STARRED"]}),
                rec(5003, labels_added={"m0": ["IMPORTANT"]}))
    labels = synced.emails()["m0"].label_ids
    assert "STARRED" not in labels and "IMPORTANT" in labels


def test_business_data_survives_label_updates(synced: World, fake_gmail: FakeGmail):
    with synced.db() as db:
        db.execute(text("UPDATE emails SET category='rejection', classifier='ai', category_confidence=0.8, "
                        "match_status='confirmed', match_reason='thread', extracted='{\"a\": 1}' "
                        "WHERE gmail_message_id='m0'"))
        db.commit()
    incremental(synced, fake_gmail, rec(5001, labels_added={"m0": ["TRASH"]}))
    e = synced.emails()["m0"]
    assert (e.category, e.classifier, e.category_confidence, e.match_status, e.match_reason, e.extracted) == (
        "rejection", "ai", 0.8, "confirmed", "thread", {"a": 1})


def test_labels_of_unknown_messages_are_ignored_unless_they_enter_the_inbox(synced: World, fake_gmail: FakeGmail):
    fake_gmail.add(make_message("back1", internal_ms=BASE_MS + 99))
    row = incremental(synced, fake_gmail,
                      rec(5001, labels_added={"stranger": ["STARRED"]}),
                      rec(5002, labels_added={"back1": ["INBOX"]}))
    assert fake_gmail.calls("get:stranger") == [] and "stranger" not in synced.emails()
    assert "back1" in synced.emails() and row.messages_created == 1


# ------------------------------------------------------------------------------------------ deletions
def test_messages_deleted_creates_a_tombstone_and_keeps_the_history_coherent(synced: World, fake_gmail: FakeGmail):
    before = synced.emails()["m2"]
    row = incremental(synced, fake_gmail, rec(5001, deleted=["m2"]))
    e = synced.emails()["m2"]
    assert row.messages_deleted == 1 and row.status == "completed"
    assert e.gmail_deleted_at is not None and e.sender == "" and e.subject == "" and e.body_preview is None
    assert e.label_ids is None and e.recipients is None and e.category is None
    assert e.thread_id == before.thread_id and e.received_at == before.received_at and e.id == before.id
    assert synced.count("emails") == 3  # the row is kept, not deleted


def test_a_deletion_keeps_the_application_link(synced: World, fake_gmail: FakeGmail):
    from app.models import Application, Email, Job

    with synced.db() as db:
        job = Job(title="Dev", company="Acme", source_url="https://x.io/1", status="applied")
        job.applications.append(Application(status="applied"))
        db.add(job)
        db.flush()
        app_id = job.applications[0].id
        db.execute(text("UPDATE emails SET application_id=:a, match_status='confirmed' "
                        "WHERE gmail_message_id='m2'"), {"a": app_id.hex})
        db.commit()
    incremental(synced, fake_gmail, rec(5001, deleted=["m2"]))
    assert synced.count("applications") == 1 and synced.count("jobs") == 1
    with synced.db() as db:
        e = db.query(Email).filter_by(gmail_message_id="m2").one()
        assert e.application_id == app_id and e.match_status == "confirmed" and e.gmail_deleted_at is not None


def test_deleting_an_unknown_or_already_deleted_message_is_a_no_op(synced: World, fake_gmail: FakeGmail):
    incremental(synced, fake_gmail, rec(5001, deleted=["m2"]))
    row = incremental(synced, fake_gmail, rec(5002, deleted=["m2", "never-seen"]))
    assert row.status == "completed" and row.messages_deleted == 0 and synced.count("emails") == 3


def test_a_tombstone_is_never_revived_by_later_events(synced: World, fake_gmail: FakeGmail):
    incremental(synced, fake_gmail, rec(5001, deleted=["m2"]))
    fake_gmail.add(make_message("m2", internal_ms=BASE_MS - 3000))  # (Gmail ids do not come back; defensive)
    incremental(synced, fake_gmail, rec(5002, added=["m2"], labels_added={"m2": ["INBOX"]}))
    e = synced.emails()["m2"]
    assert e.gmail_deleted_at is not None and e.sender == ""


def test_tombstones_come_only_from_messages_deleted(world: World, fake_gmail: FakeGmail):
    """Absent from a list, fewer results, 404 on fetch, spam, trash: none of them deletes anything locally."""
    world.connect()
    ids = add_inbox(fake_gmail, 4)
    run(world.sync())
    del fake_gmail.messages["m3"]  # gone from Gmail's listing
    fake_gmail.messages["m2"]["labelIds"] = ["SPAM"]  # moved to spam
    row = run(world.sync("full"))  # a second window sync sees fewer messages
    assert row.status == "completed" and row.messages_deleted == 0
    assert set(world.emails()) == set(ids) and all(e.gmail_deleted_at is None for e in world.emails().values())
    fake_gmail.queue("get:zz", (404, {}))
    assert world.count("emails") == 4


# ----------------------------------------------------------------------------------------- history expiry
def test_an_expired_history_cursor_falls_back_to_a_window_sync(synced: World, fake_gmail: FakeGmail):
    fake_gmail.history_expired = True
    fake_gmail.profile_history_id = "9000"
    fake_gmail.add(make_message("late", internal_ms=BASE_MS + 1))
    row = run(synced.sync())
    assert row.status == "completed" and row.mode == "full" and row.details["fallback"] == "history_expired"
    assert row.details["coverage"]["kind"] == "window" and "late" in synced.emails()
    assert synced.account().history_id == "9000" and row.messages_deleted == 0


def test_a_partial_incremental_run_does_not_advance_and_converges_later(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_max_retries=0)
    world.connect()
    add_inbox(fake_gmail, 1)
    run(world.sync())
    fake_gmail.history_current = "5100"
    fake_gmail.add(make_message("n1", internal_ms=BASE_MS + 1))
    fake_gmail.add(make_message("n2", internal_ms=BASE_MS + 2))
    fake_gmail.history_records = [rec(5001, added=["n1", "n2"])]
    fake_gmail.queue("get:n2", (500, {}))
    row = run(world.sync())
    assert row.status == "partial" and world.account().history_id == "5000" and "n1" in world.emails()
    row2 = run(world.sync())
    assert row2.status == "completed" and set(world.emails()) >= {"n1", "n2"} and world.account().history_id == "5100"
    assert len(fake_gmail.calls("get:n1")) == 1  # n1 (already stored) was not fetched again


def test_history_requests_have_no_label_filter(synced: World, fake_gmail: FakeGmail):
    incremental(synced, fake_gmail)
    q = fake_gmail.calls("history")[0].url.params
    assert "labelId" not in q and q["startHistoryId"] == "5000"
