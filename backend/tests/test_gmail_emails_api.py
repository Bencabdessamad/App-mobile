"""J5a: reading and reviewing the synchronised e-mails. Local database only; Gmail and Google must stay untouched."""
import asyncio
import logging
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app.models import Email
from app.services import email_classification_service as classification
from app.services import email_service, gmail_sync_service
from app.services.email_classification_service import classify_in_place
from app.services.email_service import InvalidCursorError, decode_cursor, encode_cursor
from app.services.gmail_data_service import tombstone_email

from .fakes_gmail import BASE_MS, FakeGmail, make_message
from .fakes_google import FakeGoogle
from .sync_api_helpers import api_client
from .sync_helpers import World

URL = "/api/v1/gmail/emails"
NOW0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
SECRET_SUBJECT = "Subject-Sentinel-5521"
SECRET_BODY = "Body-Sentinel-8842"
SECRET_SENDER = "secret.sender.4410@corp.example"
LIST_KEYS = {"id", "thread_id", "sender", "sender_name", "subject", "preview", "received_at", "status", "direction",
             "gmail_unread", "has_attachments", "category", "category_confidence", "classifier", "application_id", "match_status"}
DETAIL_KEYS = {"id", "thread_id", "sender", "sender_name", "reply_to", "recipients", "subject", "body_preview",
               "received_at", "synced_at", "status", "direction", "label_ids", "gmail_unread", "has_attachments",
               "attachments",
               "category", "category_confidence", "classifier", "category_explanation", "category_indicators",
               "classified_at", "application_id", "match_status", "match_confidence", "match_reason"}


def run(coro):
    return asyncio.run(coro)


def call(world: World, method: str, url: str, *, auth: bool = True, **kw):
    async def scenario():
        async with api_client(world, auth=auth) as client:
            return await client.request(method, url, **kw)

    return run(scenario())


def put(world: World, mid: str, *, minutes: int = 0, **kw) -> uuid.UUID:
    fields = {
        "gmail_message_id": mid, "sender": f"{mid}@corp.example", "subject": f"Subject {mid}",
        "body_preview": f"Body of {mid}", "received_at": NOW0 + timedelta(minutes=minutes), "status": "unread",
        "direction": "inbound", "thread_id": f"t-{mid}", "has_attachments": False,
    }
    fields.update(kw)
    with world.db() as db:
        email = Email(**fields)
        db.add(email)
        db.commit()
        return email.id


def tombstone(world: World, mid: str) -> None:
    with world.db() as db:
        tombstone_email(db, db.query(Email).filter_by(gmail_message_id=mid).one())
        db.commit()


def row(world: World, mid: str) -> Email:
    return world.emails()[mid]


def page_ids(body: dict) -> list[str]:
    return [i["subject"].removeprefix("Subject ") for i in body["items"]]


@pytest.fixture()
def api(world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect):
    world.connect()
    yield world


# ------------------------------------------------------------------------------------------------- pure helpers
def test_truncation_limits_are_exact():
    assert email_service.truncate(None, 5) is None and email_service.truncate("abc", 5) == "abc"
    cut = email_service.truncate("x" * 300, 200)
    assert len(cut) == 200 and cut.endswith("…")
    assert email_service.list_preview("a\n\n  b\tc") == "a b c"
    assert len(email_service.list_preview("word " * 500)) <= 200
    assert len(email_service.detail_body("y" * 10000)) == 4000
    assert email_service.detail_body("short\nbody") == "short\nbody"


def test_a_cursor_round_trips_with_microseconds_and_normalises_to_utc():
    at = datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=UTC)
    eid = uuid.uuid4()
    assert decode_cursor(encode_cursor(at, eid)) == (at, eid)


@pytest.mark.parametrize("bad", [
    "", "!!!", "e30", "bm90LWpzb24", "W10", "x" * 500,
    "eyJyIjoiMjAyNi0wMy0wMVQxMjowMDowMCIsImkiOiIwMDAwMDAwMC0wMDAwLTAwMDAtMDAwMC0wMDAwMDAwMDAwMDAifQ",  # naive datetime
    "eyJyIjoiMjAyNi0wMy0wMVQxMjowMDowMCswMDowMCIsImkiOiJub3QtYS11dWlkIn0",  # not a uuid
    "eyJyIjoibm9wZSIsImkiOiIwMDAwMDAwMC0wMDAwLTAwMDAtMDAwMC0wMDAwMDAwMDAwMDAifQ",  # not a date
    "eyJyIjoiMjAyNi0wMy0wMVQxMjowMDowMCswMDowMCIsImkiOiIwMDAwMDAwMC0wMDAwLTAwMDAtMDAwMC0wMDAwMDAwMDAwMDAiLCJ4IjoxfQ",
])
def test_a_malformed_cursor_is_refused_without_detail(bad):
    with pytest.raises(InvalidCursorError):
        decode_cursor(bad)


