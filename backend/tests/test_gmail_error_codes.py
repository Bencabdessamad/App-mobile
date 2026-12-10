"""The allowlist of exposable error codes: exact, reviewed, checked against the real producers.

The API may only expose a code that appears in ``app.gmail.error_codes``; any other value (unknown but well formed,
malformed, an exception message, something that looks like a token...) is served as ``null``. The stored values are
never rewritten: only what is exposed is filtered.
"""
import ast
import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from app.gmail import client as gmail_client
from app.gmail import oauth as gmail_oauth
from app.gmail.error_codes import (
    CLIENT_ERROR_CODES,
    ENGINE_ERROR_CODES,
    EXPOSABLE_ERROR_CODES,
    NEVER_STORED_CLIENT_CODES,
)
from app.models import GmailSyncRun
from app.schemas.common import safe_code
from app.schemas.gmail import GmailStatus, SyncRunBrief

from .fakes_gmail import FakeGmail
from .fakes_google import FakeGoogle
from .sync_api_helpers import BASE, api_client, poll_until_done, post, spin
from .sync_helpers import World, add_inbox

APP = Path(__file__).parent.parent / "app"
STATUS = "/api/v1/gmail/status"

# An independent copy of the expected list: changing the allowlist must be a visible, deliberate edit of this test too.
KNOWN = sorted([
    "invalid_grant", "client_misconfigured", "rate_limited", "google_unavailable", "network_error", "timeout",
    "api_forbidden", "not_found", "too_large", "invalid_response", "google_error", "scope_mismatch",
    "interrupted", "partial", "cancelled", "account_changed", "token_undecryptable", "database_error",
    "internal_error",
])
# well formed (lowercase words) but NOT in the list
UNKNOWN_BUT_VALID = ["secret_value", "private_data", "unknown_code", "history_expired", "access_denied",
                     "redirect_uri_mismatch", "storage_error", "connected", "ok", "error"]
MALFORMED = [
    "", " ", "Bad Code!", "<script>alert(1)</script>", "INVALID_GRANT", "Invalid_Grant", "invalid-grant",
    "invalid_grant ", " invalid_grant", "invalid_grant\n", "invalid_grant\x00", "invalid grant", "1invalid_grant",
    "ya29.a0AfH6SMBx-FAKE-ACCESS-TOKEN", "1//0gFAKE-refresh-token-value", "GOCSPX-fake-secret-value",
    "eyJhbGciOiJIUzI1NiJ9.e30.signature", "x" * 51, "x" * 5000, "invalid_grantinvalid_grant",
    "OperationalError('no such table: gmail_accounts')", "Traceback (most recent call last):",
    "Token has been expired or revoked.", "KeyError: 'secret'", "sqlite3.OperationalError: database is locked",
    "me@example.com", "https://evil.example/?token=1", "null", "None", "0",
]


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------------------------- the function itself
@pytest.mark.parametrize("code", KNOWN)
def test_every_known_code_is_kept(code: str):
    assert safe_code(code) == code
    assert SyncRunBrief(id="00000000-0000-0000-0000-000000000001", status="failed", error_code=code).error_code == code


def test_the_allowlist_is_exactly_the_expected_one():
    assert sorted(EXPOSABLE_ERROR_CODES) == KNOWN and len(KNOWN) == len(set(KNOWN)) == 19


@pytest.mark.parametrize("code", UNKNOWN_BUT_VALID)
def test_an_unknown_but_well_formed_code_becomes_none(code: str):
    assert safe_code(code) is None
    assert SyncRunBrief(id="00000000-0000-0000-0000-000000000001", status="failed", error_code=code).error_code is None


@pytest.mark.parametrize("value", MALFORMED)
def test_malformed_strings_messages_and_token_lookalikes_become_none(value: str):
    assert safe_code(value) is None


@pytest.mark.parametrize("value", [None, 0, 1, 1.5, True, b"invalid_grant", ["invalid_grant"], {"invalid_grant"},
                                   ("invalid_grant",), object()])
def test_non_strings_become_none_without_raising(value: object):
    assert safe_code(value) is None


