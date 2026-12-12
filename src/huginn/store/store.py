"""Phase 1 — the store and the normalised listing shape.

No network, no Gmail, no scoring. Pure data engineering, stdlib + sqlite only.

Design commitments being honoured (see docs/DECISIONS.md):
  * `salary_text` is kept verbatim alongside any parsed numbers. A wrong number is
    worse than no number, so `parse_salary` returns None rather than guessing.
  * An unseen listing is never a duplicate; a seen one is never inserted twice.
    `first_seen` is preserved across re-inserts, `last_seen` advances.
  * `seen.times_surfaced` exists from day one -- it is the signal that the rubric
    is wrong when a listing keeps ranking and you keep ignoring it.
  * Rejections are permanent and resurfaced listings are a bug, not a feature.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

__all__ = [
    "Listing",
    "Store",
    "make_id",
    "normalise_title",
    "parse_experience",
    "parse_salary",
]

SCHEMA_VERSION = 2   # 2 adds ats_cache (Phase 4). Additive; v1 files upgrade in place.

# ---------------------------------------------------------------- schema

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- every listing ever seen, normalised
CREATE TABLE IF NOT EXISTS listings (
    id                     TEXT PRIMARY KEY,
    title                  TEXT NOT NULL,
    title_norm             TEXT NOT NULL,
    company                TEXT,
    company_norm           TEXT,
    location               TEXT NOT NULL DEFAULT '[]',   -- JSON array
    salary_text            TEXT,                          -- verbatim, never parsed away
    salary_min             INTEGER,                       -- monthly INR, only if confident
    salary_max             INTEGER,
    salary_basis           TEXT NOT NULL DEFAULT 'unknown',
    experience_text        TEXT,
    experience_min         INTEGER,                       -- years, only if confident
    experience_max         INTEGER,
    description            TEXT NOT NULL DEFAULT '',
    description_incomplete INTEGER NOT NULL DEFAULT 0,
    url                    TEXT NOT NULL,
    source                 TEXT NOT NULL,
    company_ats            TEXT,
    track                  TEXT,                          -- 'T' | 'M' | NULL, filled by Phase 6
    score                  REAL,
    verdict                TEXT,                          -- pursue | review | flagged | NULL
    reasons                TEXT NOT NULL DEFAULT '[]',    -- JSON array, why it ranked
    first_seen             TEXT NOT NULL,
    last_seen              TEXT NOT NULL,
    raw                    TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_listings_company   ON listings(company_norm);
CREATE INDEX IF NOT EXISTS idx_listings_title     ON listings(title_norm);
CREATE INDEX IF NOT EXISTS idx_listings_first     ON listings(first_seen);
CREATE INDEX IF NOT EXISTS idx_listings_verdict   ON listings(verdict);
CREATE INDEX IF NOT EXISTS idx_listings_source    ON listings(source);

-- every place a listing was seen. a role posted to LinkedIn and to the
-- company's own ATS is one listing with two urls, not two listings.
CREATE TABLE IF NOT EXISTS listing_urls (
    listing_id  TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    url         TEXT NOT NULL,
    source      TEXT NOT NULL,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    PRIMARY KEY (listing_id, url)
);

-- how many times a listing was shown. drives rubric tuning, not filtering.
CREATE TABLE IF NOT EXISTS seen (
    listing_id      TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    times_surfaced  INTEGER NOT NULL DEFAULT 0,
    last_surfaced   TEXT
);

-- permanent. a resurfaced rejection is a bug, so this is never cleared by hand.
CREATE TABLE IF NOT EXISTS rejected (
    listing_id  TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    reason      TEXT NOT NULL,
    at          TEXT NOT NULL
);

-- Listings rejected by an off-career FAMILY rule (R13) rather than by a hard
-- constraint. -- a soft exclusion rather than a hard one. Same row as `rejected`,
-- pointed at a different shelf, and never surfaced in the daily digest.
CREATE TABLE IF NOT EXISTS idea (
    listing_id  TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    reason      TEXT NOT NULL,
    at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idea_at ON idea(at);

CREATE TABLE IF NOT EXISTS applied (
    listing_id   TEXT PRIMARY KEY REFERENCES listings(id) ON DELETE CASCADE,
    applied_at   TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'applied',
    notes        TEXT,
    updated_at   TEXT NOT NULL
);

-- Which ATS each company publishes its board on (Phase 4).
--
-- Derived, not authoritative: it can be rebuilt from scratch by re-probing.
-- It exists because resolving costs up to five requests (one per ATS until one
-- answers) and a company almost never changes systems.
--
--  * `last_verified` drives expiry -- a stale entry must not silently make a
--    company invisible, which is the worst failure this project can have.
--  * `miss_streak` counts consecutive polls that returned zero roles. Two in a
--    row triggers a re-resolve, because "moved to a different ATS" and "not
--    hiring right now" are indistinguishable from the outside.
CREATE TABLE IF NOT EXISTS ats_cache (
    slug           TEXT PRIMARY KEY,          -- what goes in the ATS url
    company        TEXT,                      -- display name
    ats            TEXT,                      -- greenhouse|lever|... NULL = unresolved
    other_ats      TEXT NOT NULL DEFAULT '[]',-- JSON array: ATSs that 404'd
    first_resolved TEXT NOT NULL,
    last_verified  TEXT NOT NULL,
    last_roles     INTEGER NOT NULL DEFAULT 0,
    miss_streak    INTEGER NOT NULL DEFAULT 0,
    note           TEXT
);
"""


