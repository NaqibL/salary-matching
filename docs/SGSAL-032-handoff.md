# SGSAL-032 employer types — handoff

Written 2026-12-11. Pick up from here.

## BLOCKER found 2026-12-11 09:00 UTC: branch was built on a stale master

`origin/master` has 7 commits this branch lacks (PRs #1 to #3, merged 22 to 24 Nov 2026 from a
cloud session): the companies list and profile rebuilt (SGSAL-031), checker fixes, and a commit
also labelled SGSAL-032 that merges company name variants, separates hourly/part-time pay and
flags firms hiring for clients. That work is what is deployed.

- **It ships its own `scripts/migrations/029_company_stats_v4.sql`** (columns `hires_for_clients`,
  `nonstandard_pay_count`, `described_ads`, `ea_licence_ads`, `client_ads`; `is_agency` also
  covers companies whose ads carry an employment-agency licence number). This branch's
  `029_employer_types.sql` replaced that view in production on 2026-12-11.
- **The deployed crawl undoes it.** `upgrade_company_stats_view()` on master rebuilds the v4 view
  at the end of a crawl when `hires_for_clients` is missing, which drops `employer_type`,
  `employer_basis` and `name_variants`. Until then the live site reads the v4 fields as
  empty (the deployed queries tolerate missing columns). `company_labels` is unaffected.
- **Merging conflicts in 11 files:** `postgres_store.py`, `base.py`, `LowballContent.tsx`,
  `companies/page.tsx`, `CompanyStatsTable.tsx`, `CompanyContent.tsx`, `api/companies/stats/route.ts`,
  `CLAUDE.md`, `tests/test_company_stats.py`, `tests/test_migration_027.py`, `tests/test_migration_029.py`.
- **To integrate:** one `company_stats` definition carrying both the v4 columns and the employer
  types (the "agency rule unchanged" claim below no longer holds: v4 widened it), renumbered as
  migration 030 with `upgrade_company_stats_view()` keyed to it; the employer filter refitted to
  the rebuilt companies page; a new ticket number, since master's SGSAL-032 is different work.
  The test and timing results below were measured on this branch's view, not the merged one.

## Where things stand (updated 2026-12-11, later the same day)

- **Database:** writable again. Migration 029 is applied, the 285 labels are loaded and
  `company_stats` / `market_stats` are refreshed: 961 agencies, 15 government (231 ads),
  63 government-linked (1,073 ads), 171 major (1,177 ads).
- **Careers@Gov: removed (owner decision).** No adapter, no `--source cag`, no workflow step, no
  env vars, no "every ad from Careers@Gov" rule. Government = UEN entity type `GA` or a curated
  row. The 1,982 historical `cag:` rows stay in `jobs`, all inactive. Do not re-add the source.
- **Code:** on branch `sgsal-032-employer-types`, pushed. Not merged, not deployed (see the blocker above).
- **Left:** steps 6 and 7 below.

Reference docs: spec `docs/superpowers/specs/2026-12-11-employer-types-design.md` and plan
`docs/superpowers/plans/2026-12-11-employer-types.md` (both written before the Careers@Gov
removal), ticket `tickets/SGSAL-032.md`, CLAUDE.md design facts 5 and 13, CHANGELOG entry
"SGSAL-032 employer types".

## Steps 0 to 2: done

Read-only lifted, migration 029 applied, labels loaded, views refreshed. To change a label, edit
`scripts/seeds/company_labels.csv`, run `scripts/load_company_labels.py --dry-run`, then without
the flag, then refresh `company_stats` and `market_stats` (in that order).

## Step 3: dropped

Was the Careers@Gov crawl. Not happening.

## Steps 4 and 5: done (2026-12-11)

- 64 tests pass against the live database, none skipped (`test_company_stats`,
  `test_employer_types`, `test_migration_027/029`, `test_company_registry`, `test_smoke`).
  Run pytest with the env loaded: `uv run --env-file .env python -m pytest ...`.
- Scoped search timing on a local API against production, "Data Analyst" query: first call
  6.4 s (government & government-linked) and 6.0 s (major), repeat calls with a different
  description 2.9 to 3.9 s; government and government-linked alone 2.9 s. The unscoped check took
  7.5 s on the same cold server, so the filter adds little. No `scoped employer-type search timed
  out` line was logged; every scope returned 20 open, correctly tagged cards and the pay range
  and percentile were identical to the unscoped check.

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
3. `frontend/content/findings.ts` quotes "78" and "171" as of 11 Dec 2026. Update the figures and
   date if it ships on a later day.
4. Set `tickets/SGSAL-032.md` and `TICKETS.md` to `done`; add the as-shipped counts to the ticket.

## Open questions and weak spots

- **Curated list accuracy.** `scripts/seeds/company_labels.csv` (285 rows): the STI rows come from
  the Wikipedia list dated 2 May 2026; the Fortune Global 500 and Temasek-ownership rows were
  written from memory. Singtel and Singapore Airlines are marked government-linked on the belief
  that Temasek holds a majority; confirm. AIA and Micron were left out for lack of a citable basis.
- **Lists go stale.** The STI changes quarterly and the Fortune list yearly; the basis text carries
  the list date. Edit the CSV and rerun the loader; it deletes rows no longer in the file.
- **Government rule.** Automatic only for UEN entity type `GA`.
  Statutory boards are curated because UEN types `GB`/`GS` also cover the Law Society, the Academy
  of Law and independent schools. A statutory board that first posts later needs a CSV row.
- **Dashboard untouched.** `market_stats` still splits only direct vs agency (SGSAL-031 is open).
- **Lint.** `npm run lint` is not configured in `frontend/` (it prompts for setup), so only `tsc`
  and the build compile step were run. `npm run build` fails locally at page-data collection
  without `NEXT_PUBLIC_API_URL`; that is unrelated to this change.

## If you hand this to Claude

Say: "Read docs/SGSAL-032-handoff.md and continue from step N." Step 7 ships to production, so
confirm it explicitly.
