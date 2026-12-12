"""Phase 4 tests: the ATS poller, the resolver cache, and the target list.

Network-free by design. The fixtures under `tests/fixtures/ats/` are real
payloads captured from the live endpoints on 2026-11-21 and trimmed to two
jobs — so a schema change upstream shows up here as a failure rather than as
a silently empty board.

Two of the behaviours locked down below were live bugs found while building
this, not hypotheticals:

  * SmartRecruiters pages. A single fetch silently returns the first 100 roles
    (Swiggy had 175), and the result looks like a company with a small board.
  * Workable needs `?details=true`. Without it the endpoint returns metadata
    only and every description is empty — a board of titles.

Run:  uv run --with pytest --python 3.12 pytest tests/ -q
"""

from __future__ import annotations

import json
import sys
import urllib.error
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from huginn.ingest import ats as atsmod
from pathlib import Path

from huginn.ingest import targets as targetsmod

_EXAMPLE_TARGETS = (Path(__file__).resolve().parents[1]
                     / "config" / "targets.example.toml")
from huginn.ingest.targets import Target
from huginn.poll import needs_resolve
from huginn.store.store import (
    SCHEMA_VERSION,
    Listing,
    Store,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ats"


def fx(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.fixture()
def store(tmp_path):
    with Store(tmp_path / "test.db") as s:
        yield s


# --------------------------------------------------------------------------
# Fixtures are real payloads and must stay loadable
# --------------------------------------------------------------------------


class TestFixtures:
    @pytest.mark.parametrize("name", [
        "greenhouse_groww", "lever_cred", "ashby_atlan", "workable_blueground",
        "smartrecruiters_swiggy_list", "smartrecruiters_swiggy_detail",
    ])
    def test_fixture_is_valid_json(self, name):
        assert isinstance(fx(name), (dict, list))

    def test_meta_records_when_captured(self):
        meta = fx("_meta")
        assert meta["captured"] == "2026-11-21"


# --------------------------------------------------------------------------
# Normalisers, against real payloads
# --------------------------------------------------------------------------


class TestNormalisers:
    def test_greenhouse_extracts_full_description(self):
        rows = atsmod.NORMALISERS["greenhouse"](fx("greenhouse_groww"))
        assert rows, "normaliser returned nothing"
        r = rows[0]
        assert r["title"] and r["url"].startswith("http")
        assert len(r["description"]) > 500, "greenhouse should carry the ad text inline"
        assert r["location"]

    def test_lever_extracts_full_description(self):
        rows = atsmod.NORMALISERS["lever"](fx("lever_cred"))
        assert rows
        assert rows[0]["url"].startswith("http")
        # Lever carries the text inline, but individual postings vary in length
        # (some are stubs) and this fixture holds only the first two. Assert on
        # the board rather than on whichever job happens to be first.
        assert max(len(r["description"]) for r in rows) > 300

    def test_ashby_extracts_full_description(self):
        rows = atsmod.NORMALISERS["ashby"](fx("ashby_atlan"))
        assert rows
        assert len(rows[0]["description"]) > 500

    def test_workable_fixture_carries_description(self):
        """Guards the `?details=true` fix. Without it this is empty."""
        rows = atsmod.NORMALISERS["workable"](fx("workable_blueground"))
        assert rows
        assert len(rows[0]["description"]) > 200, (
            "workable returned no description — the endpoint has lost ?details=true"
        )

    def test_workable_reads_the_locations_list(self):
        """The flat city/state fields are often empty strings."""
        rows = atsmod.NORMALISERS["workable"](fx("workable_blueground"))
        assert rows[0]["location"], "location came back empty; `locations` was not used"

    def test_workable_endpoint_still_asks_for_details(self):
        assert "details=true" in atsmod.ATS_ENDPOINTS["workable"], (
            "dropping ?details=true silently empties every Workable description"
        )

    def test_workable_vendor_demo_board_is_refused(self):
        """Workable's own account is reachable through the customer endpoint.

        Measured: slug `1password` returns an account named "Workable" carrying
        the vendor's own marketing job. Uncaught, that lands in the digest under
        a real company's name — plausible-looking and wrong.
        """
        vendor_payload = {
            "name": "Workable",
            "description": "<p><strong>About Workable</strong></p>",
            "jobs": [{"title": "Regional Marketing Manager, Northern Europe",
                      "url": "https://apply.workable.com/j/DFE5C996FC",
                      "shortcode": "DFE5C996FC", "country": "United Kingdom"}],
        }
        assert atsmod.NORMALISERS["workable"](vendor_payload) == []

    def test_a_real_workable_account_is_not_refused(self):
        """The guard must key on the vendor's name, not on a shape."""
        payload = {"name": "Netguru", "jobs": [
            {"title": "Golang Developer", "url": "https://apply.workable.com/j/ABC",
             "shortcode": "ABC", "country": "Poland"}]}
        rows = atsmod.NORMALISERS["workable"](payload)
        assert len(rows) == 1 and rows[0]["title"] == "Golang Developer"

    def test_smartrecruiters_list_has_no_description(self):
        """Documents the quirk rather than pretending it does not exist."""
        rows = atsmod.NORMALISERS["smartrecruiters"](fx("smartrecruiters_swiggy_list"))
        assert rows
        assert all(r["description"] == "" for r in rows)

    def test_smartrecruiters_url_carries_the_company(self):
        """A bare id resolves to a company-less page and can collide."""
        rows = atsmod.NORMALISERS["smartrecruiters"](fx("smartrecruiters_swiggy_list"))
        assert all("/SWIGGY/" in r["url"] or "/Swiggy/" in r["url"] for r in rows), (
            f"url lacks the company segment: {rows[0]['url']}"
        )

    def test_every_normaliser_survives_junk(self):
        """Schema drift must degrade, not raise."""
        for name, fn in atsmod.NORMALISERS.items():
            for junk in (None, {}, {"jobs": "not a list"}, [], {"content": [None, 1, "x"]}):
                assert isinstance(fn(junk), list), f"{name} raised on {junk!r}"


# --------------------------------------------------------------------------
# Pagination — the bug that lost 75 of Swiggy's 175 roles
# --------------------------------------------------------------------------


class TestPagination:
    def test_smartrecruiters_follows_pages(self, monkeypatch):
        """Three pages of 2, totalFound 5: must collect 5, not 2."""
        pages = {
            0: {"content": [{"id": "1"}, {"id": "2"}], "totalFound": 5},
            2: {"content": [{"id": "3"}, {"id": "4"}], "totalFound": 5},
            4: {"content": [{"id": "5"}], "totalFound": 5},
            6: {"content": [], "totalFound": 5},
        }
        monkeypatch.setattr(atsmod, "PAGE_SIZE", 2)
        monkeypatch.setattr(atsmod, "PAGE_DELAY_S", 0)

        def fake_get(url):
            off = int(url.split("offset=")[1].split("&")[0])
            return pages.get(off, {"content": [], "totalFound": 5})

        monkeypatch.setattr(atsmod, "_get_json", fake_get)
        out = atsmod._fetch_smartrecruiters("whatever")
        assert out is not None
        assert len(out["content"]) == 5, f"collected {len(out['content'])} of 5"

    def test_absent_board_returns_none_not_a_partial(self, monkeypatch):
        monkeypatch.setattr(atsmod, "_get_json", lambda url: None)
        assert atsmod._fetch_smartrecruiters("nope") is None

    def test_zero_total_does_not_loop_forever(self, monkeypatch):
        calls = {"n": 0}

        def fake_get(url):
            calls["n"] += 1
            return {"content": [], "totalFound": 0}

        monkeypatch.setattr(atsmod, "PAGE_DELAY_S", 0)
        monkeypatch.setattr(atsmod, "_get_json", fake_get)
        out = atsmod._fetch_smartrecruiters("empty")
        assert out["content"] == []
        assert calls["n"] == 1, "should stop after an empty first page"

    def test_capped_at_max_pages(self, monkeypatch):
        """A board that always looks partial must not walk forever."""
        monkeypatch.setattr(atsmod, "PAGE_SIZE", 1)
        monkeypatch.setattr(atsmod, "MAX_PAGES", 3)
        monkeypatch.setattr(atsmod, "PAGE_DELAY_S", 0)
        monkeypatch.setattr(atsmod, "_get_json",
                            lambda url: {"content": [{"id": "x"}], "totalFound": 9999})
        out = atsmod._fetch_smartrecruiters("huge")
        assert len(out["content"]) == 3


# --------------------------------------------------------------------------
# The target list
# --------------------------------------------------------------------------


class TestTargets:
    def test_real_config_loads(self):
        t = targetsmod.load(_EXAMPLE_TARGETS)
        assert t.version >= 1
        assert t.companies, "the shipped target list is empty"
        assert all(c.slug for c in t.companies), "every target needs a slug"

    def test_every_resolved_target_names_a_known_ats(self):
        t = targetsmod.load(_EXAMPLE_TARGETS)
        for c in t.resolved:
            assert c.ats in atsmod.ATS_NAMES, f"{c.name} has unknown ats {c.ats!r}"

    def test_no_duplicate_slugs(self):
        t = targetsmod.load(_EXAMPLE_TARGETS)
        slugs = [c.slug for c in t.all]
        dupes = {s for s in slugs if slugs.count(s) > 1}
        assert not dupes, f"duplicate slugs would double-poll: {dupes}"

    def test_summary_counts_match(self):
        t = targetsmod.load(_EXAMPLE_TARGETS)
        s = t.summary()
        assert s["companies"] == len(t.companies)
        assert s["unresolved"] == len(t.unresolved)
        assert sum(v for k, v in s.items() if k not in ("companies", "unresolved")) == len(t.resolved)

    def test_parse_minimal(self):
        t = targetsmod.parse({"company": [{"name": "X", "slug": "x", "ats": "lever"}]})
        assert t.companies[0].ats == "lever"
        assert t.companies[0].track == ()

    def test_track_accepts_a_bare_string(self):
        t = targetsmod.parse({"company": [{"name": "X", "slug": "x", "track": "technical"}]})
        assert t.companies[0].track == ("technical",)

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            targetsmod.load(tmp_path / "nope.toml")

    def test_as_toml_round_trips(self):
        t = Target("Acme", "acme", "ashby", ("technical",), "india")
        text = targetsmod.as_toml(t)
        assert 'slug = "acme"' in text and 'ats = "ashby"' in text
        assert text.startswith("[[company]]")


# --------------------------------------------------------------------------
# The resolution cache, and when it must expire
# --------------------------------------------------------------------------


class TestResolveCache:
    def test_remember_then_read(self, store):
        store.remember_ats("acme", "lever", company="Acme", roles=7)
        assert store.ats_for("acme") == "lever"
        assert store.ats_entry("acme")["last_roles"] == 7

    def test_remember_is_an_upsert(self, store):
        store.remember_ats("acme", "lever", roles=1)
        store.remember_ats("acme", "ashby", roles=9)
        assert store.ats_for("acme") == "ashby"
        assert store.ats_entry("acme")["last_roles"] == 9
        assert store.stats()["ats_cached"] == 1

    def test_first_resolved_is_preserved(self, store):
        store.remember_ats("acme", "lever")
        first = store.ats_entry("acme")["first_resolved"]
        store.remember_ats("acme", "lever", roles=3)
        assert store.ats_entry("acme")["first_resolved"] == first

    def test_a_successful_resolve_clears_the_miss_streak(self, store):
        store.remember_ats("acme", "lever")
        store.note_ats_miss("acme")
        store.note_ats_miss("acme")
        assert store.ats_entry("acme")["miss_streak"] == 2
        store.remember_ats("acme", "lever", roles=4)
        assert store.ats_entry("acme")["miss_streak"] == 0

    def test_unresolved_is_recorded_with_its_misses(self, store):
        store.remember_ats("nope", None, company="Nope", misses=["greenhouse", "lever"])
        e = store.ats_entry("nope")
        assert e["ats"] is None
        assert json.loads(e["other_ats"]) == ["greenhouse", "lever"]
        assert store.stats()["ats_resolved"] == 0

    def test_forget_one_and_all(self, store):
        store.remember_ats("a", "lever")
        store.remember_ats("b", "ashby")
        assert store.forget_ats("a") == 1
        assert store.ats_for("a") is None
        assert store.forget_ats() == 1
        assert store.stats()["ats_cached"] == 0

    def test_survives_reopen(self, tmp_path):
        with Store(tmp_path / "x.db") as s:
            s.remember_ats("acme", "lever", roles=5)
        with Store(tmp_path / "x.db") as s:
            assert s.ats_for("acme") == "lever"
            assert s.ats_entry("acme")["last_roles"] == 5

    def test_schema_version_is_current(self, store):
        assert SCHEMA_VERSION == 2
        assert store.con.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "2"

    def test_a_v1_file_gains_the_table_in_place(self, tmp_path):
        """A store created before Phase 4 must gain ats_cache and keep its rows.

        The addition is additive by design: the table is created IF NOT EXISTS
        and nothing existing is rewritten, so an old file upgrades on open.
        """
        p = tmp_path / "old.db"
        with Store(p) as s:
            s.upsert(Listing(title="Old Role", url="https://e.com/1", source="test"))
            # Rewind to what a pre-Phase-4 file looked like.
            s.con.execute("DROP TABLE ats_cache")
            s.con.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
            s.con.commit()

        with Store(p) as s:
            assert s.count() == 1, "the upgrade lost listings"
            assert s.con.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
            s.remember_ats("acme", "lever")
            assert s.ats_for("acme") == "lever"


class TestNeedsResolve:
    def t(self, **kw):
        return Target(kw.pop("name", "Acme"), kw.pop("slug", "acme"), **kw)

    def test_config_wins_over_the_cache(self, store):
        store.remember_ats("acme", "ashby")
        assert needs_resolve(store, self.t(ats="lever")) is False

    def test_never_seen_needs_resolving(self, store):
        assert needs_resolve(store, self.t()) is True

    def test_freshly_resolved_is_used_from_cache(self, store):
        store.remember_ats("acme", "lever", roles=3)
        assert needs_resolve(store, self.t()) is False

    def test_stale_entry_is_re_resolved(self, store):
        store.remember_ats("acme", "lever", roles=3)
        store.con.execute("UPDATE ats_cache SET last_verified = '2020-01-01T00:00:00+00:00'")
        store.con.commit()
        assert needs_resolve(store, self.t()) is True

    def test_two_empty_polls_trigger_a_re_resolve(self, store):
        store.remember_ats("acme", "lever", roles=0)
        store.note_ats_miss("acme")
        assert needs_resolve(store, self.t()) is False, "one miss is just a quiet week"
        store.note_ats_miss("acme")
        assert needs_resolve(store, self.t()) is True, "two in a row may mean a move"

    def test_an_unresolved_target_is_not_re_probed_every_run(self, store):
        """Five wasted requests per company per run is the bug this guards."""
        store.remember_ats("acme", None, misses=list(atsmod.ATS_NAMES))
        assert needs_resolve(store, self.t()) is False

    def test_an_unresolved_target_is_retried_once_stale(self, store):
        store.remember_ats("acme", None, misses=list(atsmod.ATS_NAMES))
        store.con.execute("UPDATE ats_cache SET last_verified = '2020-01-01T00:00:00+00:00'")
        store.con.commit()
        assert needs_resolve(store, self.t()) is True


# --------------------------------------------------------------------------
# poll_target — storing, flagging, and idempotence
# --------------------------------------------------------------------------


class TestPollTarget:
    def _board(self, n=3, desc=True, incomplete=False):
        return atsmod.BoardResult("lever", "acme", True, listings=[
            Listing(title=f"Role {i}", url=f"https://jobs.lever.co/acme/{i}",
                    source="ats:lever", company="Acme", location=["Remote"],
                    description=("x" * 900) if desc else "",
                    description_incomplete=incomplete, company_ats="lever",
                    raw={"ats_job_id": str(i)})
            for i in range(n)
        ])

    def test_stores_every_listing(self, store, monkeypatch):
        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: self._board(3))
        from huginn.poll import poll_target
        r = poll_target(store, Target("Acme", "acme"), "lever")
        assert r["roles"] == 3 and r["new"] == 3
        assert store.count() == 3

    def test_a_second_poll_adds_nothing(self, store, monkeypatch):
        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: self._board(3))
        from huginn.poll import poll_target
        t = Target("Acme", "acme")
        poll_target(store, t, "lever")
        r2 = poll_target(store, t, "lever")
        assert r2["new"] == 0 and r2["updated"] == 3
        assert store.count() == 3, "re-poll duplicated listings"

    def test_an_empty_board_records_a_miss(self, store, monkeypatch):
        monkeypatch.setattr(atsmod, "fetch_board",
                            lambda *a, **k: atsmod.BoardResult("lever", "acme", True, listings=[]))
        from huginn.poll import poll_target
        poll_target(store, Target("Acme", "acme"), "lever")
        assert store.ats_entry("acme")["miss_streak"] == 1

    def test_a_successful_poll_clears_the_miss_streak(self, store, monkeypatch):
        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: self._board(1))
        from huginn.poll import poll_target
        store.remember_ats("acme", "lever")
        store.note_ats_miss("acme")
        poll_target(store, Target("Acme", "acme"), "lever")
        assert store.ats_entry("acme")["miss_streak"] == 0

    def test_detail_budget_is_respected(self, store, monkeypatch):
        """Never enrich a whole board: Swiggy alone would be 175 calls."""
        calls = {"n": 0}

        def fake_detail(ats, slug, job_id):
            calls["n"] += 1
            return "y" * 1200

        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: atsmod.BoardResult(
            "smartrecruiters", "acme", True, listings=[
                Listing(title=f"R{i}", url=f"https://jobs.smartrecruiters.com/Acme/{i}",
                        source="ats:smartrecruiters", description="",
                        description_incomplete=True, company_ats="smartrecruiters",
                        raw={"ats_job_id": str(i)})
                for i in range(10)]))
        monkeypatch.setattr(atsmod, "fetch_detail", fake_detail)
        monkeypatch.setattr(atsmod, "REQUEST_DELAY_S", 0)

        from huginn.poll import poll_target
        r = poll_target(store, Target("Acme", "acme"), "smartrecruiters", detail_budget=4)
        assert calls["n"] == 4, f"fetched {calls['n']} details for a budget of 4"
        assert r["details_fetched"] == 4
        enriched = store.con.execute(
            "SELECT COUNT(*) FROM listings WHERE description_incomplete = 0").fetchone()[0]
        assert enriched == 4

    def test_no_detail_calls_when_the_budget_is_zero(self, store, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("fetch_detail called with a zero budget")

        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: atsmod.BoardResult(
            "smartrecruiters", "acme", True, listings=[
                Listing(title="R", url="https://jobs.smartrecruiters.com/Acme/1",
                        source="ats:smartrecruiters", description="",
                        description_incomplete=True, company_ats="smartrecruiters",
                        raw={"ats_job_id": "1"})]))
        monkeypatch.setattr(atsmod, "fetch_detail", boom)
        from huginn.poll import poll_target
        r = poll_target(store, Target("Acme", "acme"), "smartrecruiters", detail_budget=0)
        assert r["details_fetched"] == 0