# ---------------------------------------------------------------- helpers

def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _clean(s: str | None) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", s).strip()


_NOISE = (
    "urgent", "immediate joining", "immediate", "hiring", "opening", "vacancy",
    "job", "jobs", "apply now", "full time", "full-time", "part time",
    "(remote)", "(hybrid)", "(onsite)", "- remote", "- hybrid",
)

_PUNCT = re.compile(r"[^\w\s+#/&-]")   # keep c++, c#, r&d, front-end, a/b


def normalise_title(title: str) -> str:
    """Lowercase, strip punctuation and seniority noise. Used for dedupe only."""
    t = _clean(title).lower()
    t = _PUNCT.sub(" ", t)
    for n in _NOISE:
        t = t.replace(n, " ")
    # location qualifiers are not part of the role name; a LinkedIn copy often
    # carries "(Remote)" where the company's own board does not.
    t = re.sub(r"\((?:[^()]*)\)", " ", t)
    for loc in ("remote", "hybrid", "onsite", "on site", "work from home", "wfh"):
        t = t.replace(loc, " ")
    return re.sub(r"\s+", " ", t).strip()


def normalise_company(company: str | None) -> str:
    c = _clean(company).lower()
    for suffix in (" pvt ltd", " pvt. ltd.", " private limited", " ltd", " llp",
                   " inc", " inc.", " technologies", " technology", " solutions",
                   " services", " labs", " india"):
        c = c.removesuffix(suffix)
    return _PUNCT.sub("", c)


def make_id(url: str) -> str:
    """Stable id from the canonical url. Same url -> same id, across runs."""
    return hashlib.sha1(_clean(url).lower().encode("utf-8")).hexdigest()


def _norm_url(url: str) -> str:
    """Drop tracking params so the same posting collapses to one id."""
    u = _clean(url)
    u = re.sub(r"[?&](utm_[^&]*|src|refId|trackingId|trk|position|pageNum)=[^&]*", "", u)
    u = re.sub(r"\?$", "", u).rstrip("?&")
    return u


# ---------------------------------------------------------------- salary

