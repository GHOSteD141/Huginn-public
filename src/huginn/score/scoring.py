"""Phase 6 — apply the rubric: hard rejects, then weighting.

Order of operations is the whole design (D-001): **hard rejects first, then
weighting.** A listing that trips a hard reject is never scored, never digested
and never surfaced again. What survives is routed to a track and ranked by the
config weights, and every listing carries the signals that fired, because a
score you cannot interrogate is one you will not trust.

Matching is case-insensitive SUBSTRING across title + description concatenated,
exactly as the rubric file states. Reuses `Listing.salary` / `Listing.experience`
from the store rather than reparsing.

Nothing here writes to the network or to disk beyond the caller's store.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from huginn.score.rubric import Rubric
from huginn.store.store import Listing

__all__ = [
    "Reject",
    "Score",
    "TimingVerdict",
    "classify_timing",
    "reject_for",
    "route_track",
    "score_listing",
]


# ---------------------------------------------------------------- hard reject

@dataclass(frozen=True)
class Reject:
    """Why a listing was dropped. `rule` is the R-group id it tripped."""

    rule: str
    name: str
    pattern: str

    @property
    def reason(self) -> str:
        return f"{self.rule} {self.name}: matched {self.pattern!r}"


def _blob(listing: Listing | dict[str, Any]) -> str:
    """Title + description concatenated. The rubric's documented haystack."""
    return f"{_title(listing)}\n{_description(listing)}"


def _title(listing: Listing | dict[str, Any]) -> str:
    if isinstance(listing, dict):
        return str(listing.get("title") or "")
    return listing.title or ""


def _description(listing: Listing | dict[str, Any]) -> str:
    if isinstance(listing, dict):
        return str(listing.get("description") or "")
    return listing.description or ""


def _company(listing: Listing | dict[str, Any]) -> str:
    """The employer name, for rules that exclude on company rather than content.

    Kept out of `_blob` deliberately: the blob is the haystack for every content
    rule, and adding company names to it would change what all of them match. A
    company exclusion is a different question with its own field.
    """
    if isinstance(listing, dict):
        return str(listing.get("company") or "")
    return listing.company or ""


def _salary(listing: Listing | dict[str, Any]) -> dict[str, Any]:
    """Reuse the store's parsed salary. A dict row is re-parsed via Listing."""
    if isinstance(listing, Listing):
        return listing.salary
    return Listing(title=_title(listing), url=str(listing.get("url") or ""),
                   source=str(listing.get("source") or ""),
                   salary_text=listing.get("salary_text"),
                   experience_text=listing.get("experience_text"),
                   description=_description(listing)).salary


def reject_for(listing: Listing | dict[str, Any], rubric: Rubric) -> Reject | None:
    """First hard-reject rule that fires, or None. Order = the file's order."""
    blob = _blob(listing)
    title = _title(listing)
    company = _company(listing)
    sal = _salary(listing)

    for rule in rubric.reject:
        pat = rule.matches(blob, title, company)
        if pat is None:
            continue

        # R9 carries a pay-based exception: a below-floor geography that STATES
        # pay at or above the floor is allowed through. R8 has NO exception.
        if rubric.reject_exceptions.get(rule.id) == "pay_floor_met":
            floor = rubric.pay_floor
            stated = sal.get("max") or sal.get("min")
            if stated is not None and stated >= floor:
                continue

        return Reject(rule.id, rule.name, pat)
    return None


# ---------------------------------------------------------------- timing

@dataclass(frozen=True)
class TimingVerdict:
    """The timing classifier's output. Never a rejection — always a label."""

    flag: str                       # one of rubric.timing.flags keys
    label: str                      # human text for the digest
    window: tuple[str, str] | None  # derived IST window, or None when unstated
    anchor: str | None              # timezone anchor region that fired, if any


def _to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _fmt(minutes: int) -> str:
    minutes %= 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


# UTC offset, in minutes, of each anchor region. IST = UTC+05:30.
_REGION_UTC = {"us": -5 * 60, "uk": 0, "eu": 60, "au": 10 * 60, "in": 330}