# --------------------------------------------------------------------------
# Throttling — a 429 is "we do not know", never "not on this ATS"
# --------------------------------------------------------------------------


class TestRateLimiting:
    """A 429 cached as 'unresolved' hides a company until the entry expires.

    Found by hitting the real Workable endpoint hard enough to be throttled.
    The failure mode is silent: the poller reports a clean run and the company
    is simply absent.
    """

    @staticmethod
    def _raise(code, msg="x"):
        def boom(req, timeout=None):
            raise urllib.error.HTTPError("http://x", code, msg, {}, None)
        return boom

    def test_429_raises_ratelimited(self, monkeypatch):
        monkeypatch.setattr(atsmod.urllib.request, "urlopen", self._raise(429, "slow down"))
        with pytest.raises(atsmod.RateLimited):
            atsmod._get_json("http://example.test")

    def test_429_is_not_swallowed_as_an_absent_board(self, monkeypatch):
        """The bug this whole class exists for."""
        monkeypatch.setattr(atsmod.urllib.request, "urlopen", self._raise(429))
        with pytest.raises(atsmod.RateLimited):
            atsmod._get_json("http://example.test")

    def test_404_still_means_absent(self, monkeypatch):
        monkeypatch.setattr(atsmod.urllib.request, "urlopen", self._raise(404))
        assert atsmod._get_json("http://example.test") is None

    def test_500_is_a_plain_error(self, monkeypatch):
        monkeypatch.setattr(atsmod.urllib.request, "urlopen", self._raise(500))
        with pytest.raises(atsmod.ATSError):
            atsmod._get_json("http://example.test")
        # and specifically not misread as throttling
        monkeypatch.setattr(atsmod.urllib.request, "urlopen", self._raise(500))
        with pytest.raises(atsmod.ATSError) as ei:
            atsmod._get_json("http://example.test")
        assert not isinstance(ei.value, atsmod.RateLimited)

    def test_fetch_board_flags_throttling(self, monkeypatch):
        monkeypatch.setattr(atsmod.urllib.request, "urlopen", self._raise(429))
        r = atsmod.fetch_board("lever", "acme")
        assert r.rate_limited is True
        assert r.found is False

    def test_a_throttled_board_records_no_miss(self, store, monkeypatch):
        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: atsmod.BoardResult(
            "lever", "acme", False, rate_limited=True, reason="HTTP 429"))
        from huginn.poll import poll_target
        r = poll_target(store, Target("Acme", "acme"), "lever")
        assert r["rate_limited"] is True
        assert store.ats_entry("acme") is None, "a throttle was recorded as a miss"

    def test_resolution_aborts_and_caches_nothing(self, store, monkeypatch):
        monkeypatch.setattr(atsmod, "fetch_board", lambda *a, **k: atsmod.BoardResult(
            "lever", "acme", False, rate_limited=True, reason="HTTP 429"))
        from huginn.poll import resolve
        with pytest.raises(atsmod.RateLimited):
            resolve(store, Target("Acme", "acme"), delay=0, verbose=False)
        assert store.ats_entry("acme") is None, (
            "a throttle was cached as 'unresolved' — this company would vanish "
            "from the digest until the entry expired"
        )

    def test_a_vector_for_throttling_is_documented(self):
        """Workable, measured. The default 1s delay is what keeps us under it."""
        assert atsmod.REQUEST_DELAY_S >= 1.0


# --------------------------------------------------------------------------
# There is no scraping code, and there must never be
# --------------------------------------------------------------------------


class TestNoScraping:
    def test_no_browser_or_html_scraper_imports(self):
        src = (REPO / "src" / "huginn" / "ingest" / "ats.py").read_text()
        for banned in ("selenium", "playwright", "BeautifulSoup", "requests_html",
                       "scrapy", "pyppeteer"):
            assert banned not in src, f"{banned} in the ingest layer is a scraping path"

    def test_only_known_ats_hosts_are_contacted(self):
        hosts = {u.split("/")[2] for u in atsmod.ATS_ENDPOINTS.values()}
        assert hosts == {"boards-api.greenhouse.io", "api.lever.co",
                         "api.ashbyhq.com", "apply.workable.com",
                         "api.smartrecruiters.com"}, f"unexpected host: {hosts}"