# ----------------------------------------------------------------------------------------- protection and routing
def test_every_route_requires_the_api_token(api: World):
    eid = put(api, "m1")
    for method, url, kw in (("GET", URL, {}), ("GET", f"{URL}/thread/t-m1", {}), ("GET", f"{URL}/{eid}", {}),
                            ("PATCH", f"{URL}/{eid}", {"json": {"status": "read"}})):
        assert call(api, method, url, auth=False, **kw).status_code == 401, (method, url)
    assert row(api, "m1").status == "unread"  # the unauthorised PATCH wrote nothing


def test_every_route_answers_503_when_gmail_is_disabled(world: World):
    eid = uuid.uuid4()
    for method, url, kw in (("GET", URL, {}), ("GET", f"{URL}/thread/t1", {}), ("GET", f"{URL}/{eid}", {}),
                            ("PATCH", f"{URL}/{eid}", {"json": {"status": "read"}})):
        r = call(world, method, url, **kw)
        assert (r.status_code, r.json()) == (503, {"detail": "gmail_disabled"}), (method, url)


def test_fixed_paths_are_never_taken_for_an_e_mail_id(api: World, fake_gmail: FakeGmail):
    put(api, "m1")
    assert call(api, "GET", f"{URL}/thread/t-m1").status_code == 200  # not parsed as /{email_id}
    assert call(api, "GET", f"{URL}/not-a-uuid").status_code == 422
    assert call(api, "GET", f"{URL}/classify").status_code == 422  # POST-only path: never answered by the {id} route
    assert call(api, "PATCH", f"{URL}/thread/t-m1", json={"status": "read"}).status_code in (404, 405)
    assert call(api, "POST", f"{URL}/classify").status_code == 200  # J4 route untouched
    assert call(api, "DELETE", f"{URL}/{uuid.uuid4()}").status_code == 405  # no delete, no create
    assert call(api, "POST", URL, json={}).status_code == 405
    assert row(api, "m1").category == "other"  # J4 classified it; the other calls changed nothing
    assert fake_gmail.requests == []


def test_every_answer_is_marked_no_store(api: World):
    eid = put(api, "m1")
    for method, url, kw in (("GET", URL, {}), ("GET", f"{URL}/thread/t-m1", {}), ("GET", f"{URL}/{eid}", {}),
                            ("PATCH", f"{URL}/{eid}", {"json": {"status": "read"}})):
        assert call(api, method, url, **kw).headers["cache-control"] == "no-store", (method, url)


# -------------------------------------------------------------------------------------------- list: shape, order
def test_the_list_is_newest_first_with_a_short_one_line_preview_and_no_sensitive_extras(api: World):
    put(api, "old", minutes=0, body_preview="first line\n\nsecond   line " + "z" * 900,
        recipients=["me@example.com"], reply_to="r@x.y", label_ids=["INBOX"], rfc_message_id="<a@b>",
        in_reply_to="<c@d>", history_id="77", attachments=[{"filename": "cv.pdf", "mime_type": "application/pdf",
                                                              "size": 3}], has_attachments=True)
    put(api, "new", minutes=5, sender_name="Jane", category="rejection", classifier="rules", category_confidence=0.9,
        category_explanation="why", category_indicators=["rejection.regret@body"])
    body = call(api, "GET", URL).json()
    assert page_ids(body) == ["new", "old"] and body["next_cursor"] is None
    item = {i["subject"]: i for i in body["items"]}
    assert set(item["Subject old"]) == LIST_KEYS == set(item["Subject new"])
    preview = item["Subject old"]["preview"]
    assert len(preview) <= 200 and "\n" not in preview and preview.startswith("first line second line")
    assert (item["Subject new"]["category"], item["Subject new"]["classifier"]) == ("rejection", "rules")
    dumped = str(body)
    for hidden in ("me@example.com", "r@x.y", "<a@b>", "<c@d>", "cv.pdf", "why", "rejection.regret"):
        assert hidden not in dumped  # recipients, headers, attachments and the explanation are detail-only


