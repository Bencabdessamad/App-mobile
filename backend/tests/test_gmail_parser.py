"""Gmail message parser (J3a): pure functions, defensive on malformed input."""
import time

import pytest

from app.gmail.parser import MessageSkip, ParsedMessage, html_to_text, parse_message

from .fakes_gmail import BASE_MS, attachment, b64, make_message, part


def parse(raw, **kw):
    return parse_message(raw, preview_chars=kw.pop("preview_chars", 4000), max_bytes=kw.pop("max_bytes", 2_000_000))


def ok(raw, **kw) -> ParsedMessage:
    out = parse(raw, **kw)
    assert isinstance(out, ParsedMessage), out
    return out


def test_plain_message_fields():
    m = ok(make_message("abc", labels=["INBOX", "UNREAD"], cc="Bob <bob@x.example>, jane@corp.example"))
    assert m.gmail_message_id == "abc" and m.thread_id == "t-abc" and m.history_id == "1000"
    assert m.sender == "jane@corp.example" and m.sender_name == "Jane Recruiter"
    assert m.subject == "Interview invitation" and m.status == "unread" and m.direction == "inbound"
    assert m.recipients == ["me@example.com", "bob@x.example", "jane@corp.example"]
    assert m.received_at.isoformat() == "2025-10-09T08:53:20+00:00"  # internalDate (ms) in UTC
    assert m.body_preview == "Hello,\nWe would like to meet you."
    assert m.rfc_message_id == "<abc@mail.example>"


def test_read_and_sent_labels():
    assert ok(make_message(labels=["INBOX"])).status == "read"
    m = ok(make_message(labels=["SENT"]))
    assert m.direction == "outbound"


def test_date_header_is_ignored_internal_date_wins():
    m = ok(make_message(extra_headers=[("Date", "Mon, 01 Jan 1990 00:00:00 +0000")]))
    assert m.received_at.year == 2025


def test_html_only_is_converted_to_text():
    html = "<html><head><title>x</title><style>p{}</style></head><body><p>Hi <b>there</b></p><script>evil()</script><p>Bye</p></body></html>"
    m = ok(make_message(text=None, html=html))
    assert m.body_preview == "Hi there\n\nBye"
    assert "evil" not in (m.body_preview or "") and "<" not in (m.body_preview or "")


def test_plain_is_preferred_over_html():
    m = ok(make_message(text="plain wins", html="<p>html loses</p>"))
    assert m.body_preview == "plain wins"


def test_html_is_never_stored_and_no_link_followed():
    m = ok(make_message(text=None, html='<a href="http://evil.example/x">click</a><img src="http://t.example/p.gif">'))
    assert m.body_preview == "click"
    assert not hasattr(m, "html")


def test_attachments_described_never_decoded():
    big = part("application/pdf", b"%PDF" + b"0" * 100, filename="cv.pdf", size=104)  # inline data present
    m = ok(make_message(attachments=[attachment("cv.pdf"), big]))
    assert m.has_attachments is True
    assert m.attachments[0] == {"filename": "cv.pdf", "mime_type": "application/pdf", "size": 5000}
    assert all(set(a) == {"filename", "mime_type", "size"} for a in m.attachments)
    assert "PDF" not in (m.body_preview or "")


def test_attachment_disposition_without_filename_is_an_attachment():
    p = part("text/plain", "secret attachment text", headers=[("Content-Disposition", "attachment")])
    m = ok(make_message(text=None, payload=part("multipart/mixed", parts=[p])), )
    assert m.has_attachments and m.body_preview is None


def test_preview_is_capped():
    m = ok(make_message(text="x" * 10_000), preview_chars=4000)
    assert m.body_preview is not None and len(m.body_preview) == 4000


def test_huge_html_is_bounded_in_time_and_size():
    html = "<div>" + ("<p>lorem ipsum dolor sit amet</p>" * 200_000) + "</div>"  # ~6.8 MB of markup
    start = time.monotonic()
    m = ok(make_message(text=None, html=html), max_bytes=10_000_000)
    assert time.monotonic() - start < 5
    assert m.body_preview is not None and len(m.body_preview) <= 4000


def test_html_to_text_is_bounded_and_never_raises():
    assert len(html_to_text("<p>" + "a" * 2_000_000, 100)) <= 600_000
    assert html_to_text("<<<>>> <p unclosed", 100) is not None


def test_oversized_message_estimate_is_skipped():
    assert parse(make_message(size_estimate=3_000_000)) == MessageSkip("too_large")


