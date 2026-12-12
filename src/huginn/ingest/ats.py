"""ATS public job-board poller — Huginn Stream B.

Polls the public, documented, unauthenticated JSON feeds that applicant tracking
systems publish for each company's open roles. These are the SAME endpoints a
company's own careers page reads, so there is no scraping, no auth, and no terms
question. See docs/SOURCES.md.

Design commitments:

* **Stdlib only.** urllib, json, time. No dependency to break.
* **Every fetch is attributable.** Each returned listing records which ATS and
  which company slug it came from, and the URL it was actually fetched from.
* **A board that 404s is not an error — it means the company does not use that
  ATS.** The resolver tries each ATS in turn; a miss is expected and logged at
  debug level, never raised. Companies migrate between ATSs and slugs change.
* **Rate-limit politely.** These are free endpoints run by other people. A
  per-request delay and a per-board cap are mandatory, not optional.
* **Tolerate shape drift.** Each ATS wraps its jobs differently; normalisation is
  per-ATS, and an unrecognised field is skipped rather than raising. A parser
  that hard-fails on a schema change takes the whole run down.
* **Never submit, never log in.** Read only.

Usage:
    from huginn.ingest.ats import resolve_company, fetch_board, ATS_NAMES
    for listing in fetch_board("greenhouse", "stripe"):
        ...
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from huginn.store.store import Listing
from huginn.ingest.salary import best_salary_text

# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------

ATS_ENDPOINTS: dict[str, str] = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    # `?details=true` is load-bearing: without it this endpoint returns job
    # metadata only and every description comes back empty. With it, each job
    # carries `description`. Measured 2026-11-21 — the same URL, one query
    # parameter, the difference between a usable board and a title list.
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings",
}

ATS_NAMES = tuple(ATS_ENDPOINTS)

# A browser-ish UA. Not to evade anything — these are public endpoints — but a
# bare python-urllib UA gets blocked by generic WAF rules on some hosts, and
# identifying the tool honestly is the polite thing to do.
USER_AGENT = "Huginn/0.1 (personal job watcher; read-only; contact: owner)"

# Politeness. Do not remove these.
REQUEST_DELAY_S = 1.0
REQUEST_TIMEOUT_S = 20


class ATSError(RuntimeError):
    """Raised only for conditions worth surfacing (network death, bad JSON)."""


class RateLimited(ATSError):
    """The host asked us to slow down.

    Deliberately distinct from a miss. A 404 means "this company is not on this
    ATS" and is an *answer*; a 429 means "we do not know" and must never be
    recorded as one. Caching a rate limit as 'unresolved' would hide a company
    from the digest until the cache entry expired, and the poller would look
    like it was working perfectly the whole time.
    """


@dataclass
class BoardResult:
    """Outcome of one board fetch — including the misses, which are expected."""

    ats: str
    slug: str
    found: bool
    listings: list[Listing] = field(default_factory=list)
    reason: str | None = None  # why it was a miss
    rate_limited: bool = False  # we were throttled; this is not an answer

    def __len__(self) -> int:
        return len(self.listings)


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------


def _get_json(url: str) -> object | None:
    """GET a URL and parse JSON. Returns None on 404 (board does not exist)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            # Throttled, not absent. Callers must not read this as a miss.
            raise RateLimited(f"HTTP 429 (rate limited) for {url}") from e
        if e.code in (404, 403, 400):
            return None  # not this ATS / not this slug. Expected.
        raise ATSError(f"HTTP {e.code} for {url}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise ATSError(f"network failure for {url}: {e}") from e

    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        # A JSON endpoint that returns HTML means a WAF or a changed schema.
        # Skipping is correct; crashing the run is not.
        raise ATSError(f"non-JSON response from {url}") from e


def _clean(s: object) -> str:
    return " ".join(str(s).split()) if s else ""


def _location(raw: object) -> str:
    """Best-effort location string. Shapes differ per ATS; never raise."""
    if not raw:
        return ""
    if isinstance(raw, str):
        return _clean(raw)
    if isinstance(raw, dict):
        # greenhouse: {"name": "..."}; others nest differently
        for key in ("name", "locationStr", "location", "city", "text"):
            if raw.get(key):
                return _location(raw[key])
        parts = [raw.get("city"), raw.get("region"), raw.get("country")]
        return _clean(", ".join(p for p in parts if p))
    if isinstance(raw, list):
        return _clean("; ".join(_location(x) for x in raw if x))
    return ""


# --------------------------------------------------------------------------
# Per-ATS normalisers
#
# Each returns a list of raw dicts reduced to a common shape:
#   {id, title, url, location, description, updated_at, department}
# --------------------------------------------------------------------------


def _norm_greenhouse(data: object) -> list[dict]:
    jobs = (data or {}).get("jobs") if isinstance(data, dict) else None
    out = []
    for j in jobs or []:
        if not isinstance(j, dict) or not j.get("absolute_url"):
            continue
        depts = j.get("departments") or []
        out.append({
            "id": str(j.get("id", "")),
            "title": _clean(j.get("title")),
            "url": j["absolute_url"],
            "location": _location(j.get("location")),
            "description": _clean(j.get("content")),
            "updated_at": j.get("updated_at"),
            "department": _clean(", ".join(
                d.get("name", "") for d in depts if isinstance(d, dict))),
        })
    return out


def _norm_lever(data: object) -> list[dict]:
    if not isinstance(data, list):
        return []
    out = []
    for j in data:
        if not isinstance(j, dict) or not j.get("hostedUrl"):
            continue
        cats = j.get("categories") or {}
        out.append({
            "id": str(j.get("id", "")),
            "title": _clean(j.get("text")),
            "url": j["hostedUrl"],
            "location": _location(cats.get("location")),
            "description": _clean(j.get("descriptionPlain") or j.get("description")),
            "updated_at": (str(j.get("createdAt")) if j.get("createdAt") else None),
            "department": _clean(cats.get("team") or cats.get("department")),
            # Lever publishes pay in `additional` (a prose block, often
            # "Salary ... $135,000 - $200,000/year"). Carried through so
            # ingest can use it; see huginn.ingest.salary.
            "additionalPlain": j.get("additionalPlain") or j.get("additional"),
        })
    return out


def _norm_ashby(data: object) -> list[dict]:
    jobs = (data or {}).get("jobs") if isinstance(data, dict) else None
    out = []
    for j in jobs or []:
        if not isinstance(j, dict):
            continue
        url = j.get("jobUrl") or j.get("applyUrl")
        if not url:
            continue
        out.append({
            "id": str(j.get("id", "")),
            "title": _clean(j.get("title")),
            "url": url,
            "location": _location(j.get("location")),
            "description": _clean(j.get("descriptionPlain") or j.get("descriptionHtml")),
            "updated_at": j.get("publishedAt") or j.get("updatedAt"),
            "department": _clean(j.get("department") or j.get("team")),
            # Ashby exposes pay under `compensation` on boards that opt in.
            # Most public boards leave it null, which is fine - absence is
            # recorded honestly rather than filled in.
            "compensation": j.get("compensation") or j.get("salaryRange"),
        })
    return out


# Workable runs its own account on its own product, and that board is reachable
# through the same public widget endpoint as any customer's. Measured
# 2026-11-21: slug `1password` returns an account named "Workable" whose
# description is Workable's own company blurb and whose one job is
# "Regional Marketing Manager, Northern Europe" — the vendor's dogfood posting,
# not 1Password's hiring board. The listing page does not mention 1password at
# all. Left unguarded this puts a bogus listing in the digest under a real
# company's name, which is worse than a miss: it looks plausible.
_WORKABLE_VENDOR_ACCOUNT = "workable"


def _norm_workable(data: object) -> list[dict]:
    jobs = (data or {}).get("jobs") if isinstance(data, dict) else None

    # The vendor's own board is not any customer's board.
    if isinstance(data, dict) and str(data.get("name") or "").strip().lower() \
            == _WORKABLE_VENDOR_ACCOUNT:
        return []

    out = []
    for j in jobs or []:
        if not isinstance(j, dict):
            continue
        url = j.get("url") or j.get("shortlink") or j.get("application_url")
        if not url:
            continue
        out.append({
            "id": str(j.get("id") or j.get("shortcode") or ""),
            "title": _clean(j.get("title")),
            "url": url,
            "location": _location(
                # `locations` is the authoritative list (it carries countryCode
                # and handles multi-location postings); the flat city/state/
                # country fields are frequently empty strings even when the
                # role has a location.
                j.get("locations") or {
                    "city": j.get("city"), "region": j.get("state"),
                    "country": j.get("country"),
                }),
            "description": _clean(j.get("description") or j.get("requirements")),
            "updated_at": j.get("published_on") or j.get("created_at"),
            "department": _clean(j.get("department")),
        })
    return out


def _norm_smartrecruiters(data: object) -> list[dict]:
    jobs = (data or {}).get("content") if isinstance(data, dict) else None
    out = []
    for j in jobs or []:
        if not isinstance(j, dict):
            continue
        jid = j.get("id")
        if not jid:
            continue
        loc = j.get("location") or {}
        # The list endpoint reports only the numeric id, and a bare id resolves
        # to a company-less redirect — two companies' postings can then collide
        # on one dedupe key. The company identifier is in the payload, so use it.
        comp = j.get("company")
        ident = comp.get("identifier") if isinstance(comp, dict) else None
        url = (f"https://jobs.smartrecruiters.com/{ident}/{jid}" if ident
               else f"https://jobs.smartrecruiters.com/{jid}")
        out.append({
            "id": str(jid),
            "title": _clean(j.get("name")),
            "url": url,
            "location": _location(loc if loc else {
                "city": j.get("city"), "region": j.get("state"),
                "country": j.get("country"),
            }),
            # Empty by design: this endpoint does not carry the ad text.
            # fetch_detail() is the route, and it costs a call per posting.
            "description": "",
            "updated_at": j.get("releasedDate"),
            "department": _clean((j.get("department") or {}).get("label")
                                 if isinstance(j.get("department"), dict) else j.get("department")),
        })
    return out


NORMALISERS = {
    "greenhouse": _norm_greenhouse,
    "lever": _norm_lever,
    "ashby": _norm_ashby,
    "workable": _norm_workable,
    "smartrecruiters": _norm_smartrecruiters,
}


# --------------------------------------------------------------------------
# Pagination
#
# Most of these endpoints return the whole board in one response. SmartRecruiters
# does not: it returns 100 per page and reports the true count in `totalFound`.
# A single-page fetch therefore loses everything past the first hundred, silently
# — measured on 2026-11-21, swiggy reported totalFound=175 and returned 100. That
# is 75 open roles the watcher would never see, and the failure looks exactly
# like a company with a small board.
# --------------------------------------------------------------------------

PAGE_SIZE = 100
MAX_PAGES = 20          # 2000 roles. A runaway guard, not a target.
PAGE_DELAY_S = REQUEST_DELAY_S


def _fetch_smartrecruiters(slug: str) -> object | None:
    """Follow SmartRecruiters pagination. Returns None if the board is absent."""
    base = ATS_ENDPOINTS["smartrecruiters"]
    merged: list = []
    total: int | None = None

    for page in range(MAX_PAGES):
        url = f"{base.format(slug=slug)}?offset={page * PAGE_SIZE}&limit={PAGE_SIZE}"
        data = _get_json(url)
        if data is None:
            # Page 0 absents the board. A later page 404ing is different: it
            # means the board shrank mid-walk, so keep what we have.
            return None if page == 0 else {"content": merged, "totalFound": total}

        if not isinstance(data, dict):
            break
        if total is None:
            total = data.get("totalFound")

        content = data.get("content") or []
        if not isinstance(content, list):
            break
        merged.extend(content)

        if not content or (total is not None and len(merged) >= total):
            break
        time.sleep(PAGE_DELAY_S)

    return {"content": merged, "totalFound": total}


def _fetch_raw(ats: str, slug: str) -> object | None:
    """Fetch one board's raw payload, following pages where the ATS pages."""
    if ats == "smartrecruiters":
        return _fetch_smartrecruiters(slug)
    return _get_json(ATS_ENDPOINTS[ats].format(slug=slug))


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

# ATSs whose LIST endpoint omits the ad text. Their listings come back with an
# empty description and are flagged `description_incomplete` so nothing
# downstream treats the blank as "this role says nothing".
#   greenhouse / lever / ashby  — full text inline, measured 1.6k-18k chars
#   smartrecruiters             — metadata only; text is one call per posting
DETAIL_ATS = ("smartrecruiters",)


def fetch_detail(ats: str, slug: str, posting_id: str) -> str:
    """Full description for one posting, for ATSs that omit it from the list.

    Costs one request per posting, which is why it is opt-in: Swiggy alone has
    175 open roles, so enriching a whole board is ~3 minutes of someone else's
    bandwidth. The intended use is to enrich the few listings the rubric keeps,
    not the board.
    """
    if ats == "smartrecruiters":
        det = _get_json(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}"
        )
        if not isinstance(det, dict):
            return ""
        job_ad = det.get("jobAd")
        if not isinstance(job_ad, dict):
            return ""
        sections = job_ad.get("sections") or {}
        if not isinstance(sections, dict):
            return ""
        parts = []
        for key in ("jobDescription", "qualifications", "additionalInformation"):
            sec = sections.get(key)
            if isinstance(sec, dict) and sec.get("text"):
                parts.append(str(sec["text"]))
        return _clean(" ".join(parts))
    return ""