def _anchor_fires(blob_low: str, phrase: str) -> bool:
    """Anchor phrases match on WORD BOUNDARIES, not bare substring.

    The reject patterns use bare substring because that is the rubric's stated
    rule for them. Anchors are different: they only *derive* a window and never
    reject, and the bare phrase `ist` is a substring of `specialist`,
    `scientist`, `assistant` and `existing`. A substring match there classified
    almost the entire store as India-hours. Word boundaries fix it.
    """
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase.lower())}(?![a-z0-9])",
                     blob_low) is not None


def _window_from_anchors(blob: str, rubric: Rubric) -> tuple[str | None, tuple[str, str] | None]:
    """Derive an IST window from an explicit timezone anchor phrase.

    Anchors are only a hint — never a reject. A standard 09:00–17:00 local day
    is shifted into IST using each region's UTC offset, so a US (EST) day lands
    at 19:30–03:30 IST and an Australian (AEST) day at 04:30–12:30 IST.
    """
    low = blob.lower()
    for region, phrases in rubric.timing.timezone_anchors.items():
        for p in phrases:
            if not _anchor_fires(low, p):
                continue
            if region == "in":
                return region, rubric.timing.ideal_ist
            delta = 330 - _REGION_UTC.get(region, 0)
            start = (9 * 60 + delta)
            end = (17 * 60 + delta)
            return region, (_fmt(start), _fmt(end))
    return None, None


def classify_timing(listing: Listing | dict[str, Any], rubric: Rubric) -> TimingVerdict:
    """Label the working window. FLAGS, never rejects (R6 was deleted).

    Precedence: an explicit timezone anchor wins (it is a real constraint), then
    a stated clock window, then the unstated default (assume IST).
    """
    t = rubric.timing
    blob = _blob(listing)
    flags = t.flags

    anchor, window = _window_from_anchors(blob, rubric)

    if window is None:
        return TimingVerdict("unstated", flags.get("unstated", "hours not stated"),
                             None, anchor)

    start, end = window
    st = _to_minutes(start)
    en = _to_minutes(end)
    wraps = en <= st          # window crosses midnight (a night window)

    odd_lo, odd_hi = (_to_minutes(x) for x in t.odd_start_ist)
    odd_end_lo, odd_end_hi = (_to_minutes(x) for x in t.odd_end_ist)

    # The "Australian timing" case: an early start (~04:00-07:00) with an
    # afternoon finish. Also fires whenever the AU anchor is what derived the
    # window — that is the case the rubric names ("starts 4-6am, ends
    # afternoon"), and its 9-5 AEST day lands at 04:30-12:30 IST.
    # Flagged odd, kept, never rejected.
    if (odd_lo <= st <= odd_hi and odd_end_lo <= en <= odd_end_hi) or anchor == "au":
        return TimingVerdict("australian", flags.get("australian", "odd timing"),
                             window, anchor)

    ideal_lo, ideal_hi = (_to_minutes(x) for x in t.ideal_ist)
    if ideal_lo <= st <= ideal_hi:
        return TimingVerdict("ideal_day", flags.get("ideal_day", "ideal"), window, anchor)

    acc_lo, acc_hi = (_to_minutes(x) for x in t.acceptable_ist)
    if st < acc_lo:
        return TimingVerdict("too_early", flags.get("too_early", "too early"), window, anchor)
    # A window that wraps past midnight ends "next day": an end of 03:30 is the
    # night window that is acceptable, not a too-late finish. Only a same-day end
    # after 20:00 is too late.
    if not wraps and en > acc_hi:
        return TimingVerdict("too_late", flags.get("too_late", "too late"), window, anchor)

    # Inside 06:00-20:00 but outside the 10:00-17:00 ideal — acceptable, no flag.
    return TimingVerdict("acceptable", flags.get("acceptable", "acceptable"),
                         window, anchor)


# ---------------------------------------------------------------- routing

