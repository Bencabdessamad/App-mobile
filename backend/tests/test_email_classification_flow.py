"""J4: classification inside the synchronisation, in batches over stored mail, and its protections."""
import asyncio
import re
from pathlib import Path

from sqlalchemy import text

from app.models import Email
from app.schemas.email import EmailRead
from app.services import email_classification_service as svc
from app.services.gmail_data_service import tombstone_email

from .fakes_gmail import BASE_MS, FakeGmail, make_message
from .fakes_google import FakeGoogle
from .sync_api_helpers import api_client
from .sync_helpers import World

APP = Path(__file__).parent.parent / "app"
CLASSIFY = "/api/v1/gmail/emails/classify"
SUBJECT_SECRET = "Subject-Sentinel-7731"

MAILS = {  # id -> (sender, subject, body, expected category)
    "offer": ("Rita Recruiter <rita@talentco.io>", "Opportunité Python chez Acme",
              "Bonjour, nous recrutons un développeur Python en CDI. Rejoignez notre équipe.", "job_offer"),
    "resp": ("Careers <careers@acme.com>", "Thank you for applying",
             "We have received your application and our team is reviewing it. We will get back to you.",
             "recruiter_response"),
    "interview": ("HR <hr@acme.com>", "Interview invitation",
                  "We would like to schedule an interview. Please choose a time slot.", "interview_invitation"),
    "reject": ("Jane HR <jane@corp.example>", "Suite de votre candidature",
               "Nous avons le regret de vous informer que votre candidature n'a pas été retenue.", "rejection"),
    "news": ("Weekly <newsletter@techweekly.com>", "This week in Python",
             "Top stories. View in browser. Unsubscribe at any time.", "newsletter"),
    "other": ("Pal <pal@gmail.com>", f"Dinner? {SUBJECT_SECRET}", "Are we still on for dinner on Friday?", "other"),
}


def run(coro):
    return asyncio.run(coro)


def add_mails(fake: FakeGmail, ids=tuple(MAILS)) -> None:
    for i, mid in enumerate(ids):
        sender, subject, body, _ = MAILS[mid]
        fake.add(make_message(mid, sender=sender, subject=subject, text=body, internal_ms=BASE_MS - 1000 * (i + 1)))


def declassify(world: World, where: str = "1=1") -> None:
    """Simulate mail synchronised before J4: stored, never classified."""
    with world.db() as db:
        db.execute(text("UPDATE emails SET category=NULL, category_confidence=NULL, classifier=NULL, "
                        "category_explanation=NULL, category_indicators=NULL, classified_at=NULL "
                        f"WHERE {where}"))
        db.commit()


def classify_call(world: World, body=None, *, auth: bool = True):
    async def scenario():
        async with api_client(world, auth=auth) as c:
            return await c.post(CLASSIFY, json=body) if body is not None else await c.post(CLASSIFY)

    return run(scenario())