def test_the_status_schema_applies_the_same_rule_to_the_account_code():
    base = {"enabled": True, "configured": True, "state": "needs_reauth", "pending_flow": {"active": False},
            "redirect_uri": "http://localhost:8000/x"}
    assert GmailStatus.model_validate({**base, "last_error_code": "invalid_grant"}).last_error_code == "invalid_grant"
    for bad in ("private_data", "Bad Code!", "ya29.TOKEN", ""):
        assert GmailStatus.model_validate({**base, "last_error_code": bad}).last_error_code is None
    assert GmailStatus.model_validate({**base, "last_error_code": None}).last_error_code is None


# -------------------------------------------------------------- the list matches the real producers (no drift)
def test_the_client_codes_are_covered_and_only_history_expired_is_left_out():
    assert CLIENT_ERROR_CODES | NEVER_STORED_CLIENT_CODES == gmail_client.ERROR_CODES
    assert NEVER_STORED_CLIENT_CODES == {"history_expired"} and not CLIENT_ERROR_CODES & NEVER_STORED_CLIENT_CODES


def _engine_literals() -> set[str]:
    """Every string literal the sync engine assigns to a run/account error code, found in its source."""
    tree = ast.parse((APP / "services" / "gmail_sync_service.py").read_text())
    found: set[str] = set()

    def strings(node: ast.AST) -> set[str]:
        return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value}

    def targets_code(target: ast.AST) -> bool:
        return any((isinstance(n, ast.Name) and n.id == "code")
                   or (isinstance(n, ast.Attribute) and n.attr in {"error_code", "last_error_code"})
                   for n in ast.walk(target))

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(targets_code(t) for t in node.targets):
            found |= strings(node.value)
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg in {"error_code", "last_error_code"}:
                    found |= strings(kw.value)
    return found


def test_every_code_the_engine_can_store_is_on_the_list_and_nothing_else_is():
    found = _engine_literals()
    assert {"interrupted", "internal_error", "partial", "timeout", "cancelled", "account_changed", "invalid_grant",
            "token_undecryptable", "database_error"} <= found  # the scan itself is not vacuous
    assert found <= EXPOSABLE_ERROR_CODES, found - EXPOSABLE_ERROR_CODES
    assert ENGINE_ERROR_CODES == found - CLIENT_ERROR_CODES  # no unused engine entry, no unlisted engine code