# --------------------------------------------------------------------------------------------- list: pagination
def test_cursor_pagination_has_no_duplicate_and_no_gap(api: World):
    for i in range(7):
        put(api, f"m{i}", minutes=i)
    seen, cursor, pages = [], None, 0
    while True:
        body = call(api, "GET", URL, params={"limit": 3, **({"cursor": cursor} if cursor else {})}).json()
        pages += 1
        seen += page_ids(body)
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and seen == [f"m{i}" for i in range(6, -1, -1)]


def test_messages_with_the_same_date_are_paged_in_a_stable_order(api: World):
    for i in range(7):
        put(api, f"t{i}", minutes=0)  # one single received_at for all of them
    full = page_ids(call(api, "GET", URL, params={"limit": 100}).json())
    seen, cursor = [], None
    while True:
        body = call(api, "GET", URL, params={"limit": 2, **({"cursor": cursor} if cursor else {})}).json()
        seen += page_ids(body)
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == full and len(set(seen)) == 7


def test_mail_arriving_or_deleted_between_two_pages_disturbs_nothing_already_seen(api: World):
    for i in range(6):
        put(api, f"m{i}", minutes=i)
    first = call(api, "GET", URL, params={"limit": 3}).json()
    assert page_ids(first) == ["m5", "m4", "m3"]
    put(api, "late", minutes=100)  # a synchronisation inserts a newer message...
    tombstone(api, "m3")  # ...and Gmail deletes one that was already shown
    second = call(api, "GET", URL, params={"limit": 3, "cursor": first["next_cursor"]}).json()
    assert page_ids(second) == ["m2", "m1", "m0"] and second["next_cursor"] is None
    assert page_ids(call(api, "GET", URL, params={"limit": 2}).json()) == ["late", "m5"]


@pytest.mark.parametrize("bad", ["garbage", "e30", "W10"])
def test_an_invalid_cursor_is_a_422_with_a_fixed_detail(api: World, bad):
    put(api, "m1")
    r = call(api, "GET", URL, params={"cursor": bad})
    assert (r.status_code, r.json()) == (422, {"detail": "invalid_cursor"})


def test_limits_are_validated(api: World):
    for i in range(3):
        put(api, f"m{i}", minutes=i)
    for ok in (1, 100):
        assert call(api, "GET", URL, params={"limit": ok}).status_code == 200
    assert len(call(api, "GET", URL, params={"limit": 1}).json()["items"]) == 1
    for bad in (0, 101, -1, "x"):
        assert call(api, "GET", URL, params={"limit": bad}).status_code == 422
    assert call(api, "GET", URL, params={"cursor": "x" * 201}).status_code == 422


# ----------------------------------------------------------------------------------------------- list: filters
def seed_for_filters(api: World) -> uuid.UUID:
    app_id = uuid.uuid4()
    with api.db() as db:  # a real application row for the foreign key
        from app.models import Application, Job
        job = Job(title="Dev", company="Acme")
        db.add(job)
        db.flush()
        db.add(Application(id=app_id, job_id=job.id))
        db.commit()
    put(api, "a", minutes=1, category="rejection", classifier="rules", category_confidence=0.9, status="unread")
    put(api, "b", minutes=2, category="newsletter", classifier="manual", category_confidence=1.0, status="read",
        has_attachments=True)
    put(api, "c", minutes=3, category=None, status="processed", direction="outbound")
    put(api, "d", minutes=4, category="job_offer", classifier="rules", category_confidence=0.8, status="archived",
        application_id=app_id, match_status="confirmed")
    put(api, "e", minutes=5, category="other", classifier="rules", category_confidence=0.5, status="unread")
    return app_id


