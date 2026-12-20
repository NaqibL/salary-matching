# SG Salary Check — Claude Guide

Singapore salary intelligence tool. Pulls listings from **MyCareersFuture (MCF)**, embeds them with BGE, and serves a Next.js UI centred on salary benchmarking and market analytics.

## Product direction

| Surface | Audience | Status |
|---|---|---|
| **Salary Checker** (`/lowball`) | Public — anyone can use | Core feature, client-facing |
| **Market Dashboard** (`/dashboard`) | Public — anyone can use | Client-facing |
| **Resume Matching** (`/matches`) | Owner only (personal use) | Hidden from nav, code kept |
| **Saved Jobs** (`/saved`) | Owner only (personal use) | Hidden from nav, code kept |
| **Profile** (`/profile`) | Owner only (personal use) | Hidden from nav, code kept |

When working on the frontend, default to improving the salary checker and dashboard experience. Do not surface or promote the matching/saved/profile pages to general users.

---

## Quick start

```bash
# Backend (note: use python -m uvicorn, not uv run uvicorn — script path bug on Windows)
uv run python -m uvicorn mcf.api.server:app --reload --port 8000

# Frontend
cd frontend && npm run dev

# Tests (smoke only, real Postgres via DATABASE_URL, skipped if unset)
# note: use python -m pytest, not uv run pytest — same Windows script path bug
uv run python -m pytest tests/ -v

# All CLI commands
uv run mcf <command>
```

Local dev: copy `.env.example` to `.env`. Set `DATABASE_URL` to your Supabase connection string. Set `ALLOW_ANONYMOUS_LOCAL=true` to skip Supabase auth.

---

## Architecture boundaries — never break these

| Rule | Detail |
|---|---|
| **Storage interface** | All DB access through `Storage` ABC (`src/mcf/lib/storage/base.py`). Never import `PostgresStore` directly in routes. |
| **Frontend API layer** | All API calls through `frontend/lib/api.ts`. Never use `axios`/`fetch` directly in components. |
| **DB** | `DATABASE_URL` (Postgres/Supabase) is required — no DuckDB fallback. |
| **Python deps** | `uv add <package>`. `requirements.txt` is auto-generated for Docker — do not hand-edit. |
| **Tests** | Real Postgres via `DATABASE_URL`. No mocks. No external API calls. Tests skip if `DATABASE_URL` is unset. |

---

## Core data flow

```
External API (MCF REST)
  → incremental_crawl.py        src/mcf/lib/pipeline/
  → Storage (jobs + embeddings) src/mcf/lib/storage/
  → BGE embeddings              src/mcf/lib/embeddings/
  → MatchingService             src/mcf/matching/
  → FastAPI                     src/mcf/api/
  → Next.js Route Handlers      frontend/app/api/
  → Browser
```

---

## Production stack

| Service | Role | Cost |
|---|---|---|
| **Supabase** | Postgres, Auth (JWT/JWKS), Storage (`resumes` bucket) | Free |
| **Railway** | FastAPI via `Dockerfile.api` | $5/mo |
| **Vercel** | Next.js frontend (root dir: `frontend/`) | Free |
| **GitHub Actions** | Daily crawl cron (02:00 UTC / 10:00 SGT) | Free |

---

## Environment variables

**Backend (Railway):**

| Var | Required | Purpose |
|---|---|---|
| `DATABASE_URL` | Prod only | Supabase Postgres connection string |
| `SUPABASE_URL` | Yes | Project URL — used for JWT JWKS verification |
| `SUPABASE_SERVICE_KEY` | Yes | Service role key — used for resume storage uploads |
| `ALLOWED_ORIGINS` | Yes | CORS — comma-separated Vercel + localhost URLs |
| `SUPABASE_JWT_SECRET` | Legacy only | Skip if project uses JWT Signing Keys (new Supabase default) |
| `OPENROUTER_API_KEY` | Optional | Enables the OpenRouterCleaner LLM pass during embed |
| `OPENROUTER_MODEL` | Optional | Cleaner model slug (default `google/gemma-4-26b-a4b-it`) |
| `COMPANY_LABEL_MODEL` | Optional | Model for the daily employer-label step (default `anthropic/claude-sonnet-5.5`); `COMPANY_LABEL_ENABLED=0` turns the step off |
| `LLM_CLEAN_WORKERS` | Optional | Parallel LLM cleaning calls during crawl / re-embed (default 8) |
| `CRON_SECRET` | Optional | Auth for post-crawl cache invalidation webhook |
| `ALLOW_ANONYMOUS_LOCAL` | Dev only | Bypass Supabase auth for local testing |

