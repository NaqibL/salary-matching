# Changelog

Technical record for Lowball (sglowball.vercel.app). Newest first. Public-facing notes live on
the site's [Findings](https://sglowball.vercel.app/findings) page, which links here per entry;
headings below are stable anchors, so keep them when editing. Tickets are under `tickets/`,
design notes under `docs/superpowers/specs/`.

---

## SGSAL-036 AI-assigned employer labels

**2026-12-20.** The `major` label stops being list-matching. Every non-agency company with an
open ad (12,922) was looked at once by a model and answered `government`, `gov_linked`, `major`,
`none` or `unknown`, with the parent group, a one-sentence basis and a confidence. `major` now
means large or widely known: the company or its group is listed, has about 1,000 staff or more,
about S$100M revenue or more, or is a household name. The first run was done by 65 Claude Sonnet
agents (`scripts/seeds/company_ai_answers.csv`); new companies are answered daily through
OpenRouter (`COMPANY_LABEL_MODEL`, default `anthropic/claude-sonnet-5.5`) by a step in
`daily-embed.yml`. Migration 031 (additive, no view rebuild): table `company_label_answers`;
`company_labels.source` (`curated` | `ai`); `none` allowed as a curated label, which blocks an
AI label. `Storage.sync_ai_company_labels()` copies answers at confidence 0.8 or more into
`company_labels`; curated rows always win and the loader no longer touches AI rows. Result at
0.8: 1,177 more labelled companies (1,160 major, 14 government-linked, 3 government); open ads at
a labelled non-agency employer go from 2,472 to 7,468 of 42,094. Against the 262 labels that
already existed the model labelled 247 and gave 236 the same label. The labelled-employer card
scan with the larger set takes 0.6–1.8 s (cap 6 s). Checker and companies pages need no code
change beyond copy: the tick-box, chips and tags read the same view. Limit: answers come from
model memory with no lookups.

**Pay range follows the employer filter.** Until now an employer filter changed the cards only.
The range, percentile and verdict are now computed from ads at the chosen employers, open and
closed; `range_scope` in the response says which employers were used (`null` = all). The pool is
the 100 nearest postings at those employers (same size and salary rules as the unfiltered pool),
limited to ads whose similarity is within 0.05 of the weakest ad in the unfiltered pool; with
fewer than 20 salaried ads the range falls back to all employers and the page says so. Migration
032: `employer_posting_vectors`, one halfvec(768) row per posting with an ad at a labelled
employer (about 45,000 rows), with its own HNSW index, kept in step at crawl end by
`Storage.refresh_employer_posting_vectors()`. Filtering a deep scan of the main index took
11–13 s per search and was rejected. Sets that include agencies or unlabelled employers filter
the 500 nearest ads. The results page reloads the whole result on a chip change.

## SGSAL-035 employer tick-box before the search

**2026-12-18.** Checker form: a tick-box "Government and major employers only". Ticked sends
`employer_types: [government, gov_linked, major]` with the search, so the first cards already
leave out recruitment agencies and unlabelled employers. It is the same state as the results
page's "Employers" chips; cards only, percentiles and verdict unchanged. No backend change, no
migration. Labels: a fourth basis for `major`, "Member firm of a Big Four accounting network"
(Deloitte's rows cited the Fortune Global 500, which does not list the Big Four; Ernst & Young,
KPMG and PwC were unlabelled), and 30 rows under the existing rules (National Parks Board,
Surbana Jurong, Great Eastern, UOL, a second spelling of UOB, Alibaba/Lazada, Abbott and
others). `company_labels.csv` goes from 285 to 322 rows.

## SGSAL-034 employer category filter

