"""Salary extraction for ATS payloads.

Split out of ats.py so the extraction rules are testable on their own and so a
new ATS only needs a small mapping added, never a rewrite.

Design rules, carried over from store.parse_salary:
  * A wrong number is worse than no number. Return None rather than guess.
  * Keep the verbatim text always; parse numbers only when confident.
  * Every ATS exposes pay differently, and most expose it not at all. Absence
    is the normal case, not a failure.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

# ---------------------------------------------------------------- text helpers

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _plain(value: object) -> str:
    """HTML or JSON blob -> readable text. Empty string if nothing usable."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    s = html.unescape(str(value))
    s = _TAG.sub(" ", s)
    return _WS.sub(" ", s).strip()


# ------------------------------------------------------- "is this a salary" test
# Used to decide whether a text block is worth showing to parse_salary at all.
# Deliberately narrow: a currency amount plus a period word, or a range keyword.
_LOOKS_LIKE_PAY = re.compile(
    r"(?:"
    r"(?:[$€£₹]|\brs\.?|\binr\b|\busd\b|\beur\b|\bgbp\b)\s*[\d]"
    r"|\b\d[\d,\.]*\s*(?:lpa|lakhs?|lacs?|per\s+annum|pa|p\.a\.|per\s+year)"
    r"|\bsalary\s+(?:range|band|is)\b"
    r"|\bcompensation\s+(?:range|band)\b"
    r"|\bpay\s+(?:range|band)\b"
    r")",
    re.IGNORECASE,
)


def looks_like_pay(text: str) -> bool:
    return bool(text) and bool(_LOOKS_LIKE_PAY.search(text))


# ------------------------------------------------------------- per-ATS mapping
# Each entry: ordered list of the payload fields that may carry a pay statement,
# then (optionally) fields to scan because they hold free text.
#
# Order matters: a structured range field outranks prose. If none of these
# yield anything, the caller falls back to scanning the description.

PAY_TLDS = (
    # generic keys seen across ATS providers
    "compensation", "compensationTierSummary", "compensationTierSummaryHtml",
    "salary", "salaryRange", "salary_range", "salaryText", "salary_text",
    "payRange", "pay_range", "pay", "remuneration", "wage",
    "additionalPlain", "additional", "additionalHtml",
)


def extract_from_ats(ats: str, job: dict) -> str | None:
    """Pull the verbatim pay text out of one ATS job record.

    Returns the first field that looks like a pay statement, else None.
    """
    if not isinstance(job, dict):
        return None

    for key in PAY_TLDS:
        if key not in job:
            continue
        raw = job.get(key)
        if raw in (None, "", [], {}):
            continue
        text = _plain(raw)
        if text and looks_like_pay(text):
            return text[:2000]

    return None


def extract_from_description(description: str | None) -> str | None:
    """Last resort: find a pay sentence inside the job description.

    Only returns a window around a match, never the whole description — the
    parser wants a salary phrase, not 4000 words of job advert.
    """
    text = _plain(description)
    if not text:
        return None
    for m in _LOOKS_LIKE_PAY.finditer(text):
        start = max(0, m.start() - 120)
        end = min(len(text), m.end() + 160)
        window = text[start:end].strip()
        if window:
            return window
    return None


def best_salary_text(ats: str, job: dict, description: str | None) -> str | None:
    """Structured field first, then description scan. None if neither has pay."""
    return extract_from_ats(ats, job) or extract_from_description(description)
