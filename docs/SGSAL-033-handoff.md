# SGSAL-033 employer types — handoff

Written 2026-12-11. Pick up from here.

## Shipped 2026-12-11

Merged to `master` (`5d1121a`), pushed, Railway deployment `5cb351b4` live, live API and findings
page checked. Left: a browser click-through (step 6) and the curated-list confirmations under
"Open questions". Everything below is the record of how it got here.

## State on 2026-12-11 after merging origin/master (renumbered SGSAL-033)

The branch had been cut from a master 7 commits behind `origin/master`. Those commits (companies
pages rebuilt, checker fixes, company name merging / pay kinds / "hires for clients", migration
`029_company_stats_v4.sql`, called SGSAL-032 on master) are now merged in; this work is SGSAL-033.

- **One view definition:** `scripts/migrations/030_employer_types.sql` = master's 029 view
  unchanged plus `employer_type`, `employer_basis`, `name_variants`. `is_agency` is master's rule.
- **Validated read-only against production (nothing written):** 14,421 companies; 981 agencies
  (the 961 registration-based plus 20 from the licence-number rule), 11 firms hiring for clients,
  15 government (231 ads), 63 government-linked (1,073 ads), 171 major (1,177 ads); `is_agency`
  equals `employer_type = 'agency'` everywhere; Ministry of Football, the Law Society and Hwa
  Chong untagged.
- **Production database:** migration 030 applied 2026-12-11 09:15 UTC (99 s). `company_stats`
  carries the 029 columns and the employer types; `company_labels` holds the 285 rows. The
  deployed crawl leaves this view alone (it only checks for `hires_for_clients`).
- **Careers@Gov:** removed, owner decision. Do not re-add. 1,982 historical `cag:` rows stay inactive.
- **Frontend:** master's companies page kept; an "Employer type" select (`?employer=public|major`)
  sits beside the hide-agencies tick-box; labels show where the agency note does (basis on hover);
  the company profile shows the label and its basis. The checker's "Employer type" select is as built.
- **Verified on the merged code against production:** all 226 tests pass, none skipped;
  frontend type-checks. Checker, "Data Analyst" query on a local API: unscoped 4.0 s; government
  & government-linked 2.9 s, government 3.0 s, government-linked 3.5 s, major 5.7 s, direct 1.9 s;
  20 open, correctly tagged cards each time, pay range and percentile identical to the unscoped
  check, no timeout logged. Companies API: all 14,421, direct 13,429, agency (incl. firms hiring
  for clients) 992, government & linked 78, major 171; the NUS profile returns its label and basis.
- **Not verified:** anything in a browser.

## Next steps

Browser check and ship: below.

## Step 6: browser check (local dev, then production)

- **Checker (`/`):** run a check, change "Employer type" to each option. Cards change and carry the
  right tag; the pay range and percentile do not move; the note under the filter bar names the
  scope; an empty result offers "Show all employers".
- **Companies (`/companies`):** "Employer type" select; `?employer=public` and `?employer=major`
  load directly; labels show a basis on hover; the tick-box still hides agencies and client-hiring firms.
- **Company profile:** a government-linked company (e.g. NUS) shows the tag and the basis line; an
  agency shows no basis line; an untagged company shows nothing new.
- **Findings (`/findings`):** new entry at the top, three new glossary terms.
- Spot-check that "MINISTRY OF FOOTBALL PRIVATE LIMITED", the Law Society and Hwa Chong are untagged.

## Step 7: ship

1. Merge `sgsal-032-employer-types` into `master` (fast-forward now) and push.
2. Backend (Railway) must be live before the frontend (Vercel) matters: an old backend ignores
   `employer_type` and returns unfiltered results rather than failing.
3. `frontend/content/findings.ts` quotes "78" and "171" as of 11 Dec 2026. Update the figures and
   date if it ships on a later day.
4. Set `tickets/SGSAL-033.md` and `TICKETS.md` to `done`; add the as-shipped counts to the ticket.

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

Say: "Read docs/SGSAL-033-handoff.md and continue from step N." Step 7 ships to production, so
confirm it explicitly.
