import json
import re
from pathlib import Path
from typing import Any

CV = dict[str, Any]


def load_master_cv(path: Path) -> CV:
    data: CV = json.loads(path.read_text(encoding="utf-8"))
    return data


def _norm(values: list[str]) -> set[str]:
    return {v.lower() for v in values}


def extract_keywords(text: str, vocabulary: set[str]) -> set[str]:
    """Return the vocabulary terms (tags) that appear in the given text."""
    lowered = text.lower()
    return {t for t in vocabulary if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", lowered)}


def _vocabulary(cv: CV) -> set[str]:
    vocab: set[str] = set()
    for exp in cv["experiences"]:
        vocab |= _norm(exp["tags"])
        for ach in exp["achievements"]:
            vocab |= _norm(ach["tags"])
    for cat in cv["skills"]:
        for item in cat["items"]:
            vocab |= _norm(item["tags"])
    return vocab


def tailor_cv(cv: CV, keywords: list[str], job_text: str = "", variant: str = "default") -> CV:
    """Return a copy of the master CV ordered/filtered for the given keywords.

    Nothing is added or rewritten: only selection and ordering change.
    """
    wanted = _norm(keywords) | extract_keywords(job_text, _vocabulary(cv))

    def overlap(tags: list[str]) -> int:
        return len(_norm(tags) & wanted)

    out: CV = json.loads(json.dumps(cv))
    summaries: dict[str, str] = cv["profile"]["summary_variants"]
    out["profile"]["summary"] = summaries.get(variant, summaries["default"])

    experiences: list[CV] = out["experiences"]
    for exp in experiences:
        exp["achievements"].sort(key=lambda a: -overlap(a["tags"]))
        exp["_score"] = overlap(exp["tags"]) + sum(overlap(a["tags"]) for a in exp["achievements"])
    # Reverse-chronological order is kept (CV convention); scores only order achievements.
    experiences.sort(key=lambda e: e["start_date"], reverse=True)

    for cat in out["skills"]:
        cat["items"].sort(key=lambda i: -overlap(i["tags"]))
        cat["_score"] = sum(overlap(i["tags"]) for i in cat["items"])
    out["skills"].sort(key=lambda c: -c["_score"])
    out["_matched_keywords"] = sorted(wanted)
    return out
