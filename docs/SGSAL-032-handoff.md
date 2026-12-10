# SGSAL-032 employer types — handoff

Written 2026-12-11. Pick up from here.

## Where things stand

- **Code:** complete and committed on branch `sgsal-032-employer-types` (commit `0defb0b`). Not pushed, not merged, not deployed.
- **Production database:** nothing applied. No `company_labels` table, no view rebuild, no labels, no Careers@Gov crawl.
- **Blocker:** the Supabase project is read-only. The first write failed with
  `cannot execute CREATE TABLE in a read-only transaction`; the server reports
  `default_transaction_read_only = on`; the database is 7,439 MB; the last crawl run recorded
  finished at 2026-12-10 00:47 UTC, so daily crawls have not written since.
- **Verified so far:** 48 offline tests pass; frontend type-checks and compiles; the new
  `company_stats` definition, run read-only against production, matches the live view on every
  existing column for all 14,404 companies.
- **Not verified:** database-backed tests for the new columns, the real timing of the checker's
  scoped search, and anything in a browser.

Reference docs: spec `docs/superpowers/specs/2026-12-11-employer-types-design.md`, plan
`docs/superpowers/plans/2026-12-11-employer-types.md`, ticket `tickets/SGSAL-032.md`,
CLAUDE.md design facts 5 and 13, CHANGELOG entry "SGSAL-032 employer types".

## Step 0: lift read-only (you, in the Supabase dashboard)

Check Usage / Billing: last time (2026-11-01) it looked like spend cap plus disk overage. Do not
work around it with `SET default_transaction_read_only = off`; the steps below add data.

Confirm it is lifted (must print `off`):

```bash
uv run python -c "import os,psycopg2;from dotenv import load_dotenv;load_dotenv('.env');c=psycopg2.connect(os.environ['DATABASE_URL']);k=c.cursor();k.execute('show default_transaction_read_only');print(k.fetchone()[0])"
```

Use a fresh connection each time: the pooler can leak a session's setting to the next client.

## Step 1: apply migration 029

Paste the whole of `scripts/migrations/029_employer_types.sql` into the Supabase SQL editor and run it.

- It creates `company_labels`, drops `market_stats` and `company_stats`, and recreates both.
- The dashboard and companies page read empty for 1 to 2 minutes while the views build.
- The currently deployed backend keeps working afterwards: every old column is still there.
- If the editor times out, run it over a direct connection with `SET statement_timeout = 0` first.

## Step 2: load the labels, then refresh

```bash
uv run python scripts/load_company_labels.py --dry-run   # expect insert: 285, update: 0, delete: 0
uv run python scripts/load_company_labels.py
```

Then in the SQL editor (order matters, `market_stats` reads `company_stats`):

```sql
REFRESH MATERIALIZED VIEW CONCURRENTLY company_stats;
REFRESH MATERIALIZED VIEW CONCURRENTLY market_stats;
SELECT employer_type, count(*), sum(active_count) FROM company_stats GROUP BY 1 ORDER BY 1;
```

Expected, give or take a day's drift: agency about 960 companies; government about 15 (217 ads);
gov_linked about 63 (1,070 ads); major about 170 (1,175 ads).

## Step 3: Careers@Gov

1. Add to `.env` (values are the commented lines in `.env.example`): `CAG_ALGOLIA_APP_ID`, `CAG_ALGOLIA_API_KEY`.
2. Add the same two as GitHub Actions secrets, or the new step in `daily-crawl-2.yml` does nothing (it is `continue-on-error`).
3. Run one crawl. It writes about 2,400 jobs:

```bash
uv run mcf crawl-incremental --source cag --no-embed
```

4. The ads only become searchable once embedded: wait for the `daily-embed` workflow or trigger it.
5. Check: `SELECT count(*) FROM jobs WHERE job_uuid LIKE 'cag:%' AND is_active;` should be about 2,400,
   and after the next view refresh the government count should rise sharply.

