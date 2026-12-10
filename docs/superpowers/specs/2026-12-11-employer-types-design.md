# Employer types — government, government-linked and major-employer labels (SGSAL-032)

Date: 2026-12-11. Status: design, awaiting owner review. Scope approved in chat on 2026-12-11.

## Goal

Today a company is either a "Recruitment agency" or untagged. This adds three more labels and
makes all four usable as a filter, so a visitor can restrict the checker's similar roles and the
companies page to, for example, government employers only.

## Findings that shape the design (probed 2026-12-10, read-only)

| Fact | Number |
|---|---|
| Companies with live ads (`company_stats`) | 14,448, carrying 68,386 live ads |
| Tagged agencies | 983 companies, 23,953 live ads |
| Companies whose UEN entity type is `GA`/`GB`/`GS` and have live ads | 18 companies, 124 live ads |
| Careers@Gov rows in `jobs` | 1,962, none active, last seen 2026-03-10 |
| `companies.employee_count` filled | 2,898 of 21,827 (null for DBS, Google, Micron) |
| Public-class SSIC (72/84/85/86), non-agency, live | about 1,200 companies, 4,400 live ads, mixed with tuition centres, private clinics and international schools |

Consequences:

- Core government can be rule-based (UEN entity type, or a Careers@Gov source).
- Government-linked cannot: NUS, NTU, A*STAR, the healthcare clusters and ST Engineering are
  registered like ordinary companies. It needs a curated list.
- "Large / well-known" has no usable signal in our data (head count is mostly empty; ad volume
  ranks direct-sales firms first). It needs a curated list with a cited basis.
- A government filter is thin until the Careers@Gov crawl works again.

## Labels

One `employer_type` per company. Precedence top to bottom; the first match wins.

| Value | UI label | Rule |
|---|---|---|
| `agency` | Recruitment agency | Existing rule from migration 027, unchanged |
| `government` | Government | UEN entity type `GA` (`^[ST]\d{2}GA`), or every job of the company comes from Careers@Gov (`job_uuid LIKE 'cag:%'`), or a curated row. Statutory boards are curated: UEN types `GB`/`GS` also cover the Law Society, the Academy of Law and independent schools (found in validation, 2026-12-11) |
| `gov_linked` | Government-linked | Curated only. Majority government-owned, or a public institution: autonomous universities, public healthcare clusters and their hospitals, companies majority-owned by Temasek or a ministry holding company (ST Engineering, PSA, SMRT, Synapxe) |
| `major` | Major employer | Curated only. Each row cites a checkable basis: STI constituent, Fortune Global 500, or licensed full bank in Singapore |
| `NULL` | (no tag) | Everything else |

Rules that carry over from the agency label:

- Never a bare name keyword. A company without a registration match or a curated row stays untagged.
- A curated row can never turn an agency into something else, and never turns a company into an agency.
- Minority Temasek holdings (DBS) are not `gov_linked`; they qualify as `major` through the STI. Singtel and Singapore Airlines are listed as majority Temasek-owned in the draft CSV and so are `gov_linked`; the owner should confirm those two rows. A*STAR is a statutory board, so it is `government`.
- Copy states the fact and its basis. No judgement words ("top", "best", "reputable").

`is_agency` stays in `company_stats` as `employer_type = 'agency'`, so existing readers keep working.

## Data model

### `company_labels` (new table, migration 029)