def fetch_board(ats: str, slug: str, company: str | None = None) -> BoardResult:
    """Fetch one company's board from one ATS. Never raises for a 404."""
    if ats not in ATS_ENDPOINTS:
        raise ValueError(f"unknown ATS {ats!r}; known: {ATS_NAMES}")

    try:
        data = _fetch_raw(ats, slug)
    except RateLimited as e:
        # Not a miss. The caller decides whether to retry or abandon, and must
        # not record this company as "not on this ATS".
        return BoardResult(ats, slug, False, rate_limited=True, reason=str(e))
    except ATSError as e:
        return BoardResult(ats, slug, False, reason=str(e))

    if data is None:
        return BoardResult(ats, slug, False, reason="not on this ATS (404)")

    try:
        raw = NORMALISERS[ats](data)
    except Exception as e:  # noqa: BLE001 — schema drift must skip, not kill the run
        return BoardResult(ats, slug, False, reason=f"schema drift: {type(e).__name__}")

    if not raw:
        return BoardResult(ats, slug, False, reason="no open roles")

    # Salary is captured per-posting, from whichever field this ATS uses. Most
    # boards publish no pay at all; that is the normal case and leaves
    # salary_text None, which the store records honestly.
    raw_by_id = {str(r.get("id", "")): r for r in raw if r.get("title")}

    listings = [
        Listing(
            title=r["title"],
            company=company or slug,
            url=r["url"],
            source=f"ats:{ats}",
            location=r["location"],
            description=r["description"],
            description_incomplete=ats in DETAIL_ATS and not r["description"],
            salary_text=best_salary_text(ats, raw_by_id.get(str(r.get("id", "")), {}),
                                         r["description"]),
            company_ats=ats,
            raw={"ats_job_id": r.get("id"), "department": r.get("department"),
                 "updated_at": r.get("updated_at")},
        )
        for r in raw
        if r.get("title")
    ]
    return BoardResult(ats, slug, True, listings=listings)