_LPA = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|lacs?|l\b)", re.IGNORECASE)
_LPA1 = re.compile(r"(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|lacs?|l\b)", re.IGNORECASE)
_CTC = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-|to)?\s*(\d+(?:\.\d+)?)?\s*(?:lpa|lakhs?|lacs?)\s*ctc", re.IGNORECASE)
# "Rs 9,00,000 per annum" / "INR 900000 per year" / "6,00,000 pa"
_ANNUAL = re.compile(r"(?:₹|rs\.?|inr)\s*([\d][\d,]*)\s*(?:/-)?\s*(?:per\s+)?(?:annum|year|yearly|pa|p\.a\.)", re.IGNORECASE)
# "Rs 9,00,000 to 12,00,000 per annum"
_ANNUAL_RANGE = re.compile(r"(?:₹|rs\.?|inr)\s*([\d][\d,]*)\s*(?:-|to|–)\s*(?:₹|rs\.?|inr)?\s*([\d][\d,]*)\s*(?:per\s+)?(?:annum|year|yearly|pa|p\.a\.)", re.IGNORECASE)
# "Rs 1.2 lakh per month"
_LAKH_MONTH = re.compile(r"(?:₹|rs\.?|inr)\s*([\d.]+)\s*(?:lakh|lac)\s*(?:/|per\s*)?\s*(?:month|monthly|pm)", re.IGNORECASE)
# "Rs 50,000/month" | "INR 45,000 pm" | "Rs 50k pm"
_MONTH = re.compile(r"(?:₹|rs\.?|inr)\s*([\d][\d,]*)\s*(k|thousand)?\s*(?:/-)?\s*(?:/|per\s*)?\s*(?:month|monthly|pm|p\.m\.)", re.IGNORECASE)

# --- foreign-currency ranges, the shape US/UK/EU boards actually publish ------
# "$135,000 - $200,000/year" | "£70,000-£95,000 per annum" | "€60k – €80k pa"
# The period word is what makes these salaries rather than budgets or revenue,
# and it is frequently written as "/year" rather than "per year", which is why
# the older _ANNUAL pattern above misses them.
_FC_RANGE = re.compile(
    r"(?P<cur>[$\u00a3\u20ac])\s*(?P<lo>\d[\d,]*(?:\.\d+)?)\s*(?P<lok>k)?\s*"
    r"(?:-|to|\u2013|\u2014)\s*"
    r"(?:[$\u00a3\u20ac]\s*)?(?P<hi>\d[\d,]*(?:\.\d+)?)\s*(?P<hik>k)?\s*"
    r"(?:/\s*|\s*(?:per|a)\s+)?(?:year|yr|annum|annually|p\.a\.?|pa)\b",
    re.IGNORECASE,
)
# single figure: "$135,000/year"
_FC_SINGLE = re.compile(
    r"(?P<cur>[$\u00a3\u20ac])\s*(?P<v>\d[\d,]*(?:\.\d+)?)\s*(?P<vk>k)?\s*"
    r"(?:/\s*|\s*(?:per|a)\s+)?(?:year|yr|annum|annually|p\.a\.?|pa)\b",
    re.IGNORECASE,
)
# hourly / daily, only used to REJECT - "$45/hour" is not a monthly salary and
# converting it would mean guessing hours per month.
_FC_HOURLY = re.compile(
    r"[$\u00a3\u20ac]\s*\d[\d,\.]*\s*(?:/|per\s*)?(?:hour|hr|day)\b", re.IGNORECASE)
_NOT_DISCLOSED = re.compile(r"not\s+disclosed|negotiable|as\s+per\s+(?:company\s+)?(?:standards|norms)|doe", re.IGNORECASE)


def _to_int(s: str | None) -> int | None:
    """Indian-grouped or plain digits -> int. '9,00,000' -> 900000."""
    if not s:
        return None
    try:
        return int(float(s.replace(",", "")))
    except (ValueError, TypeError):
        return None

DISCLAIMER = "never guess a salary it cannot parse"