@pytest.mark.parametrize(("params", "expected"), [
    ({"category": "rejection"}, ["a"]),
    ({"category": ["rejection", "job_offer"]}, ["d", "a"]),
    ({"classified": "false"}, ["c"]),
    ({"classified": "true"}, ["e", "d", "b", "a"]),
    ({"classifier": "manual"}, ["b"]),
    ({"classifier": ["rules", "manual"]}, ["e", "d", "b", "a"]),
    ({"status": "unread"}, ["e", "a"]),
    ({"status": ["processed", "archived"]}, ["d", "c"]),
    ({"direction": "outbound"}, ["c"]),
    ({"direction": "inbound"}, ["e", "d", "b", "a"]),
    ({"has_attachments": "true"}, ["b"]),
    ({"has_attachments": "false"}, ["e", "d", "c", "a"]),
    ({"linked": "true"}, ["d"]),
    ({"linked": "false"}, ["e", "c", "b", "a"]),
    ({"received_after": "2026-03-01T12:02:00Z"}, ["e", "d", "c", "b"]),  # inclusive
    ({"received_before": "2026-03-01T12:02:00Z"}, ["a"]),  # exclusive
    ({"received_after": "2026-03-01T12:02:00Z", "received_before": "2026-03-01T12:04:00Z"}, ["c", "b"]),
    ({"category": "other", "status": "unread"}, ["e"]),
    ({"classified": "false", "category": "other"}, []),
    ({"received_after": "2026-03-01T14:02:00+02:00"}, ["e", "d", "c", "b"]),  # another offset, same instant
])
def test_structured_filters(api: World, params, expected):
    seed_for_filters(api)
    body = call(api, "GET", URL, params=params).json()
    assert page_ids(body) == expected


def test_the_application_filter_and_invalid_filter_values(api: World):
    app_id = seed_for_filters(api)
    assert page_ids(call(api, "GET", URL, params={"application_id": str(app_id)}).json()) == ["d"]
    assert page_ids(call(api, "GET", URL, params={"application_id": str(uuid.uuid4())}).json()) == []
    for bad in ({"category": "spam"}, {"status": "deleted"}, {"direction": "sideways"}, {"classifier": "human"},
                {"application_id": "x"}, {"received_after": "2026-03-01T12:00:00"}, {"received_after": "yesterday"},
                {"classified": "maybe"}):
        assert call(api, "GET", URL, params=bad).status_code == 422, bad


def test_there_is_no_free_text_search(api: World):
    put(api, "m1", subject="Subject m1", body_preview="needle")
    put(api, "m2", minutes=1, subject="Subject m2", body_preview="other")
    # unknown query parameters are ignored: nothing filters on the text, so nothing about the text can leak into a URL
    body = call(api, "GET", URL, params={"q": "needle", "search": "needle", "subject": "needle"}).json()
    assert page_ids(body) == ["m2", "m1"]
    import inspect
    assert "search" not in inspect.signature(email_service.list_emails).parameters


# ----------------------------------------------------------------------------------------- detail and threads
def test_the_detail_holds_the_text_up_to_4000_characters_and_the_explanation(api: World):
    eid = put(api, "m1", body_preview="line one\nline two " + "q" * 9000, recipients=["me@example.com"],
              reply_to="r@x.y", label_ids=["INBOX", "UNREAD"], rfc_message_id="<a@b>", in_reply_to="<c@d>",
              references_header="<c@d>", history_id="77", has_attachments=True,
              attachments=[{"filename": "cv.pdf", "mime_type": "application/pdf", "size": 3},
                           {"filename": None, "mime_type": None, "size": None}],
              category="rejection", classifier="rules", category_confidence=0.9, category_explanation="why",
              category_indicators=["rejection.regret@body"], classified_at=NOW0)
    r = call(api, "GET", f"{URL}/{eid}")
    body = r.json()
    assert r.status_code == 200 and set(body) == DETAIL_KEYS
    assert len(body["body_preview"]) == 4000 and body["body_preview"].startswith("line one\nline two ")
    assert body["recipients"] == ["me@example.com"] and body["label_ids"] == ["INBOX", "UNREAD"]
    assert body["attachments"][0] == {"filename": "cv.pdf", "mime_type": "application/pdf", "size": 3}
    assert (body["category"], body["category_explanation"], body["category_indicators"]) == (
        "rejection", "why", ["rejection.regret@body"])
    for internal in ("rfc_message_id", "in_reply_to", "references_header", "history_id", "extracted",
                     "security_flags", "suggested_application_status", "gmail_deleted_at"):
        assert internal not in body
    assert call(api, "GET", f"{URL}/{uuid.uuid4()}").status_code == 404


def test_a_short_text_is_returned_whole_and_nulls_become_empty_lists(api: World):
    eid = put(api, "m1", body_preview="Hello", recipients=None, label_ids=None, attachments=None,
              category_indicators=None)
    body = call(api, "GET", f"{URL}/{eid}").json()
    assert body["body_preview"] == "Hello"
    assert (body["recipients"], body["label_ids"], body["attachments"], body["category_indicators"]) == ([], [], [], [])


