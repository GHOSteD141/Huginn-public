# tests

Empty. Arrive with Phase 1.

**One fixture per board's alert email format** goes in `tests/fixtures/`. Those templates change
without notice, so a committed fixture is how a broken parser becomes *detectable* instead of silent.

Do not commit real inbox content — `tests/fixtures/live/` is gitignored for that reason.