def resolve_company(slug: str, company: str | None = None,
                    delay: float = REQUEST_DELAY_S) -> BoardResult:
    """Try every ATS in turn until one has this company's board.

    A miss is normal: most companies are on exactly one ATS. Returns the first
    hit; if none hit, returns the last miss with a combined reason.
    """
    last = BoardResult("", slug, False, reason="no ATS tried")
    for ats in ATS_NAMES:
        res = fetch_board(ats, slug, company=company)
        if res.found:
            return res
        last = res
        time.sleep(delay)
    return BoardResult("", slug, False, reason=f"not found on any ATS ({last.reason})")


def poll_companies(pairs: list[tuple[str, str, str]],
                   delay: float = REQUEST_DELAY_S) -> tuple[list[Listing], list[BoardResult]]:
    """Poll a list of (slug, company_name, ats_or_empty) triples.

    If `ats` is given, poll only that ATS. If empty, resolve across all of them.
    Returns (listings, per-board results) so the caller can report misses —
    a board that silently returns nothing is how a watcher rots unnoticed.
    """
    listings: list[Listing] = []
    results: list[BoardResult] = []
    for slug, company, ats in pairs:
        res = fetch_board(ats, slug, company) if ats else resolve_company(slug, company)
        results.append(res)
        listings.extend(res.listings)
        time.sleep(delay)
    return listings, results