def test_the_oauth_result_codes_are_a_closed_set_enforced_at_the_source():
    """``last_oauth_result.code`` is not an error_code column: it is produced only from these literals."""
    tree = ast.parse((APP / "services" / "gmail_connection_service.py").read_text())
    literals: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in {
                "record_result", "CallbackOutcome"}:
            literals |= {a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
    assert literals <= gmail_oauth.ERROR_CODES | {"connected"} and {"connected", "internal_error"} <= literals


# ---------------------------------------------------------------------------------------- through the routes
def seed(world: World, codes: list[str | None]) -> dict[str | None, str]:
    ids: dict[str | None, str] = {}
    with world.db() as db:
        for i, code in enumerate(codes):
            row = GmailSyncRun(mode="full", trigger="manual", status="failed", error_code=code,
                               error_detail="raw detail that must not matter",
                               created_at=datetime(2026, 5, 1, 9, 0, tzinfo=UTC).replace(second=i % 60, minute=i // 60))
            db.add(row)
            db.flush()
            ids[code] = str(row.id)
        db.commit()
    return ids


def test_the_routes_expose_known_codes_and_never_the_others(world: World, google: FakeGoogle, real_disconnect, caplog):
    world.connect()
    stored = [*KNOWN, *UNKNOWN_BUT_VALID, "Bad Code!", "ya29.SECRET-TOKEN-VALUE", "KeyError: 'secret'"]
    ids = seed(world, stored)
    caplog.set_level(logging.DEBUG)

    async def scenario():
        async with api_client(world) as c:
            raw = await c.get(f"{BASE}/runs?limit=100")
            responses = {code: await c.get(f"{BASE}/runs/{rid}") for code, rid in ids.items()}
            bodies = raw.text + "".join(r.text for r in responses.values())
            return raw.json()["items"], {code: r.json() for code, r in responses.items()}, bodies

    listing, details, bodies = run(scenario())
    by_id = {i["id"]: i["error_code"] for i in listing}
    assert len(listing) == len(stored)
    for code, rid in ids.items():
        expected = code if code in KNOWN else None
        assert by_id[rid] == expected and details[code]["error_code"] == expected, code
    exposed = {i["error_code"] for i in listing} - {None}
    assert exposed == set(KNOWN) and exposed <= EXPOSABLE_ERROR_CODES
    assert "secret_value" not in bodies and "SECRET-TOKEN" not in bodies and "raw detail" not in bodies
    assert "SECRET-TOKEN" not in caplog.text


@pytest.mark.parametrize(("stored", "exposed"), [(c, c) for c in KNOWN] + [
    ("secret_value", None), ("private_data", None), ("internal_error ", None), ("Bad Code!", None),
    ("ya29.TOKEN-LOOKALIKE", None), ("KeyError: 'x'", None), (None, None)])
def test_gmail_status_exposes_no_unauthorised_code(world: World, google: FakeGoogle, real_disconnect,
                                                   stored: str | None, exposed: str | None):
    world.connect()
    with world.db() as db:
        db.execute(text("UPDATE gmail_accounts SET last_error_code=:c"), {"c": stored})
        db.add(GmailSyncRun(mode="full", trigger="manual", status="failed", error_code=stored))
        db.commit()

    async def scenario():
        async with api_client(world) as c:
            r = await c.get(STATUS)
            return r.json(), r.text

    s, body = run(scenario())
    assert s["last_error_code"] == exposed and s["sync"]["last_run"]["error_code"] == exposed
    if stored is not None and exposed is None:
        assert stored not in body


def test_the_filter_never_rewrites_what_is_stored(world: World, google: FakeGoogle, real_disconnect):
    world.connect()
    with world.db() as db:
        db.execute(text("UPDATE gmail_accounts SET last_error_code='private_data'"))
        db.add(GmailSyncRun(mode="full", trigger="manual", status="failed", error_code="secret_value"))
        db.commit()

    async def scenario():
        async with api_client(world) as c:
            for _ in range(2):
                await c.get(STATUS)
                await c.get(f"{BASE}/runs")

    run(scenario())
    with world.db() as db:
        assert db.execute(text("SELECT error_code FROM gmail_sync_runs")).scalar_one() == "secret_value"
        assert db.execute(text("SELECT last_error_code FROM gmail_accounts")).scalar_one() == "private_data"


# --------------------------------------------- synchronisations are unchanged: what they store is what is shown
def test_codes_really_stored_by_the_engine_are_all_exposed_unchanged(world: World, fake_gmail: FakeGmail,
                                                                     google: FakeGoogle, real_disconnect):
    world.connect(history_id="100")
    add_inbox(fake_gmail, 1)

    async def scenario():
        out = {}
        async with api_client(world) as c:
            # partial (a transient Gmail error)
            fake_gmail.queue("get:m0", *[(503, {"error": {"message": "x"}})] * 10)
            out["partial"] = await poll_until_done(c, (await post(c, {"mode": "full"})).json()["id"])
            # cancelled (shutdown while a run is parked on the network)
            fake_gmail.gates["list"] = asyncio.Event()
            rid = (await post(c, {"mode": "full"})).json()["id"]
            await spin()
            assert await world.service.shutdown(5) is True
            out["cancelled"] = (await c.get(f"{BASE}/runs/{rid}")).json()
        return out

    out = run(scenario())
    assert (out["partial"]["status"], out["partial"]["error_code"]) == ("partial", "google_unavailable")
    assert (out["cancelled"]["status"], out["cancelled"]["error_code"]) == ("failed", "cancelled")
    with world.db() as db:
        stored = set(db.execute(text("SELECT error_code FROM gmail_sync_runs")).scalars())
    assert stored == {"google_unavailable", "cancelled"} and stored <= EXPOSABLE_ERROR_CODES


def test_an_invalid_grant_run_keeps_its_code_in_the_run_the_account_and_the_status(
    world: World, fake_gmail: FakeGmail, google: FakeGoogle, real_disconnect
):
    world.connect()
    fake_gmail.queue("token", (400, {"error": "invalid_grant"}))

    async def scenario():
        async with api_client(world) as c:
            done = await poll_until_done(c, (await post(c)).json()["id"])
            return done, (await c.get(STATUS)).json()

    done, status = run(scenario())
    assert done["error_code"] == "invalid_grant" and status["last_error_code"] == "invalid_grant"
    assert status["sync"]["last_run"]["error_code"] == "invalid_grant"
    assert world.account().last_error_code == "invalid_grant" and world.run_row(__import__("uuid").UUID(done["id"])).error_code == "invalid_grant"
