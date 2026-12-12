# Huginn

A job-market watcher that reads **public ATS feeds** and tells you which open
roles are worth your attention — and, crucially, holds its reasoning out where
you can argue with it.

No scraping of job boards. No LinkedIn, Indeed, Naukri or similar. Only the
public JSON endpoints that companies publish themselves.

---

## What it does

```
   public ATS feeds        normalise        score + reject        digest
   ────────────────        ─────────        ──────────────        ──────
   greenhouse       ─┐
   lever            ─┤
   ashby            ─┼──►  one shape  ──►  rubric R1..Rn  ──►  markdown
   workable         ─┤     per listing       pay + seniority      report
   smartrecruiters  ─┘                       location + timing
```

Every listing is scored against a rubric **you write**, and every rejection
records which rule fired and why. Nothing is silently dropped.

---

## Quick start

Requires Python 3.11+.

```bash
git clone <this-repo> huginn && cd huginn

# 1. copy the example config and edit it
cp config/rubric.example.toml  config/rubric.toml
cp config/targets.example.toml config/targets.toml

# 2. edit config/targets.toml  -> the companies you want to watch
# 3. edit config/rubric.toml   -> your own rules (see docs/WRITING-A-RUBRIC.md)

# 4. poll, score, and print a digest
uv run python -m huginn.poll
uv run python -m huginn.score.score
uv run python -m huginn.digest
```

Run the tests:

```bash
uv run --with pytest python -m pytest tests/ -q
```

---

## ATS adapters

| ATS | Endpoint shape | Pay source |
|---|---|---|
| greenhouse | `/v1/boards/{slug}/jobs` | usually absent; description fallback |
| lever | `/v0/postings/{slug}?mode=json` | `additional` prose block |
| ashby | `/posting-api/job-board/{slug}` | `compensation` when opted in |
| workable | `/api/v1/widget/accounts/{slug}?details=true` | usually absent |
| smartrecruiters | `/v1/companies/{slug}/postings` | usually absent |

**Most boards publish no salary at all.** That is the normal case. The engine
records `salary_text` as empty rather than inventing a number, and a listing
whose pay is unknown can be flagged rather than rejected.

---

## Salary handling, and why it is careful

A salary figure that is wrong is worse than no figure: you make a decision on a
number nobody wrote. So the parser refuses rather than guesses.

It reads:

- Indian annual, lakh-per-month, per-month and LPA/CTC forms
- `$`, `£`, `€` annual ranges, which is what US, UK and EU boards publish
- ranges written with `/year`, `per annum`, `pa`, or `annually`

It **refuses**:

- hourly and daily rates — converting them needs an hours basis nobody stated
- any figure below a plausible annual floor
- "competitive", "negotiable", "not disclosed"

Foreign-currency pay is stored **annually, in its own currency**, tagged
`annual_USD` / `annual_GBP` / `annual_EUR`. It is not converted: a conversion
requires an FX rate and a date, and a stale conversion is exactly the wrong
number this module exists to avoid. Monthly-INR rules therefore do not fire on
a foreign figure.

---

## The rubric

A TOML file describing your rules. Two kinds:

**Hard rejects** — matching any pattern drops the listing.

```toml
[[reject]]
id = "R1"
name = "seniority_mismatch"
why = "Title scope, because whole-posting matching hits boilerplate."
match_scope = "title_and_lead_800"
patterns = ["senior", "principal"]
```

**Tracks** — lanes to sort survivors into, with weights.

```toml
[[tracks]]
id = "T1"
name = "primary"
priority = 1
aspirational = false
signals = ["backend", "python"]
```

`match_scope` matters more than it looks:

| scope | haystack | use for |
|---|---|---|
| `full` | title + description | most rules |
| `title_and_lead_800` | title + first 800 chars | experience/seniority rules, which otherwise match boilerplate |
| `title` | title only | job-function patterns |

---

## The idea shelf

Some rules reject a *job family* rather than a hard constraint. A "Content Lead"
role might be a hard no today and interesting in a year.

Those can be routed to a separate `idea` shelf instead of `rejected`:

- the listing keeps its full row in `listings` — description, pay, URL
- it disappears from the digest
- it is never deleted

```python
store.ideas(limit=200)   # read the shelf back
```

A hard rejection, by contrast, is permanent and never resurfaced: a rejection
that comes back is a bug.

---

## Design rules this code holds to

1. **A wrong number is worse than no number.** Missing salary stays missing.
2. **A silent failure is worse than a loud one.** A board that returns nothing
   is reported as a miss, not as "no open roles" — otherwise a broken watcher
   looks like a quiet market.
3. **Every rejection is attributable.** It names the rule and the pattern.
4. **Nothing is dropped without a record.** Rejects are rows, not silence.
5. **No scraping.** Public feeds only.

---

## Layout

```
src/huginn/
├── ingest/
│   ├── ats.py         five adapters + normalisers
│   ├── salary.py      per-ATS pay extraction
│   └── targets.py     the company watchlist
├── score/
│   ├── rubric.py      rubric loader (TOML)
│   ├── scoring.py     rules + scoring
│   └── score.py       the run: score -> persist -> digest
├── store/
│   └── store.py       SQLite: listings, rejected, idea, applied
├── digest.py          markdown output
└── poll.py            the poller
```

---

## Licence

Add your own. Nothing is implied by this file.