**2026-12-11.** The single-choice employer selects of SGSAL-033 become one filter with five
categories that combine freely: `government`, `gov_linked`, `major`, `agency`, `other` (no
label). They split every company exactly once (15 + 63 + 171 + 992 + 13,180 = 14,421). No
migration. Storage: `get_company_stats(employer_types=[...])` (supersedes `employer_type` and
`agency`; all five = no filter). API: `employer_types` on `GET /api/companies/stats`
(comma-separated) and on `POST /api/lowball/check` (list); the older `employer_type` values still
work. Checker: an "Employers" chip row in the similar-roles filter bar, debounced 600 ms, kept
across searches; it restricts the cards only, percentiles and verdict are unchanged. Sets made
only of labelled categories use the exact open-role scan (6 s cap); sets with `agency` or `other`
filter the 500 nearest ads. Companies page: five tick-boxes replace the select and the "hide
agencies" tick-box; default is everything except agencies; URL `?employers=`; older
`?employer=` / `?agencies=show` links still resolve. On the companies page an unlabelled firm
that hires for clients counts with the agencies; on checker cards it has no label and falls
under "other".

## SGSAL-033 employer types

**2026-12-11.** (Numbered SGSAL-032 while in progress; renumbered because master's company name /
pay kind / hires-for-clients work already uses that number and migration 029.)
One `employer_type` per company: `agency` (rule unchanged), `government`,
`gov_linked`, `major`, or none. Migration 030 (`030_employer_types.sql`) adds `company_labels` (curated rows matched by UEN or
by lower(canonical name); source of truth `scripts/seeds/company_labels.csv`, loader
`scripts/load_company_labels.py` with `--dry-run`) and rebuilds `company_stats` as the migration-029 view plus
`employer_type`, `employer_basis` and `name_variants`; `market_stats` is dropped and recreated
unchanged because it joins `company_stats`. Government = UEN entity type `GA` or a curated row. The first draft also used UEN `GB`/`GS`; a read-only run of the view
showed those tag the Law Society, the Singapore Academy of Law and four independent schools, so
statutory boards are curated instead. Government-linked (public universities, public healthcare,
majority government/Temasek-owned companies) and major employer (Straits Times Index list of
2 May 2026, Fortune Global 500 2025 list, full-bank groups) are curated only; nothing is tagged
from a name keyword. Verified read-only against production before applying: the new view matches
the migration-027 view on every existing column for all 14,404 companies; 15 government, 63
government-linked and 170 major-employer companies with live ads (217 / 1,070 / 1,175 ads).
Applied 2026-12-11: 15 / 63 / 171 companies (231 / 1,073 / 1,177 ads), 961 agencies.
API: `employer_type` on `GET /api/companies/stats` (supersedes `agency`) and on
`POST /api/lowball/check`, where it restricts the cards only (`cards_scope`); percentiles and the
verdict are computed from the unscoped pool as before. Scoped cards = matches among the 500 nearest
plus open roles at those employers from an exact scan (`get_jobs_ranked_by_employer_types`, 6 s cap).
Scanning those employers' closed history as well measured 5-11 s on a cold cache and a filtered
HNSW pull of the nearest 8,000 took about 19 s, so the scan is open-roles-only. UI: `EmployerTag`
(tooltip shows the basis) and "Employer type" select on the checker; "Employer type" select on the
Companies page (`employer=public|major`) beside the hide-agencies tick-box, the label shown where the
agency note is; label and basis line on the company profile.
Careers@Gov removed (owner decision, 2026-12-11): the source adapter (`cag_source.py`), the
`--source cag|all` CLI values, the `CAG_ALGOLIA_*` env vars and the draft "every ad from Careers@Gov"
government rule are gone; MyCareersFuture is the only source. No ad had arrived from it since
2026-03-10. The 1,982 historical `cag:` job rows stay in `jobs`, all inactive (20 of them from a
test crawl on 2026-12-11 that was rolled back to inactive). Spec (written before the removal): `docs/superpowers/specs/2026-12-11-employer-types-design.md`.

---

## SGSAL-030 dashboard and companies v3

