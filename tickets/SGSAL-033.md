---
id: SGSAL-033
project: salary-matching
title: Employer types — government, government-linked and major-employer labels, usable as a search filter
status: done
priority: high
type: feature
labels: [storage, frontend, product, crawl]
created: 2026-12-11
updated: 2026-12-11
depends_on: [SGSAL-028]
blocks: []
---

## Summary

Extend the single "Recruitment agency" label to one `employer_type` per company: agency,
government, government-linked, major employer, or untagged. Expose it as a filter on the salary
checker's similar roles and on the companies page.

Spec: `docs/superpowers/specs/2026-12-11-employer-types-design.md`.

## Owner decisions (2026-12-11)

- Major employer ships in the same build as a curated list; every row cites a checkable basis.
- Government-linked = majority government-owned or a public institution. Minority Temasek
  holdings (DBS) are not government-linked; they qualify as major employers. (Singtel and SIA
  turned out to be listed as majority Temasek-owned in the draft list: owner to confirm.)
- ~~The Careers@Gov crawl fix is in scope.~~ Reversed the same day: owner does not want
  Careers@Gov used at all; the source was removed from the code (see the last section).

## Steps

1. Diagnose and fix the Careers@Gov crawl; confirm active `cag:` rows.
2. Draft `scripts/seeds/company_labels.csv` (150 to 250 rows); owner reviews before it is loaded.
3. Migration 029: `company_labels` table, `company_stats` rebuilt with `employer_type` and
   `employer_basis`; `ensure_schema()` copy.
4. Storage + API: `employer_type` filter on company stats; scoped similar-role search on the checker.
5. Frontend: `EmployerTag`, checker filter, companies control, profile basis line, findings entry.
6. Docs: CLAUDE.md design fact, CHANGELOG, API README.

## Acceptance

- No company is tagged from a name keyword alone.
- `is_agency` is unchanged for every company.
- Choosing "Government & government-linked" on the checker shows only such employers' roles and
  leaves the pay range unchanged.
- Dashboard untouched (SGSAL-031).

## State on 2026-12-11 (code complete on branch `sgsal-032-employer-types`, nothing applied to production)

Done in code: Careers@Gov parser/URL/workflow step; `scripts/seeds/company_labels.csv` (285 rows);
loader; migration 029 + `ensure_schema` copy; storage, API, frontend, docs. Offline tests pass;
the new view was run read-only against production and matches the live view on every old column.

Owner steps, in order:

1. Review `scripts/seeds/company_labels.csv` (especially Singtel / Singapore Airlines as
   government-linked, and the Fortune Global 500 rows, which were written from memory).
2. Apply `scripts/migrations/030_employer_types.sql`, run `scripts/load_company_labels.py`
   (`--dry-run` first), refresh `company_stats` then `market_stats`.
3. Add GitHub secrets `CAG_ALGOLIA_APP_ID` and `CAG_ALGOLIA_API_KEY` (values in `.env.example`),
   and the same two lines to the local `.env`; run one `mcf crawl-incremental --source cag`.
4. Run the database tests (`tests/test_company_stats.py`, `tests/test_employer_types.py`) and
   check the three pages in a browser, then deploy backend before frontend.

Not verified yet: database-backed tests for the new columns, cold/warm timing of the open-only
scoped search on the real view, and any browser check (the Chrome extension was not connected).

## Blocked on 2026-12-11: database is read-only

Owner approved applying everything. The first write (`CREATE TABLE company_labels`) was refused:
`cannot execute CREATE TABLE in a read-only transaction`. The server reports
`default_transaction_read_only = on` for the `postgres` role, the database is 7,439 MB, and the
last crawl run recorded finished at 2026-12-10 00:47 UTC, so the daily crawls have not written
since. This is the same project-level restriction as the 2026-11-01 incident and is lifted from
the Supabase dashboard, not from SQL. Nothing was applied: no table, no labels, no view rebuild,
no Careers@Gov crawl. Resume from "Owner steps" item 2 once writes are back.

## Applied 2026-12-11 (database writable again); Careers@Gov removed

- Migration 029 applied, 285 labels loaded, `company_stats` and `market_stats` refreshed:
  961 agencies, 15 government (231 ads), 63 government-linked (1,073 ads), 171 major (1,177 ads).
  `is_agency` equals `employer_type = 'agency'` for every company; Ministry of Football, the Law
  Society and Hwa Chong are untagged.
- Owner decision: no Careers@Gov. Removed the source adapter, the `--source cag|all` CLI values,
  the workflow step, the env vars and the "every ad from Careers@Gov" government rule (migration
  029 edited in place and re-applied). Government = UEN entity type `GA` or a curated row.
- A 20-job test crawl had run before the decision: those rows were set inactive (not deleted) and
  the 6 registry rows it created were removed. 1,982 historical `cag:` rows remain, all inactive.
- Left: scoped-search timing, browser check, merge and deploy (backend before frontend).

## Integrated with master 2026-12-11; renumbered SGSAL-033

The branch had been cut from a local master 7 commits behind `origin/master` (PRs #1 to #3:
companies list and profile rebuilt, checker fixes, and company name merging / pay kinds / "hires
for clients", which master's commits and code call SGSAL-032 and ship as migration
`029_company_stats_v4.sql`). This ticket was therefore renumbered from SGSAL-032 to SGSAL-033.

- One view: `scripts/migrations/030_employer_types.sql` = the 029 view unchanged plus
  `employer_type`, `employer_basis`, `name_variants`. `is_agency` is master's rule (registration,
  or 2+ ads with an agency licence number), so the "agency rule unchanged from 027" statement
  above no longer holds.
- `upgrade_company_stats_view()` rebuilds when `employer_type` is missing; queries read the new
  columns through `to_jsonb(cs)`, so either code version works on either view.
- Companies page: master's rebuilt page kept; an "Employer type" select
  (`?employer=public|major`) replaces the five-way control from this ticket's first build.
  Labels show where the "Recruitment agency" note does, with the basis on hover; the company
  profile shows the label and its basis line.
- `direct` / `agency` filters keep master's meaning (firms hiring for clients count with agencies).

Migration 030 applied to production 2026-12-11 09:15 UTC: 981 agencies, 11 firms hiring for
clients, 15 government, 63 government-linked, 171 major. 226 tests pass on the merged code.
Left: browser check, merge to master, deploy.

## Shipped 2026-12-11

`master` fast-forwarded to `5d1121a` and pushed; Railway deployment `5cb351b4` succeeded (about
17:30 SGT). Live API: government & government-linked 78 companies, major 171, direct 13,429,
agency incl. firms hiring for clients 992; the checker with `employer_type=public` returned 20
cards (7 government, 13 government-linked) with the pay range unchanged. The live findings page
serves the new entry. Not done: a click-through in a browser; confirming the curated rows written
from memory (Fortune Global 500, Singtel / Singapore Airlines as government-linked).
