---
id: SGSAL-035
project: salary-matching
title: Checker — "Government and major employers only" tick-box before the search; label list review
status: done
priority: high
type: feature
labels: [frontend, product, data]
created: 2026-12-18
updated: 2026-12-18
depends_on: [SGSAL-034]
blocks: []
---

## Summary

Owner's aim for the employer labels: when comparing jobs on the checker, cut out the mass of
companies nobody recognises. SGSAL-034 put five "Employers" chips on the results; this ticket
adds the same choice to the search form, so the first set of cards is already limited.

## What changed

- **Checker form** — a tick-box "Government and major employers only" above the submit button.
  Ticked = `employer_types: [government, gov_linked, major]` on the search; unticked = every
  employer. It is the same state as the results-page chips (`employerCats`), so the two always
  agree and the choice carries over to the next search. If the chips were left on another set
  (for example agencies only), the form says so and offers "Show all employers".
- **Cards only** — as in SGSAL-033/034 the pay range, percentile and verdict never change.
- `frontend/lib/employerCategories.ts`: `PUBLIC_AND_MAJOR`, `isPublicAndMajorOnly`.
- No backend change, no migration.

## Label list review (2026-12-18)

`scripts/seeds/company_labels.csv` matched the database exactly (dry run: 0 insert / update /
delete) before the edits below. 57 of 285 rows match no company with an open ad today.

**Added to the CSV (30 rows, same rules as before, loaded 2026-12-18):**
National Parks Board (statutory board); Surbana Jurong ×4, ST Engineering Info-Security, Ensign
InfoSecurity (Temasek-owned); Great Eastern Life, United Overseas Bank Limited (a second
spelling of UOB), United Overseas Insurance, UOL ×3, Jardine Engineering, Keppel Capital
International (STI groups); Agricultural Bank of China, Alibaba SEA Holding, Lazada, Abbott ×3,
Coca-Cola, CMA CGM, Saint-Gobain, Denso, Citicorp Investment Bank, SMBC Nikko, CITIC ×3
(Fortune Global 500 groups). Together about 70 open ads. Group membership is from memory of
the lists, not re-checked against the sources on the day.

**Open questions for the owner:**

1. ~~Deloitte's basis is wrong.~~ Decided 2026-12-18: a fourth basis for `major`, "Member firm
   of a Big Four accounting network". Deloitte's 8 rows now cite it (they cited the Fortune
   Global 500, which does not list the Big Four) and 7 rows were added for Ernst & Young / EY
   (4), KPMG (1) and PwC (2). The CSV has 322 rows.
2. *Well-known employers that no current rule covers* (open ads / all-time): Micron 124 / 2,021,
   TikTok 117 / 741, ByteDance 92 / 576, Applied Materials 37 / 345, STMicroelectronics 46 / 242,
   GlobalFoundries 14 / 192, Parkway Hospitals 20 / 189, Prudential 13 / 128, SPH Media 19 / 126,
   Grab 10 / 124, Raffles Hospital 12 / 123, Stripe 4 / 119, Dyson 7 / 103, Shopee 4 / 90,
   Seagate 9 / 86, Income Insurance 15 / 85, NTUC FairPrice 7 / 71, Bloomberg 2 / 64, SBS Transit
   5 / 53, Infineon 6 / 51, BCG, Bain, McKinsey. A wider published list (for example the Forbes
   Global 2000) would cover most of the listed ones; private firms (ByteDance, Stripe, Dyson,
   the consultancies) would need a second basis.
3. *Not checked against the 2025 Fortune list, left out:* AIA, AIG, Olam, Netflix, Visa,
   Mitsubishi Heavy Industries. *Ownership not checked, left out:* Changi Airport Planners and
   Engineers.

## Known limits (unchanged from SGSAL-033/034)

- Government, government-linked and major employers hold about 3.6% of open ads and 3% of all
  ads ever seen (24,900 of 833,255), so the toggle narrows the cards a lot.
- A label exists only while the company has an open ad (`company_stats` keeps companies with
  `active_count > 0`), so closed ads of a labelled employer with nothing open count as "other".
- The labelled-only search looks at closed ads only among the 500 nearest; beyond those it
  scans open roles only (the closed-history scan took 5–11 s cold on 2026-12-11).

## Checks (2026-12-18, local servers against production data)

- `npx tsc --noEmit` clean. The frontend has no test runner and `next lint` is not configured.
- Form HTML contains the tick-box and its label.
- "Data Analyst", $5,000: without the set, 20 cards (10 agency, 8 unlabelled, 1 major, 1
  government); with `[government, gov_linked, major]`, 20 cards (8 major, 8 government-linked,
  4 government). Median $4,750 and percentile 58.3 identical in both. 18.3 s (cold) and 8.8 s.
- Loader dry run with the new CSV: 30 insert, 0 update, 0 delete; all 30 resolve to a company.
- Not done: a click-through in a browser (the browser extension was not connected).

## Shipped 2026-12-18

`master` at `63f08cd`. `company_labels` loaded (37 insert, 8 update, 0 delete; 322 rows) and
`company_stats` refreshed (40 s). Companies with open ads: government 14, government-linked 67,
major 190 (271 in all, was 234), holding 2,574 open ads (was 2,375). Live: the checker page
serves the tick-box; `/api/companies/stats` returns National Parks Board under government and
Ernst & Young, KPMG and PwC under major. The checker's card labels refresh hourly in the API
(`_employer_keys`). Not done: a live checker search with the box ticked, and a click-through
in a browser (the browser extension was not connected).

## Still open

Questions 2 and 3 above (a wider rule for `major`; the unchecked candidates), and the three
known limits.