**2026-11-08.** `market_stats` materialised view (migration 028; long format `dimension/key` =
`total/all`, `family/<role_family>`, `poster/direct|agency`, `bucket/1|2|3-5|6-10|11+`), refreshed
at crawl end after `company_stats`; `GET /api/dashboard/market-stats-public` (1 h cache) feeds the
whole public dashboard, so nothing aggregates `jobs` per request. Dashboard rebuilt as one scroll in
four sections: This week (six tiles with scope words: live ads ± 7 days, new this week vs the week
before, median days an ad stays up, median advertised monthly base, share posted before, share from
agencies; the added/removed chart with a local 30/90/365 switch), Job types (24-row table: live ads
with inline bar, median advertised monthly base, new this week, posted before %, from agencies %;
rows link to the companies page; pay by seniority as a table), Most requested skills (top 10 with a
job-type select), Posted before (share tiles incl. direct vs agency, share by job type with the
all-types reference line, times-posted histogram). Cut: active-jobs area chart, MCF-category chart
and drilldown, employment-type pie, position-level bar, salary histogram, skills trend, the 20-row
most-reposted table (endpoint kept for profiles). Companies: "Direct employers · Recruitment
agencies · All" segmented control (`who=`), "Distinct ads" and "Posted before" columns, default
sort by distinct ads, openings floor scoped to the chosen job type (default 3 within a type).
Profile: "Median advertised monthly base", "Posted before", hire-mix above openings, two MCF mini
charts removed. Not shipped: per-job-type 4-week change, because role families were only ever
classified on active ads and the 4–8-week cohort sits in `other` (see the ticket). Design:
`docs/superpowers/specs/2026-11-08-dashboard-companies-v3-design.md` (design agent) with a
product-manager critique applied (segment label, "ads stay up" tile, direct-vs-agency as a tile).

## SGSAL-028 companies registry and agency label

**2026-11-08.** `companies` table (migration 025) stores each posting company's UEN and SSIC
codes, captured by the crawler from MCF job detail (`postedCompany.ssicCode2020`) and backfilled
by `scripts/backfill_companies.py` (~14.8k companies, ~2/s). `company_stats` v3 (migration 027)
derives `is_agency`: SSIC 78xxx, or a recruitment-style name (recruit, staffing, headhunt,
employment agency, personnel, human resource, HR, manpower) whose registration is known and is
not a public body (SSIC 72, 84, 85, 86, 91, 94 excluded; names containing "ministry" excluded).
Bare name keywords are never used; CAG companies are never tagged. The earlier heuristic (10+
role families) mislabelled NUS, NTU, A*STAR and Micron and was removed. The checker's card tag
reads the same set via `get_agency_company_keys`, which derives from the view. Companies page v2
(Company, Openings, Hires mainly, per-family median when a family is selected; agencies hidden by
default), profile v2 (registered industry, "1 in N" reposts with the typical-company figure,
repeat postings), dashboard tiles for visitors (Live jobs, New this week, Companies hiring,
Postings tracked) with pipeline counts moved to `/admin`. Reviews: a code-review agent (17
findings, high and medium fixed in 62f2d0c) and a job-seeker agent on production (fixes in
cb2efc1). Spec: `docs/superpowers/specs/2026-11-08-ux-v2-agencies-open-roles-design.md`.

## SGSAL-027 checker shows open roles first

**2026-11-08.** `check_lowball` ranks the 500 nearest postings, puts open ones first and fills with
closed; the percentile pool stays the closest `top_k*5` historical ads with compliant ranges.
Response carries `open_matched`. Verified on production: a Data Analyst check returned 20 closed
cards before, 59 open of 98 after. Copy: "{n} closest ads · {open} open now", "{pct}% match",
ordinal percentiles. Chips became sentences: "Posted N times since Mon YYYY", "Same ad under N
company names", "Also posted directly by X".

## SGSAL-026 companies explorer

**2026-11-08.** First version of the filterable Companies page on a `company_stats` materialised
view (migration 024, refreshed at crawl end after `posting_groups`). Superseded the same day by
SGSAL-028 after review: role-mix bar, repost-rate bar and "Tracked since" removed; the
family-spread agency heuristic replaced.

