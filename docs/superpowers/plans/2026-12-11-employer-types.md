# Employer Types (SGSAL-032) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give every company one `employer_type` (agency, government, gov_linked, major, or none) and let the checker and companies page filter on it.

**Architecture:** A curated `company_labels` table (seeded from `scripts/seeds/company_labels.csv`) plus a UEN entity-type rule feed two new columns on the `company_stats` materialised view. Storage exposes the type as a filter and as a key map; the checker uses a company-scoped vector search for its cards while the pay range stays unscoped.

**Tech Stack:** Postgres/Supabase (materialised views, pgvector halfvec), FastAPI, psycopg2, Next.js + SWR, pytest against the real database.

**Spec:** `docs/superpowers/specs/2026-12-11-employer-types-design.md`

## Global Constraints

- All DB access through the `Storage` ABC; routes never import `PostgresStore`.
- All frontend calls through `frontend/lib/api.ts`.
- Never tag from a bare name keyword. Agency always wins precedence; `is_agency` must equal `employer_type = 'agency'` and must not change for any company.
- Vector queries keep the exact expression `embedding::halfvec(768) <=> %s::halfvec(768)`.
- Copy states facts and a basis; no "top", "best", "reputable". No company named in editorial copy.
- UI labels: "Recruitment agency", "Government", "Government-linked", "Major employer".
- Dashboard and `market_stats` columns are not changed (the view is only dropped and recreated because it depends on `company_stats`).
- Tests run against the production database through `DATABASE_URL`. **Migration 029 is a production change: apply it only after the owner confirms, right before deploy.** Until then, validate SQL with read-only SELECTs.
- Use `uv run python -m pytest`, never `uv run pytest`.
- Commit and push only when the owner asks.

## File map

| File | Change |
|---|---|
| `src/mcf/lib/sources/cag_source.py`, `.github/workflows/daily-crawl-2.yml`, `src/mcf/lib/pipeline/incremental_crawl.py` | CAG crawl fix; CAG employers written to `companies` with `source='cag'` |
| `scripts/seeds/company_labels.csv` | Curated labels (source of truth) |
| `scripts/load_company_labels.py` | Loader with `--dry-run` |
| `scripts/migrations/029_employer_types.sql` | Table + view rebuild |
| `src/mcf/lib/storage/postgres_store.py`, `base.py` | View SQL copy, filter, key map, scoped search |
| `src/mcf/api/routes/companies.py`, `lowball.py` | `employer_type` param and fields |
| `tests/test_company_stats.py`, `tests/test_employer_types.py` | Storage and loader tests |
| `frontend/lib/types.ts`, `lib/api.ts`, `app/api/companies/stats/route.ts`, `app/api/lowball/check/route.ts` | Types and pass-through |
| `frontend/app/components/EmployerTag.tsx`, `AgencyTag.tsx` | Tag component |
| `frontend/app/lowball/*`, `app/companies/*`, `app/company/[name]/CompanyContent.tsx`, `content/findings.ts` | UI |
| `CLAUDE.md`, `CHANGELOG.md`, `src/mcf/api/README.md`, `tickets/SGSAL-032.md` | Docs |

---

### Task 1: Careers@Gov crawl

Known cause (found while planning): commit 223f476 removed the hardcoded Algolia key, `cag_source.py` now requires `CAG_ALGOLIA_APP_ID` and `CAG_ALGOLIA_API_KEY`, neither is set locally or in any workflow, and both crawl workflows run `--source mcf` only.

- [ ] Step 1: Open the Careers@Gov job search in a browser, read the Algolia app id, search key and index name from its network requests, and confirm `job_index` and the field names used in `get_job_detail` still exist. If the site no longer uses Algolia, stop and report.
- [ ] Step 2: With the two env vars set in the shell only, run `uv run mcf crawl-incremental --source cag --no-embed --limit 5` against a dry check first (`CareersGovJobSource().list_job_ids(limit=5)` in a Python one-liner, no DB writes) and confirm ids and one detail parse.
- [ ] Step 3: In `incremental_crawl.py`, replace the MCF-only registry condition so CAG rows are written too:

```python
if normalized.company_name and normalized.source_id in ("mcf", "cag"):
    company_rows.append({
        "name": normalized.company_name,
        "uen": normalized.company_uen,
        "ssic_code": normalized.company_ssic_code,
        "ssic_code_2020": normalized.company_ssic_code_2020,
        "ssic_description": normalized.company_ssic_description,
        "employee_count": normalized.company_employee_count,
        "source": normalized.source_id,
    })
```