def test_oversized_part_is_ignored_even_if_size_lies():
    p = part("text/plain", "y" * 5000, size=10)  # claims 10 bytes, carries 5000
    m = ok(make_message(text=None, payload=part("multipart/alternative", parts=[p, part("text/html", "<p>ok</p>")]), size_estimate=10),
           max_bytes=1000)
    assert m.body_preview == "ok"


@pytest.mark.parametrize("raw", [
    None, [], "x", 42, {}, {"id": "m1"},
    {"id": "bad id!", "internalDate": "1", "payload": {}},
    {"id": "m1", "internalDate": "abc", "payload": {"headers": []}},
    {"id": "m1", "internalDate": "-5", "payload": {"headers": []}},
    {"id": "m1", "internalDate": "9" * 40, "payload": {"headers": []}},
    {"id": "m1", "internalDate": "1", "payload": "nope"},
    {"id": "m1", "internalDate": "1", "payload": {"headers": "nope"}},
    {"id": "m1", "internalDate": "1", "payload": {"headers": [{"name": "From", "value": "not an address"}]}},
    {"id": "m1", "internalDate": "1", "payload": {"headers": [{"name": "To", "value": "a@b.example"}]}},
])
def test_malformed_messages_are_skipped_not_raised(raw):
    assert parse(raw) == MessageSkip("malformed")


def test_invalid_base64_part_is_ignored():
    p = part("text/plain")
    p["body"] = {"size": 5, "data": "!!!not-base64!!!"}
    m = ok(make_message(text=None, payload=part("multipart/alternative", parts=[p, part("text/html", "<p>fallback</p>")])))
    assert m.body_preview == "fallback"


def test_non_dict_children_and_garbage_parts_do_not_crash():
    m = ok(make_message(text=None, payload=part("multipart/mixed", parts=[None, 3, "x", {"mimeType": 5}, part("text/plain", "fine")])))
    assert m.body_preview == "fine"


def test_deep_nesting_is_bounded():
    node = part("text/plain", "deep secret")
    for _ in range(50):
        node = part("multipart/mixed", parts=[node])
    m = ok(make_message(text=None, payload=node))
    assert m.body_preview is None  # deeper than MAX_DEPTH: ignored, no recursion error


def test_too_many_parts_are_bounded():
    parts = [part("text/plain", "") for _ in range(1000)] + [part("text/plain", "late")]
    m = ok(make_message(text=None, payload=part("multipart/mixed", parts=parts)))
    assert m.body_preview is None


def test_unknown_charset_falls_back_and_latin1_decodes():
    m = ok(make_message(text=None, payload=part("text/plain", "café", charset="iso-8859-1")))
    assert m.body_preview == "café"
    p = part("text/plain", b"caf\xc3\xa9", headers=[("Content-Type", "text/plain; charset=nonexistent-xyz")])
    assert ok(make_message(text=None, payload=p)).body_preview == "café"


def test_rfc2047_subject_and_control_characters():
    m = ok(make_message(subject="=?utf-8?q?Entretien_=C3=A0_Paris?=\r\nInjected: x"))
    assert m.subject.startswith("Entretien à Paris") and "\n" not in m.subject and "\r" not in m.subject
    assert ok(make_message(subject="bad =?utf-8?b?@@@?= encoded")).subject


def test_nul_and_control_characters_removed_from_body():
    m = ok(make_message(text="a\x00b\x07c\u200bd\r\ne"))
    assert m.body_preview == "abcd\ne"


def test_recipients_capped_and_bcc_never_read():
    many = ", ".join(f"u{i}@x.example" for i in range(60))
    m = ok(make_message(to=many, extra_headers=[("Bcc", "hidden@x.example")]))
    assert len(m.recipients) == 20 and "hidden@x.example" not in m.recipients


def test_labels_are_validated_and_capped():
    m = ok(make_message(labels=["INBOX", "Label_12", "bad label!", 5, "x" * 100] + [f"L{i}" for i in range(300)]))
    assert "bad label!" not in m.label_ids and len(m.label_ids) == 100


def test_reply_to_and_threading_headers():
    m = ok(make_message(reply_to="Noreply <hr@corp.example>", extra_headers=[("In-Reply-To", "<p@x>"), ("References", "<a@x> <b@x>")]))
    assert m.reply_to == "hr@corp.example" and m.in_reply_to == "<p@x>" and m.references_header == "<a@x> <b@x>"


def test_message_without_body_has_no_preview():
    assert ok(make_message(text=None, html=None)).body_preview is None


def test_internal_date_zero_and_far_future_are_handled():
    assert isinstance(parse(make_message(internal_ms=0)), ParsedMessage)
    assert isinstance(parse(make_message(internal_ms=BASE_MS)), ParsedMessage)


def test_b64_helper_roundtrip():
    assert b64("é") == "w6k"