Known limits: Careers@Gov ads carry no salary, and only HRP-sourced ads get a job URL
(Greenhouse and Workable ones have none).

## Step 4: tests

```bash
uv run python -m pytest tests/test_company_stats.py tests/test_employer_types.py tests/test_migration_029.py tests/test_smoke.py -v
```

The three new tests in `test_company_stats.py` skip themselves until migration 029 is applied;
after step 2 they must run, not skip.

## Step 5: measure the scoped search

The checker's employer filter runs an exact vector scan over open roles at the chosen employers,
capped at 6 s (`get_jobs_ranked_by_employer_types`). Its timing on the real view is unmeasured.
Earlier measurements on a similar query: about 0.2 to 0.5 s warm, about 1.3 ms per vector cold.
After the Careers@Gov ads are embedded, "Government & government-linked" covers roughly 3,500
vectors, so a cold call could take around 4 to 5 s.

Run a checker query with each employer type locally, first call and second call. If a first call
regularly hits the cap (the log line is `scoped employer-type search timed out`), the cards fall
back to matches among the 500 nearest only; decide then whether that is acceptable or whether the
scan needs a smaller scope.

## Step 6: browser check (local dev, then production)

- **Checker (`/`):** run a check, change "Employer type" to each option. Cards change and carry the
  right tag; the pay range and percentile do not move; the note under the filter bar names the
  scope; an empty result offers "Show all employers".
- **Companies (`/companies`):** five-way control; `?who=public` and `?who=major` load directly;
  tags show a basis on hover; check the control wraps on a phone width.
- **Company profile:** a government-linked company (e.g. NUS) shows the tag and the basis line; an
  agency shows no basis line; an untagged company shows nothing new.
- **Findings (`/findings`):** new entry at the top, three new glossary terms.
- Spot-check that "MINISTRY OF FOOTBALL PRIVATE LIMITED", the Law Society and Hwa Chong are untagged.

## Step 7: ship

1. Merge `sgsal-032-employer-types` into `master` and push.
2. Backend (Railway) must be live before the frontend (Vercel) matters: an old backend ignores
   `employer_type` and returns unfiltered results rather than failing.
3. `frontend/content/findings.ts` quotes "78" and "170" as of 11 Dec 2026. Update the figures and
   date to the day it actually ships, especially once Careers@Gov ads are in.
4. Set `tickets/SGSAL-032.md` and `TICKETS.md` to `done`; add the as-shipped counts to the ticket.

## Open questions and weak spots

- **Curated list accuracy.** `scripts/seeds/company_labels.csv` (285 rows): the STI rows come from
  the Wikipedia list dated 2 May 2026; the Fortune Global 500 and Temasek-ownership rows were
  written from memory. Singtel and Singapore Airlines are marked government-linked on the belief
  that Temasek holds a majority; confirm. AIA and Micron were left out for lack of a citable basis.
- **Lists go stale.** The STI changes quarterly and the Fortune list yearly; the basis text carries
  the list date. Edit the CSV and rerun the loader; it deletes rows no longer in the file.
- **Government rule.** Automatic only for UEN entity type `GA` and Careers@Gov-only employers.
  Statutory boards are curated because UEN types `GB`/`GS` also cover the Law Society, the Academy
  of Law and independent schools. A statutory board that first posts later needs a CSV row.
- **Dashboard untouched.** `market_stats` still splits only direct vs agency (SGSAL-031 is open).
- **Lint.** `npm run lint` is not configured in `frontend/` (it prompts for setup), so only `tsc`
  and the build compile step were run. `npm run build` fails locally at page-data collection
  without `NEXT_PUBLIC_API_URL`; that is unrelated to this change.

## If you hand this to Claude

Say: "Read docs/SGSAL-032-handoff.md and continue from step N." Steps 1 to 3 write to production,
so confirm them explicitly.