**Frontend (Vercel):**

| Var | Purpose |
|---|---|
| `NEXT_PUBLIC_API_URL` | Railway API URL |
| `NEXT_PUBLIC_SUPABASE_URL` | Supabase project URL |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | Supabase anon key |

**GitHub Actions secrets:** `DATABASE_URL` (required), `CRON_SECRET` + `CRAWL_WEBHOOK_URL` (optional — enables post-crawl cache invalidation).

---

## Design facts

1. **Matching is pure semantic** — cosine similarity + recency decay. Skills overlap code exists but weight is 0.
2. **Caching stacks (innermost → outermost):** embeddings LRU → active-jobs pool (24 h, `ACTIVE_JOBS_POOL_TTL_SECONDS`; one load is ~650 MB of Supabase egress, cleared by the post-crawl `invalidate-pool` call) → FastAPI matches cache (10 min/user) → FastAPI response cache → Next.js `unstable_cache`. Invalidate in reverse order.
3. **Taste embeddings:** stored as `candidate_embeddings.profile_id = <uuid>:taste` alongside the resume row for the same user.
4. **Job UUIDs:** MCF uses raw API id. Historical Careers@Gov rows are prefixed `cag:<id>`.
5. **Careers@Gov is not a source (owner decision 2026-12-11).** The adapter, the `--source cag` CLI value, the workflow step and the `CAG_ALGOLIA_*` vars were removed; do not re-add them. 1,982 historical `cag:` rows stay in `jobs`, all inactive (never delete job rows); queries that skip `cag:%` rows exist because those rows have no title or description.
6. **First request after deploy:** 30–60 s — BGE model downloads at runtime, not at build time.
7. **LLM cleaning:** `OpenRouterCleaner` (default model `google/gemma-4-26b-a4b-it`, set via `OPENROUTER_MODEL`; `GeminiFlashCleaner` is a kept alias) runs during embed when `OPENROUTER_API_KEY` is set, on a thread pool (`LLM_CLEAN_WORKERS`). Note `OPENROUTER_MODEL` is also read by the owner-only resume cleaner. Extracts `min_years_experience` and `llm_fields_json` (canonical skills, inferred seniority). These are **hints only** — never override scraper-provided `position_levels`, `salary_min/max`, or `employment_types`.
8. **Role family + seniority tier:** `JevClassifier` (`src/mcf/lib/embeddings/jev_classifier.py`, TypeSafe Jev via the OpenRouter decisions API) assigns one of 24 role families and a tier (`T1_Entry..T4_Management`) per job during the crawl. Written to `jobs.role_family` / `role_conf` / `tier_conf`; `role_cluster` now holds `role_families.id` and `predicted_tier` the Jev tier so the matches filters keep working. Role < 0.5 confidence → `other` (id 0). Backfill: `scripts/backfill_role_families.py` (resumable; also runs in `daily-embed.yml` after the embed step, so every new job is classified). Without an `OPENROUTER_API_KEY` the crawl leaves jobs unclassified for that step. The legacy KMeans/LR models were removed (SGSAL-022 C7); the candidate's tier on the matches page is the majority Jev tier of the 30 nearest active jobs (`infer_candidate_tier` in `mcf.matching.service`). `job_run_status` is pruned to 90 days at the end of each crawl.
9. **Posting groups (SGSAL-024):** `jobs.content_hash` = `posting_key(title, description)` (company excluded); `jobs.canonical_job_uuid` points at the group member that owns the `job_embeddings` row, LLM fields and Jev labels. `job_embeddings` holds canonical rows only once the backfill `--apply` has run (a hash can keep a second self-canonical when the first never had a vector); active-job vector queries gate on "some active member owns or points at the vector"; the crawl links reposts in Phase 1 (`mcf.lib.pipeline.reposts`) and skips cleaner/embed/Jev for them. `posting_groups` (materialised view, refreshed at crawl end) feeds the repost badge, `/api/jobs/{uuid}/reposts` and the dashboard's most-reposted table. The checker shows one card per posting (latest occurrence) and counts one salary per posting. Never delete `jobs` rows; vectors are derived and deduplicated, not pruned (policy decided 2026-11-07).

