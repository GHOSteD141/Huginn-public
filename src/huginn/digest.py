"""Phase 7 — the daily digest. The deliverable the rest of Huginn exists to produce.

    python -m huginn.digest                      # score, render, write the digest
    python -m huginn.digest --top 8              # cap each section at 8
    python -m huginn.digest --dry-run            # render, write nothing
    python -m huginn.digest --db <path>          # non-default store

Writes `~/.huginn/digests/<YYYY-MM-DD>.md` and prints a short summary.

WHY THIS IS A SEPARATE MODULE FROM THE SCORER

The scorer's job is to apply the rubric and prove it worked — it prints rule
counts, reject breakdowns and per-section rankings, which is what you want while
tuning. The digest's job is different: it is the thing the user reads over coffee, and
it must survive being skimmed. So it drops the diagnostics, leads with the roles,
and keeps one line of justification per listing, because a score you cannot
interrogate is one you will not trust.

WHAT IT DELIBERATELY DOES NOT DO

No passing off an absence as a result. When the `pursue` section is empty because
no listing states a salary (D-002), the digest SAYS that rather than printing an
empty heading — an empty section that looks like a quiet day is the failure mode
this project has already hit twice.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

from huginn.score import rubric as rubmod
from huginn.score.score import SECTION_ORDER, run as score_run

DIGEST_DIR = Path(os.path.expanduser("~/.huginn/digests"))

# What each section means, in the words the user'd use rather than the rubric's.
SECTION_BLURB = {
    "global_remote": "Global remote, matching the resume — top priority",
    "pursue": "Non-aspirational track, pay stated — apply",
    "reach": "Aspirational track (DevOps / cloud) — look, do not apply yet",
    "odd_timing": "Timing does not suit a night shift — check before applying",
    "flagged": "Survived the rubric, but a fact is missing (usually salary)",
}


def _ids(report: dict, name: str) -> set[str]:
    """Section membership, recomputed here so the digest does not depend on the
    scorer's print path having run."""
    from huginn.score.score import section_of
    out = set()
    for s, row in report["scores"]:
        if name == "global_remote":
            if s.components.get("remote_global") and \
               s.components["remote_global"] == report["remote_weight"]:
                out.add(s.listing_id)
        elif section_of(s, row) == name:
            out.add(s.listing_id)
    return out


def _is_new(row: dict, hours: int = 36) -> bool:
    """First seen inside the window — these get flagged so the user can scan for them."""
    fs = row.get("first_seen")
    if not fs:
        return False
    try:
        seen = dt.datetime.fromisoformat(str(fs).replace("Z", "+00:00"))
    except ValueError:
        return False
    now = dt.datetime.now(seen.tzinfo) if seen.tzinfo else dt.datetime.now()
    return (now - seen) <= dt.timedelta(hours=hours)


def _loc(row: dict, limit: int = 2) -> str:
    """Location as readable text.

    The store keeps `location` as a JSON-serialised list (the ATS adapters return
    an array), so a naive render prints `["Singapore"]` — which looks like a
    serialisation bug to the reader and undermines trust in everything else on
    the line.
    """
    raw = row.get("location")
    if not raw:
        return "location not stated"
    s = str(raw).strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            import json
            vals = [str(v).strip() for v in json.loads(s) if str(v).strip()]
        except (ValueError, TypeError):
            vals = [s.strip("[]\"' ")]
    else:
        vals = [s]
    vals = [v for v in vals if v and v.lower() not in ("n/a", "none")]
    if not vals:
        return "location not stated"
    if len(vals) > limit:
        return ", ".join(vals[:limit]) + f" +{len(vals) - limit}"
    return ", ".join(vals)


def _why(score, n: int = 4) -> str:
    """The reasons line, tidied.

    The rubric's track patterns carry word-boundary guards, so a matched pattern
    can print as `DAI track ( llm)` — the guard's own padding leaking into the
    output. It reads as a bug, so the padding is collapsed here.
    """
    import re as _re
    txt = score.top_reasons(n)
    txt = _re.sub(r"\(\s+", "(", txt)
    txt = _re.sub(r"\s+\)", ")", txt)
    txt = _re.sub(r"\s{2,}", " ", txt)
    return txt