- [ ] Step 4: Add a CAG step to `.github/workflows/daily-crawl-2.yml` after the MCF steps, with `continue-on-error: true` and the two secrets in `env`. Report to the owner that the two GitHub secrets (and `.env` entries) are theirs to add.
- [ ] Step 5: Fix design fact 5 in `CLAUDE.md` (there is no hardcoded fallback).

### Task 2: Curated list and loader

**Produces:** `scripts/seeds/company_labels.csv` with header `match_key,match_kind,label,basis,source_url`; `scripts/load_company_labels.py` with `load(csv_path, store_url, dry_run) -> dict`.

- [ ] Step 1: Draft candidates per source (government directory, MOH clusters, autonomous universities, Temasek majority holdings, STI constituents, Fortune Global 500, MAS full banks). Check the STI and bank lists on the web rather than from memory.
- [ ] Step 2: Resolve each candidate read-only against `companies` (UEN) and `company_stats`/`jobs` (canonical name); keep only entities that have appeared in `jobs`; prefer `uen` rows. `match_key` is the UEN, or `lower(canonical name)`.
- [ ] Step 3: Write the CSV and validate: labels in the allowed set, non-empty basis, unique `match_key`, no row resolving to a company the agency rule tags.
- [ ] Step 4: Loader. Parses and validates the whole file before touching the DB (any bad row aborts), upserts on `match_key`, deletes keys not in the file, and under `--dry-run` only prints inserts/updates/deletes plus, per row, the resolved company and live-ad count, and rows matching nothing.
- [ ] Step 5: Test `tests/test_employer_types.py::test_loader_validation` (pure parsing: bad label raises, empty basis raises, duplicate key raises) and `::test_loader_dry_run_writes_nothing` (row count of `company_labels` unchanged; skipped when the table does not exist).
- [ ] Step 6: Owner reviews the CSV.

### Task 3: Migration 029 and the view

**Produces:** `company_stats.employer_type TEXT`, `company_stats.employer_basis TEXT`; `is_agency` unchanged.

- [ ] Step 1: Write `scripts/migrations/029_employer_types.sql`:

```sql
CREATE TABLE IF NOT EXISTS company_labels (
    match_key   TEXT PRIMARY KEY,
    match_kind  TEXT NOT NULL CHECK (match_kind IN ('uen', 'name')),
    label       TEXT NOT NULL CHECK (label IN ('government', 'gov_linked', 'major')),
    basis       TEXT NOT NULL,
    source_url  TEXT,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE company_labels ENABLE ROW LEVEL SECURITY;

DROP MATERIALIZED VIEW IF EXISTS market_stats;   -- depends on company_stats; recreated below
DROP MATERIALIZED VIEW IF EXISTS company_stats;
```

followed by the 027 view with these changes, then the unchanged 028 `market_stats` statement and all indexes plus `CREATE INDEX idx_company_stats_employer_type ON company_stats (employer_type)`.

In `base`, add columns and joins:

```sql
           (j.job_uuid LIKE 'cag:%')                                    AS cag_row,
           CASE WHEN c.uen ~ '^[ST]\d{2}(GA|GB|GS)' THEN substr(c.uen, 4, 2) END AS gov_code,
           COALESCE(lu.label, ln.label)                                 AS cur_label,
           COALESCE(lu.basis, ln.basis)                                 AS cur_basis,
           CASE COALESCE(lu.label, ln.label)
                WHEN 'government' THEN 1 WHEN 'gov_linked' THEN 2 WHEN 'major' THEN 3 END AS cur_rank
      ...
      LEFT JOIN company_labels lu ON lu.match_kind = 'uen'  AND lu.match_key = c.uen
      LEFT JOIN company_labels ln ON ln.match_kind = 'name'
                                 AND ln.match_key = lower(COALESCE(j.company_canonical, j.company_name))
```

In `agg`, add:

```sql
           max(gov_code)                                                AS gov_code,
           bool_and(cag_row)                                            AS all_cag,
           min(cur_rank)                                                AS cur_rank,
           (array_agg(cur_basis ORDER BY cur_rank) FILTER (WHERE cur_rank IS NOT NULL))[1] AS cur_basis
```

In the final SELECT, add:

```sql
       CASE WHEN a.is_agency THEN 'agency'
            WHEN a.gov_code IS NOT NULL OR a.all_cag OR a.cur_rank = 1 THEN 'government'
            WHEN a.cur_rank = 2 THEN 'gov_linked'
            WHEN a.cur_rank = 3 THEN 'major' END                         AS employer_type,
       CASE WHEN a.is_agency THEN NULL
            WHEN a.gov_code = 'GA' THEN 'Registered as a government agency'
            WHEN a.gov_code = 'GB' THEN 'Registered as a statutory board'
            WHEN a.gov_code = 'GS' THEN 'Registered as a government school'
            WHEN a.cur_rank IS NOT NULL THEN a.cur_basis
            WHEN a.all_cag THEN 'Listed on Careers@Gov' END              AS employer_basis
```

- [ ] Step 2: Validate read-only before anything is applied: run the view's SELECT as a plain query with `company_labels` supplied by a `WITH company_labels(...) AS (VALUES ...)` CTE built from the CSV. Check: `is_agency` identical to the live view for every key; counts per `employer_type`; "ministry of football private limited" untagged.
- [ ] Step 3: Mirror the SQL in `postgres_store.py` (`_COMPANY_LABELS_DDL` before `_COMPANY_STATS_VIEW_SQL` in `ensure_schema`, updated view constant and comment, new index).
- [ ] Step 4: **Owner confirmation, then** apply 029 to production and run the loader.

### Task 4: Storage

**Produces:**
- `get_company_stats(..., employer_type: str | None = None)`; values `all|direct|agency|government|gov_linked|public|major`; when `None`, the legacy `agency` argument applies.
- `get_employer_type_keys() -> dict[str, tuple[str, str | None]]` (lowercased canonical key and raw names → `(employer_type, basis)`).
- `get_jobs_ranked_by_company_keys(query_embedding, company_keys: list[str], limit: int = 200) -> list[tuple[str, float, Any]]`.
- `get_agency_company_keys()` unchanged in result.

- [ ] Step 1: Failing tests in `tests/test_company_stats.py`:

```python
def test_employer_type_filter_and_invariants(store):
    for et in ("agency", "government", "gov_linked", "major"):
        rows = store.get_company_stats(employer_type=et, min_active=1, limit=50)["rows"]
        assert all(r["employer_type"] == et for r in rows), et
    public = store.get_company_stats(employer_type="public", min_active=1, limit=200)["rows"]
    assert all(r["employer_type"] in ("government", "gov_linked") for r in public)
    direct = store.get_company_stats(employer_type="direct", min_active=1, limit=50)["rows"]
    assert all(r["employer_type"] != "agency" for r in direct)
    everything = store.get_company_stats(min_active=1, limit=200)["rows"]
    assert all(r["is_agency"] == (r["employer_type"] == "agency") for r in everything)
    assert store.get_company_stats(employer_type="nonsense", min_active=10, limit=5)["total_matching"] == \
        store.get_company_stats(min_active=10, limit=5)["total_matching"]


def test_employer_rules(store):
    lta = store.get_company_stats_one("Land Transport Authority of Singapore")
    if lta is not None:
        assert lta["employer_type"] == "government" and lta["employer_basis"]
    football = store.get_company_stats_one("MINISTRY OF FOOTBALL PRIVATE LIMITED")
    if football is not None:
        assert football["employer_type"] is None
    keys = store.get_employer_type_keys()
    assert {k for k, (t, _) in keys.items() if t == "agency"} == store.get_agency_company_keys()


def test_scoped_search_stays_in_scope(store):
    keys = [k for k, (t, _) in store.get_employer_type_keys().items() if t == "government"]
    if not keys:
        pytest.skip("no government employers labelled")
    ranked = store.get_jobs_ranked_by_company_keys([0.01] * 768, keys, limit=20)
    assert len(ranked) <= 20
    dists = [d for _, d, _ in ranked]
    assert dists == sorted(dists)
```

- [ ] Step 2: Run, expect failures (`employer_type` unknown argument).
- [ ] Step 3: Implement. Filter clauses:

```python
_EMPLOYER_TYPE_WHERE = {
    "direct": "employer_type IS DISTINCT FROM 'agency'",
    "agency": "employer_type = 'agency'",
    "government": "employer_type = 'government'",
    "gov_linked": "employer_type = 'gov_linked'",
    "major": "employer_type = 'major'",
    "public": "employer_type IN ('government', 'gov_linked')",
}
```