def parse_salary(text: str | None) -> dict[str, Any]:
    """Return {'text','min','max','basis'} with monthly-INR min/max when CONFIDENT.

    Returns None for min/max whenever the figure is ambiguous, per the design rule
    that a wrong number is worse than no number. `text` is always preserved.
    """
    out: dict[str, Any] = {"text": _clean(text) or None, "min": None, "max": None,
                           "basis": "unknown"}
    if not out["text"]:
        return out
    t = out["text"]

    if _NOT_DISCLOSED.search(t):
        out["basis"] = "not_disclosed"
        return out

    # --- annual first: "per annum" outranks a bare number ---
    m = _ANNUAL_RANGE.search(t)
    if m:
        lo, hi = _to_int(m.group(1)), _to_int(m.group(2))
        if lo and hi and lo >= 50_000:
            out.update(min=round(min(lo, hi) / 12), max=round(max(lo, hi) / 12), basis="annual")
            return out

    m = _ANNUAL.search(t)
    if m:
        v = _to_int(m.group(1))
        if v and v >= 50_000:          # a plausible annual figure
            out.update(min=round(v / 12), max=round(v / 12), basis="annual")
            return out

    # --- explicit lakh-per-month ---
    m = _LAKH_MONTH.search(t)
    if m:
        try:
            v = float(m.group(1)) * 100_000
        except ValueError:
            return out
        out.update(min=round(v), max=round(v), basis="monthly")
        return out

    # --- explicit per-month ---
    m = _MONTH.search(t)
    if m:
        v = _to_int(m.group(1))
        if v is None:
            return out
        if m.group(2) and v < 1000:    # "50k" -> 50000
            v *= 1000
        elif v < 1000:                 # "Rs 50" is meaningless; do not guess
            return out
        out.update(min=v, max=v, basis="monthly")
        return out

    # --- LPA / CTC ---
    m = _CTC.search(t) or _LPA.search(t)
    if m:
        lo = float(m.group(1))
        hi = float(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) else lo
        out.update(min=round(lo * 100_000 / 12), max=round(hi * 100_000 / 12), basis="ctc")
        return out

    m = _LPA1.search(t)
    if m:
        v = float(m.group(1))
        if v < 1 or v > 200:           # 0.5 LPA or 500 LPA is a parse error, not a salary
            return out
        out.update(min=round(v * 100_000 / 12), max=round(v * 100_000 / 12), basis="annual")
        return out

    # --- foreign currency, annual. Checked last so an INR or LPA figure always
    # wins when a posting states both, and an hourly rate is left unparsed
    # rather than converted on a guessed hours-per-month.
    if _FC_HOURLY.search(t):
        return out                       # "$45/hour" - basis unrepresentable

    cur = None
    lo = hi = 0.0
    m = _FC_RANGE.search(t)
    if m:
        lo = float(m.group("lo").replace(",", "")) * (1000 if m.group("lok") else 1)
        hi = float(m.group("hi").replace(",", "")) * (1000 if m.group("hik") else 1)
        cur = {"$": "USD", "\u00a3": "GBP", "\u20ac": "EUR"}.get(m.group("cur"), "?")
    else:
        m = _FC_SINGLE.search(t)
        if m:
            lo = hi = float(m.group("v").replace(",", "")) * (1000 if m.group("vk") else 1)
            cur = {"$": "USD", "\u00a3": "GBP", "\u20ac": "EUR"}.get(m.group("cur"), "?")

    if cur and lo and hi:
        lo_i, hi_i = round(min(lo, hi)), round(max(lo, hi))
        if lo_i < 10_000:                # below any real annual salary
            return out
        # Reported ANNUALLY IN THE POSTING'S OWN CURRENCY. Deliberately not
        # converted to monthly INR: that needs an FX rate and an hours basis,
        # and a stale or guessed conversion is the wrong number this function
        # exists to avoid. salary_basis records which currency it is, and the
        # monthly-INR rules simply do not fire on a foreign-currency figure.
        out.update(min=lo_i, max=hi_i, basis=f"annual_{cur}")
        return out

    return out


# ---------------------------------------------------------------- experience

_YN = re.compile(r"(\d{1,2})\s*(?:\+|\-|to|–|—)\s*(\d{1,2})?\s*(?:years?|yrs?|y\b)", re.IGNORECASE)
_YN1 = re.compile(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?|y)\b", re.IGNORECASE)
_FRESHER = re.compile(r"\bfresher|entry level|no experience required|0-1\b", re.IGNORECASE)