def route_track(blob: str, rubric: Rubric) -> tuple[str | None, str | None]:
    """First matching track in file order (the order given in the rubric). Escalates
    across tracks: a cybersecurity phrase outranks a marketing one."""
    low = blob.lower()
    for track in rubric.tracks:
        for p in track.patterns:
            if p.lower() in low:
                return track.id, p
    return None, None


# ---------------------------------------------------------------- scoring

@dataclass
class Score:
    """The scored listing. `reasons` is what the digest prints."""

    listing_id: str
    title: str
    company: str | None
    url: str
    source: str
    track: str | None
    aspirational: bool
    total: float
    components: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    timing: TimingVerdict | None = None
    salary_stated: bool = False
    salary_below_floor: bool = False
    verdict: str = "review"           # pursue | reach | flagged | review

    def top_reasons(self, n: int = 4) -> str:
        return "; ".join(self.reasons[:n]) if self.reasons else "no strong signals"


def _phrase_hits(low: str, phrase: str) -> bool:
    """Weighting signals match on word boundaries for short tokens.

    A bare substring works for phrases ("work from anywhere") but not for short
    acronyms: `ist` sits inside `Logistics`, `specialist` and `tourist`, and
    `sem` inside `semantic`. Boosting every logistics listing as India-remote is
    exactly the false signal this guards. Multi-word phrases keep plain
    substring; short single tokens require a word boundary.
    """
    p = phrase.lower()
    if " " in p or len(p) > 4:
        return p in low
    return re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", low) is not None


def _signals(blob: str, phrases: tuple[str, ...]) -> list[str]:
    low = blob.lower()
    return [p for p in phrases if _phrase_hits(low, p)]


def _location_text(listing: Listing | dict[str, Any]) -> str:
    """The listing's own location field, as searchable text.

    The location boost must consider this, not only the description: a listing
    whose location field says "Bengaluru" but whose ad text never repeats the
    city would otherwise be scored as an unknown Indian city.
    """
    if isinstance(listing, Listing):
        return " ".join(listing.location or [])
    raw = listing.get("location")
    if isinstance(raw, str):
        try:
            import json
            parts = json.loads(raw)
        except (ValueError, TypeError):
            parts = [raw]
    else:
        parts = raw or []
    return " ".join(str(p) for p in parts)