def test_a_thread_is_oldest_first_and_never_mixes_threads(api: World):
    put(api, "x2", minutes=2, thread_id="T1")
    put(api, "x1", minutes=1, thread_id="T1")
    put(api, "y1", minutes=3, thread_id="T2")
    body = call(api, "GET", f"{URL}/thread/T1").json()
    assert body["thread_id"] == "T1" and page_ids(body) == ["x1", "x2"] and body["has_more"] is False
    assert set(body["items"][0]) == LIST_KEYS
    assert call(api, "GET", f"{URL}/thread/unknown").status_code == 404


def test_a_very_long_thread_is_capped_at_200_and_says_so(api: World):
    with api.db() as db:
        db.add_all(Email(gmail_message_id=f"l{i}", sender="a@b.c", subject=f"Subject l{i}", received_at=NOW0 + timedelta(
            minutes=i), status="read", direction="inbound", thread_id="LONG") for i in range(201))
        db.commit()
    body = call(api, "GET", f"{URL}/thread/LONG").json()
    assert len(body["items"]) == 200 and body["has_more"] is True and page_ids(body)[0] == "l0"


@pytest.mark.parametrize("bad", ["a b", "a%2Fb", "x" * 256, "é", "a;b"])
def test_a_malformed_thread_id_is_refused(api: World, bad):
    assert call(api, "GET", f"{URL}/thread/{bad}").status_code in (404, 422)
    if bad in ("a b", "x" * 256, "é", "a;b"):
        assert call(api, "GET", f"{URL}/thread/{bad}").status_code == 422


# ------------------------------------------------------------------------------------------------- tombstones
def test_a_tombstone_is_exposed_nowhere_and_cannot_be_modified(api: World):
    live = put(api, "live", minutes=1, thread_id="T")
    dead = put(api, "dead", minutes=2, thread_id="T", category="other", classifier="rules", category_confidence=0.5)
    only_dead = put(api, "gone", minutes=3, thread_id="G")
    tombstone(api, "dead")
    tombstone(api, "gone")
    assert page_ids(call(api, "GET", URL).json()) == ["live"]
    assert call(api, "GET", f"{URL}/{dead}").status_code == 404
    assert call(api, "GET", f"{URL}/{live}").status_code == 200
    assert page_ids(call(api, "GET", f"{URL}/thread/T").json()) == ["live"]
    assert call(api, "GET", f"{URL}/thread/G").status_code == 404
    for target in (dead, only_dead):
        assert call(api, "PATCH", f"{URL}/{target}", json={"category": "newsletter", "status": "read"}).status_code == 404
    for mid in ("dead", "gone"):  # nothing was written to the tombstone: it stays wiped
        e = row(api, mid)
        assert (e.category, e.classifier, e.category_explanation, e.classified_at, e.sender, e.subject) == (
            None, None, None, None, "", "")
        assert e.gmail_deleted_at is not None
    for params in ({"classified": "false"}, {"status": "unread"}, {"category": "other"}, {"direction": "inbound"}):
        assert "dead" not in page_ids(call(api, "GET", URL, params=params).json())


# --------------------------------------------------------------------------------------------------- PATCH
def test_a_manual_category_is_stored_as_a_durable_manual_classification(api: World):
    eid = put(api, "m1", category="rejection", classifier="rules", category_confidence=0.9,
              category_explanation="rules said", category_indicators=["rejection.regret@body"])
    r = call(api, "PATCH", f"{URL}/{eid}", json={"category": "interview_invitation"})
    body = r.json()
    assert r.status_code == 200 and set(body) == DETAIL_KEYS
    assert (body["category"], body["classifier"], body["category_confidence"]) == ("interview_invitation", "manual", 1.0)
    assert body["category_explanation"] == "Category set manually by the user." and body["category_indicators"] == []
    assert body["classified_at"] is not None and body["status"] == "unread"  # status untouched
    e = row(api, "m1")
    assert (e.category, e.classifier, e.category_confidence, e.category_indicators) == (
        "interview_invitation", "manual", 1.0, [])
    again = call(api, "PATCH", f"{URL}/{eid}", json={"category": "newsletter"}).json()  # a manual one can be replaced
    assert (again["category"], again["classifier"]) == ("newsletter", "manual")
    same = call(api, "PATCH", f"{URL}/{eid}", json={"category": "newsletter"})
    assert same.status_code == 200 and same.json()["category"] == "newsletter"  # idempotent


