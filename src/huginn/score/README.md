# score

rubric application: hard rejects, routing, weighting (Phase 6)

**BUILT 2026-11-23.** The rubric lives in `config/rubric.toml` (read with the stdlib `tomllib`; see
D-011 in `docs/DECISIONS.md`). Rationale for every rule: `docs/SCORING.md`.

- `rubric.py` — load and validate the rubric; raises rather than degrading
- `scoring.py` — hard-reject filter, track routing, weighting, timing classifier
- `score.py` — the CLI, `python -m huginn.score.score`
