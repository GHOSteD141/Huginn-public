# Writing a rubric

The rubric is the only part of Huginn that is about *you*. Everything else is
plumbing. This document is about writing one that behaves predictably.

---

## The shape

```toml
version = 1
updated = "2026-01-01"

balance_signals  = [...]   # add to score
level_match      = [...]   # add to score when it matches your level
negative_signals = [...]   # subtract from score

[[reject]]                 # zero or more hard rules
[[tracks]]                 # one or more lanes
[pay] [weights] [location] [digest] [timing]
```

`reject` and `tracks` are required; a rubric with no rejects is refused at load
time, because it would pass the entire market through.

---

## Writing a reject rule that actually works

### Pick the scope deliberately

This is the single most common way a rubric goes wrong.

```toml
match_scope = "full"                # title + description
match_scope = "title_and_lead_800"  # title + first 800 chars
match_scope = "title"               # title only
```

- **`full`** is right for phrases that only ever describe the job itself
  (`"rotational shift"`, `"unpaid"`).
- **`title_and_lead_800`** is right for experience requirements. A description
  saying *"5+ years of relevant experience preferred"* appears in nearly every
  ad regardless of level. Matching the whole description rejects everything.
- **`title`** is right for job-function patterns. A listing called
  *"Security Engineer"* whose ad says *"partner with our Solutions Architect"*
  is not a solutions role. Searching the description would wrongly drop it.

### Never shorten a pattern to a bare word

A pattern of `"call"` matches `"on-call SRE"`, `"call graph"` and `"firewall
call"`. A pattern of `"outbound"` matches `"outbound firewall rule"`. Qualify
every pattern with the context that makes it meaningful:
`"cold call"`, not `"call"`.

### Use `companies` for employers

A job ad rarely names its own employer. `"We are a leading fintech..."` does not
contain the company name, so a title/description search cannot find it. The
`companies` list searches the company-name field instead:

```toml
[[reject]]
id = "R9"
name = "excluded_employer"
companies = ["example corp"]
```

### Test what you wrote

After editing, run the suite:

```bash
uv run --with pytest python -m pytest tests/ -q
```

Then check the rule against real titles before trusting it:

```python
from huginn.score.rubric import load
r = load("config/rubric.toml").reject_by_id("R1")
for title in ["Senior Engineer", "Engineer II", "Sales Manager"]:
    print(title, "->", r.matches(title, title=title, company="X"))
```

If a rule matches a title you would have wanted, its scope or pattern is wrong.

---

## Tracks and weighting

```toml
[[tracks]]
id = "T1"
name = "backend"
priority = 1              # digest order
aspirational = false      # true -> surfaced as "reach", never "apply now"
signals = ["backend", "python", "distributed"]
```

`aspirational = true` is for a lane you do not yet have the skills for. Its
listings still appear, marked as reach, so you can see the gap without being
told to apply to it.

---

## The pay floor

```toml
[pay]
floor_monthly_inr = 50000
reject_only_when_stated = true
flag_when_unknown = true
```

`reject_only_when_stated = true` means a listing is only rejected for low pay
when the posting actually states pay. Without it, every listing with no salary
would be dropped — which in practice is most of them.

`flag_when_unknown = true` surfaces those listings separately rather than
hiding them, so you can judge for yourself.

**Foreign-currency pay never triggers the INR floor.** A US posting at
`$135,000/year` is stored as `annual_USD` and left alone: converting it would
need an FX rate at a specific date, and a stale conversion is a confident wrong
answer.

---

## The idea shelf

If a rule rejects a job *family* rather than a hard constraint, route it to the
idea shelf:

```toml
[digest]
idea_shelf = true
```

Rules whose `id` appears in `idea_shelf_rules` are shelved instead of rejected.
The listing keeps its full text and can be read back with `store.ideas()`. It
simply stops appearing in the daily digest.

Use this for "not for me right now" rather than "never". A rejection is
permanent by design.

---

## A rubric that is too strict looks like a quiet market

If your digest suddenly has nothing in it, do not assume there are no jobs.
Check:

```bash
uv run python -m huginn.polldiag     # per-board miss report
```

A board that returns nothing is reported as a miss with a reason. A rule that
matches everything looks exactly like a market with nothing in it — which is
why the tests exist.