## SGSAL-025 halfvec index cut-over

**2026-11-08.** `idx_job_embeddings_halfvec`, a `halfvec(768)` HNSW expression index (migration
023), replaced the full-precision index: 719 MB vs 1,910 MB, `job_embeddings` 5.2 GB to 3.3 GB,
database 9.0 GB to 7.1 GB. The post-delete `VACUUM` that had run 9 hours against the old index
was cancelled; after the drop it took 1.5 minutes. Job-side similarity queries must keep the
exact `embedding::halfvec(768) <=> %s::halfvec(768)` expression. Remaining steps in the ticket:
re-embed old-model vectors with v2, role-family routed partitions, cold-tier quantisation.

## SGSAL-024 posting history and one vector per ad

**2026-11-07 to 08.** `jobs.content_hash = posting_key(title, description)` (company excluded)
and `canonical_job_uuid` make every repost share one embedding, one set of LLM fields and one Jev
label. `backfill_posting_keys.py --apply` deleted 255,252 duplicate vectors (627,040 to 371,788
rows). `posting_groups` (materialised view) feeds the repost chips, `/api/jobs/{uuid}/reposts`,
the dashboard's most-reposted table and the company pages. Findings at the time: 45% of all
vectors were exact reposts; 5,753 posting groups span two or more company names. Policy decided
2026-11-07: never prune job rows or expired postings; vectors are deduplicated and compressed
instead. Dashboard summary became canonical-aware (a job is searchable when a vector exists for
it or its canonical posting): 664,978 searchable of 716,225 seen, 371,788 vectors.

## SGSAL-022 Jev role families

**Oct to Nov 2026.** 24 role families and a seniority tier per job via a TypeSafe Jev classifier
through the OpenRouter decisions API, written to `jobs.role_family` / `role_conf` / `tier_conf`;
legacy KMeans/LR classifiers removed. Cleaner model switched to `google/gemma-4-26b-a4b-it` after
a shootout. Backfill is resumable and runs after the daily embed.

## SGSAL-019 hot jobs

**2026-07-01.** `/hot-jobs` surfaces live roles paying above the median of their peer group,
scored post-crawl against a separate `hot_jobs_cluster` (k=23). Salary-baseline and percentage
caps guard against outliers. Shipped the day of the Straits Times feature.

## June 2026 methodology and matching model

- Headline figure is the median (P50) of similar ads; P25/P75 shown for context (2026-05-26,
  2026-06-02).
- Each ad counts as the midpoint of its advertised range; ranges with `max > 2 × min` are excluded
  from the benchmark pool (EP compliance rule), validated against real postings with a recruiter
  contact.
- Salary figures labelled "Monthly base salary (SGD)"; recruiter caveat that posted ranges run
  10 to 20 percent above actual offers.
- Fine-tuned embedding models `NaqibL/bge-base-sgmarket-v1` (2026-06-09, 85% pairwise accuracy)
  and `v2` (2026-06-15, 87.5%, cross-function hard negatives); all embeddings re-indexed
  (2026-06-16). Seniority filter added to the checker.
- Reliability: connection-pool sizing, `SET LOCAL` for `hnsw.ef_search` behind PgBouncer,
  stale-SSL recovery, thundering-herd guard, cache sweeper for a memory leak.

## May 2026 public launch

**2026-05-31.** Rebranded from "SG Salary" to Lowball; `/` and `/lowball` consolidated; Open Graph
previews. A structured security review ran before the repo and site went public and every
blocker it raised was fixed. Companies browse and profile pages, company-name canonicalisation,
and public job-detail pages shipped in the weeks before launch (2026-05-10 to 05-29).

## April 2026 prototype

**2026-04-05.** First commit. Job-description ingestion, embedding pipeline, salary search, daily
crawl, LLM cleaning pass for `min_years_experience`, seniority and canonical skills. Pivoted to
the salary checker as the core surface on 2026-05-16.