def parse_experience(text: str | None) -> dict[str, Any]:
    """Return {'text', 'min', 'max'} in years. None when not stated or unclear."""
    out: dict[str, Any] = {"text": _clean(text) or None, "min": None, "max": None}
    if not out["text"]:
        return out
    t = out["text"]
    m = _YN.search(t)
    if m:
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        if lo <= 40 and hi <= 40:
            out.update(min=min(lo, hi), max=max(lo, hi))
            return out
    if _FRESHER.search(t):
        out.update(min=0, max=1)
        return out
    m = _YN1.search(t)
    if m:
        v = int(m.group(1))
        if v <= 40:
            out.update(min=v, max=v)
    return out


# ---------------------------------------------------------------- listing

@dataclass
class Listing:
    """One normalised listing, source-agnostic.

    `id` is derived from the url, so re-ingesting the same posting is idempotent
    even if the title is edited slightly upstream.
    """

    title: str
    url: str
    source: str
    company: str | None = None
    location: Sequence[str] = field(default_factory=list)
    salary_text: str | None = None
    experience_text: str | None = None
    description: str = ""
    description_incomplete: bool = False
    company_ats: str | None = None
    first_seen: str | None = None
    last_seen: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    id: str | None = None

    def __post_init__(self) -> None:
        self.title = _clean(self.title)
        self.company = _clean(self.company) or None
        self.url = _norm_url(self.url)
        self.description = self.description or ""
        if not self.id:
            self.id = make_id(self.url)
        if isinstance(self.location, str):
            self.location = [x.strip() for x in self.location.split(",") if x.strip()]
        self.location = [_clean(x) for x in self.location if _clean(x)]
        self.salary = parse_salary(self.salary_text)
        if self.salary["text"] and not self.salary_text:
            self.salary_text = self.salary["text"]
        self.experience = parse_experience(self.experience_text)

    def to_row(self, now: str) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "title_norm": normalise_title(self.title),
            "company": self.company,
            "company_norm": normalise_company(self.company) or None,
            "location": json.dumps(list(self.location), ensure_ascii=False),
            "salary_text": self.salary_text,
            "salary_min": self.salary["min"],
            "salary_max": self.salary["max"],
            "salary_basis": self.salary["basis"],
            "experience_text": self.experience_text,
            "experience_min": self.experience["min"],
            "experience_max": self.experience["max"],
            "description": self.description,
            "description_incomplete": int(bool(self.description_incomplete)),
            "url": self.url,
            "source": self.source,
            "company_ats": self.company_ats,
            "first_seen": self.first_seen or now,
            "last_seen": self.last_seen or now,
            "raw": json.dumps(self.raw, ensure_ascii=False, default=str),
        }


# ---------------------------------------------------------------- store