# ------------------------------------------------------------------------------------- new mail, in the sync
def test_newly_synchronised_emails_are_classified_and_persisted(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_mails(fake_gmail)
    row = run(world.sync("full"))
    assert row.status == "completed" and row.messages_created == 6
    emails = world.emails()
    for mid, (_, _, _, expected) in MAILS.items():
        e = emails[mid]
        assert e.category == expected, (mid, e.category, e.category_indicators)
        assert e.classifier == "rules" and e.classified_at == world.service._clock()
        assert 0 <= e.category_confidence <= 1 and e.category_explanation.startswith(f"Classified as {expected}")
        assert isinstance(e.category_indicators, list)
        assert (e.category == "other") == (e.category_confidence in (0.5, 0.4))
    # the other stored fields are what they always were
    assert emails["reject"].sender == "jane@corp.example" and emails["reject"].status == "unread"
    assert emails["reject"].application_id is None and emails["reject"].match_status == "unmatched"


def test_a_duplicate_synchronisation_creates_nothing_and_keeps_every_classification(world: World,
                                                                                    fake_gmail: FakeGmail):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    before = {m: (e.id, e.category, e.category_confidence, e.category_explanation, e.category_indicators,
                  e.classified_at) for m, e in world.emails().items()}
    again = run(world.sync("full"))
    run(world.sync("full"))
    after = {m: (e.id, e.category, e.category_confidence, e.category_explanation, e.category_indicators,
                 e.classified_at) for m, e in world.emails().items()}
    assert again.messages_created == 0 and world.count("emails") == 6 and after == before


def test_an_unclassified_email_touched_by_a_sync_is_classified_but_a_reviewed_one_never(
    world: World, fake_gmail: FakeGmail
):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    fake_gmail.history_current = "5100"
    declassify(world)
    with world.db() as db:  # the user reviewed these two before: one with a category, one deliberately left blank
        db.execute(text("UPDATE emails SET category='other', classifier='manual', category_confidence=1.0 "
                        "WHERE gmail_message_id='reject'"))
        db.execute(text("UPDATE emails SET classifier='manual' WHERE gmail_message_id='offer'"))
        db.commit()
    run(world.sync("full"))  # known messages are not fetched again: nothing is touched, nothing is classified
    assert world.emails()["resp"].category is None
    fake_gmail.history_records = [{"id": "5001", "labelsAdded": [
        {"message": {"id": m, "threadId": f"t-{m}"}, "labelIds": ["STARRED"]} for m in ("resp", "reject", "offer")]}]
    run(world.sync("incremental"))
    e = world.emails()
    assert (e["reject"].category, e["reject"].classifier, e["reject"].category_confidence) == ("other", "manual", 1.0)
    assert e["reject"].category_explanation is None and e["reject"].classified_at is None
    assert (e["offer"].category, e["offer"].classifier) == (None, "manual")
    assert (e["resp"].category, e["resp"].classifier) == ("recruiter_response", "rules")  # touched, eligible
    assert e["news"].category is None  # not touched: the batch route handles it


def test_an_incremental_sync_keeps_classifications_and_classifies_new_mail(world: World, fake_gmail: FakeGmail):
    world.connect(history_id="100")
    add_mails(fake_gmail, ("reject",))
    run(world.sync("full"))
    first = world.emails()["reject"]
    fake_gmail.messages["reject"]["labelIds"] = ["INBOX"]  # a label change only
    fake_gmail.history_records = []
    run(world.sync("incremental"))
    e = world.emails()["reject"]
    assert (e.category, e.classified_at, e.category_explanation) == (
        first.category, first.classified_at, first.category_explanation)


def test_a_classification_failure_never_fails_the_synchronisation(world: World, fake_gmail: FakeGmail, monkeypatch):
    world.connect()
    add_mails(fake_gmail, ("reject", "news"))

    def boom(email):
        raise RuntimeError("ya29.NOT-A-REAL-TOKEN broken rule")

    monkeypatch.setattr(svc, "classify_email", boom)
    row = run(world.sync("full"))
    assert row.status == "completed" and row.error_code is None and world.count("emails") == 2
    assert all(e.category is None for e in world.emails().values())
    monkeypatch.undo()
    with world.db() as db:  # the batch picks them up afterwards
        assert svc.classify_pending(db, 10).remaining == 0
    assert {e.category for e in world.emails().values()} == {"rejection", "newsletter"}


# -------------------------------------------------------------------------------------------- the batch route
def test_the_batch_classifies_old_emails_in_bounded_steps_without_touching_google(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    declassify(world)
    calls_before = len(fake_gmail.requests)

    first = classify_call(world, {"limit": 4}).json()
    assert (first["processed"], first["skipped"], first["remaining"]) == (4, 0, 2)
    assert sum(first["classified"].values()) == 4 and set(first["classified"]) == {
        "job_offer", "recruiter_response", "interview_invitation", "rejection", "newsletter", "other"}
    assert sum(e.category is not None for e in world.emails().values()) == 4
    second = classify_call(world, {"limit": 4}).json()
    assert (second["processed"], second["remaining"]) == (2, 0)
    third = classify_call(world).json()  # default body, nothing left
    assert (third["processed"], third["remaining"], sum(third["classified"].values())) == (0, 0, 0)
    for mid, e in world.emails().items():
        assert e.category == MAILS[mid][3] and e.classifier == "rules" and e.classified_at is not None
    assert len(fake_gmail.requests) == calls_before and google.requests == []  # local only


def test_the_batch_is_newest_first_and_never_exceeds_the_limit(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                               real_disconnect):
    world.connect()
    add_mails(fake_gmail)  # received newest -> oldest in the dict order
    run(world.sync("full"))
    declassify(world)
    classify_call(world, {"limit": 2})
    done = [m for m, e in world.emails().items() if e.category is not None]
    assert sorted(done) == sorted(["offer", "resp"])  # the two most recent


def test_the_batch_skips_reviewed_deleted_and_already_classified_mail(world: World, fake_gmail: FakeGmail,
                                                                       google: FakeGoogle, real_disconnect):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    declassify(world)
    with world.db() as db:
        db.execute(text("UPDATE emails SET classifier='manual' WHERE gmail_message_id='news'"))
        db.execute(text("UPDATE emails SET category='job_offer', classifier='manual', category_confidence=1.0 "
                        "WHERE gmail_message_id='reject'"))
        tombstone_email(db, db.query(Email).filter_by(gmail_message_id="other").one())
        db.commit()
    body = classify_call(world, {"limit": 500}).json()
    assert (body["processed"], body["remaining"]) == (3, 0)  # offer, resp, interview
    e = world.emails()
    assert (e["news"].category, e["news"].classifier) == (None, "manual")
    assert (e["reject"].category, e["reject"].classifier, e["reject"].category_explanation) == ("job_offer", "manual", None)
    assert e["other"].gmail_deleted_at is not None and e["other"].category is None  # the tombstone stays wiped


def test_the_batch_response_holds_counts_only(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                              real_disconnect):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    declassify(world)
    r = classify_call(world)
    assert r.status_code == 200 and set(r.json()) == {"processed", "classified", "skipped", "remaining"}
    for needle in (SUBJECT_SECRET, "jane@corp.example", "talentco", "rejection wording", "Dinner", "Python"):
        assert needle not in r.text


def test_the_route_is_protected_validated_and_disabled_without_gmail(world: World, fake_gmail: FakeGmail,
                                                                     google: FakeGoogle, real_disconnect):
    world.connect()
    assert classify_call(world, auth=False).status_code == 401
    for bad in ({"limit": 0}, {"limit": 501}, {"limit": "x"}, {"limit": 5, "extra": 1}, {"force": True}):
        assert classify_call(world, bad).status_code == 422, bad
    assert classify_call(world, {"limit": 1}).status_code == 200


def test_the_route_answers_503_when_gmail_is_disabled(world: World):
    assert classify_call(world).status_code == 503  # no Gmail environment configured in this test


# ---------------------------------------------------------------------------------- persistence and schema
def test_classification_fields_are_exposed_by_the_email_schema_and_wiped_with_a_tombstone(
    world: World, fake_gmail: FakeGmail
):
    world.connect()
    add_mails(fake_gmail, ("reject",))
    run(world.sync("full"))
    with world.db() as db:
        e = db.query(Email).one()
        out = EmailRead.model_validate(e)
        assert (out.category, out.classifier) == ("rejection", "rules") and out.category_indicators
        assert out.category_explanation and out.classified_at is not None and out.category_confidence is not None
        tombstone_email(db, e)
        db.commit()
        assert (e.category, e.category_confidence, e.classifier, e.category_explanation, e.category_indicators,
                e.classified_at) == (None,) * 6


# ------------------------------------------------------------------------------------------- safety checks
def test_classification_never_writes_to_gmail_and_uses_no_external_service(world: World, fake_gmail: FakeGmail):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    declassify(world)
    with world.db() as db:
        svc.classify_pending(db, 100)
    methods = {(r.method, r.url.host) for r in fake_gmail.requests}
    assert {m for m, _ in methods} <= {"GET", "POST"} and fake_gmail.unexpected == []
    assert all(m == "GET" or h == "oauth2.googleapis.com" for m, h in methods)  # POST only for the token refresh
    for module in ("email_classifier.py", "email_classification_service.py"):
        src = (APP / "services" / module).read_text()
        assert not re.search(r"^\s*(import|from)\s+(httpx|requests|aiohttp|urllib|socket|openai|anthropic)\b", src, re.MULTILINE)


def test_a_reauthorisation_needed_account_keeps_its_classified_mail_and_the_batch_still_works(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))
    assert run(world.sync("full")).error_code == "invalid_grant"
    snapshot = {m: (e.category, e.category_explanation) for m, e in world.emails().items()}
    assert world.account().status == "needs_reauth" and all(c for c, _ in snapshot.values())
    requests = len(fake_gmail.requests)
    declassify(world, "gmail_message_id='news'")
    body = classify_call(world).json()
    assert (body["processed"], body["remaining"]) == (1, 0)
    assert world.emails()["news"].category == "newsletter"
    assert len(fake_gmail.requests) == requests and google.requests == []
    assert {m: v for m, v in {m: (e.category, e.category_explanation) for m, e in world.emails().items()}.items()
            if m != "news"} == {m: v for m, v in snapshot.items() if m != "news"}


def test_disconnecting_still_purges_classified_mail(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                    real_disconnect):
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    assert world.count("emails") == 6

    async def scenario():
        async with api_client(world) as c:
            return await c.post("/api/v1/gmail/disconnect")

    r = run(scenario())
    assert r.status_code == 200 and world.count("emails") == 0 and world.count("gmail_accounts") == 0


# ---------------------------------------------------------------------------- J4 corrective pass: races and limits
def _synced(world: World, fake_gmail: FakeGmail) -> None:
    world.connect()
    add_mails(fake_gmail)
    run(world.sync("full"))
    declassify(world)


def test_two_concurrent_batches_never_classify_the_same_row_twice(world: World, fake_gmail: FakeGmail,
                                                                  google: FakeGoogle, real_disconnect, monkeypatch):
    _synced(world, fake_gmail)
    real = svc.classify_email
    inner: list[svc.BatchResult] = []

    def nested(email):  # the second batch runs completely while the first one is between selection and writing
        if not inner:
            inner.append(svc.BatchResult(0, {}, 0, 0))
            with world.db() as db2:
                inner[0] = svc.classify_pending(db2, 500)
        return real(email)

    monkeypatch.setattr(svc, "classify_email", nested)
    with world.db() as db:
        outer = svc.classify_pending(db, 500)
    assert inner[0].processed == len(MAILS) and sum(inner[0].classified.values()) == len(MAILS)
    assert (outer.processed, outer.skipped, sum(outer.classified.values()), outer.remaining) == (len(MAILS), len(MAILS), 0, 0)
    assert sum(inner[0].classified.values()) + sum(outer.classified.values()) == len(MAILS)  # each row counted once
    assert all(e.category == MAILS[m][3] and e.classifier == "rules" for m, e in world.emails().items())


def test_a_row_reviewed_classified_or_deleted_while_a_batch_runs_is_never_overwritten(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect, monkeypatch
):
    _synced(world, fake_gmail)
    real = svc.classify_email
    done = []

    def meanwhile(email):
        if not done:
            done.append(1)
            with world.db() as db2:  # the user / a sync / a Gmail deletion win the race on three other rows
                db2.execute(text("UPDATE emails SET category='rejection', classifier='manual', category_confidence=1.0 "
                                 "WHERE gmail_message_id='news'"))
                db2.execute(text("UPDATE emails SET category='other', classifier='rules', category_confidence=0.5 "
                                 "WHERE gmail_message_id='resp'"))
                tombstone_email(db2, db2.query(Email).filter_by(gmail_message_id="interview").one())
                db2.commit()
        return real(email)

    monkeypatch.setattr(svc, "classify_email", meanwhile)
    with world.db() as db:
        r = svc.classify_pending(db, 500)
    e = world.emails()
    assert (e["news"].category, e["news"].classifier, e["news"].category_explanation) == ("rejection", "manual", None)
    assert (e["resp"].category, e["resp"].category_confidence) == ("other", 0.5)  # not replaced by the batch
    assert e["interview"].gmail_deleted_at is not None and e["interview"].category is None
    assert e["interview"].category_explanation is None and e["interview"].category_indicators is None  # stays wiped
    assert r.skipped == 3 and sum(r.classified.values()) == len(MAILS) - 3
    assert e["offer"].category == "job_offer" and e["reject"].category == "rejection" and e["other"].category == "other"


def test_a_batch_running_during_a_synchronisation_keeps_one_classification_per_row(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    _synced(world, fake_gmail)
    fake_gmail.add(make_message("late", sender="HR <hr@acme.com>", subject="Interview invitation",
                                text="We would like to schedule an interview. Please choose a time slot.",
                                internal_ms=BASE_MS + 1000))
    seen: list[svc.BatchResult] = []

    def hook(request, key):
        if key == "get:late" and not seen:
            with world.db() as db2:
                seen.append(svc.classify_pending(db2, 500))

    fake_gmail.on_request = hook
    row = run(world.sync("full"))
    assert row.status == "completed" and seen and seen[0].processed == len(MAILS)
    e = world.emails()
    assert len(e) == len(MAILS) + 1 and world.count("emails") == len(MAILS) + 1
    assert e["late"].category == "interview_invitation" and e["late"].classifier == "rules"
    assert all(x.category == MAILS[m][3] for m, x in e.items() if m != "late")


def test_an_exception_inside_a_batch_skips_only_that_row(world: World, fake_gmail: FakeGmail, google: FakeGoogle,
                                                        real_disconnect, monkeypatch, caplog):
    _synced(world, fake_gmail)
    real = svc.classify_email

    def flaky(email):
        if email.gmail_message_id == "reject":
            raise RuntimeError("boom with jane@corp.example")
        return real(email)

    monkeypatch.setattr(svc, "classify_email", flaky)
    r = classify_call(world, {"limit": 500})
    assert r.status_code == 200
    body = r.json()
    assert (body["processed"], body["skipped"], body["remaining"]) == (len(MAILS), 1, 1)  # the failing row stays pending
    assert sum(body["classified"].values()) == len(MAILS) - 1
    e = world.emails()
    assert e["reject"].category is None and e["reject"].classifier is None and e["reject"].classified_at is None
    assert e["offer"].category == "job_offer"
    assert "jane@corp.example" not in caplog.text and "boom" not in caplog.text  # only the exception type is logged
    monkeypatch.setattr(svc, "classify_email", real)
    assert classify_call(world).json()["remaining"] == 0  # a later batch picks it up
    assert world.emails()["reject"].category == "rejection"


def test_a_sent_message_found_in_the_inbox_is_outbound_and_never_classified_as_recruitment(
    world: World, fake_gmail: FakeGmail
):
    world.connect()
    fake_gmail.add(make_message("mine", sender="Me <me@example.org>", subject="Candidature spontanée",
                                text="Nous avons le regret de vous informer que votre candidature n'a pas été retenue.",
                                labels=["INBOX", "SENT"], internal_ms=BASE_MS - 1000))
    run(world.sync("full"))
    e = world.emails()["mine"]
    assert e.direction == "outbound"
    assert (e.category, e.category_confidence, e.classifier) == ("other", 0.5, "rules")


def test_the_api_accepts_the_limits_1_and_500_and_leaks_no_personal_data(world: World, fake_gmail: FakeGmail,
                                                                          google: FakeGoogle, real_disconnect):
    _synced(world, fake_gmail)
    one = classify_call(world, {"limit": 1})
    assert one.status_code == 200 and one.json()["processed"] == 1 and one.json()["remaining"] == len(MAILS) - 1
    big = classify_call(world, {"limit": 500})
    assert big.status_code == 200 and big.json()["processed"] == len(MAILS) - 1 and big.json()["remaining"] == 0
    for r in (one, big):
        assert set(r.json()) == {"processed", "classified", "skipped", "remaining"}
        for needle in (SUBJECT_SECRET, "jane@corp.example", "rita@talentco.io", "Dinner", "Python", "regret"):
            assert needle not in r.text
    assert classify_call(world, {"limit": 501}).status_code == 422


def test_a_row_with_a_reserved_ai_classifier_and_no_category_is_still_eligible(world: World, fake_gmail: FakeGmail,
                                                                               google: FakeGoogle, real_disconnect):
    _synced(world, fake_gmail)
    with world.db() as db:
        db.execute(text("UPDATE emails SET classifier='ai' WHERE gmail_message_id='offer'"))
        db.commit()
    body = classify_call(world).json()
    assert body["processed"] == len(MAILS)
    e = world.emails()["offer"]
    assert (e.category, e.classifier) == ("job_offer", "rules")