`get_employer_type_keys` selects `company_key, employer_type, employer_basis FROM company_stats WHERE employer_type IS NOT NULL` unioned with the raw active job names mapping to those keys (same shape as today's `get_agency_company_keys`); `get_agency_company_keys` becomes `{k for k, (t, _) in self.get_employer_type_keys().items() if t == "agency"}` and keeps its `UndefinedColumn` fallback to the old query. Scoped search:

```sql
SELECT c.job_uuid, (e.embedding::halfvec(768) <=> %s::halfvec(768)) AS distance, c.last_seen_at
  FROM (SELECT DISTINCT COALESCE(j.canonical_job_uuid, j.job_uuid) AS cu
          FROM jobs j
         WHERE lower(COALESCE(j.company_canonical, j.company_name)) = ANY(%s)) m
  JOIN job_embeddings e ON e.job_uuid = m.cu AND e.embedding IS NOT NULL
  JOIN jobs c ON c.job_uuid = m.cu
 ORDER BY distance ASC
 LIMIT %s
```

Check `EXPLAIN ANALYZE` for the `major` key set; if the company predicate seq-scans `jobs`, match on raw `company_name = ANY(...)` and `company_canonical = ANY(...)` instead so migration 018's indexes are used.
- [ ] Step 4: Add `employer_type, employer_basis` to `_COMPANY_STATS_COLS`; update ABC docstrings.
- [ ] Step 5: Tests pass (after Task 3 step 4).

### Task 5: API

- [ ] Step 1: `companies.py`: `CompanyStatsRow` gains `employer_type: str | None = None`, `employer_basis: str | None = None`; route gains `employer_type: Literal["all","direct","agency","government","gov_linked","public","major"] | None = Query(default=None)`, added to the cache key and passed to storage.
- [ ] Step 2: `lowball.py`: `LowballCheckRequest.employer_type: Literal["direct","government","gov_linked","public","major"] | None = None`; `LowballResult.cards_scope: str | None = None`; `_AGENCY_CACHE` becomes an employer-type cache holding the key map; `_build_similar_jobs` adds `employer_type` and `employer_basis` per card; cache key includes `employer_type`.
- [ ] Step 3: In `_compute_lowball`, when `employer_type` is set: for `direct`, keep rows of `jobs_all` whose company is not an agency; otherwise take `get_jobs_ranked_by_company_keys(vector, keys, limit=200)`, load rows with `get_jobs_with_salary_by_uuids(..., representative=True)`, drop rows with invalid salary or whose own company is outside the key set, dedup, then open-first as today. Percentiles and verdict are computed exactly as before. Set `cards_scope = body.employer_type` and `open_matched` from the scoped rows.
- [ ] Step 4: Smoke test in `tests/test_smoke.py` style: same body with and without `employer_type="public"` returns equal `market_p50`, and every scoped card has `employer_type` in `("government", "gov_linked")`.
- [ ] Step 5: Time the scoped call for each type; if `major` p95 > 1.5 s, switch `major` to the 500-nearest filter and set `cards_scope = "major_nearest"`.
- [ ] Step 6: Update `src/mcf/api/README.md`.

### Task 6: Frontend

- [ ] Step 1: `types.ts`: `EmployerType = 'agency' | 'government' | 'gov_linked' | 'major'`; fields on `CompanyStatsRow` and `SimilarJob`; `CompanyAgencyFilter` widened to `'all' | 'direct' | 'public' | 'major' | 'agency'`; `CompanyStatsParams.employer_type`; `LowballResult.cards_scope`. `api.ts` and both route handlers pass `employer_type` through.
- [ ] Step 2: `EmployerTag.tsx` with `EMPLOYER_LABEL`, `EMPLOYER_TOOLTIP` and props `{ type, basis?, size? }`; `AgencyTag` re-exports through it.
- [ ] Step 3: Checker: tag on cards; "Employer type" select in `SimilarRoleFilterBar` (All · Direct employers · Government & government-linked · Major employers) that refetches; reworded note; empty state from the spec.
- [ ] Step 4: Companies page segmented control with five options; `who` URL param; "other view" count logic kept for direct/agency only.
- [ ] Step 5: Company profile: tag and basis line.
- [ ] Step 6: Findings entry and three glossary terms; bump the checker banner key.
- [ ] Step 7: `npm run lint` and `npm run build`; browser check of the three surfaces.

### Task 7: Docs and close-out

- [ ] CLAUDE.md design fact 13, CHANGELOG entry, ticket status, TICKETS.md.
