"""Phase 4 — poll the target list over the ATS public feeds.

Read-only by construction: these are the endpoints each company's own careers
page reads. Nothing here logs in, submits, or contacts anyone. See docs/SOURCES.md.

    python -m huginn.poll                    # poll every resolved target
    python -m huginn.poll --resolve-only     # probe the unresolved ones
    python -m huginn.poll --limit 5          # smoke test
    python -m huginn.poll --details 25       # enrich N metadata-only postings
    python -m huginn.poll --forget slug      # drop one cached resolution

Why there is a cache at all: resolving a company costs up to five requests, one
per ATS until one answers, and a company essentially never changes systems. The
cache lives in the store so it travels with the data and can be dropped at any
time. Two things expire it, because a stale entry makes a company *invisible*,
which is the worst failure this project can have:

  * `--stale-days` (default 30) — resolved this long ago, re-probe
  * two consecutive polls returning zero roles — looks identical to a company
    having moved ATS, so re-probe rather than assume
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from huginn.ingest import ats as atsmod
from huginn.ingest import targets as targetsmod
from huginn.ingest.targets import Target
from huginn.store.store import Store

STALE_DAYS = 30
MISS_STREAK_RESOLVE = 2


def _now() -> datetime:
    return datetime.now(UTC)


def _age_days(iso: str | None) -> float:
    if not iso:
        return 1e9
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return 1e9
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return (_now() - then).total_seconds() / 86400


def needs_resolve(store: Store, target: Target, stale_days: int = STALE_DAYS) -> bool:
    """Should this company be re-probed rather than polled from cache?"""
    if target.ats:
        return False                      # the config states it; trust the config

    entry = store.ats_entry(target.slug)

    if not entry:
        return True                       # never looked at this company

    if not entry.get("ats"):
        # Attempted and still nothing. Re-probing on every run would burn five
        # requests per company for a result that has not changed, so a company
        # that resolved to nothing is left alone until the attempt goes stale.
        return _age_days(entry.get("last_verified")) > stale_days

    if _age_days(entry.get("last_verified")) > stale_days:
        return True                       # too old to trust

    # Two empty polls in a row: the company may have moved ATS.
    return int(entry.get("miss_streak") or 0) >= MISS_STREAK_RESOLVE


def resolve(store: Store, target: Target, delay: float = atsmod.REQUEST_DELAY_S,
            verbose: bool = True) -> tuple[str | None, list[str]]:
    """Probe every ATS for this slug. Returns (ats or None, ats names that 404'd).

    Raises `RateLimited` if a host throttles us, and caches nothing when it does:
    a throttle is not an answer, and recording it as 'unresolved' would hide the
    company until the entry expired.
    """
    misses: list[str] = []
    for name in atsmod.ATS_NAMES:
        res = atsmod.fetch_board(name, target.slug, company=target.name)
        if res.found:
            store.remember_ats(target.slug, name, company=target.name,
                               roles=len(res.listings), misses=misses)
            if verbose:
                print(f"    resolved {target.name:<18} -> {name:<16} "
                      f"({len(res.listings)} roles; {len(misses)} miss"
                      f"{'es' if len(misses) != 1 else ''})")
            return name, misses
        if res.rate_limited:
            raise atsmod.RateLimited(res.reason or f"throttled by {name}")
        misses.append(name)
        time.sleep(delay)
    store.remember_ats(target.slug, None, company=target.name, roles=0, misses=misses)
    if verbose:
        print(f"    unresolved {target.name:<16} (not on any of {len(misses)} ATSs)")
    return None, misses


def poll_target(store: Store, target: Target, ats: str,
                detail_budget: int = 0) -> dict:
    """Fetch one board and store every listing. Idempotent by url-derived id."""
    res = atsmod.fetch_board(ats, target.slug, company=target.name)
    out = {"target": target, "ats": ats, "found": res.found,
           "roles": len(res.listings), "new": 0, "updated": 0,
           "reason": res.reason, "details_fetched": 0,
           "rate_limited": res.rate_limited}

    if res.rate_limited:
        # No miss recorded. Being throttled says nothing about whether the
        # company is hiring, and two throttles would otherwise trigger a
        # pointless re-resolve.
        return out

    if not res.found or not res.listings:
        store.note_ats_miss(target.slug)
        return out

    for listing in res.listings:
        # Metadata-only boards: enrich up to a budget, never the whole board.
        # Swiggy has 175 open roles; enriching all of them is minutes of someone
        # else's bandwidth for a list the rubric will cut to a handful.
        if (detail_budget > 0 and listing.description_incomplete
                and listing.company_ats in atsmod.DETAIL_ATS):
            job_id = (listing.raw or {}).get("ats_job_id")
            if job_id:
                text = atsmod.fetch_detail(ats, target.slug, str(job_id))
                if text:
                    listing.description = text
                    listing.description_incomplete = False
                    out["details_fetched"] += 1
                    detail_budget -= 1
                time.sleep(atsmod.REQUEST_DELAY_S)

        outcome = store.upsert(listing)
        out["new" if outcome == "new" else "updated"] += 1

    store.remember_ats(target.slug, ats, company=target.name, roles=len(res.listings))
    return out


def run(db: str | Path, target_path: str | Path, *, resolve_only: bool = False,
        limit: int | None = None, details: int = 0, stale_days: int = STALE_DAYS,
        forget: str | None = None, delay: float = atsmod.REQUEST_DELAY_S,
        quiet: bool = False) -> dict:
    """The whole Phase 4 run. Returns a report dict; prints a summary."""
    tl = targetsmod.load(target_path)
    started = time.time()

    with Store(db) as store:
        if forget is not None:
            n = store.forget_ats(None if forget == "*" else forget)
            print(f"  forgot {n} cached resolution(s)")
            return {"forgot": n}

        todo: list[tuple[Target, str]] = []
        to_probe: list[Target] = []

        for t in tl.all:
            if t.ats:
                todo.append((t, t.ats))
            elif resolve_only or needs_resolve(store, t, stale_days):
                to_probe.append(t)
            else:
                cached = store.ats_for(t.slug)
                if cached:
                    todo.append((t, cached))

        if limit:
            todo = todo[:limit]
            to_probe = to_probe[:limit]

        if to_probe:
            print(f"  resolving {len(to_probe)} target(s) — up to "
                  f"{len(atsmod.ATS_NAMES)} requests each")
            resolved_now = 0
            try:
                for t in to_probe:
                    ats, _ = resolve(store, t, delay=delay, verbose=not quiet)
                    if ats:
                        todo.append((t, ats))
                        resolved_now += 1
            except atsmod.RateLimited as e:
                # Stop rather than push on. Continuing would hammer a host that
                # has already asked us to slow down, and any 404 we collected
                # after being throttled would be worthless anyway.
                left = len(to_probe) - resolved_now
                print(f"\n  THROTTLED — stopping resolution: {e}")
                print(f"  nothing was cached for the remaining {left} target(s); "
                      f"they will be retried on the next run")
            print()

        if resolve_only:
            print("  --- paste these into config/targets.toml ---")
            for t in to_probe:
                got = store.ats_for(t.slug)
                if got:
                    print(targetsmod.as_toml(Target(t.name, t.slug, got, t.track, t.region)))
                    print()
            print(f"  {sum(1 for t in to_probe if store.ats_for(t.slug))} of "
                  f"{len(to_probe)} resolved")
            return {"resolved": sum(1 for t in to_probe if store.ats_for(t.slug))}

        print(f"  polling {len(todo)} board(s)\n")
        results = []
        remaining_details = details
        for t, ats in todo:
            budget = max(0, remaining_details)
            try:
                r = poll_target(store, t, ats, detail_budget=budget)
            except Exception as e:  # noqa: BLE001 — one board must not kill the run
                r = {"target": t, "ats": ats, "found": False, "roles": 0,
                     "new": 0, "updated": 0, "reason": f"{type(e).__name__}: {e}",
                     "details_fetched": 0, "rate_limited": False}
            results.append(r)
            remaining_details = max(0, remaining_details - r.get("details_fetched", 0))
            if r.get("rate_limited"):
                flag = "THROTTLED"
            elif r["roles"]:
                flag = "ok "
            else:
                flag = "MISS"
            print(f"    {flag:<9} {t.name:<18} {r['ats']:<16} roles={r['roles']:<5} "
                  f"new={r['new']:<5} upd={r['updated']:<5}"
                  + (f"  <- {r['reason']}" if not r["roles"] and r["reason"] else ""))
            time.sleep(delay)

        stats = store.stats()
        throttled = [r for r in results if r.get("rate_limited")]
        empty_boards = [r for r in results if r["found"] and not r["roles"]]
        failed_boards = [r for r in results
                         if not r["found"] and not r.get("rate_limited")]

        print(f"\n  --- {time.time() - started:.0f}s ---")
        print(f"  boards polled : {len(results)}")
        print(f"  roles seen    : {sum(r['roles'] for r in results)}")
        print(f"  new listings  : {sum(r['new'] for r in results)}")
        print(f"  updated       : {sum(r['updated'] for r in results)}")
        print(f"  full details  : {sum(r['details_fetched'] for r in results)} fetched")
        print(f"  boards empty  : {len(empty_boards)}")
        print(f"  boards failed : {len(failed_boards)}")
        if throttled:
            print(f"  THROTTLED     : {len(throttled)}  (retry later; not counted as misses)")
        print(f"  store now     : {stats['listings']} listings "
              f"({stats['ats_resolved']} ATS resolutions cached)")

        return {"results": results, "stats": stats, "seconds": time.time() - started}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="huginn.poll",
        description="Poll the target list over the ATS public feeds (Phase 4).",
    )
    ap.add_argument("--db", default="data/huginn.db", help="store path")
    ap.add_argument("--targets", default=str(targetsmod.DEFAULT_PATH), help="target list")
    ap.add_argument("--resolve-only", action="store_true",
                    help="probe unresolved targets and print pasteable TOML")
    ap.add_argument("--limit", type=int, default=None, help="poll at most N boards")
    ap.add_argument("--details", type=int, default=0,
                    help="fetch full text for at most N metadata-only postings")
    ap.add_argument("--stale-days", type=int, default=STALE_DAYS,
                    help=f"re-resolve a cache entry older than this (default {STALE_DAYS})")
    ap.add_argument("--forget", default=None, metavar="SLUG",
                    help="drop a cached resolution ('*' for all)")
    ap.add_argument("--delay", type=float, default=atsmod.REQUEST_DELAY_S,
                    help="seconds between requests; do not lower this")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    run(args.db, args.targets, resolve_only=args.resolve_only, limit=args.limit,
        details=args.details, stale_days=args.stale_days, forget=args.forget,
        delay=args.delay, quiet=args.quiet)
    return 0


if __name__ == "__main__":
    sys.exit(main())
