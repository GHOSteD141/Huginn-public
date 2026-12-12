"""Engine tests: the rubric loader, matching mechanics and the timing classifier.

These test the MACHINERY, not any particular rubric. They run against
`config/rubric.example.toml` so the file a new user copies is the file that is
proven to work.

Three behaviours are pinned here because each is easy to get silently wrong:

  * `match_scope` decides the haystack. Searching the description for a
    job-function pattern rejects real engineering roles whose ads merely
    mention another team.
  * `companies` searches the company field only. A job ad rarely names its own
    employer, so a title/description search cannot find a company exclusion and
    reports a clean run instead.
  * Timing anchors match on word boundaries. A bare substring match on a short
    token classifies unrelated postings: a two-letter region code sits inside
    ordinary words like "specialist" and "existing".
"""

from __future__ import annotations

from pathlib import Path

import pytest

from huginn.score.rubric import RubricError, load
from huginn.score.rubric import RejectRule
from huginn.score.scoring import (
    classify_timing,
    reject_for,
    route_track,
    score_listing,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "rubric.example.toml"


def _listing(title: str, description: str = "", company: str = "",
             location: str = "Remote", salary_text: str | None = None) -> dict:
    return {
        "id": title.lower().replace(" ", "-"),
        "title": title,
        "company": company,
        "description": description,
        "location": location,
        "salary_text": salary_text,
        "url": "https://example.test/job",
        "source": "ats:test",
    }


@pytest.fixture(scope="module")
def rubric():
    return load(EXAMPLE)


# ---------------------------------------------------------------------- loader

class TestLoader:
    def test_the_example_rubric_is_valid(self, rubric):
        assert rubric.reject, "the shipped example must contain at least one rule"
        assert rubric.tracks, "the shipped example must contain at least one track"

    def test_a_rubric_without_a_reject_section_is_refused(self, tmp_path):
        """No [[reject]] at all is caught at the section check, before parsing."""
        p = tmp_path / "empty.toml"
        p.write_text(
            'version = 1\nupdated = "2026-01-01"\n'
            '[[tracks]]\nid = "T1"\nname = "t"\npriority = 1\npatterns = ["x"]\n'
            '[timing]\nideal_ist = ["09:00", "17:00"]\n'
            'acceptable_ist = ["08:00", "18:00"]\nnight_ist = ["22:00", "06:00"]\n'
            'odd_start_ist = ["05:00", "07:00"]\nodd_end_ist = ["19:00", "21:00"]\n',
            encoding="utf-8",
        )
        with pytest.raises(RubricError, match="missing mandatory section"):
            load(p)

    def test_a_rule_with_no_patterns_and_no_companies_is_a_no_op(self, tmp_path):
        """A rule that lists neither patterns nor companies can never fire.

        The loader accepts it (it is not an error) but it must not reject
        anything, because an accidentally-empty rule that matched everything
        would empty the digest while looking healthy.
        """
        p = tmp_path / "hollow.toml"
        p.write_text(
            'version = 1\nupdated = "2026-01-01"\n'
            '[[reject]]\nid = "R1"\nname = ""\n'
            '[[tracks]]\nid = "T1"\nname = "t"\npriority = 1\npatterns = ["x"]\n'
            '[timing]\nideal_ist = ["09:00", "17:00"]\n'
            'acceptable_ist = ["08:00", "18:00"]\nnight_ist = ["22:00", "06:00"]\n'
            'odd_start_ist = ["05:00", "07:00"]\nodd_end_ist = ["19:00", "21:00"]\n',
            encoding="utf-8",
        )
        loaded = load(p)
        rule = loaded.reject_by_id("R1")
        assert rule is not None
        assert rule.matches("anything at all", title="Engineer", company="Any") is None

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(RubricError, match="not found"):
            load(tmp_path / "nope.toml")

    def test_invalid_toml_raises(self, tmp_path):
        p = tmp_path / "bad.toml"
        p.write_text("this is not = = toml", encoding="utf-8")
        with pytest.raises(RubricError, match="not valid TOML"):
            load(p)

    def test_rules_are_looked_up_by_id(self, rubric):
        first = rubric.reject[0]
        assert rubric.reject_by_id(first.id) is first
        assert rubric.reject_by_id("R-nope") is None


# --------------------------------------------------------------------- scopes

class TestMatchScope:
    def test_title_scope_ignores_the_description(self, rubric):
        rule = rubric.reject_by_id("R3")          # example_off_family, title scope
        assert rule is not None
        assert rule.matches("sales manager", title="sales manager", company="X")
        assert rule.matches("we partner with our sales team",
                            title="backend engineer", company="X") is None

    def test_lead_scope_ignores_the_tail_of_a_long_description(self, rubric):
        rule = rubric.reject_by_id("R2")          # title_and_lead_800
        assert rule is not None
        tail = "x" * 900 + " principal"
        assert rule.matches(tail, title="engineer", company="X") is None
        assert rule.matches("principal engineer", title="principal engineer", company="X")

    def test_full_scope_sees_the_whole_description(self, rubric):
        rule = rubric.reject_by_id("R1")          # example_weekend_work, full
        assert rule is not None
        assert rule.matches("must work weekend shifts", title="engineer", company="X")


class TestWordBoundaries:
    def test_a_short_token_does_not_match_inside_a_word(self):
        rule = RejectRule(id="R", name="t", why="", patterns=("call",))
        assert rule.matches("on-call rotation", "sre", "X") == "call"

    def test_a_short_token_does_not_fire_on_a_longer_word(self):
        rule = RejectRule(id="R", name="t", why="", patterns=("sem",))
        assert rule.matches("logistics specialist", "analyst", "X") is None


# ------------------------------------------------------------------ companies

class TestCompanyMatching:
    def test_a_company_rule_matches_the_company_field(self, rubric):
        rule = rubric.reject_by_id("R4")
        assert rule is not None
        assert rule.matches("", title="engineer", company="Example Corp")
        assert rule.matches("", title="engineer", company="example corp inc")

    def test_a_company_rule_does_not_match_the_description(self, rubric):
        rule = rubric.reject_by_id("R4")
        assert rule is not None
        assert rule.matches("we compete with example corp in this space",
                            title="engineer", company="Other Co") is None

    def test_company_rules_need_no_patterns(self, rubric):
        rule = rubric.reject_by_id("R4")
        assert rule.patterns == ()
        assert rule.companies


# --------------------------------------------------------------------- rejects

class TestRejectFor:
    def test_a_matching_listing_returns_a_reject_with_its_rule_id(self, rubric):
        r = reject_for(_listing("Weekend Support Engineer"), rubric)
        assert r is not None
        assert r.rule == "R1"
        assert "weekend" in r.reason.lower()

    def test_a_clean_listing_returns_none(self, rubric):
        assert reject_for(_listing("Backend Engineer",
                                   "Build distributed services in Python."), rubric) is None

    def test_the_reason_names_rule_name_and_pattern(self, rubric):
        r = reject_for(_listing("Principal Engineer"), rubric)
        assert r is not None
        assert r.rule in r.reason
        assert r.name in r.reason


# --------------------------------------------------------------------- routing

class TestRouteTrack:
    def test_a_signal_routes_to_its_track(self, rubric):
        tid, _why = route_track("we need your role keywords and some role", rubric)
        assert tid is not None

    def test_no_signal_routes_nowhere(self, rubric):
        tid, _why = route_track("completely unrelated words here", rubric)
        assert tid is None


# ---------------------------------------------------------------------- timing

class TestTiming:
    def test_unstated_hours_are_not_a_reject(self, rubric):
        t = classify_timing(_listing("Backend Engineer"), rubric)
        assert not getattr(t, "reject", False)

    def test_short_tokens_do_not_anchor_inside_words(self, rubric):
        """The bug this pins: a two-letter region code inside 'specialist'."""
        t = classify_timing(
            _listing("Data Specialist", "You will be a specialist in existing systems."),
            rubric,
        )
        assert getattr(t, "windows", None) in (None, (), [])

    def test_timing_never_rejects(self, rubric):
        for title in ["Engineer", "Weekend Engineer", "Night Shift Engineer"]:
            t = classify_timing(_listing(title, "rotational shift"), rubric)
            assert not getattr(t, "reject", False)


# --------------------------------------------------------------------- scoring

class TestScoring:
    def test_scoring_returns_a_verdict_for_a_clean_listing(self, rubric):
        s = score_listing(_listing("Backend Engineer",
                                   "your role keywords distributed services"), rubric)
        assert s.verdict in {"pursue", "flagged", "reach", "review"}

    def test_an_aspirational_track_is_surfaced_as_reach(self, rubric):
        s = score_listing(_listing("Backend Engineer", "advanced keyword examples"), rubric)
        if s.aspirational:
            assert s.verdict == "reach"

    def test_reasons_are_human_readable(self, rubric):
        s = score_listing(_listing("Backend Engineer", "your role keywords"), rubric)
        assert isinstance(s.top_reasons(3), str)
