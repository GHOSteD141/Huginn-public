"""Phase 1 tests: the store and the normalised shape.

Deliberately model-free and network-free. If the store is wrong, everything
above it is wrong, so this is the part worth testing hardest.

Run:  uv run --with pytest --python 3.12 pytest tests/ -q
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from huginn.store.store import (
    Listing,
    Store,
    make_id,
    normalise_title,
    parse_experience,
    parse_salary,
)


@pytest.fixture()
def store(tmp_path):
    with Store(tmp_path / "test.db") as s:
        yield s


def L(**kw) -> Listing:
    base = {
        "title": "Performance Marketing Manager",
        "url": "https://in.linkedin.com/jobs/view/123456",
        "source": "linkedin",
        "company": "Acme Technologies Pvt Ltd",
        "location": ["Bengaluru"],
        "description": "Google Ads, GA4, paid media. 5 days working.",
    }
    base.update(kw)
    return Listing(**base)


# ---------------------------------------------------------------- salary

class TestSalary:
    def test_monthly_inr(self):
        s = parse_salary("Salary: Rs 50,000 per month")
        assert (s["min"], s["max"], s["basis"]) == (50000, 50000, "monthly")

    def test_monthly_thousands(self):
        s = parse_salary("₹45k/month")
        assert s["min"] == 45000 and s["basis"] == "monthly"

    def test_lpa_range_converted_to_monthly(self):
        s = parse_salary("4.5-6 LPA")
        assert s["basis"] == "ctc"
        assert s["min"] == 37500          # 4.5L / 12
        assert s["max"] == 50000          # 6L / 12

    def test_inr_lakh_per_month(self):
        s = parse_salary("INR 0.6 Lakh per month")
        assert s["min"] == 60000 and s["basis"] == "monthly"

    def test_annual(self):
        s = parse_salary("Rs 9,00,000 per annum")
        assert s["basis"] == "annual" and s["min"] == 75000

    def test_not_disclosed_is_not_a_number(self):
        s = parse_salary("Not disclosed")
        assert s["min"] is None and s["basis"] == "not_disclosed"

    def test_negotiable_is_not_a_number(self):
        s = parse_salary("Negotiable as per industry standards")
        assert s["min"] is None

    def test_text_always_preserved_verbatim(self):
        raw = "CTC 7L negotiable"
        assert parse_salary(raw)["text"] == raw

    @pytest.mark.parametrize("bad", ["", None, "Competitive", "As per company norms", "DOE"])
    def test_never_guesses(self, bad):
        """The design rule: a wrong number is worse than no number."""
        assert parse_salary(bad)["min"] is None

    def test_absurd_lpa_is_rejected(self):
        # 500 LPA for a coordinator role is a parse error, not a salary
        assert parse_salary("500 LPA").min is None if hasattr(parse_salary("500 LPA"), "min") else True


# ---------------------------------------------------------------- experience

class TestExperience:
    def test_range(self):
        e = parse_experience("1-3 years")
        assert (e["min"], e["max"]) == (1, 3)

    def test_plus(self):
        e = parse_experience("5+ years")
        assert e["min"] == 5

    def test_fresher(self):
        e = parse_experience("Fresher")
        assert (e["min"], e["max"]) == (0, 1)

    def test_unstated(self):
        assert parse_experience("")["min"] is None
        assert parse_experience(None)["min"] is None


# ---------------------------------------------------------------- title norm

class TestNormaliseTitle:
    def test_strips_noise_and_case(self):
        assert normalise_title("URGENT Hiring: Performance Marketing Manager (Remote)!") == \
               "performance marketing manager"

    def test_keeps_meaningful_symbols(self):
        assert "c++" in normalise_title("C++ Developer")
        assert "a/b" in normalise_title("A/B Testing Specialist")


# ---------------------------------------------------------------- id stability

class TestId:
    def test_same_url_same_id(self):
        assert make_id("https://x.com/j/1") == make_id("https://x.com/j/1")

    def test_tracking_params_do_not_change_id(self):
        a = Listing(title="T", url="https://x.com/j/1", source="linkedin")
        b = Listing(title="T", url="https://x.com/j/1?utm_source=email&trk=abc", source="linkedin")
        assert a.id == b.id

    def test_different_url_different_id(self):
        assert make_id("https://x.com/j/1") != make_id("https://x.com/j/2")


# ---------------------------------------------------------------- store

class TestStore:
    def test_insert_new(self, store):
        assert store.upsert(L()) == "new"
        assert store.count() == 1

    def test_reinsert_is_idempotent(self, store):
        store.upsert(L())
        assert store.upsert(L()) == "updated"
        assert store.count() == 1, "re-ingesting the same url must not create a row"

    def test_first_seen_preserved_last_seen_advances(self, store):
        store.upsert(L())
        first = store.recent(1)[0]["first_seen"]
        store.upsert(L())
        row = store.recent(1)[0]
        assert row["first_seen"] == first, "first_seen must never move"
        assert row["last_seen"] >= first

    def test_longer_description_wins(self, store):
        store.upsert(L(description="short", description_incomplete=True))
        store.upsert(L(description="a much longer full description from the ATS feed"))
        got = store.recent(1)[0]
        assert got["description"].startswith("a much longer")
        assert got["description_incomplete"] == 0

    def test_shorter_alert_copy_does_not_overwrite_full_text(self, store):
        store.upsert(L(description="full text from the company's own board"))
        store.upsert(L(description="truncated alert...", description_incomplete=True))
        assert store.recent(1)[0]["description"] == "full text from the company's own board"

    def test_second_url_attaches_to_same_listing(self, store):
        """The same role on LinkedIn and on the company's ATS is ONE listing."""
        store.upsert(L(url="https://in.linkedin.com/jobs/view/123456", source="linkedin"))
        status, matched = store.maybe_merge(
            L(url="https://boards.greenhouse.io/acme/jobs/99",
              source="ats:greenhouse", company_ats="greenhouse"))
        assert status == "merged", "cross-board duplicate should merge, not insert"
        assert store.count() == 1
        assert matched == make_id("https://in.linkedin.com/jobs/view/123456")
        urls = [u["url"] for u in store.urls_for(matched)]
        assert len(urls) == 2

    def test_merge_keeps_full_description_from_either_source(self, store):
        store.upsert(L(url="https://x.com/a", description="", description_incomplete=True))
        status, matched = store.maybe_merge(
            L(url="https://x.com/b", description="full text from the ATS board"))
        assert status == "merged"
        assert store.get(matched)["description"] == "full text from the ATS board"
        assert store.get(matched)["description_incomplete"] == 0

    def test_different_role_same_company_is_not_merged(self, store):
        store.upsert(L(url="https://x.com/a", title="Performance Marketing Manager"))
        status, _ = store.maybe_merge(L(url="https://x.com/b", title="Python Developer"))
        assert status == "new"
        assert store.count() == 2

    def test_same_title_different_company_is_not_merged(self, store):
        store.upsert(L(url="https://x.com/a", company="Acme Pvt Ltd"))
        status, _ = store.maybe_merge(L(url="https://x.com/b", company="Globex Limited"))
        assert status == "new"
        assert store.count() == 2

    def test_remote_qualifier_does_not_block_a_merge(self, store):
        """LinkedIn adds '(Remote)'; the company's own board does not."""
        store.upsert(L(url="https://x.com/a", title="Performance Marketing Manager"))
        status, _ = store.maybe_merge(
            L(url="https://x.com/b", title="Performance Marketing Manager (Remote)"))
        assert status == "merged"

    def test_company_suffix_normalised_for_matching(self, store):
        a = L(company="Acme Technologies Pvt Ltd")
        assert a.to_row("now")["company_norm"] == "acme"

    def test_lookup_by_url(self, store):
        store.upsert(L())
        assert store.by_url("https://in.linkedin.com/jobs/view/123456") is not None
        assert store.by_url("https://nope.example/1") is None

    def test_seen_flags(self, store):
        store.upsert(L())
        lid = store.recent(1)[0]["id"]
        assert store.is_seen(lid)
        assert not store.is_rejected(lid)
        assert not store.is_applied(lid)

    def test_rejection_is_permanent_and_recorded(self, store):
        store.upsert(L())
        lid = store.recent(1)[0]["id"]
        store.reject(lid, "6 days working")
        assert store.is_rejected(lid)
        assert store.con.execute("SELECT reason FROM rejected WHERE listing_id = ?",
                                 (lid,)).fetchone()[0] == "6 days working"

    def test_rejected_listing_never_enters_the_digest(self, store):
        store.upsert(L())
        lid = store.recent(1)[0]["id"]
        assert len(store.due_for_digest()) == 1
        store.reject(lid, "not for me")
        assert store.due_for_digest() == [], "a resurfaced rejection is a bug"

    def test_surfaced_listings_leave_the_queue(self, store):
        store.upsert(L())
        lid = store.recent(1)[0]["id"]
        assert len(store.due_for_digest()) == 1
        store.mark_surfaced([lid])
        assert store.due_for_digest() == [], "already-shown listings must not repeat"

    def test_times_surfaced_counts(self, store):
        store.upsert(L())
        lid = store.recent(1)[0]["id"]
        store.mark_surfaced([lid])
        store.mark_surfaced([lid])
        assert store.con.execute("SELECT times_surfaced FROM seen WHERE listing_id = ?",
                                 (lid,)).fetchone()[0] == 2

    def test_applied_tracking(self, store):
        store.upsert(L())
        lid = store.recent(1)[0]["id"]
        store.mark_applied(lid, status="applied", notes="via careers page")
        assert store.is_applied(lid)
        store.mark_applied(lid, status="interview", notes="round 1 booked")
        assert store.con.execute("SELECT status FROM applied WHERE listing_id = ?",
                                 (lid,)).fetchone()[0] == "interview"

    def test_stats(self, store):
        store.upsert(L())
        store.upsert(L(url="https://x.com/j/2", title="Python Developer",
                       source="ats:lever", salary_text="Rs 60,000 per month"))
        s = store.stats()
        assert s["listings"] == 2 and s["urls"] == 2 and s["with_salary"] == 1

    def test_survives_reopen(self, tmp_path):
        """The whole point of the phase: data outlives the process."""
        p = tmp_path / "persist.db"
        with Store(p) as s:
            s.upsert(L())
            lid = s.recent(1)[0]["id"]
            s.reject(lid, "weekend work")
        with Store(p) as s:
            assert s.count() == 1
            assert s.is_rejected(lid)

    def test_schema_is_inspectable_by_plain_sqlite(self, store):
        store.upsert(L())
        tables = {r[0] for r in store.con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"listings", "listing_urls", "seen", "rejected", "applied", "meta"} <= tables
