import json
from pathlib import Path

from app.cv.generator import render_pdf
from app.cv.selector import load_master_cv, tailor_cv
from app.gmail.reader import classify
from app.scrapers.remotive import parse_jobs

MASTER = Path(__file__).resolve().parent.parent / "data" / "master_cv.json"


def test_tailor_prioritises_matching_content() -> None:
    cv = tailor_cv(load_master_cv(MASTER), ["fastapi"], variant="ai")
    freelance = next(e for e in cv["experiences"] if e["id"] == "exp-freelance")
    assert "FastAPI" in freelance["achievements"][0]["text"]
    assert cv["profile"]["summary"].startswith("Ingénieur logiciel avec un Master")


def test_job_text_keywords_detected() -> None:
    cv = tailor_cv(load_master_cv(MASTER), [], job_text="Looking for Appian and SAP experts")
    assert {"appian", "sap"} <= set(cv["_matched_keywords"])


def test_pdf_generated(tmp_path: Path) -> None:
    cv = tailor_cv(load_master_cv(MASTER), ["java"])
    out = render_pdf(cv, tmp_path / "cv.pdf")
    assert out.read_bytes().startswith(b"%PDF")


def test_parse_remotive() -> None:
    payload = {"jobs": [{"id": 1, "title": "Dev", "company_name": "X", "url": "http://x",
                         "description": "<p>Hello <b>world</b></p>"}]}
    jobs = parse_jobs(payload)
    assert jobs[0].description == "Hello world"


def test_classify_email() -> None:
    assert classify("Invitation à un entretien", "") == "interview"
    assert classify("Update", "Unfortunately we ...") == "rejection"
    assert classify("Newsletter", "") == "other"


def test_master_cv_has_no_todo() -> None:
    assert "TODO" not in json.dumps(load_master_cv(MASTER))
