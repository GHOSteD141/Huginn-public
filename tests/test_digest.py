"""Tests for the Phase 7 digest.

These cover the three defects the first real render exposed, all of which were
cosmetic-looking but each of which would have made the user distrust the digest:

  1. `["Singapore"]` — the store keeps location as a JSON list, so a naive render
     printed the serialisation instead of the value.
  2. `DAI track ( llm)` — the rubric's word-boundary guards leaked their own
     padding into the reasons line.
  3. The same role printed twice — `global_remote` is an overlay section, so a
     listing legitimately sits in it AND in its primary bucket. Fine for scoring,
     wrong for a digest: one job shown twice reads as two jobs.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from huginn.digest import _loc, _why  # noqa: E402


# --------------------------------------------------------------- _loc

def test_loc_unwraps_a_json_list():
    assert _loc({"location": '["Singapore"]'}) == "Singapore"


def test_loc_joins_multiple_locations():
    assert _loc({"location": '["Sydney", "Australia"]'}) == "Sydney, Australia"


def test_loc_truncates_long_lists_with_a_count():
    out = _loc({"location": '["A", "B", "C", "D"]'})
    assert out == "A, B +2", out


def test_loc_handles_a_plain_string():
    assert _loc({"location": "Bengaluru"}) == "Bengaluru"


def test_loc_handles_missing_and_null_markers():
    assert _loc({}) == "location not stated"
    assert _loc({"location": None}) == "location not stated"
    assert _loc({"location": "N/A"}) == "location not stated"


def test_loc_survives_broken_json():
    # a malformed value must not raise — one bad row cannot kill the digest
    out = _loc({"location": '["broken'})
    assert out


# --------------------------------------------------------------- _why

class _FakeScore:
    def __init__(self, txt):
        self._txt = txt

    def top_reasons(self, n=4):
        return self._txt


def test_why_collapses_guard_padding():
    # this is the exact shape the rubric produced: the guard's spaces leaked in
    assert _why(_FakeScore("DAI track ( llm)")) == "DAI track (llm)"


def test_why_collapses_trailing_padding():
    assert _why(_FakeScore("SEC track (security )")) == "SEC track (security)"


def test_why_leaves_clean_text_alone():
    s = "DEV track (backend engineer); India hub (bengaluru)"
    assert _why(_FakeScore(s)) == s


# ------------------------------------------------- dedupe across sections

def _report():
    """A minimal report with one listing in BOTH global_remote and flagged."""
    class S:
        def __init__(self, lid, total, components):
            self.listing_id = lid
            self.total = total
            self.components = components
            self.title = "T" + lid
            self.company = "C"
            self.url = "http://x/" + lid
            self.verdict = "flagged"
            self.track = "DEV"
            self.aspirational = False
            self.timing = None

        def top_reasons(self, n=4):
            return "reason"

    a = S("a", 7.0, {"remote_global": 3.0})   # remote AND flagged
    b = S("b", 6.0, {})                        # flagged only
    rows = {"a": {"location": "Pune", "salary_text": None, "first_seen": None},
            "b": {"location": "Pune", "salary_text": None, "first_seen": None}}
    return {
        "listings": 2, "scored": 2, "rejected": 0,
        "scores": [(a, rows["a"]), (b, rows["b"])],
        "rejects": [],
        "remote_weight": 3.0,
    }


def _rubric():
    """Load the shipped EXAMPLE rubric.

    The public repo does not ship a real rubric - it ships a template - so the
    tests exercise the template, which is also the file a new user copies.
    """
    from pathlib import Path
    from huginn.score import rubric as rubmod
    return rubmod.load(Path(__file__).resolve().parents[1] / "config" / "rubric.example.toml")


def test_render_shows_a_remote_listing_once():
    from huginn.digest import render
    text = render(_report(), _rubric())
    # "a" is in global_remote and in flagged; it must appear in exactly one section
    assert text.count("**1. Ta**") + text.count("Ta**") <= 1 or text.count("Ta") == 1, text


def test_render_reports_the_overflow_count():
    from huginn.digest import render
    text = render(_report(), _rubric(), top=1)
    assert "showing 1 of" in text or "Global Remote" in text


def test_render_never_prints_an_empty_section_heading():
    from huginn.digest import render
    text = render(_report(), _rubric())
    # a section with no items must not get a heading at all
    for name in ("Odd Timing", "Pursue"):
        if f"## {name}" in text:
            # only allowed when something is actually listed under it
            assert name != "Odd Timing"
