"""The rubric, loaded from TOML with the stdlib `tomllib`.

`config/rubric.toml` is the hand-edited source of truth for every filtering and
ranking rule. It was migrated from `config/rubric.yaml` on 2026-11-23: there is
no YAML parser in this project (pyyaml is not installed and D-010 forbids adding
one), and a hand-rolled YAML parser would be fragile for a file this size. TOML
carries the same nested data and is read by Python 3.11+'s stdlib `tomllib`.

The shape parsed here mirrors the file one-for-one. Nothing is inferred and
nothing is defaulted silently: a missing mandatory key raises, because a rubric
that quietly loses its reject list would let the whole job market through.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# src/huginn/score/rubric.py -> parents[3] is the directory holding config/.
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PATH = REPO_ROOT / "config" / "rubric.toml"


class RubricError(RuntimeError):
    """The rubric file is missing or malformed. Never swallowed."""


@dataclass(frozen=True)
class RejectRule:
    """One hard-reject group. Matching ANY pattern drops the listing outright.

    Two haystacks, because they answer different questions. `patterns` search the
    title + description, which is what most rules want. `companies` search the
    COMPANY NAME only, and exist because the posting text never reliably names the
    employer: a Palantir ad does not say "Palantir" in its body, so a title and
    description search cannot find it. Without this a company exclusion is
    silently ineffective — it would match nothing and report a clean run.
    """

    id: str
    name: str
    why: str
    patterns: tuple[str, ...] = ()
    companies: tuple[str, ...] = ()
    match_scope: str = "full"          # "full" | "title_and_lead_800" | "title"

    def matches(self, haystack: str, title: str = "", company: str = "") -> str | None:
        """Return the first pattern that fires, or None.

        Matching is case-insensitive substring search. The scope decides the
        haystack, and picking the wrong one produces silent false positives:

          "full"                — whole title + description. Default.
          "title_and_lead_800"  — title + first 800 chars. R5 uses this because the
                                  whole-posting version matched "5+ years" 426
                                  times, every one in boilerplate.
          "title"               — the title ONLY. For patterns that name a job
                                  function rather than describe a technology.
                                  R11 needs this: its patterns are job titles, and
                                  searching the description rejected a real
                                  "Security Engineer" whose ad said "partner with
                                  our Solutions Architect".
        """
        if self.companies:
            low_co = (company or "").lower()
            if low_co:
                for c in self.companies:
                    if c.lower() in low_co:
                        return c
        if self.match_scope == "title":
            scope = title
        elif self.match_scope == "title_and_lead_800":
            scope = f"{title}\n{haystack[:800]}"
        else:
            scope = haystack
        low = scope.lower()
        for p in self.patterns:
            if p.lower() in low:
                return p
        return None


@dataclass(frozen=True)
class Track:
    """One target lane. `aspirational` tracks are surfaced as reach, never pursue."""

    id: str
    name: str
    priority: str
    aspirational: bool
    note: str
    patterns: tuple[str, ...]

    def matches(self, haystack: str) -> str | None:
        low = haystack.lower()
        for p in self.patterns:
            if p.lower() in low:
                return p
        return None


@dataclass(frozen=True)
class Timing:
    """The timing classifier. FLAGS, never rejects."""

    ideal_ist: tuple[str, str]
    acceptable_ist: tuple[str, str]
    night_ist: tuple[str, str]
    odd_start_ist: tuple[str, str]
    odd_end_ist: tuple[str, str]
    odd_timing_action: str
    timezone_anchors: dict[str, tuple[str, ...]]
    flags: dict[str, str]


@dataclass(frozen=True)
class Rubric:
    version: int
    updated: str
    reject: tuple[RejectRule, ...]
    reject_exceptions: dict[str, str]
    pay: dict[str, Any]
    tracks: tuple[Track, ...]
    weights: dict[str, float]
    location: dict[str, Any]
    balance_signals: tuple[str, ...]
    level_match: tuple[str, ...]
    negative_signals: tuple[str, ...]
    digest: dict[str, Any]
    timing: Timing
    _track_by_id: dict[str, Track] = field(default_factory=dict, repr=False)

    # -- convenience -------------------------------------------------------

    def reject_by_id(self, rule_id: str) -> RejectRule | None:
        return next((r for r in self.reject if r.id == rule_id), None)

    def track_by_id(self, track_id: str) -> Track | None:
        return next((t for t in self.tracks if t.id == track_id), None)

    @property
    def pay_floor(self) -> int:
        return int(self.pay.get("floor_monthly_inr", 50_000))


def _as_tuple(v: Any) -> tuple[str, ...]:
    if v is None:
        return ()
    if isinstance(v, str):
        return (v,)
    return tuple(str(x) for x in v)


def _pair(v: Any, key: str) -> tuple[str, str]:
    if not (isinstance(v, (list, tuple)) and len(v) == 2):
        raise RubricError(f"timing.{key} must be a [start, end] pair, got {v!r}")
    return (str(v[0]), str(v[1]))


def parse(data: dict[str, Any]) -> Rubric:
    """Build a Rubric from a parsed TOML document."""
    try:
        reject_rows = data["reject"]
        track_rows = data["tracks"]
        timing = data["timing"]
    except KeyError as e:                       # pragma: no cover - defensive
        raise RubricError(f"rubric is missing mandatory section {e}") from e

    reject = tuple(
        RejectRule(
            id=str(r["id"]),
            name=str(r["name"]),
            why=str(r.get("why", "")),
            patterns=_as_tuple(r.get("patterns")),
            companies=_as_tuple(r.get("companies")),
            match_scope=str(r.get("match_scope", "full")),
        )
        for r in reject_rows
    )
    if not reject:
        raise RubricError("rubric has no hard-reject rules — everything would pass")

    tracks = tuple(
        Track(
            id=str(t["id"]),
            name=str(t["name"]),
            priority=str(t.get("priority", "normal")),
            aspirational=bool(t.get("aspirational", False)),
            note=str(t.get("note", "")),
            patterns=_as_tuple(t.get("patterns")),
        )
        for t in track_rows
    )
    if not tracks:
        raise RubricError("rubric has no tracks — nothing could be routed")

    loc = data.get("location", {})
    tim = Timing(
        ideal_ist=_pair(timing["ideal_ist"], "ideal_ist"),
        acceptable_ist=_pair(timing["acceptable_ist"], "acceptable_ist"),
        night_ist=_pair(timing["night_ist"], "night_ist"),
        odd_start_ist=_pair(timing["odd_start_ist"], "odd_start_ist"),
        odd_end_ist=_pair(timing["odd_end_ist"], "odd_end_ist"),
        odd_timing_action=str(timing.get("odd_timing_action", "keep_and_label")),
        timezone_anchors={k: _as_tuple(v)
                          for k, v in timing.get("timezone_anchors", {}).items()},
        flags={k: str(v) for k, v in timing.get("flags", {}).items()},
    )

    return Rubric(
        version=int(data.get("version", 1)),
        updated=str(data.get("updated", "")),
        reject=reject,
        reject_exceptions={str(k): str(v)
                           for k, v in data.get("reject_exceptions", {}).items()},
        pay=dict(data.get("pay", {})),
        tracks=tracks,
        weights={k: float(v) for k, v in data.get("weights", {}).items()},
        location={
            "boost": _as_tuple(loc.get("boost")),
            "boost_international": _as_tuple(loc.get("boost_international")),
            "boost_remote": _as_tuple(loc.get("boost_remote")),
            "boost_remote_global_india": _as_tuple(loc.get("boost_remote_global_india")),
            "boost_remote_india": _as_tuple(loc.get("boost_remote_india")),
            "neutral": _as_tuple(loc.get("neutral")),
            "slight_penalty": str(loc.get("slight_penalty", "any other indian city")),
        },
        balance_signals=_as_tuple(data.get("balance_signals")),
        level_match=_as_tuple(data.get("level_match")),
        negative_signals=_as_tuple(data.get("negative_signals")),
        digest=dict(data.get("digest", {})),
        timing=tim,
    )


def load(path: str | Path = DEFAULT_PATH) -> Rubric:
    """Read and parse the rubric. Raises rather than degrading."""
    p = Path(path)
    if not p.exists():
        raise RubricError(f"rubric not found: {p}")
    with p.open("rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise RubricError(f"rubric is not valid TOML: {e}") from e
    return parse(data)