def score_listing(listing: Listing | dict[str, Any], rubric: Rubric) -> Score:
    """Weight one listing that has already survived the hard rejects.

    Weights are additive and independent, exactly as docs/SCORING.md describes.
    A listing with no signal at all scores 0 and is still returned — it is not
    the scorer's job to hide it, only to rank it.
    """
    blob = _blob(listing)
    # Location and remote signals read the location field too: an alert or ATS
    # copy may carry the city only in the structured field, never in the text.
    where = f"{_location_text(listing)}\n{blob}"
    w = rubric.weights
    loc = rubric.location
    sal = _salary(listing)

    lid = (listing.id if isinstance(listing, Listing) else listing.get("id")) or ""
    components: dict[str, float] = {}
    reasons: list[str] = []

    # -- track match (first match in file order) --
    track_id, track_pat = route_track(blob, rubric)
    track = rubric.track_by_id(track_id) if track_id else None
    if track_pat:
        components["track_match"] = w.get("track_match", 3.0)
        reasons.append(f"{track_id} track ({track_pat})")

    # -- remote, and the top global-remote-to-India tier --
    remote_global = _signals(where, loc["boost_remote_global_india"])
    remote_india = _signals(where, loc["boost_remote_india"])
    remote_any = _signals(where, loc["boost_remote"])
    if remote_global:
        components["remote_global"] = w.get("remote_global", 3.0)
        reasons.append(f"global remote open to India ({remote_global[0]})")
    elif remote_india:
        # India-remote still clears the timezone trap; half the top weight.
        components["remote_global"] = w.get("remote_global", 3.0) * 0.5
        reasons.append(f"remote, India/IST-friendly ({remote_india[0]})")
    elif remote_any:
        components["remote_global"] = w.get("remote_global", 3.0) * 0.25
        reasons.append(f"remote/hybrid stated ({remote_any[0]})")

    # -- location --
    hub = _signals(where, loc["boost"])
    intl = _signals(where, loc["boost_international"])
    neutral = _signals(where, loc["neutral"])
    if hub:
        components["location"] = w.get("location", 2.5)
        reasons.append(f"India hub ({hub[0]})")
    elif intl:
        components["location"] = w.get("location", 2.5) * 0.5
        reasons.append(f"international market ({intl[0]})")
    elif remote_any or remote_global or remote_india:
        components["location"] = 0.0        # remote with no city penalty
    elif neutral:
        components["location"] = 0.0
    else:
        # another Indian city, with no remote escape: slight penalty
        components["location"] = -1.0
        reasons.append("other Indian city (relocation ask)")

    # -- balance signals --
    bal = _signals(blob, rubric.balance_signals)
    if bal:
        components["balance_signals"] = w.get("balance_signals", 2.0) * min(len(bal), 3) / 3
        reasons.append("balance signals (" + ", ".join(bal[:2]) + ")")

    # -- level match --
    lvl = _signals(blob, rubric.level_match)
    if lvl:
        components["level_match"] = w.get("level_match", 1.5)
        reasons.append(f"level matches ({lvl[0]})")

    # -- pay above floor --
    stated = sal.get("min")
    below = False
    if stated is not None:
        if stated >= rubric.pay_floor:
            components["pay_above_floor"] = w.get("pay_above_floor", 1.5)
            reasons.append(f"pay stated, at/above floor (₹{stated:,}/mo)")
        else:
            below = True
            reasons.append(f"pay stated BELOW floor (₹{stated:,}/mo)")

    # -- negative signals --
    neg = _signals(blob, rubric.negative_signals)
    if neg:
        components["negative_signals"] = w.get("negative_signals", -1.0) * min(len(neg), 3)
        reasons.append("negative signals (" + ", ".join(neg[:2]) + ")")

    total = round(sum(components.values()), 3)

    timing = classify_timing(listing, rubric)

    # -- verdict --
    if track and track.aspirational:
        verdict = "reach"
    elif stated is None:
        verdict = "flagged"           # survived, but a missing fact (D-002)
    else:
        verdict = "pursue"

    return Score(
        listing_id=str(lid),
        title=_title(listing),
        company=(listing.company if isinstance(listing, Listing) else listing.get("company")),
        url=(listing.url if isinstance(listing, Listing) else str(listing.get("url") or "")),
        source=(listing.source if isinstance(listing, Listing)
                else str(listing.get("source") or "")),
        track=track_id,
        aspirational=bool(track.aspirational) if track else False,
        total=total,
        components=components,
        reasons=reasons or ["no strong signals"],
        timing=timing,
        salary_stated=stated is not None,
        salary_below_floor=below,
        verdict=verdict,
    )


# ---------------------------------------------------------------- row -> Listing

def row_to_listing(row: dict[str, Any]) -> Listing:
    """Rebuild a Listing from a store row so `.salary` / `.experience` parse.

    The store persists salary_min/max separately, but the scorer wants the
    verbatim text re-parsed through the same helper the ingest used, so the two
    can never drift.
    """
    import json

    loc = row.get("location") or "[]"
    try:
        location = json.loads(loc) if isinstance(loc, str) else list(loc)
    except (ValueError, TypeError):
        location = []
    return Listing(
        title=row.get("title") or "",
        url=row.get("url") or "",
        source=row.get("source") or "",
        company=row.get("company"),
        location=location,
        salary_text=row.get("salary_text"),
        experience_text=row.get("experience_text"),
        description=row.get("description") or "",
        description_incomplete=bool(row.get("description_incomplete")),
        company_ats=row.get("company_ats"),
        first_seen=row.get("first_seen"),
        last_seen=row.get("last_seen"),
        id=row.get("id"),
    )