def render(report: dict, rubric: rubmod.Rubric, top: int | None = None) -> str:
    """The digest as markdown."""
    today = dt.date.today().isoformat()
    caps = {
        "global_remote": rubric.digest.get("max_pursue", 10),
        "pursue": rubric.digest.get("max_pursue", 10),
        "reach": rubric.digest.get("max_reach", 5),
        "flagged": rubric.digest.get("max_flagged", 5),
        "odd_timing": rubric.digest.get("max_odd_timing", 10),
    }
    L = []
    L.append(f"# Huginn digest — {today}")
    L.append("")
    L.append(f"{report['listings']} listings scanned · "
             f"{report['rejected']} rejected · {report['scored']} survived the rubric.")
    L.append("")

    # rejects by rule — one line, so the user can see WHY the pool shrank
    by_rule: dict[str, int] = {}
    for _s, _row, r in report.get("rejects", []):
        by_rule[r.rule] = by_rule.get(r.rule, 0) + 1
    if by_rule:
        names = {rule.id: rule.name for rule in rubric.reject}
        bits = [f"{names.get(k, k)} {n}" for k, n in
                sorted(by_rule.items(), key=lambda kv: -kv[1])]
        L.append("Rejected by: " + " · ".join(bits))
        L.append("")

    # global_remote is an OVERLAY in the rubric, so a listing can sit in it AND in
    # its primary section. Fine for the scorer, bad for a digest — the same role
    # twice looks like two opportunities. It is shown once, at the top, and
    # suppressed below.
    remote_ids = _ids(report, "global_remote")
    seen_ids: set[str] = set()

    printed_any = False
    for name in SECTION_ORDER:
        ids = _ids(report, name)
        items = [(s, row) for s, row in report["scores"] if s.listing_id in ids]
        if name != "global_remote":
            items = [(s, row) for s, row in items if s.listing_id not in remote_ids]
        cap = top if top is not None else caps.get(name, 10)
        shown = items[:cap]
        if not shown:
            continue
        printed_any = True
        overflow = f" — showing {len(shown)} of {len(items)}" if len(items) > len(shown) else ""
        L.append(f"## {name.replace('_', ' ').title()} ({len(items)}){overflow}")
        L.append(f"_{SECTION_BLURB.get(name, '')}_")
        L.append("")
        for i, (s, row) in enumerate(shown, 1):
            if s.listing_id in seen_ids:
                continue
            seen_ids.add(s.listing_id)
            new = "  **NEW**" if _is_new(row) else ""
            L.append(f"**{i}. {s.title}** — {s.company or '?'}{new}")
            sal = row.get("salary_text") or "salary not stated"
            L.append(f"{_loc(row)} · {sal} · score {s.total:.2f}")
            if s.url:
                L.append(f"<{s.url}>")
            if rubric.digest.get("include_reasons", True):
                L.append(f"_{_why(s)}_")
            L.append("")

    if not printed_any:
        L.append("## Nothing survived the rubric today")
        L.append("")

    return "\n".join(L)


def summary(report: dict, rubric: rubmod.Rubric) -> str:
    """The short version, sized for a chat message."""
    from huginn.score.score import section_of
    counts = {name: 0 for name in SECTION_ORDER}
    for s, row in report["scores"]:
        counts[section_of(s, row)] = counts.get(section_of(s, row), 0) + 1

    top = report["scores"][0] if report["scores"] else None
    L = [f"Huginn: {report['scored']} of {report['listings']} survived "
         f"({report['rejected']} rejected)."]
    live = [f"{name.replace('_',' ')} {n}" for name, n in counts.items() if n]
    if live:
        L.append(" · ".join(live) + ".")
    if top:
        s, row = top
        L.append(f"Top: {s.title} — {s.company or '?'} ({s.total:.2f}).")
    if not counts.get("pursue"):
        L.append("Pursue is empty: no listing stated a salary (D-002). "
                 "Stream A is what fixes that.")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="huginn.digest",
        description="Render and store the daily job digest (Phase 7).",
    )
    ap.add_argument("--db", default="data/huginn.db")
    ap.add_argument("--rubric", default=str(rubmod.DEFAULT_PATH))
    ap.add_argument("--top", type=int, default=None,
                    help="cap each section at N (default: the rubric's cap)")
    ap.add_argument("--dry-run", action="store_true", help="write nothing")
    args = ap.parse_args(argv)

    rubric = rubmod.load(args.rubric)
    report = score_run(args.db, args.rubric, quiet=True)
    report["remote_weight"] = rubric.weights.get("remote_global", 3.0)

    text = render(report, rubric, top=args.top)

    if not args.dry_run:
        DIGEST_DIR.mkdir(parents=True, exist_ok=True)
        path = DIGEST_DIR / f"{dt.date.today().isoformat()}.md"
        path.write_text(text, encoding="utf-8")
        print(f"  digest written: {path}")
    else:
        print(text)

    print()
    print(summary(report, rubric))
    return 0


if __name__ == "__main__":
    sys.exit(main())