def test_a_manual_category_can_be_set_on_an_unclassified_message_and_status_alone_changes_nothing_else(api: World):
    eid = put(api, "m1", category=None)
    r = call(api, "PATCH", f"{URL}/{eid}", json={"status": "archived"}).json()
    assert (r["status"], r["category"], r["classifier"], r["classified_at"]) == ("archived", None, None, None)
    both = call(api, "PATCH", f"{URL}/{eid}", json={"category": "other", "status": "processed"}).json()
    assert (both["category"], both["classifier"], both["status"]) == ("other", "manual", "processed")
    only_status = call(api, "PATCH", f"{URL}/{eid}", json={"status": "read"}).json()
    assert (only_status["category"], only_status["classifier"], only_status["status"]) == ("other", "manual", "read")


@pytest.mark.parametrize("payload", [
    {}, {"category": None}, {"status": None}, {"category": "spam"}, {"status": "deleted"},
    {"sender": "x@y.z"}, {"subject": "x"}, {"body_preview": "x"}, {"application_id": str(uuid.uuid4())},
    {"classifier": "rules"}, {"category_confidence": 0.1}, {"match_status": "confirmed"}, {"category": "other", "x": 1},
    {"category": ["other"]},
])
def test_only_the_category_and_the_status_can_be_changed_and_nothing_is_cleared(api: World, payload):
    eid = put(api, "m1", category="other", classifier="manual", category_confidence=1.0, status="read")
    before = (row(api, "m1").category, row(api, "m1").classifier, row(api, "m1").status, row(api, "m1").subject)
    assert call(api, "PATCH", f"{URL}/{eid}", json=payload).status_code == 422
    e = row(api, "m1")
    assert (e.category, e.classifier, e.status, e.subject) == before


def test_patch_with_a_bad_id_or_body(api: World):
    assert call(api, "PATCH", f"{URL}/{uuid.uuid4()}", json={"status": "read"}).status_code == 404
    assert call(api, "PATCH", f"{URL}/not-a-uuid", json={"status": "read"}).status_code == 422
    assert call(api, "PATCH", f"{URL}/{uuid.uuid4()}", content=b"not json").status_code == 422


def test_a_database_that_stays_locked_answers_503_without_leaking_the_statement(api: World, monkeypatch):
    eid = put(api, "m1")

    def locked(*_a, **_k):
        raise OperationalError("UPDATE emails SET subject='Sentinel-statement'", {}, Exception("database is locked"))

    monkeypatch.setattr(email_service, "update_email", locked)
    r = call(api, "PATCH", f"{URL}/{eid}", json={"status": "read"})
    assert (r.status_code, r.json()) == (503, {"detail": "database_busy"}) and r.headers["retry-after"] == "2"
    assert "Sentinel-statement" not in r.text


# ------------------------------------------------------------------- durability against J4 and the synchronisation
def sync_one(api: World, fake_gmail: FakeGmail, mid: str = "m1", **kw) -> uuid.UUID:
    fake_gmail.add(make_message(mid, sender="HR <hr@acme.com>", subject="Interview invitation",
                                text="We would like to schedule an interview. Please choose a time slot.",
                                internal_ms=BASE_MS - 1000, **kw))
    run(api.sync("full"))
    return api.emails()[mid].id


def label_event(fake_gmail: FakeGmail, mid: str, *labels: str) -> None:
    fake_gmail.history_records = [{"id": "5001", "labelsAdded": [
        {"message": {"id": mid, "threadId": f"t-{mid}"}, "labelIds": list(labels)}]}]


def test_a_manual_category_survives_label_events_the_batch_and_repeated_syncs(api: World, fake_gmail: FakeGmail):
    eid = sync_one(api, fake_gmail)
    assert row(api, "m1").category == "interview_invitation" and row(api, "m1").classifier == "rules"
    assert call(api, "PATCH", f"{URL}/{eid}", json={"category": "newsletter", "status": "processed"}).status_code == 200
    fake_gmail.history_current = "5100"
    label_event(fake_gmail, "m1", "STARRED")
    run(api.sync("incremental"))  # touches the message: labels change, J4 would classify it if it had no category
    assert call(api, "POST", f"{URL}/classify", json={"limit": 500}).json()["processed"] == 0
    run(api.sync("full"))
    e = row(api, "m1")
    assert "STARRED" in e.label_ids  # the synchronisation did write the Gmail-owned fields...
    assert (e.category, e.classifier, e.category_confidence, e.category_explanation, e.status) == (
        "newsletter", "manual", 1.0, "Category set manually by the user.", "processed")  # ...and nothing of the review