10. **Companies registry + stats (SGSAL-026/028):** `companies` (migration 025) stores each posting company's UEN and SSIC code, captured by the crawler from MCF job detail and backfilled by `scripts/backfill_companies.py`. **"Recruitment agency" = SSIC 78xxx, OR a recruitment-style name (recruit, staffing, headhunt, employment agency, personnel, human resource, HR, manpower) vetted by a known MCF registration that is not a public body (SSIC 72/84/85/86/91/94 excluded, 'ministry' excluded). Never a bare name keyword** — without a registration row a company stays untagged (A*STAR, MOM, e2i, universities, hospitals are never tagged). Rule lives in migration 027; `get_agency_company_keys` derives from `company_stats` so checker cards and the companies page agree. `company_stats` (materialised view, migration 027, refreshed at crawl end right after `posting_groups`) holds one row per company: openings, distinct postings, repost share, multi-company share, company-wide and per-role-family medians, `role_family_counts`, `top_family_share`, registered industry and `is_agency`. `/api/companies/stats`, the company profile and the checker's card tags read it; nothing aggregates `jobs` per request. Copy names facts, never judgements ("Posted 20 times since Mar 2026", "Same ad under 3 company names"; repost rates with context, no "spam" tags).
12. **Public dashboard reads one view (SGSAL-030):** `market_stats` (migration 028, long format `dimension/key`: total, family, poster, bucket; refreshed at crawl end after `company_stats`) feeds `/api/dashboard/market-stats-public` and every tile, the job-types table and the "Posted before" section. Nothing on the dashboard aggregates `jobs` per request. Copy: "Posted before" (never "reposts" in UI), "Median advertised monthly base", "Direct employers · Recruitment agencies · All". The per-family 4-week change is not shown: role families were only classified on active ads, so older closed ads sit in `other`.

13. **Companies list and profile (SGSAL-031):** the list shows three facts per company — name, open roles, typical pay (median of open ads, shown from 3 salaried ads; pay sort ranks only companies with 10+) — with a name search, a job-type select and one "Hide recruitment agencies" tick-box. Search also matches `company_aliases` spellings and a small short-name map (`_SHORT_NAMES` in `routes/companies.py`: NUH, GovTech, …) and ranks exact/short-name/prefix matches first. The profile is built from the company's **open ads in one request** (`get_company_job_counts` + `get_open_jobs_by_company`), so its open-role count, pay sentence, pay-by-job-type table and ad list always agree; `company_stats` is used there only for the registered industry and the agency flag. The Next routes for `/api/companies/stats` and `/api/company/[name]` must stay `no-store` (no `unstable_cache`): saved copies per filter/sort were served for days and made one company show different numbers per view. Formats come from `frontend/lib/companyFormat.ts`. No tiles, icons, pills or charts on these pages.

