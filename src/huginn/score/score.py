"""Phase 6 — the scoring CLI.

    python -m huginn.score.score                 # score every listing, print digest
    python -m huginn.score.score --limit 200     # smoke test on the newest 200
    python -m huginn.score.score --top 10        # show 10 per digest section
    python -m huginn.score.score --rejected      # list the rejects too
    python -m huginn.score.score --dry-run       # score, print, write nothing
    python -m huginn.score.score --section pursue  # one section only

Reads `config/rubric.toml` (stdlib `tomllib`; see docs/DECISIONS.md D-011).

Two writes happen on a normal run, and both are idempotent:
  * survivors get `track`, `score`, `verdict` and `reasons` written back
  * rejects are recorded in the store's `rejected` table, permanently

The digest is printed as the deliverable — a score alone is not, because a score
the user cannot interrogate is one the user will not trust.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from huginn.score import rubric as rubmod
from huginn.score.scoring import (
    Score,
    classify_timing,
    reject_for,
    row_to_listing,
    score_listing,
)
from huginn.store.store import Store

# section name -> predicate over a Score
SECTION_ORDER = ("pursue", "reach", "global_remote", "odd_timing", "flagged")


def _row_is_reachable(score: Score) -> bool:
    return bool(score.timing and score.timing.flag in
                ("australian", "too_early", "too_late"))


def section_of(score: Score, row: dict[str, Any]) -> str:
    """Which digest bucket this listing belongs in.

    `pursue`  — non-aspirational track, pay stated
    `reach`   — aspirational track (DevOps/GCP); never "apply now"
    `flagged` — survived, but a fact is missing (usually salary; D-002)
    """
    if _row_is_reachable(score):
        return "odd_timing"
    if score.aspirational:
        return "reach"
    if score.verdict == "flagged":
        return "flagged"
    return "pursue"


def run(db: str | Path, rubric_path: str | Path = rubmod.DEFAULT_PATH, *,
        limit: int | None = None, top: int | None = None,
        dry_run: bool = False, show_rejected: int = 0,
        section: str | None = None, quiet: bool = False) -> dict[str, Any]:
    """Score the whole store and print the digest. Returns a report dict."""
    rubric = rubmod.load(rubric_path)

    with Store(db) as store:
        rows = [dict(r) for r in store.con.execute(
            "SELECT * FROM listings ORDER BY first_seen DESC"
            + (f" LIMIT {int(limit)}" if limit else ""))]
        already_rejected = {r[0] for r in store.con.execute(
            "SELECT listing_id FROM rejected")}

        scored: list[tuple[Score, dict[str, Any]]] = []
        rejects: list[tuple[Score, dict[str, Any], Any]] = []
        timing_counts: dict[str, int] = {}

        for row in rows:
            listing = row_to_listing(row)
            verdict = classify_timing(listing, rubric)
            timing_counts[verdict.flag] = timing_counts.get(verdict.flag, 0) + 1

            r = reject_for(listing, rubric)
            base = Score(
                listing_id=listing.id or "",
                title=listing.title,
                company=listing.company,
                url=listing.url,
                source=listing.source,
                track=None, aspirational=False, total=0.0,
                timing=verdict,
            )
            if r is not None:
                rejects.append((base, row, r))
                continue
            scored.append((score_listing(listing, rubric), row))

        scored.sort(key=lambda sr: sr[0].total, reverse=True)

        # -- persist --
        if not dry_run:
            for s, _row in scored:
                store.con.execute(
                    "UPDATE listings SET track = ?, score = ?, verdict = ?, reasons = ? "
                    "WHERE id = ?",
                    (s.track, s.total, s.verdict, json.dumps(s.reasons), s.listing_id),
                )
            if rubric.digest.get("dedupe_rejected", True):
                for _s, _row, r in rejects:
                    # R13 rejects a job FAMILY, not a hard constraint, so those
                    # listings are shelved to `idea` instead of being discarded, so they
                    # can be reviewed later.
                    if r.rule == "R13":
                        store.shelve_idea(_s.listing_id, r.reason)
                    else:
                        store.reject(_s.listing_id, r.reason)
            store.con.commit()

        # -- assemble the digest --
        sections: dict[str, list[tuple[Score, dict[str, Any]]]] = \
            {name: [] for name in SECTION_ORDER}
        for s, row in scored:
            sections[section_of(s, row)].append((s, row))

        # `global_remote` is an OVERLAY, not an exclusive bucket: the rubric
        # lists it as a section the user wants to see at the top, so a listing can
        # appear both here and in its primary section (pursue/flagged/reach).
        top_remote_weight = rubric.weights.get("remote_global", 3.0)
        sections["global_remote"] = [
            (s, row) for s, row in scored
            if s.components.get("remote_global") == top_remote_weight
        ]

        caps = {
            "pursue": rubric.digest.get("max_pursue", 10),
            "reach": rubric.digest.get("max_reach", 5),
            "flagged": rubric.digest.get("max_flagged", 5),
            "odd_timing": rubric.digest.get("max_odd_timing", 10),
            "global_remote": rubric.digest.get("max_pursue", 10),
        }
        want = int(top) if top is not None else None

        if not quiet:
            _print_report(rubric, len(rows), scored, rejects, timing_counts)
            for name in SECTION_ORDER:
                if section and name != section:
                    continue
                cut = want if want is not None else caps.get(name, 10)
                _print_section(name, sections[name][:cut], rubric)
            if show_rejected and rejects:
                print(f"\n  --- rejected ({len(rejects)} of {len(rows)}) --- first "
                      f"{show_rejected}:")
                for s, _row, r in rejects[:show_rejected]:
                    print(f"    {r.reason:<58} {s.title[:50]} — {s.company or '?'}")

        return {
            "listings": len(rows),
            "scored": len(scored),
            "rejected": len(rejects),
            "already_rejected": len(already_rejected),
            "timing": timing_counts,
            "sections": {k: len(v) for k, v in sections.items()},
            "scores": scored,
            "rejects": rejects,
        }


def _print_report(rubric: rubmod.Rubric, total: int, scored, rejects,
                  timing_counts: dict[str, int]) -> None:
    print(f"  rubric v{rubric.version} (updated {rubric.updated}) — "
          f"{len(rubric.reject)} reject rules, {len(rubric.tracks)} tracks\n")
    print(f"  listings        : {total}")
    print(f"  rejected        : {len(rejects)}  ({_pct(len(rejects), total)})")
    print(f"  scored          : {len(scored)}")
    print("\n  --- rejects by rule ---")
    by_rule: dict[str, int] = {}
    for _s, _row, r in rejects:
        by_rule[r.rule] = by_rule.get(r.rule, 0) + 1
    for rule in rubric.reject:
        n = by_rule.get(rule.id, 0)
        if n:
            print(f"    {rule.id:<4} {rule.name:<32} {n}")
    print("\n  --- timing classification (flags, never rejects) ---")
    for flag, n in sorted(timing_counts.items(), key=lambda kv: -kv[1]):
        print(f"    {flag:<12} {n}")
    print()


def _print_section(name: str, items, rubric: rubmod.Rubric) -> None:
    if not items:
        return
    print(f"  ================ {name.upper()} ({len(items)}) ================")
    for rank, (s, _row) in enumerate(items, 1):
        timing = f"  [{s.timing.flag}]" if s.timing else ""
        print(f"  {rank:>2}. {s.total:>5.2f}  {s.title[:64]} — {s.company or '?'}"
              f"{timing}")
        print(f"        {s.url}")
        if rubric.digest.get("include_reasons", True):
            print(f"        WHY: {s.top_reasons(4)}")
    print()


def _pct(n: int, total: int) -> str:
    return f"{100 * n / total:.0f}%" if total else "0%"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="huginn.score",
        description="Apply the rubric to every stored listing (Phase 6).",
    )
    ap.add_argument("--db", default="data/huginn.db", help="store path")
    ap.add_argument("--rubric", default=str(rubmod.DEFAULT_PATH), help="rubric path")
    ap.add_argument("--limit", type=int, default=None,
                    help="score at most N listings (newest first)")
    ap.add_argument("--top", type=int, default=None,
                    help="show at most N per digest section (default: the config cap)")
    ap.add_argument("--section", default=None, choices=SECTION_ORDER,
                    help="print one digest section only")
    ap.add_argument("--rejected", type=int, nargs="?", const=20, default=0,
                    metavar="N", help="also list up to N rejects (default 20)")
    ap.add_argument("--dry-run", action="store_true",
                    help="score and print, but write nothing back to the store")
    ap.add_argument("--quiet", action="store_true", help="no digest output")
    args = ap.parse_args(argv)

    run(args.db, args.rubric, limit=args.limit, top=args.top,
        dry_run=args.dry_run, show_rejected=args.rejected,
        section=args.section, quiet=args.quiet)
    return 0


if __name__ == "__main__":
    sys.exit(main())