```sql
CREATE TABLE IF NOT EXISTS company_labels (
    match_key   TEXT PRIMARY KEY,   -- a UEN, or lower(canonical company name)
    match_kind  TEXT NOT NULL CHECK (match_kind IN ('uen', 'name')),
    label       TEXT NOT NULL CHECK (label IN ('government', 'gov_linked', 'major')),
    basis       TEXT NOT NULL,      -- shown to users, e.g. 'Statutory board under MND'
    source_url  TEXT,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

UEN rows are preferred because they survive renames. Name rows exist for canonical names that
have no registry row (`NUS`, `A*STAR`, `National University Hospital`), and match
`company_stats.company_key`.

### Seed list

`scripts/seeds/company_labels.csv` (columns as above, plus a `company` column for human review that
is not loaded) is the source of truth, checked into the repo (`data/` is gitignored).
`scripts/load_company_labels.py` upserts it and deletes rows no longer in the file; `--dry-run`
prints the diff and, for each row, the company it resolves to and its live-ad count, plus rows
that match nothing.

Sources for the draft: the Singapore Government Directory (ministries, statutory boards, organs
of state), MOH's public healthcare cluster list, the six autonomous universities, Temasek's
published portfolio (majority holdings only), the current STI constituents, the Fortune Global
500, and MAS's list of full banks. Target 150 to 250 rows, limited to entities that have appeared
in `jobs`. **The owner reviews the CSV before it is loaded into production.**

### `company_stats` (migration 029, drop + rebuild)

Adds `employer_type TEXT` and `employer_basis TEXT`. `base` gains a join to `companies` (already
there) for the UEN test and two joins to `company_labels` (by UEN, by canonical key).
`is_agency` becomes `employer_type = 'agency'`. Basis for rule-derived government rows:
"Registered as a government agency / statutory board / government school" from the UEN code, or
"Listed on Careers@Gov". New index on `(employer_type)`.

As with 027, this migration changes columns, so it is applied by hand immediately before the
deploy, and `ensure_schema()` carries the same CREATE.

### `market_stats`

Not changed. The dashboard stays as it is until SGSAL-031 is answered.

## Backend

Storage ABC (`base.py`) and `PostgresStore`:

- `get_company_stats(...)`: new `employer_type` argument (`all | direct | agency | government |
  gov_linked | public | major`). `direct` keeps today's meaning (not an agency); `public` means
  `government` or `gov_linked`. The existing `agency` argument is kept as an alias so cached
  clients do not break.
- `get_employer_type_keys() -> dict[str, tuple[str, str]]`: every spelling (canonical key and raw
  job company names) mapped to `(employer_type, basis)`. Replaces the body of
  `get_agency_company_keys`, which becomes a thin filter over it.
- `get_jobs_ranked_by_employer_types(vector, employer_types, limit)`: nearest OPEN postings among
  companies of those types, keeping the exact `embedding::halfvec(768) <=> %s::halfvec(768)`
  expression. It resolves names through `company_stats.name_variants` so the migration-018 company
  indexes are used, and is capped at 6 s (returns [] on timeout).

Routes:

- `GET /api/companies/stats`: `employer_type` query param; rows carry `employer_type` and
  `employer_basis`.
- `GET /api/companies/{name}/profile`: `stats` carries both fields.
- `POST /api/lowball/check`: optional `employer_type` (`government | gov_linked | public | major |
  direct`). When set, the **cards** come from the scoped search, open roles first as today. The
  percentile pool and the verdict stay on the unscoped nearest ads, and the response says so with
  `cards_scope`. Each card carries `employer_type`. The response cache key includes the new field.
  The in-process key cache follows the existing `_AGENCY_CACHE` pattern (1 h).

Performance, as measured on 2026-12-11: scanning a label's whole history exactly took 5-11 s on a
cold cache (0.3-0.5 s warm), and pulling the nearest 8,000 through HNSW took about 19 s. The cards
therefore combine (a) matches of that type among the 500 nearest, open or closed, which cost
nothing extra, with (b) open roles at those employers from the exact scan. `direct` only uses (a).

## Frontend

All calls through `frontend/lib/api.ts`; types in `frontend/lib/types.ts`.

- `EmployerTag` component replaces `AgencyTag` (which stays as a re-export). One neutral style per
  label; tooltip is the label definition plus the row's basis.
- **Checker** (`LowballContent`, `SimilarRoleFilterBar`): tag on each card; an "Employer type"
  select in the filter bar (All · Direct employers · Government & government-linked · Major
  employers). Changing it refetches with `employer_type`; the existing note is reworded to "The
  pay range above is still based on all matched roles." Empty state: "No similar roles from
  government employers. Careers@Gov ads are included when live."
- **Companies page**: the segmented control becomes Direct employers · Government & linked ·
  Major employers · Recruitment agencies · All. URL param stays `who`.
- **Company profile**: tag in the header and one line with the basis.
- **Findings page**: one entry and three glossary terms, aggregate only, no company named in copy.

## Careers@Gov crawl

First task of the build, because the government label depends on it. Diagnose why nothing has
been seen since 2026-03-10 (the Algolia key in `cag_source.py` is the first suspect, per design
fact 5), fix, run one crawl, and confirm active `cag:` rows. CAG employers get `companies` rows
with `source = 'cag'` so they receive `government` from the rule. If the cause is not a
straightforward key or schema change (for example the site moved off Algolia), stop and report;
the rest of the ticket does not wait on it.

## Error handling

- `company_labels` missing (migration not applied): the view cannot build, so `ensure_schema()`
  creates the table first. Storage readers already tolerate a missing `employer_type` column the
  way `get_agency_company_keys` tolerates a missing view: return no labels.
- Unknown `employer_type` value on any route: treated as `all`.
- Loader: a CSV row with an unknown label or empty basis aborts the whole load.

## Testing

Real Postgres, no mocks (`tests/test_company_stats.py`, `tests/test_smoke.py`):

- Precedence: an SSIC 78 company with a curated `major` row stays `agency`.
- UEN rule: `T08GB0027D` gives `government`; a `GS` school gives `government`.
- Curated name row and curated UEN row both resolve; an unmatched row changes nothing.
- No keyword tagging: "MINISTRY OF FOOTBALL PRIVATE LIMITED" is untagged.
- `is_agency` equals `employer_type = 'agency'` for every row.
- `get_company_stats(employer_type='public')` returns only the two public labels.
- Checker: with `employer_type` set, every card has that type and the percentiles equal the
  unfiltered request's.
- Loader `--dry-run` writes nothing.

Browser check of the checker filter, companies control and a profile before calling it done.

## Out of scope

Dashboard changes (SGSAL-031); sub-types within government (ministry vs statutory board); a
head-count or revenue size band; labels for charities, SMEs or startups; merging agency
duplicates on the checker.

## Rollout

1. CAG crawl fix.
2. Draft CSV, owner review.
3. Migration 029 (table), loader, then view rebuild by hand right before deploy.
4. Backend, then frontend.
5. CLAUDE.md design fact, CHANGELOG, findings entry, checker banner key bump.