LOCAL_STATUSES = ("read", "processed", "archived", "unread")


@pytest.mark.parametrize("local", LOCAL_STATUSES)
def test_a_local_status_survives_full_and_incremental_synchronisations(api: World, fake_gmail: FakeGmail, local):
    eid = sync_one(api, fake_gmail)  # created with INBOX + UNREAD: Gmail says unread
    assert call(api, "PATCH", f"{URL}/{eid}", json={"status": local}).json()["status"] == local
    run(api.sync("full"))  # a full synchronisation leaves the known row alone
    assert row(api, "m1").status == local
    for n, labels in enumerate((["STARRED"], ["IMPORTANT"]), start=1):  # label events reach the row
        fake_gmail.history_current = f"{5000 + 100 * n}"
        fake_gmail.history_records = [{"id": f"{5000 + 100 * n - 50}", "labelsAdded": [
            {"message": {"id": "m1", "threadId": "t-m1"}, "labelIds": labels}]}]
        run(api.sync("incremental"))
        assert row(api, "m1").status == local and labels[0] in row(api, "m1").label_ids
    assert call(api, "GET", f"{URL}/{eid}").json()["status"] == local


def test_gmail_read_state_and_the_local_status_are_two_different_things(api: World, fake_gmail: FakeGmail):
    eid = sync_one(api, fake_gmail)
    first = call(api, "GET", f"{URL}/{eid}").json()
    assert (first["status"], first["gmail_unread"]) == ("unread", True)
    call(api, "PATCH", f"{URL}/{eid}", json={"status": "processed"})  # local decision while Gmail still says unread
    listed = call(api, "GET", URL).json()["items"][0]
    assert (listed["status"], listed["gmail_unread"]) == ("processed", True)
    fake_gmail.history_current = "5100"
    fake_gmail.history_records = [{"id": "5050", "labelsRemoved": [
        {"message": {"id": "m1", "threadId": "t-m1"}, "labelIds": ["UNREAD"]}]}]
    run(api.sync("incremental"))  # the user reads it in Gmail
    after = call(api, "GET", f"{URL}/{eid}").json()
    assert (after["status"], after["gmail_unread"]) == ("processed", False)  # Gmail's state moved, the local one did not
    assert "UNREAD" not in after["label_ids"]


@pytest.mark.parametrize("local", LOCAL_STATUSES)
@pytest.mark.parametrize("labels", [["INBOX", "UNREAD"], ["INBOX"], ["INBOX", "UNREAD", "STARRED"], []])
def test_the_label_update_of_a_stored_row_never_touches_its_status(local, labels):
    """The very function both existing-row paths of the synchronisation use (full / window and label events)."""
    email = Email(gmail_message_id="x", sender="a@b.c", subject="s", received_at=NOW0, status=local,
                  label_ids=["INBOX", "UNREAD"])
    changed = gmail_sync_service.GmailSyncService._set_labels(email, list(labels), NOW0)
    assert email.status == local and email.label_ids == labels and changed == (labels != ["INBOX", "UNREAD"])


def test_local_status_changes_write_nothing_to_gmail(api: World, fake_gmail: FakeGmail):
    eid = sync_one(api, fake_gmail)
    before = len(fake_gmail.requests)
    for local in LOCAL_STATUSES:
        call(api, "PATCH", f"{URL}/{eid}", json={"status": local})
    assert len(fake_gmail.requests) == before  # the fixture also fails on anything but GET gmail / POST token
    assert all(r.method in ("GET", "POST") for r in fake_gmail.requests)
    assert not [r for r in fake_gmail.requests if r.method == "POST" and "oauth2" not in str(r.url)
                and "token" not in str(r.url)]