---

# Earlier entries (detailed, as written at the time)

## 2026-06-02

### Salary checker: EP compliance filter and UX polish

- **Monthly base label** — salary input and result band now explicitly labelled "Monthly Base (SGD)" to match EP/PEP framing
- **Recruiter caveat** — note beneath the salary bar flags that posted ranges tend to run 10–20% above actual offers
- **EP compliance filter** — ranges where `salary_max > 2× salary_min` (malformed outliers) are now excluded from the percentile pool before P25/P50/P75 are computed
- **P50 as headline** — "Typical salary" is now the primary figure; P25/P75 move to secondary context with sample size and methodology note
- **Mobile fix** — job description text on similar-roles cards no longer overflows on small screens (capped scroll height + preserved whitespace)

---

## 2026-05 — Performance and reliability

### Query performance
- Added HNSW index on `job_embeddings.embedding` (`vector_cosine_ops`) — cosine search drops from full table scan to ANN
- Rewrote HNSW query as a subquery to prevent nested-loop over-scan; capped ranked results at 500 to match `ef_search`
- Binary embedding transfer via pgvector psycopg2 adapter — reduces serialization overhead on every vector read
- Active-jobs pool cache (pre-stacked numpy matrix, 15-min TTL) now used by lowball routes, not only matches

### Connection pool and SSL resilience
- TCP keepalives + SELECT 1 probe on connection checkout to catch stale SSL sockets early
- Discard unrestorable connections instead of returning them dirty to the pool
- BaseException handling in `_transaction_cur` prevents pool corruption on KeyboardInterrupt / OOM
- `SET LOCAL statement_timeout` via `_transaction_cur` across all slow queries (PgBouncer-compatible)
- Pool size tuned to 50 (Supabase Pro direct limit: 60)
- Thundering-herd guard on active-jobs pool cache miss to prevent OOM under concurrent cold starts

### Other backend fixes
- `ensure_schema` timeout caught at startup so a slow DB doesn't crash the server on first request
- DB connections opened after MCF API fetch to avoid SSL expiry during long crawls

---

## 2026-04 — Company pages and public launch

### Company Explorer
- **Companies browse page** — list all hiring companies with popular filter; recruitment agencies excluded
- **Company profile page** — salary range, hiring patterns (monthly listings), top skills breakdown, latest openings
- **Company canonicalization** — LLM-assisted dedup merges variant spellings; `company_canonical` used throughout autocomplete and lookup
- **Custom CompanyCombobox** — replaces native `<datalist>` for reliable overflow behaviour; bloat/agency names filtered from suggestions

### Public launch hardening
- Removed Sign In nav link — public users no longer funnel into the auth gate
- Job detail page and endpoint made publicly accessible (no auth required)
- Rate limiter IP detection fixed; input validation hardened on lowball and companies routes
- Open Graph meta tags + static OG screenshot for link previews

### Rebrand
- Renamed from "SG Salary" to **Lowball** across the UI
- Consolidated `/` and `/lowball` — homepage is now the full salary checker; `/lowball` redirects

---

## 2026-03 — Salary checker core and LLM enrichment

### Salary Checker
- Launched `/lowball` salary checker — paste a job title + description, get a percentile band vs. live market data
- Company filter tab — narrow results to what a specific employer pays
- Salary midpoint used for percentile calculation when both min and max are present

### LLM enrichment
- `GeminiFlashCleaner` (Gemini 2.5 Flash Lite via OpenRouter) runs during embed to extract `min_years_experience`, inferred seniority, and canonical skills
- Enriched fields surface on similar-roles cards (experience badge, seniority tag, skill chips)
- LLM hints never override scraper-provided salary, position levels, or employment types

### Infrastructure
- Removed DuckDB — Postgres/Supabase is the only backend
- HNSW `ef_search = 100` set at query time via `SET LOCAL` (PgBouncer-compatible)
- Telegram job digest bot for personal use