14. **Company names, pay kinds and client hiring (SGSAL-032, migration 029):**
    - *Names:* `Storage.link_company_name_variants()` runs at crawl end, before the views. It groups displayed names by `mcf.lib.companies.names.name_key` (drops capital letters, the legal form and a trailing place qualifier only), sets one `company_canonical` per group and records the other spellings in `company_aliases`. Sister companies of one brand (SMRT Trains / Buses, the Deloitte entities, NUH / NUHS) are **not** merged. Preview: `scripts/link_company_names.py`; full list and reasoning in `docs/company-name-duplicates.md`.
    - *Pay kinds:* `mcf.lib.companies.pay.pay_kind` (mirrored in the view; `tests/test_company_pay.py` keeps them equal): amounts under $100 are hourly, under $500 daily; "Part Time" or "Internship" with no "Full Time"/"Permanent" is part-time/internship; the rest is `standard`. **Typical pay everywhere on the companies pages counts `standard` ads only**; the others are counted in `nonstandard_pay_count` and listed with their own rate.
    - *Agency, extended:* `is_agency` is also true when 2+ of a company's open ads carry an employment-agency licence number (a licence fact the company states itself). *Hires for clients* (`hires_for_clients`): not an agency, but 30%+ of its described open ads (10+) say the role is with a client or that staff are deployed to one. Public bodies are never flagged by either. The "Hide…" tick-box hides both; `agency=direct` means neither.
    - *View upgrade:* `Storage.upgrade_company_stats_view()` (crawl end) rebuilds `company_stats` + `market_stats` in one transaction when the database predates 029. Queries read the 029 columns through `to_jsonb(cs)`, so the API works on either definition — keep that when adding view columns.

15. **Employer types (SGSAL-033, migration 030):** `company_stats.employer_type` is one of `agency | government | gov_linked | major | NULL`, with `employer_basis` (shown to users) and `name_variants`, added on top of the migration-029 view (every 029 column and rule is kept). Precedence: the agency rule of fact 14 (unchanged, `is_agency` ≡ `employer_type = 'agency'`) → government (UEN entity type `GA` or a curated row) → gov_linked → major (both curated only). Curated rows live in `company_labels`, loaded from `scripts/seeds/company_labels.csv` by `scripts/load_company_labels.py` (`--dry-run` first; the CSV is the source of truth, each row cites a basis). **Never tag from a name keyword, never from UEN `GB`/`GS` alone** (those also cover the Law Society and independent schools), **never from the job source.** Government-linked = public institution or majority government/Temasek-owned; minority holdings (DBS) are `major` via the STI. `get_company_stats(employer_type=...)` supersedes `agency`: `direct` / `agency` keep fact 14's meaning (firms hiring for clients count with the agencies), `public` = government + gov_linked. Companies page: an "Employer type" select (`?employer=public|major`) beside the tick-box; labels appear where the agency note does. Checker: the `employer_type` request field restricts the CARDS only (open roles at those employers via `get_jobs_ranked_by_employer_types`, an exact scan capped at 6 s, plus matches among the 500 nearest); since SGSAL-036 the pay range follows the filter too (fact 18). `upgrade_company_stats_view()` rebuilds when either `hires_for_clients` or `employer_type` is missing. The STI and Fortune lists in the CSV are dated and need a refresh when they change. `major` also covers member firms of the Big Four accounting networks (SGSAL-035, owner decision 2026-12-18). The checker form's "Government and major employers only" tick-box (SGSAL-035) sets the same state as the results-page chips to government + gov_linked + major.

16. **Employer category filter (SGSAL-034):** on top of fact 15, five categories split every company exactly once — `government`, `gov_linked`, `major`, `agency`, `other` (no label) — and combine freely. `get_company_stats(employer_types=[...])` supersedes `employer_type`/`agency` (all five = no filter); there an unlabelled firm that hires for clients counts as `agency`. `/api/companies/stats?employer_types=a,b` and the checker's `employer_types` list use the same names; the older single values still work. Companies page: five tick-boxes (default everything except agencies, URL `?employers=`; `?employer=` and `?agencies=show` still resolve). Checker: an "Employers" chip row in the filter bar, debounced, kept across searches (cards, and since SGSAL-036 the pay range: fact 18); labelled-only sets use the scoped scan, sets with `agency`/`other` filter the 500 nearest. Shared names and labels: `frontend/lib/employerCategories.ts`.