def test_a_patch_can_never_interleave_with_a_synchronisation_write(api: World, fake_gmail: FakeGmail, monkeypatch):
    """The sync holds SQLite's write lock from its first statement to its commit, so a correction made while it loads,
    classifies and flushes a row cannot land in the middle and be overwritten with a stale value."""
    eid = sync_one(api, fake_gmail)
    call(api, "PATCH", f"{URL}/{eid}", json={"category": "newsletter"})
    fake_gmail.history_current = "5100"
    label_event(fake_gmail, "m1", "STARRED")
    outcomes: list[str] = []
    db_file = api.engine.url.database
    real = gmail_sync_service.classify_in_place

    def spy(email, now):  # runs inside the sync transaction
        con = sqlite3.connect(db_file, timeout=0)
        try:
            con.execute("UPDATE emails SET category='other', classifier='manual' WHERE gmail_message_id='m1'")
            outcomes.append("written")
        except sqlite3.OperationalError:
            outcomes.append("locked")
        finally:
            con.close()
        return real(email, now)

    monkeypatch.setattr(gmail_sync_service, "classify_in_place", spy)
    run(api.sync("incremental"))
    assert outcomes == ["locked"]
    assert (row(api, "m1").category, row(api, "m1").classifier) == ("newsletter", "manual")


def test_a_manual_correction_made_during_a_batch_is_never_overwritten_by_it(api: World, monkeypatch):
    target = put(api, "a", minutes=2, category=None, sender="HR <hr@acme.com>",
                 subject="Interview invitation", body_preview="We would like to schedule an interview. Choose a time slot.")
    put(api, "b", minutes=1, category=None, sender="Weekly <newsletter@x.com>", subject="Digest",
        body_preview="View in browser. Unsubscribe.")
    real, done = classification.classify_email, []

    def meanwhile(email):
        if not done:
            done.append(1)  # the user corrects the first row after the batch selected it, before it writes
            with api.db() as db2:
                email_service.update_email(db2, target, category="rejection")
        return real(email)

    monkeypatch.setattr(classification, "classify_email", meanwhile)
    body = call(api, "POST", f"{URL}/classify", json={"limit": 10}).json()
    assert (body["processed"], body["skipped"], sum(body["classified"].values())) == (2, 1, 1)
    a, b = row(api, "a"), row(api, "b")
    assert (a.category, a.classifier, a.category_explanation) == ("rejection", "manual", "Category set manually by the user.")
    assert (b.category, b.classifier) == ("newsletter", "rules")


def test_the_classifier_never_touches_a_manual_row_even_in_memory(api: World):
    eid = put(api, "m1", category="other", classifier="manual", category_confidence=1.0, category_explanation="mine",
              subject="Interview invitation", body_preview="We would like to schedule an interview. Choose a time slot.")
    with api.db() as db:
        email = db.get(Email, eid)
        assert classify_in_place(email, NOW0) is False
        db.rollback()
    e = row(api, "m1")
    assert (e.category, e.classifier, e.category_explanation) == ("other", "manual", "mine")


# ------------------------------------------------------------------- privacy: logs, Google, Gmail writes, sources
def test_no_mail_content_reaches_any_log_and_nothing_is_sent_to_google_or_gmail(
    api: World, fake_gmail: FakeGmail, google: FakeGoogle, caplog
):
    caplog.set_level(logging.DEBUG)
    eid = put(api, "m1", sender=SECRET_SENDER, subject=SECRET_SUBJECT, body_preview=SECRET_BODY, thread_id="TS")
    tombstone_id = put(api, "dead", minutes=1)
    tombstone(api, "dead")
    calls = [("GET", URL, {}), ("GET", f"{URL}/{eid}", {}), ("GET", f"{URL}/thread/TS", {}),
             ("PATCH", f"{URL}/{eid}", {"json": {"category": "other", "status": "read"}}),
             ("PATCH", f"{URL}/{eid}", {"json": {"category": None}}), ("GET", f"{URL}/{tombstone_id}", {}),
             ("GET", URL, {"params": {"cursor": "garbage"}})]
    for method, url, kw in calls:
        call(api, method, url, **kw)
    for sentinel in (SECRET_SUBJECT, SECRET_BODY, SECRET_SENDER):
        assert sentinel not in caplog.text
    assert fake_gmail.requests == [] and google.requests == []


def test_the_new_code_has_no_way_to_reach_gmail_google_or_the_network():
    app_dir = Path(__file__).parent.parent / "app"
    for name in ("services/email_service.py", "api/routes/gmail_emails.py"):
        src = (app_dir / name).read_text()
        for banned in ("httpx", "requests", "aiohttp", "urllib", "googleapis", "GmailApiClient", "gmail.client",
                       "gmail.oauth", "get_gmail_sync_service", "get_gmail_service", "SCOPE", ".send(", "smtplib",
                       "logging", "logger"):
            assert banned not in src, f"{name}: {banned}"
    assert not re.search(r"@router\.(post|put|delete)", (app_dir / "api/routes/gmail_emails.py").read_text())
