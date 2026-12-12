"""The target list — which companies Stream B watches.

Read from `config/targets.toml` with the **stdlib** `tomllib` (Python 3.11+).
No dependency, and the file stays hand-editable, which matters because the list
is meant to be curated rather than generated.

Two sections, and the split is the point:

* `[[company]]`   — resolved. An `ats` is present because that endpoint was
                    observed answering, never because it seemed likely.
* `[[unresolved]]` — probed and not found on any ATS. Kept so a later re-resolve
                    can pick them up; a company absent from every ATS today may
                    migrate onto one tomorrow.

An unresolved target is not ignored — it is retried by `--resolve-only`, and a
company that quietly stays unresolvable is visible in the report rather than
silently missing from the digest.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

# config/targets.toml, relative to the repo root. src/huginn/ingest/targets.py
# -> parents[3] is the directory holding config/, docs/ and src/.
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PATH = REPO_ROOT / "config" / "targets.toml"


@dataclass(frozen=True)
class Target:
    """One company worth watching."""

    name: str
    slug: str
    ats: str | None = None
    track: tuple[str, ...] = ()
    region: str = ""
    note: str = ""

    @property
    def resolved(self) -> bool:
        return bool(self.ats)

    def __str__(self) -> str:
        return f"{self.name} ({self.ats or 'unresolved'})"


@dataclass(frozen=True)
class Targets:
    version: int
    probed: str
    companies: tuple[Target, ...]
    unresolved: tuple[Target, ...]

    @property
    def all(self) -> tuple[Target, ...]:
        return self.companies + self.unresolved

    @property
    def resolved(self) -> tuple[Target, ...]:
        return tuple(t for t in self.all if t.resolved)

    def by_region(self, region: str) -> tuple[Target, ...]:
        return tuple(t for t in self.resolved if t.region == region)

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {"companies": len(self.companies),
                               "unresolved": len(self.unresolved)}
        for t in self.resolved:
            ats = t.ats or "unresolved"
            out[ats] = out.get(ats, 0) + 1
        return out


def _mk(raw: dict) -> Target:
    track = raw.get("track") or ()
    if isinstance(track, str):
        track = (track,)
    return Target(
        name=str(raw.get("name") or raw.get("slug") or "?"),
        slug=str(raw.get("slug") or ""),
        ats=(str(raw["ats"]).lower() if raw.get("ats") else None),
        track=tuple(str(t) for t in track),
        region=str(raw.get("region") or ""),
        note=str(raw.get("note") or ""),
    )


def load(path: str | Path = DEFAULT_PATH) -> Targets:
    """Parse the target list. Raises on a malformed file — silence here would
    mean watching nothing, which looks exactly like a quiet job market."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"target list not found: {p}")
    with p.open("rb") as f:
        data = tomllib.load(f)
    return parse(data)


def parse(data: dict) -> Targets:
    return Targets(
        version=int(data.get("version", 1)),
        probed=str(data.get("probed", "")),
        companies=tuple(_mk(c) for c in data.get("company", [])),
        unresolved=tuple(_mk(c) for c in data.get("unresolved", [])),
    )


def as_toml(target: Target, section: str = "company") -> str:
    """Render one target as a block to paste back into targets.toml."""
    lines = [f"[[{section}]]", f'name = "{target.name}"', f'slug = "{target.slug}"']
    if target.ats:
        lines.append(f'ats = "{target.ats}"')
    if target.track:
        tracks = ", ".join(f'"{t}"' for t in target.track)
        lines.append(f"track = [{tracks}]")
    if target.region:
        lines.append(f'region = "{target.region}"')
    return "\n".join(lines)