17. **AI-assigned employer labels (SGSAL-036, migration 031):** fact 15's "`major` is curated only" no longer holds. Every non-agency company in `company_stats` gets one answer from a model (`government | gov_linked | major | none | unknown`, plus parent group, a one-sentence factual basis and a confidence), stored in `company_label_answers`. `Storage.sync_ai_company_labels()` copies answers that are a real label, at confidence ≥ 0.8, with a basis, into `company_labels` as `source = 'ai'` name rows; the view is unchanged and picks them up at the next `company_stats` refresh. **A curated row always wins** (`source = 'curated'`, from the CSV) and may say `none` to block a label; `load_company_labels.py` touches curated rows only and re-syncs afterwards. `major` now means "large or widely known": the company or its group is listed, has about 1,000+ staff, about S$100M+ revenue, or is a household name. Agencies keep fact 14's rule and are never sent to the model. Still never: a label from a name keyword alone, from UEN `GB`/`GS` alone, or from the job source. Code: `mcf.lib.companies.labeller` (instructions, `parse_answer`, `plan_ai_label_rows`), `scripts/label_companies.py` (daily step in `daily-embed.yml`, needs `OPENROUTER_API_KEY`; `--from-csv` loads a file of answers). Migration 031 is applied by `ensure_company_label_schema()`, called only by the two label scripts — keep it out of `ensure_schema()`. First run 2026-12-20: 12,922 companies answered by Claude Sonnet agents (`scripts/seeds/company_ai_answers.csv`), 1,177 new labels. Site copy says the labels are AI-assigned.

18. **An employer filter narrows the pay range too (SGSAL-036, migration 032).** This reverses "cards only — percentiles never change" in facts 15 and 16. When the checker has an employer filter, the range, percentile and verdict are computed from ads at the chosen employers, open and closed, and the response says so in `range_scope` (equal to `cards_scope`; `None` = all employers). Rules in `routes/lowball.py`: the pool is the `top_k*5` nearest postings at those employers, same size and same salary rules as the unfiltered pool; an ad counts only if its similarity is within `_RANGE_SIM_MARGIN` (0.05) of the weakest ad in the unfiltered pool; fewer than `_RANGE_MIN_ADS` (20) salaried ads → the range falls back to all employers and the page says so. Labelled-only sets read `employer_posting_vectors` (one halfvec row per posting with an ad at a government / government-linked / major employer, own HNSW index, about 45k rows) through `get_employer_postings_ranked`; sets with `agency` / `other` filter the 500 nearest. `Storage.refresh_employer_posting_vectors()` keeps the table in step at crawl end, after `refresh_company_stats`, and creates it when missing (not in `ensure_schema`); pass `rebuild=True` after any re-embed, because existing rows keep their old vector. Until the table exists the route falls back to the SGSAL-033 open-role scan and an unfiltered range. A deep filtered scan of the main HNSW index was measured at 11–13 s and is not an option. Closed ads at a company with no open ad are still unlabelled (`company_stats` only has companies with an open ad).

11. **Checker cards show open roles first (SGSAL-027):** `check_lowball` ranks the 500 nearest postings, puts open ones first and fills with closed; the percentile pool stays the closest `top_k*5` historical ads by design. Response carries `open_matched`.

---

## Agent routing

Read the relevant agent file before starting work in that area:

| Task area | Agent file |
|---|---|
| Storage, schema changes, migrations | `.claude/agents/db-agent.md` |
| Embeddings, LLM cleaning, BGE pipeline | `.claude/agents/embeddings-agent.md` |
| Frontend, Next.js, components, API client | `.claude/agents/frontend-agent.md` |
| Matching, scoring, Rocchio, caching | `.claude/agents/matching-agent.md` |
| Code review before merging | `.claude/agents/code-reviewer.md` |
| Architecture decisions, scaling | `.claude/agents/design-consultant.md` |
| Supabase, Railway, Vercel, GitHub Actions config | `.claude/agents/infra-agent.md` |
| Live Railway queries (logs, metrics, variables, deployments) | `.claude/agents/railway-agent.md` |

---

## Current roadmap (priority order)

### Performance — salary checker query latency (done)

All three root causes of the slow `/api/lowball/check` endpoint are fixed:

1. **LLM clean on every query** — removed (SGSAL-004). The lowball route embeds the raw description.
2. **pgvector HNSW index** — `idx_job_embeddings_halfvec`, a halfvec(768) expression index (SGSAL-017 → SGSAL-025, migration 023); the job-side similarity queries must keep the exact `embedding::halfvec(768) <=> %s::halfvec(768)` expression or the planner stops using it. `hnsw.ef_search` is set per query in `postgres_store.py`.
3. **Response cache** — 15-min TTL cache on `/api/lowball/check` and `/api/salary/search` (commit cd7a30c), same pattern as `src/mcf/api/cache/response.py`.