class Store:
    """SQLite-backed store. One file, inspectable with the sqlite3 CLI."""

    def __init__(self, path: str | Path = "data/huginn.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path))
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        # Upsert, not INSERT OR IGNORE: an older file must report the version of
        # the schema it now actually has, not the one it was created with.
        self.con.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("schema_version", str(SCHEMA_VERSION)),
        )
        self.con.commit()

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- write -------------------------------------------------------------

    def upsert(self, listing: Listing) -> str:
        """Insert or refresh. Returns 'new' | 'updated'.

        On an existing listing only `last_seen` advances and empty fields are
        backfilled -- `first_seen` is never overwritten, and a longer description
        (usually the ATS copy) wins over a truncated alert copy.
        """
        now = _now()
        row = listing.to_row(now)
        existing = self.con.execute(
            "SELECT id, description, description_incomplete, company, location, "
            "       salary_text, experience_text, company_ats "
            "FROM listings WHERE id = ?", (listing.id,),
        ).fetchone()

        if existing is None:
            cols = ", ".join(row)
            ph = ", ".join("?" * len(row))
            self.con.execute(f"INSERT INTO listings ({cols}) VALUES ({ph})", list(row.values()))
            self.con.execute(
                "INSERT INTO listing_urls(listing_id, url, source, first_seen, last_seen) "
                "VALUES (?,?,?,?,?)",
                (listing.id, row["url"], row["source"], now, now),
            )
            self.con.execute(
                "INSERT INTO seen(listing_id, first_seen, last_seen) VALUES (?,?,?)",
                (listing.id, now, now),
            )
            self.con.commit()
            return "new"

        # refresh in place
        desc = existing["description"] or ""
        new_desc = row["description"] or ""
        use_new_desc = len(new_desc) > len(desc) or (
            existing["description_incomplete"] and not listing.description_incomplete
        )
        self.con.execute(
            """UPDATE listings SET
                   last_seen       = ?,
                   description     = CASE WHEN ? THEN ? ELSE description END,
                   description_incomplete = CASE WHEN ? THEN 0 ELSE description_incomplete END,
                   company         = COALESCE(NULLIF(company, ''), ?),
                   location        = CASE WHEN location IN ('', '[]') THEN ? ELSE location END,
                   salary_text     = COALESCE(salary_text, ?),
                   salary_min      = COALESCE(salary_min, ?),
                   salary_max      = COALESCE(salary_max, ?),
                   salary_basis    = CASE WHEN salary_basis = 'unknown' THEN ? ELSE salary_basis END,
                   experience_text = COALESCE(experience_text, ?),
                   experience_min  = COALESCE(experience_min, ?),
                   experience_max  = COALESCE(experience_max, ?),
                   company_ats     = COALESCE(company_ats, ?)
               WHERE id = ?""",
            (now, int(use_new_desc), new_desc, int(use_new_desc),
             row["company"], row["location"], row["salary_text"],
             row["salary_min"], row["salary_max"], row["salary_basis"],
             row["experience_text"], row["experience_min"], row["experience_max"],
             row["company_ats"], listing.id),
        )
        self.con.execute(
            "INSERT INTO listing_urls(listing_id, url, source, first_seen, last_seen) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(listing_id, url) DO UPDATE SET last_seen = excluded.last_seen",
            (listing.id, row["url"], row["source"], now, now),
        )
        self.con.execute("UPDATE seen SET last_seen = ? WHERE listing_id = ?", (now, listing.id))
        self.con.commit()
        return "updated"

    def mark_surfaced(self, listing_ids: Iterable[str]) -> int:
        """Record that these listings were shown. Drives rubric tuning."""
        now = _now()
        n = 0
        for lid in listing_ids:
            cur = self.con.execute(
                "UPDATE seen SET times_surfaced = times_surfaced + 1, last_surfaced = ? "
                "WHERE listing_id = ?", (now, lid),
            )
            n += cur.rowcount
        self.con.commit()
        return n

    def reject(self, listing_id: str, reason: str) -> None:
        """Permanent. A resurfaced rejection is a bug, not a feature."""
        self.con.execute(
            "INSERT INTO rejected(listing_id, reason, at) VALUES (?,?,?) "
            "ON CONFLICT(listing_id) DO UPDATE SET reason = excluded.reason, at = excluded.at",
            (listing_id, _clean(reason) or "no reason given", _now()),
        )
        self.con.commit()

    def shelve_idea(self, listing_id: str, reason: str) -> None:
        """Park a listing on the `idea` shelf: out of the digest, out of `rejected`.

        Used for R13 (off-career role family). The listing keeps its row in
        `listings` with full text, so it can be read later; only the daily
        digest stops showing it. Distinct from reject() because a rejection is
        meant to be permanent and never revisited, and these are explicitly
        meant to be revisited.
        """
        now = _now()
        self.con.execute(
            "INSERT INTO idea(listing_id, reason, at) VALUES (?,?,?) "
            "ON CONFLICT(listing_id) DO UPDATE SET reason = excluded.reason, at = excluded.at",
            (listing_id, _clean(reason) or "off-career role family", now),
        )
        self.con.commit()

    def ideas(self, limit: int = 200) -> list[dict]:
        """Everything shelved to `idea`, newest first, with the full listing."""
        cur = self.con.execute(
            "SELECT l.id, l.title, l.company, l.location, l.url, l.salary_text, "
            "       i.reason, i.at "
            "FROM idea i JOIN listings l ON l.id = i.listing_id "
            "ORDER BY i.at DESC LIMIT ?",
            (limit,),
        )
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def mark_applied(self, listing_id: str, status: str = "applied", notes: str = "") -> None:
        now = _now()
        self.con.execute(
            "INSERT INTO applied(listing_id, applied_at, status, notes, updated_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(listing_id) DO UPDATE SET "
            "status = excluded.status, notes = excluded.notes, updated_at = excluded.updated_at",
            (listing_id, now, status, notes or None, now),
        )
        self.con.commit()

    def find_match(self, title: str, company: str | None,
                   exclude_id: str | None = None) -> dict[str, Any] | None:
        """Cross-board dedupe: the same role posted to two sites.

        Matches on normalised company + normalised title. Phase 5 will add a fuzzy
        pass and a description-overlap check on top; this is the cheap exact pass,
        and it is what lets a LinkedIn copy and an ATS copy collapse into one row
        with two urls.
        """
        cn = normalise_company(company)
        tn = normalise_title(title)
        if not cn or not tn:
            return None
        row = self.con.execute(
            "SELECT * FROM listings WHERE company_norm = ? AND title_norm = ? AND id != ? "
            "ORDER BY first_seen LIMIT 1",
            (cn, tn, exclude_id or ""),
        ).fetchone()
        return dict(row) if row else None

    def attach_url(self, listing_id: str, url: str, source: str) -> bool:
        """Record an additional place the same listing was seen."""
        now = _now()
        cur = self.con.execute(
            "INSERT INTO listing_urls(listing_id, url, source, first_seen, last_seen) "
            "VALUES (?,?,?,?,?) ON CONFLICT(listing_id, url) DO UPDATE SET last_seen = excluded.last_seen",
            (listing_id, _norm_url(url), source, now, now),
        )
        self.con.execute("UPDATE listings SET last_seen = ? WHERE id = ?", (now, listing_id))
        self.con.commit()
        return cur.rowcount > 0

    def maybe_merge(self, listing: Listing) -> tuple[str, str | None]:
        """Insert, or attach to an existing listing that is the same role.

        Returns (status, matched_id). Status is 'new' | 'updated' | 'merged'.
        """
        existing = self.get(listing.id)
        if existing is not None:
            return self.upsert(listing), listing.id

        match = self.find_match(listing.title, listing.company, exclude_id=listing.id)
        if match:
            self.attach_url(match["id"], listing.url, listing.source)
            # backfill anything the first sighting lacked
            if not match["description"] and listing.description:
                self.con.execute(
                    "UPDATE listings SET description = ?, description_incomplete = 0 WHERE id = ?",
                    (listing.description, match["id"]))
                self.con.commit()
            return "merged", match["id"]

        return self.upsert(listing), listing.id

    # -- read --------------------------------------------------------------

    def get(self, listing_id: str) -> dict[str, Any] | None:
        r = self.con.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        return dict(r) if r else None

    def by_url(self, url: str) -> dict[str, Any] | None:
        return self.get(make_id(_norm_url(url)))

    def count(self) -> int:
        return self.con.execute("SELECT COUNT(*) FROM listings").fetchone()[0]

    def is_seen(self, listing_id: str) -> bool:
        return self.con.execute(
            "SELECT 1 FROM seen WHERE listing_id = ?", (listing_id,)
        ).fetchone() is not None

    def is_rejected(self, listing_id: str) -> bool:
        return self.con.execute(
            "SELECT 1 FROM rejected WHERE listing_id = ?", (listing_id,)
        ).fetchone() is not None

    def is_applied(self, listing_id: str) -> bool:
        return self.con.execute(
            "SELECT 1 FROM applied WHERE listing_id = ?", (listing_id,)
        ).fetchone() is not None

    def urls_for(self, listing_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.con.execute(
            "SELECT url, source, first_seen, last_seen FROM listing_urls "
            "WHERE listing_id = ? ORDER BY first_seen", (listing_id,))]

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM listings ORDER BY first_seen DESC LIMIT ?", (limit,))]

    def due_for_digest(self, limit: int = 50) -> list[dict[str, Any]]:
        """Not yet rejected, and never surfaced. The Phase 6 input."""
        return [dict(r) for r in self.con.execute(
            """SELECT l.* FROM listings l
               JOIN seen s ON s.listing_id = l.id
               LEFT JOIN rejected rj ON rj.listing_id = l.id
               WHERE rj.listing_id IS NULL AND s.times_surfaced = 0
               ORDER BY l.first_seen DESC LIMIT ?""", (limit,))]

    # -- ATS resolution cache (Phase 4) ------------------------------------
    #
    # Derived data. Losing it costs re-probing, never data.

    def remember_ats(self, slug: str, ats: str | None, company: str | None = None,
                     roles: int = 0, misses: Sequence[str] | None = None,
                     note: str | None = None) -> None:
        """Record which ATS a company answered on. Clears the miss streak."""
        now = _now()
        other = json.dumps(list(misses)) if misses is not None else None
        if self.ats_entry(slug):
            self.con.execute(
                "UPDATE ats_cache SET company = COALESCE(?, company), "
                "       ats = COALESCE(?, ats), "
                "       other_ats = COALESCE(?, other_ats), "
                "       last_verified = ?, last_roles = ?, miss_streak = 0, "
                "       note = COALESCE(?, note) "
                " WHERE slug = ?",
                (company, ats, other, now, roles, note, slug),
            )
        else:
            self.con.execute(
                "INSERT INTO ats_cache(slug, company, ats, other_ats, first_resolved, "
                "       last_verified, last_roles, miss_streak, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (slug, company, ats, json.dumps(list(misses or [])), now, now, roles, note),
            )
        self.con.commit()

    def note_ats_miss(self, slug: str) -> int:
        """A poll came back with zero roles. Returns the new miss streak.

        Two in a row is the signal to re-resolve: a company that moved ATS and
        a company that simply is not hiring look identical from out here.

        Inserts when there is no row yet. A plain UPDATE would silently affect
        nothing, and the miss would be lost — which is exactly the signal the
        streak exists to carry.
        """
        now = _now()
        if not self.ats_entry(slug):
            self.con.execute(
                "INSERT INTO ats_cache(slug, ats, first_resolved, last_verified, "
                "       last_roles, miss_streak) VALUES (?, NULL, ?, ?, 0, 1)",
                (slug, now, now),
            )
            self.con.commit()
            return 1
        self.con.execute(
            "UPDATE ats_cache SET miss_streak = miss_streak + 1, last_verified = ? "
            " WHERE slug = ?", (now, slug),
        )
        self.con.commit()
        r = self.ats_entry(slug)
        return r["miss_streak"] if r else 0

    def ats_for(self, slug: str) -> str | None:
        r = self.ats_entry(slug)
        return r["ats"] if r else None

    def ats_entry(self, slug: str) -> dict[str, Any] | None:
        r = self.con.execute("SELECT * FROM ats_cache WHERE slug = ?", (slug,)).fetchone()
        return dict(r) if r else None

    def ats_cache_rows(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM ats_cache ORDER BY COALESCE(company, slug)")]

    def forget_ats(self, slug: str | None = None) -> int:
        cur = (self.con.execute("DELETE FROM ats_cache WHERE slug = ?", (slug,))
               if slug else self.con.execute("DELETE FROM ats_cache"))
        self.con.commit()
        return cur.rowcount

    def stats(self) -> dict[str, int]:
        q = lambda sql: self.con.execute(sql).fetchone()[0]
        return {
            "listings": q("SELECT COUNT(*) FROM listings"),
            "urls": q("SELECT COUNT(*) FROM listing_urls"),
            "seen": q("SELECT COUNT(*) FROM seen"),
            "rejected": q("SELECT COUNT(*) FROM rejected"),
            "applied": q("SELECT COUNT(*) FROM applied"),
            "surfaced_once_or_more": q("SELECT COUNT(*) FROM seen WHERE times_surfaced > 0"),
            "with_salary": q("SELECT COUNT(*) FROM listings WHERE salary_min IS NOT NULL"),
            "incomplete_desc": q("SELECT COUNT(*) FROM listings WHERE description_incomplete = 1"),
            "ats_cached": q("SELECT COUNT(*) FROM ats_cache"),
            "ats_resolved": q("SELECT COUNT(*) FROM ats_cache WHERE ats IS NOT NULL"),
        }