Remaining known gap: the active-jobs pool cache (`src/mcf/api/cache/job_pool.py`, 24 h TTL) is only used by the matches route; the lowball route still queries the DB on a cache miss.

### Pipeline — Jev role families (SGSAL-022, in progress)

The daily embed workflow runs `scripts/backfill_role_families.py` after embedding, so every new active job gets a `role_family` / tier. Legacy KMeans/LR classifiers removed (C7). Left for Luqman: E1/E2 (prod auth var, stale secret). Decided 2026-11-07: **never prune job rows or expired postings**; vectors are deduplicated/compressed instead. SGSAL-024 is live (merged 2026-11-08, `backfill_posting_keys.py --apply` run the same day: ≈255k duplicate vectors deleted, 371,788 rows left). SGSAL-025 step 1 is done (2026-11-08): `idx_job_embeddings_halfvec` (719 MB) is the only vector index; `idx_job_embeddings_vector` is dropped — never recreate it. Remaining SGSAL-025 steps: re-embed old-model vectors with v2, role-family routed partitions, cold-tier quantisation. SGSAL-023 covers near-duplicate postings with changed titles.

### Client-facing (salary checker + dashboard)

- ~~**Richer salary results**~~ — done. `min_years_experience`, `inferred_seniority`, `canonical_skills` now surface on similar-roles cards.
- ~~**Salary checker UX polish**~~ — done. Loading context, empty state, smarter reset, mobile layout, description hint.
- ~~**Consolidate `/` and `/lowball`**~~ — done. `/` is now the full checker; `/lowball` redirects.
- ~~**Dashboard improvements**~~ — done (6082f2d). Seniority, top-skills, skills-trend and role-family analytics; skills-trend uses `idx_jobs_posted_or_seen_date` (migration 020).
- ~~**Filters on similar roles**~~ — done (16c7bb5). Client-side filters on the top-20 results.
- **Company dropdown canonicalization** — run `scripts/canonicalize_companies.py` first to populate `company_canonical`. Then update two storage methods: (1) `get_distinct_companies()` — use `DISTINCT COALESCE(company_canonical, company_name)` so duplicates collapse in the autocomplete; (2) `get_active_job_uuids_by_company()` — match on `company_canonical = %s OR (company_canonical IS NULL AND company_name = %s)` so the company results tab still works after canonicalization. Only `PostgresStore` needs updating.

### Personal use only (matching pipeline — do not expose publicly)

- **Filters on matches page** — seniority chips, min-years range, salary slider, employment type chips. Data already in DB. Needs filter params on matching API + filter panel on `frontend/app/matches/page.tsx`.
- **Richer job cards on matches** — experience badge, seniority tag, skill chips on `JobCard`.
- **Experience level on candidate profile** — `target_seniority` and `years_experience` to profile DB + API + UI. Soft boost/penalty in matching pipeline.

---

## Slash commands

| Command | What it does |
|---|---|
| `/crawl-check` | Report recent crawl run stats, job counts, source health |
| `/match-debug` | Run matcher, diagnose top results, suggest tuning |
| `/backfill-status` | Report jobs missing embeddings or LLM fields, estimate backfill time |
| `/schema-diff` | Surface schema divergences between the Storage ABC and PostgresStore implementation |

---

## Other docs

| Doc | What it covers |
|---|---|
| `DEPLOYMENT.md` | Step-by-step Supabase / Railway / Vercel / GitHub Actions setup |
| `README.md` | Public-facing overview and full CLI reference |
| `scripts/LOCAL_CRAWL_WORKFLOW.md` | Local crawl → Supabase export workflow |
| `scripts/BACKFILL_README.md` | Backfilling rich fields for existing jobs |
| `src/mcf/api/README.md` | FastAPI endpoints, caching, auth |
| `src/mcf/lib/*/README.md` | Module-level docs for embeddings, pipeline, sources, storage |
| `frontend/app/components/README.md` | Shared React components |
| `frontend/lib/README.md` | Frontend utilities, types, API client |
