"""PostgreSQL-backed storage for incremental crawling and embeddings.

Uses psycopg2. DATABASE_URL must be a libpq-style connection string, e.g.:
  postgresql://user:password@host:5432/dbname?sslmode=require
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

import psycopg2
import psycopg2.extras
from pgvector.psycopg2 import register_vector

from mcf.lib.companies.labeller import plan_ai_label_rows
from mcf.lib.companies.names import name_key, pick_display_name
from psycopg2 import pool as pg_pool
from psycopg2.extras import execute_values

from mcf.lib.storage.base import RunStats, Storage

logger = logging.getLogger(__name__)


# SGSAL-024: must stay identical to the view statement in
# scripts/migrations/022_posting_groups.sql.
_POSTING_GROUPS_VIEW_SQL = """CREATE MATERIALIZED VIEW IF NOT EXISTS posting_groups AS
WITH occ AS (
    SELECT job_uuid, content_hash, canonical_job_uuid, is_active, first_seen_at,
           COALESCE(posted_date, (first_seen_at AT TIME ZONE 'UTC')::date) AS occurrence_date,
           lower(COALESCE(company_canonical, company_name)) AS company_key,
           COALESCE(company_canonical, company_name) AS company,
           salary_min, salary_max
      FROM jobs
     WHERE content_hash IS NOT NULL
), ranked AS (
    SELECT occ.*,
           row_number() OVER (PARTITION BY content_hash
                              ORDER BY is_active DESC, occurrence_date DESC, first_seen_at DESC) AS rn
      FROM occ
)
SELECT content_hash,
       min(canonical_job_uuid)                                           AS canonical_job_uuid,
       max(job_uuid)    FILTER (WHERE rn = 1)                            AS latest_job_uuid,
       count(*)::int                                                     AS repost_count,
       (count(*) FILTER (WHERE is_active))::int                          AS active_count,
       min(occurrence_date)                                              AS first_posted,
       max(occurrence_date)                                              AS last_posted,
       (count(*) FILTER (WHERE occurrence_date >= current_date - 90))::int  AS reposts_90d,
       (count(*) FILTER (WHERE occurrence_date >= current_date - 365))::int AS reposts_365d,
       count(DISTINCT company_key)::int                                  AS distinct_companies,
       max(salary_min)  FILTER (WHERE rn = 1)                            AS latest_salary_min,
       max(salary_max)  FILTER (WHERE rn = 1)                            AS latest_salary_max,
       min(salary_min)                                                   AS min_salary_seen,
       max(salary_max)                                                   AS max_salary_seen,
       jsonb_agg(jsonb_build_object(
           'job_uuid', job_uuid, 'date', occurrence_date, 'company', company,
           'salary_min', salary_min, 'salary_max', salary_max, 'is_active', is_active)
           ORDER BY occurrence_date DESC, first_seen_at DESC)            AS occurrences
  FROM ranked
 GROUP BY content_hash"""

# SGSAL-033: must stay identical to scripts/migrations/030_employer_types.sql.
_COMPANY_LABELS_DDL = """CREATE TABLE IF NOT EXISTS company_labels (
    match_key   TEXT PRIMARY KEY,
    match_kind  TEXT NOT NULL CHECK (match_kind IN ('uen', 'name')),
    label       TEXT NOT NULL CHECK (label IN ('government', 'gov_linked', 'major')),
    basis       TEXT NOT NULL,
    source_url  TEXT,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now()
)"""

# SGSAL-036: must stay identical to the statements in
# scripts/migrations/031_company_label_answers.sql (tests/test_company_labels.py). Not part of
# ensure_schema: applied by ensure_company_label_schema(), which the label scripts call.
_COMPANY_LABEL_ANSWERS_SQL = """CREATE TABLE IF NOT EXISTS company_label_answers (
    company_key    TEXT PRIMARY KEY,
    label          TEXT NOT NULL CHECK (label IN ('government', 'gov_linked', 'major', 'none', 'unknown')),
    parent_group   TEXT,
    basis          TEXT,
    confidence     REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    model          TEXT NOT NULL,
    labelled_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE company_label_answers ENABLE ROW LEVEL SECURITY;

ALTER TABLE company_labels ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'curated';
ALTER TABLE company_labels DROP CONSTRAINT IF EXISTS company_labels_source_check;
ALTER TABLE company_labels ADD CONSTRAINT company_labels_source_check CHECK (source IN ('curated', 'ai'));
ALTER TABLE company_labels DROP CONSTRAINT IF EXISTS company_labels_label_check;
ALTER TABLE company_labels ADD CONSTRAINT company_labels_label_check
    CHECK (label IN ('government', 'gov_linked', 'major', 'none'));"""

# SGSAL-036: must stay identical to scripts/migrations/032_employer_posting_vectors.sql
# (tests/test_employer_range.py). Applied by refresh_employer_posting_vectors(), not ensure_schema.
_EMPLOYER_POSTING_VECTORS_SQL = """CREATE TABLE IF NOT EXISTS employer_posting_vectors (
    job_uuid        TEXT PRIMARY KEY,
    embedding       halfvec(768) NOT NULL,
    employer_types  TEXT[] NOT NULL
);
ALTER TABLE employer_posting_vectors ENABLE ROW LEVEL SECURITY;"""

_LABELLED_EMPLOYER_TYPES = ("government", "gov_linked", "major")

# SGSAL-033: must stay identical to the company_stats statement in
# scripts/migrations/030_employer_types.sql (tests/test_migration_030.py). Older databases are
# upgraded by upgrade_company_stats_view().
_COMPANY_STATS_VIEW_SQL = r"""CREATE MATERIALIZED VIEW IF NOT EXISTS company_stats AS
WITH base AS (
    SELECT j.job_uuid,
           lower(COALESCE(j.company_canonical, j.company_name)) AS company_key,
           COALESCE(j.company_canonical, j.company_name)        AS company,
           j.is_active, j.first_seen_at, j.last_seen_at,
           COALESCE(j.content_hash, j.job_uuid)                 AS posting_key,
           COALESCE(j.role_family, 'other')                     AS role_family,
           CASE WHEN j.salary_min IS NOT NULL AND j.salary_max IS NOT NULL
                THEN (j.salary_min + j.salary_max) / 2
                ELSE j.salary_min END                           AS salary_mid,
           -- pay kind (mcf.lib.companies.pay.pay_kind): hourly / daily rates and part-time or
           -- internship pay are kept out of "typical pay", which is full-time monthly only
           CASE WHEN j.salary_min IS NULL OR COALESCE(j.salary_max, j.salary_min) < 5 THEN NULL
                WHEN COALESCE(j.salary_max, j.salary_min) < 100 THEN 'hourly'
                WHEN COALESCE(j.salary_max, j.salary_min) < 500 THEN 'daily'
                WHEN j.employment_types_json ~* '"(full time|permanent)"' THEN 'standard'
                WHEN j.employment_types_json ~* '"part time"' THEN 'part_time'
                WHEN j.employment_types_json ~* '"internship' THEN 'internship'
                ELSE 'standard' END                             AS pay_kind,
           -- ad text, open ads only: an employment-agency licence number, or wording that
           -- says the role is with a client (thresholds applied per company below)
           (j.is_active AND j.description IS NOT NULL AND length(j.description) > 100)  AS described,
           (j.is_active AND j.description ~* '\mEA\s*(licen[cs]e|lic|reg|registration|personnel|no)\M|\m\d{2}C\d{4}\M') AS ea_ad,
           (j.is_active AND j.description ~* '\m(our|my) client(''s|’s)?\s*(,|is|are|has|in|based|located|-|–|:|who|which|seeks|seeking|requires|needs)|\mon behalf of (our|a|the|my) client\M|\mfor (our|my) client\M|\mpersonnel (to be|will be|shall be) deployed\M|\mname of authority\M|\m(to be|will be|shall be) (deployed|seconded|stationed) (to|at)\M|\moutsourced (staff|personnel|role|position|contract)\M') AS client_ad,
           (c.ssic_code_2020 ~ '^(72|84|85|86|91|94)'
            OR COALESCE(j.company_canonical, j.company_name) ~* 'ministry')             AS public_body_row,
           j.categories_json,
           pg.repost_count, pg.distinct_companies,
           c.ssic_code_2020, c.ssic_description,
           (c.ssic_code_2020 LIKE '78%'
            OR (c.ssic_code_2020 IS NULL AND c.ssic_code LIKE '78%')
            -- name rule, vetted by registration: only MCF companies whose SSIC is known and
            -- is not a public body (72 research, 84 public admin, 85 education, 86 health,
            -- 91 libraries/museums, 94 membership organisations) — keeps A*STAR, MOM,
            -- universities and hospitals out whatever their name says
            OR (c.source = 'mcf' AND c.ssic_code_2020 IS NOT NULL
                AND c.ssic_code_2020 !~ '^(72|84|85|86|91|94)'
                AND COALESCE(j.company_canonical, j.company_name)
                    ~* '(recruit|staffing|headhunt|employment agenc|personnel|human resource|\mhr\M|manpower)'
                AND COALESCE(j.company_canonical, j.company_name) !~* 'ministry'))  AS agency_row,
           -- SGSAL-033 employer types: UEN entity type GA (government agency) or a
           -- curated company_labels row (UEN match first). GB and GS are NOT rules: they also
           -- cover the Law Society and independent schools, so statutory boards are curated.
           (c.uen ~ '^[ST]\d{2}GA')                                    AS gov_uen_row,
           COALESCE(lu.basis, ln.basis)                                 AS cur_basis,
           CASE COALESCE(lu.label, ln.label)
                WHEN 'government' THEN 1 WHEN 'gov_linked' THEN 2 WHEN 'major' THEN 3 END AS cur_rank
      FROM jobs j
      LEFT JOIN posting_groups pg ON pg.content_hash = j.content_hash
      LEFT JOIN companies c ON c.company_key = lower(j.company_name)
      LEFT JOIN company_labels lu ON lu.match_kind = 'uen' AND lu.match_key = c.uen
      LEFT JOIN company_labels ln ON ln.match_kind = 'name'
                                 AND ln.match_key = lower(COALESCE(j.company_canonical, j.company_name))
     WHERE j.company_name IS NOT NULL
       AND COALESCE(j.company_canonical, j.company_name) NOT IN
           (SELECT canonical_name FROM company_aliases WHERE is_excluded = TRUE)
), fam AS (
    SELECT company_key,
           jsonb_object_agg(role_family, n)                                  AS role_family_counts,
           count(*)::int                                                     AS family_count,
           (array_agg(role_family ORDER BY n DESC, role_family))[1]          AS top_family,
           (array_agg(n ORDER BY n DESC, role_family))[1]                    AS top_family_n
      FROM (SELECT company_key, role_family, count(*)::int AS n
              FROM base WHERE is_active GROUP BY 1, 2) f
     GROUP BY company_key
), famsal AS (
    SELECT company_key,
           jsonb_object_agg(role_family, med) AS family_medians,
           jsonb_object_agg(role_family, n)   AS family_salary_n
      FROM (SELECT company_key, role_family,
                   (percentile_cont(0.5) WITHIN GROUP (ORDER BY salary_mid))::int AS med,
                   count(*)::int AS n
              FROM base WHERE is_active AND salary_mid IS NOT NULL AND pay_kind = 'standard' GROUP BY 1, 2) x
     GROUP BY company_key
), cat AS (
    SELECT company_key, jsonb_object_agg(category, n) AS category_counts
      FROM (SELECT b.company_key, c.category, count(*)::int AS n
              FROM (SELECT company_key, categories_json FROM base
                     WHERE is_active AND categories_json LIKE '[%') b,
                   jsonb_array_elements_text(b.categories_json::jsonb) AS c(category)
             GROUP BY 1, 2) x
     GROUP BY company_key
), agg AS (
    SELECT company_key,
           mode() WITHIN GROUP (ORDER BY company)                                       AS company,
           (count(*) FILTER (WHERE is_active))::int                                     AS active_count,
           (count(DISTINCT posting_key) FILTER (WHERE is_active))::int                  AS distinct_postings,
           (count(*) FILTER (WHERE is_active AND repost_count >= 2))::int               AS reposted_count,
           (count(*) FILTER (WHERE is_active AND distinct_companies >= 2))::int         AS multi_company_count,
           COALESCE(max(repost_count) FILTER (WHERE is_active), 1)::int                 AS max_repost_count,
           (percentile_cont(0.5) WITHIN GROUP (ORDER BY salary_mid)
                FILTER (WHERE is_active AND salary_mid IS NOT NULL AND pay_kind = 'standard'))::int AS median_salary,
           (count(salary_mid) FILTER (WHERE is_active AND pay_kind = 'standard'))::int  AS salary_sample,
           (count(*) FILTER (WHERE is_active AND pay_kind IS NOT NULL
                                   AND pay_kind <> 'standard'))::int                    AS nonstandard_pay_count,
           (count(*) FILTER (WHERE described))::int                                     AS described_ads,
           (count(*) FILTER (WHERE ea_ad))::int                                         AS ea_licence_ads,
           (count(*) FILTER (WHERE client_ad))::int                                     AS client_ads,
           COALESCE(bool_or(public_body_row), FALSE)                                    AS public_body,
           count(*)::int                                                                AS total_seen,
           min(first_seen_at)                                                           AS first_seen,
           max(last_seen_at)                                                            AS last_seen,
           mode() WITHIN GROUP (ORDER BY ssic_code_2020)                                AS ssic_code_2020,
           mode() WITHIN GROUP (ORDER BY ssic_description)                              AS ssic_description,
           COALESCE(bool_or(agency_row), FALSE)                                         AS registered_agency,
           COALESCE(bool_or(gov_uen_row), FALSE)                                        AS gov_uen,
           min(cur_rank)                                                                AS cur_rank,
           (array_agg(cur_basis ORDER BY cur_rank) FILTER (WHERE cur_rank IS NOT NULL))[1] AS cur_basis,
           -- exact spellings behind this key, so scoped searches can use the jobs company indexes
           array_agg(DISTINCT company)                                                  AS name_variants
      FROM base
     GROUP BY company_key
), flagged AS (
    -- agency: registered as one (SSIC 78 / vetted name), or its own open ads carry an
    -- employment-agency licence number (2+ ads; public bodies never)
    SELECT g.*, (g.registered_agency OR (g.ea_licence_ads >= 2 AND NOT g.public_body)) AS is_agency
      FROM agg g
)
SELECT a.company_key, a.company, a.active_count, a.distinct_postings, a.reposted_count,
       a.multi_company_count, a.max_repost_count, a.median_salary, a.salary_sample,
       COALESCE(f.role_family_counts, '{}'::jsonb) AS role_family_counts,
       COALESCE(f.family_count, 0)                 AS family_count,
       f.top_family,
       CASE WHEN a.active_count > 0
            THEN round(COALESCE(f.top_family_n, 0)::numeric / a.active_count, 3) END AS top_family_share,
       COALESCE(fs.family_medians, '{}'::jsonb)    AS family_medians,
       COALESCE(fs.family_salary_n, '{}'::jsonb)   AS family_salary_n,
       COALESCE(c.category_counts, '{}'::jsonb)    AS category_counts,
       a.total_seen, a.first_seen, a.last_seen,
       a.ssic_code_2020, a.ssic_description,
       a.is_agency,
       -- hires for clients: not an agency, but 30%+ of its described open ads (10+) say the
       -- role is with a client or that staff are deployed to one
       (NOT a.registered_agency AND NOT (a.ea_licence_ads >= 2) AND NOT a.public_body
        AND a.described_ads >= 10 AND a.client_ads::numeric / a.described_ads >= 0.3)   AS hires_for_clients,
       a.nonstandard_pay_count, a.described_ads, a.ea_licence_ads, a.client_ads,
       -- employer type precedence: agency, government, government-linked, major employer;
       -- NULL = untagged. is_agency always equals employer_type = 'agency'.
       CASE WHEN a.is_agency THEN 'agency'
            WHEN a.gov_uen OR a.cur_rank = 1 THEN 'government'
            WHEN a.cur_rank = 2 THEN 'gov_linked'
            WHEN a.cur_rank = 3 THEN 'major' END                        AS employer_type,
       CASE WHEN a.is_agency THEN NULL
            WHEN a.cur_rank IS NOT NULL THEN a.cur_basis
            WHEN a.gov_uen THEN 'Registered as a government agency' END              AS employer_basis,
       a.name_variants
  FROM flagged a
  LEFT JOIN fam f USING (company_key)
  LEFT JOIN famsal fs USING (company_key)
  LEFT JOIN cat c USING (company_key)
 WHERE a.active_count > 0
"""

# SGSAL-030: must stay identical to scripts/migrations/028_market_stats.sql (tests/test_migration_028.py).
_MARKET_STATS_VIEW_SQL = """CREATE MATERIALIZED VIEW IF NOT EXISTS market_stats AS
WITH live AS (
    SELECT COALESCE(j.role_family, 'other') AS role_family,
           CASE WHEN j.salary_min > 0 AND j.salary_max IS NOT NULL AND j.salary_max <= 2 * j.salary_min
                THEN (j.salary_min + j.salary_max) / 2.0 END          AS mid_ok,
           COALESCE(pg.repost_count, 1) >= 2                           AS is_repost,
           COALESCE(pg.distinct_companies, 1) >= 2                     AS is_multi_company,
           COALESCE(cs.is_agency, FALSE)                               AS is_agency
      FROM jobs j
      LEFT JOIN posting_groups pg ON pg.content_hash = j.content_hash
      LEFT JOIN company_stats cs ON cs.company_key = lower(COALESCE(j.company_canonical, j.company_name))
     WHERE j.is_active = TRUE
), live_by_family AS (
    SELECT role_family,
           count(*)::int                                               AS live,
           count(*) FILTER (WHERE is_repost)::int                      AS live_reposts,
           count(*) FILTER (WHERE is_agency)::int                      AS live_agency,
           count(*) FILTER (WHERE is_multi_company)::int               AS live_multi_company,
           (percentile_cont(0.5) WITHIN GROUP (ORDER BY mid_ok))::int  AS median_salary,
           count(mid_ok)::int                                          AS salary_n
      FROM live GROUP BY role_family
), windows AS (
    SELECT COALESCE(role_family, 'other') AS role_family,
           count(*) FILTER (WHERE first_seen_at >= now() - interval '7 days')::int                                           AS new_7d,
           count(*) FILTER (WHERE first_seen_at >= now() - interval '14 days' AND first_seen_at < now() - interval '7 days')::int   AS new_prev_7d,
           count(*) FILTER (WHERE first_seen_at >= now() - interval '28 days')::int                                          AS new_28d,
           count(*) FILTER (WHERE first_seen_at >= now() - interval '56 days' AND first_seen_at < now() - interval '28 days')::int AS new_prev_28d,
           count(*) FILTER (WHERE is_active = FALSE AND last_seen_at >= now() - interval '7 days')::int                      AS closed_7d,
           (percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(epoch FROM last_seen_at - first_seen_at) / 86400.0)
                FILTER (WHERE is_active = FALSE AND last_seen_at >= now() - interval '30 days'))::numeric(6,1)              AS median_days_up,
           count(*) FILTER (WHERE first_seen_at < now() - interval '7 days'
                              AND (is_active = TRUE OR last_seen_at >= now() - interval '7 days'))::int                      AS live_7d_ago
      FROM jobs
     GROUP BY 1
), families AS (
    SELECT 'family'::text AS dimension, f.role_family AS key,
           COALESCE(l.live, 0) AS live, COALESCE(l.live_reposts, 0) AS live_reposts,
           COALESCE(l.live_agency, 0) AS live_agency, COALESCE(l.live_multi_company, 0) AS live_multi_company,
           l.median_salary, COALESCE(l.salary_n, 0) AS salary_n,
           COALESCE(w.new_7d, 0) AS new_7d, COALESCE(w.new_prev_7d, 0) AS new_prev_7d,
           COALESCE(w.new_28d, 0) AS new_28d, COALESCE(w.new_prev_28d, 0) AS new_prev_28d,
           COALESCE(w.closed_7d, 0) AS closed_7d, w.median_days_up, COALESCE(w.live_7d_ago, 0) AS live_7d_ago,
           NULL::int AS texts
      FROM (SELECT role_family FROM live_by_family UNION SELECT role_family FROM windows) f
      LEFT JOIN live_by_family l USING (role_family)
      LEFT JOIN windows w USING (role_family)
), total AS (
    SELECT 'total'::text, 'all'::text,
           count(*)::int, count(*) FILTER (WHERE is_repost)::int, count(*) FILTER (WHERE is_agency)::int,
           count(*) FILTER (WHERE is_multi_company)::int,
           (percentile_cont(0.5) WITHIN GROUP (ORDER BY mid_ok))::int, count(mid_ok)::int,
           (SELECT sum(new_7d)::int FROM windows), (SELECT sum(new_prev_7d)::int FROM windows),
           (SELECT sum(new_28d)::int FROM windows), (SELECT sum(new_prev_28d)::int FROM windows),
           (SELECT sum(closed_7d)::int FROM windows),
           (SELECT (percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(epoch FROM last_seen_at - first_seen_at) / 86400.0))::numeric(6,1)
              FROM jobs WHERE is_active = FALSE AND last_seen_at >= now() - interval '30 days'),
           (SELECT sum(live_7d_ago)::int FROM windows),
           NULL::int
      FROM live
), poster AS (
    SELECT 'poster'::text, CASE WHEN is_agency THEN 'agency' ELSE 'direct' END,
           count(*)::int, count(*) FILTER (WHERE is_repost)::int, count(*) FILTER (WHERE is_agency)::int,
           count(*) FILTER (WHERE is_multi_company)::int,
           (percentile_cont(0.5) WITHIN GROUP (ORDER BY mid_ok))::int, count(mid_ok)::int,
           NULL::int, NULL::int, NULL::int, NULL::int, NULL::int, NULL::numeric(6,1), NULL::int, NULL::int
      FROM live GROUP BY is_agency
), bucket AS (
    SELECT 'bucket'::text,
           CASE WHEN repost_count = 1 THEN '1' WHEN repost_count = 2 THEN '2'
                WHEN repost_count <= 5 THEN '3-5' WHEN repost_count <= 10 THEN '6-10' ELSE '11+' END,
           sum(active_count)::int, NULL::int, NULL::int, NULL::int, NULL::int, NULL::int,
           NULL::int, NULL::int, NULL::int, NULL::int, NULL::int, NULL::numeric(6,1), NULL::int,
           count(*)::int
      FROM posting_groups WHERE active_count > 0 GROUP BY 2
)
SELECT *, now() AS computed_at FROM families
UNION ALL SELECT *, now() FROM total
UNION ALL SELECT *, now() FROM poster
UNION ALL SELECT *, now() FROM bucket"""

# SGSAL-028: must stay identical to scripts/migrations/025_companies.sql.
_COMPANIES_DDL = """CREATE TABLE IF NOT EXISTS companies (
    company_key      TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    uen              TEXT,
    ssic_code        TEXT,
    ssic_code_2020   TEXT,
    ssic_description TEXT,
    employee_count   INTEGER,
    source           TEXT NOT NULL DEFAULT 'mcf',
    fetched_at       TIMESTAMPTZ NOT NULL DEFAULT now()
)"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Coarse k=23 peer-group clusters occasionally pair a high-comp role (finance,
# leadership) with a peer-group median that doesn't reflect its true pay band,
# producing absurd above_market_pct blowouts (e.g. 4000%+). Cap the value used
# for filtering/ranking/display; the raw stored value is kept for review.
HOT_JOBS_PCT_CAP = 150.0


# SGSAL-024: a vector is "active" when SOME active job owns it or points at it
# (reposts share their canonical's vector, and the canonical is usually the
# oldest, often expired, occurrence). The OR form keeps idx_jobs_canonical and
# the jobs PK usable. Format with the job_embeddings alias.
_ACTIVE_VECTOR_GATE = (
    "EXISTS (SELECT 1 FROM jobs a WHERE a.is_active = TRUE"
    " AND (a.canonical_job_uuid = {e}.job_uuid"
    " OR (a.canonical_job_uuid IS NULL AND a.job_uuid = {e}.job_uuid)))"
)

# Latest last_seen_at over the active members of a vector; zero rows when no
# active member exists, so a JOIN LATERAL on it doubles as the active gate.
_ACTIVE_MEMBERS_LATERAL = (
    "JOIN LATERAL (SELECT max(a.last_seen_at) AS last_seen_at FROM jobs a"
    " WHERE a.is_active = TRUE"
    " AND (a.canonical_job_uuid = {e}.job_uuid"
    " OR (a.canonical_job_uuid IS NULL AND a.job_uuid = {e}.job_uuid))"
    " HAVING count(*) > 0) act ON TRUE"
)

# IS TRUE: NULL pointer AND vector would otherwise be NULL and sort last
_CANON_RANK_EXISTING = "((j.canonical_job_uuid = j.job_uuid AND e.job_uuid IS NOT NULL) IS TRUE) DESC"

# SGSAL-024: copy rules for a repost. hot_jobs_cluster is copied (identical vector);
# above_market_pct is NOT — it is derived from the row's own salary_min, which varies
# within a posting group, so reposts are scored by assign_hot_jobs_scores instead.
_LINK_REPOSTS_SQL = """
UPDATE jobs AS j
   SET canonical_job_uuid   = v.canonical,
       min_years_experience = COALESCE(j.min_years_experience, c.min_years_experience),
       llm_fields_json      = COALESCE(j.llm_fields_json, c.llm_fields_json),
       role_family          = COALESCE(j.role_family, c.role_family),
       role_cluster         = COALESCE(j.role_cluster, c.role_cluster),
       predicted_tier       = COALESCE(j.predicted_tier, c.predicted_tier),
       role_conf            = COALESCE(j.role_conf, c.role_conf),
       tier_conf            = COALESCE(j.tier_conf, c.tier_conf),
       hot_jobs_cluster     = COALESCE(j.hot_jobs_cluster, c.hot_jobs_cluster)
  FROM (VALUES %s) AS v(job_uuid, canonical)
  JOIN jobs c ON c.job_uuid = v.canonical
 WHERE j.job_uuid = v.job_uuid
"""

_COPY_FIELDS_SQL = """
UPDATE jobs j
   SET min_years_experience = COALESCE(j.min_years_experience, c.min_years_experience),
       llm_fields_json      = COALESCE(j.llm_fields_json, c.llm_fields_json),
       role_family          = COALESCE(j.role_family, c.role_family),
       role_cluster         = COALESCE(j.role_cluster, c.role_cluster),
       predicted_tier       = COALESCE(j.predicted_tier, c.predicted_tier),
       role_conf            = COALESCE(j.role_conf, c.role_conf),
       tier_conf            = COALESCE(j.tier_conf, c.tier_conf),
       hot_jobs_cluster     = COALESCE(j.hot_jobs_cluster, c.hot_jobs_cluster)
  FROM jobs c
 WHERE c.job_uuid = j.canonical_job_uuid
   AND j.canonical_job_uuid <> j.job_uuid
   AND ((j.llm_fields_json IS NULL AND c.llm_fields_json IS NOT NULL)
        OR (j.role_family IS NULL AND c.role_family IS NOT NULL)
        OR (j.hot_jobs_cluster IS NULL AND c.hot_jobs_cluster IS NOT NULL))
"""

_ASSIGN_CANONICALS_SQL = f"""
WITH ranked AS (
    SELECT j.job_uuid, j.content_hash,
           row_number() OVER (
               PARTITION BY j.content_hash
               ORDER BY {_CANON_RANK_EXISTING},
                        (e.model_name = 'NaqibL/bge-base-sgmarket-v2') DESC NULLS LAST,
                        (e.job_uuid IS NOT NULL) DESC,
                        j.first_seen_at ASC, j.job_uuid ASC) AS rn
      FROM jobs j
      LEFT JOIN job_embeddings e ON e.job_uuid = j.job_uuid
     WHERE j.content_hash IS NOT NULL
), canon AS (
    SELECT content_hash, job_uuid AS canonical FROM ranked WHERE rn = 1
)
UPDATE jobs j SET canonical_job_uuid = canon.canonical
  FROM canon
 WHERE j.content_hash = canon.content_hash AND j.canonical_job_uuid IS NULL
"""


def _like_escape(text: str | None) -> str:
    """Escape LIKE wildcards so user-typed text matches literally."""
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresStore(Storage):
    """PostgreSQL-backed persistence layer (Supabase)."""

    def __init__(self, database_url: str) -> None:
        self._url = database_url
        self._pool = pg_pool.ThreadedConnectionPool(
            minconn=2,
            maxconn=50,
            dsn=database_url,
            keepalives=1,
            keepalives_idle=60,
            keepalives_interval=10,
            keepalives_count=5,
        )
        self.ensure_schema()

    def ensure_schema(self) -> None:
        """Add new columns to existing tables if they don't exist yet."""
        migrations = [
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS min_years_experience INTEGER",
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS llm_fields_json TEXT",
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS company_canonical TEXT",
            """CREATE TABLE IF NOT EXISTS company_aliases (
                raw_name TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )""",
            "CREATE INDEX IF NOT EXISTS company_aliases_canonical_idx ON company_aliases(canonical_name)",
            "ALTER TABLE company_aliases ADD COLUMN IF NOT EXISTS is_excluded BOOLEAN NOT NULL DEFAULT FALSE",
            # 019: Jev role families (scripts/migrations/019_role_families.sql)
            """CREATE TABLE IF NOT EXISTS role_families (
                id INTEGER PRIMARY KEY,
                key TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                description TEXT NOT NULL
            )""",
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS role_family TEXT",
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS role_conf REAL",
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS tier_conf REAL",
            "CREATE INDEX IF NOT EXISTS idx_jobs_role_family ON jobs (role_family) WHERE is_active = TRUE",
            # Backfill / daily classify work queue: ORDER BY job_uuid LIMIT n over the
            # unclassified rows without walking classified ones (migration 021).
            "CREATE INDEX IF NOT EXISTS idx_jobs_role_family_todo ON jobs (job_uuid) WHERE is_active = TRUE AND role_family IS NULL",
            # SGSAL-024 content-addressed embeddings (migration 022). Non-concurrent
            # IF NOT EXISTS copies for fresh DBs; production was migrated by hand.
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS content_hash TEXT",
            "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS canonical_job_uuid TEXT",
            "CREATE INDEX IF NOT EXISTS idx_jobs_content_hash ON jobs (content_hash) WHERE content_hash IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs (canonical_job_uuid) WHERE canonical_job_uuid IS NOT NULL",
            _POSTING_GROUPS_VIEW_SQL,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_posting_groups_hash ON posting_groups (content_hash)",
            "CREATE INDEX IF NOT EXISTS idx_posting_groups_canonical ON posting_groups (canonical_job_uuid)",
            "CREATE INDEX IF NOT EXISTS idx_posting_groups_reposts_365d ON posting_groups (reposts_365d DESC)",
            # SGSAL-028 companies registry (migration 025) — must precede company_stats, which joins it.
            _COMPANIES_DDL,
            "CREATE INDEX IF NOT EXISTS idx_companies_uen ON companies (uen)",
            # SGSAL-033 curated employer labels (migration 030) — must precede company_stats.
            _COMPANY_LABELS_DDL,
            # SGSAL-026/028/032/033 company_stats (migration 030). An existing older view is left
            # alone here and rebuilt at crawl end by upgrade_company_stats_view().
            _COMPANY_STATS_VIEW_SQL,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_company_stats_key ON company_stats (company_key)",
            "CREATE INDEX IF NOT EXISTS idx_company_stats_active ON company_stats (active_count DESC)",
            "CREATE INDEX IF NOT EXISTS idx_company_stats_employer_type ON company_stats (employer_type)",
            # SGSAL-030 market_stats (migration 028): depends on posting_groups and company_stats.
            _MARKET_STATS_VIEW_SQL,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_market_stats_key ON market_stats (dimension, key)",
        ]
        try:
            with self._transaction_cur() as cur:
                cur.execute("SET LOCAL statement_timeout = 0")
                for ddl in migrations:
                    cur.execute(ddl)
        except Exception as e:
            import logging
            logging.warning(f"ensure_schema skipped (columns likely already exist): {e}")

    def close(self) -> None:
        self._pool.closeall()

    def _get_conn(self) -> Any:
        """Get a live, clean connection from the pool with autocommit=True.
        Normalises state on fresh/recycled connections and discards stale ones."""
        for attempt in range(2):
            conn = self._pool.getconn()
            try:
                if not conn.autocommit:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    conn.autocommit = True
                register_vector(conn)
                # Probe to detect stale SSL sockets — register_vector may skip its
                # OID lookup on already-registered connections, letting dead sockets
                # through to the caller's first execute.
                with conn.cursor() as _probe:
                    _probe.execute("SELECT 1")
                return conn
            except (psycopg2.OperationalError, psycopg2.ProgrammingError):
                self._pool.putconn(conn, close=True)
                if attempt == 1:
                    raise

    @contextmanager
    def _cur(self):
        conn = self._get_conn()
        try:
            with conn.cursor() as cur:
                yield cur
        finally:
            self._pool.putconn(conn)

    @contextmanager
    def _transaction_cur(self):
        """Cursor inside an explicit transaction — required for SET LOCAL to persist across statements.
        Needed for PgBouncer compatibility (port 6543 transaction mode drops session SETs)."""
        conn = self._get_conn()
        try:
            conn.autocommit = False
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            restored = False
            try:
                conn.rollback()  # no-op if committed; clears any aborted state
                conn.autocommit = True
                restored = True
            except Exception:
                pass
            self._pool.putconn(conn, close=not restored)

    # === Crawl runs ===

    def begin_run(self, *, kind: str, categories: Sequence[str] | None) -> RunStats:
        started_at = _utcnow()
        run_id = started_at.strftime("%Y%m%dT%H%M%S.%fZ")
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO crawl_runs(run_id, started_at, finished_at, kind, categories_json,
                                      total_seen, added, maintained, removed)
                VALUES (%s, %s, NULL, %s, %s, 0, 0, 0, 0)
                """,
                [run_id, started_at, kind, json.dumps(list(categories) if categories else [])],
            )
        return RunStats(
            run_id=run_id,
            started_at=started_at,
            finished_at=None,
            total_seen=0,
            added=0,
            maintained=0,
            removed=0,
        )

    def finish_run(
        self, run_id: str, *, total_seen: int, added: int, maintained: int, removed: int
    ) -> None:
        with self._cur() as cur:
            cur.execute(
                """
                UPDATE crawl_runs
                   SET finished_at = %s,
                       total_seen = %s,
                       added = %s,
                       maintained = %s,
                       removed = %s
                 WHERE run_id = %s
                """,
                [_utcnow(), total_seen, added, maintained, removed, run_id],
            )

    def get_recent_runs(self, limit: int = 10) -> list[dict]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT run_id, started_at, finished_at, total_seen, added, maintained, removed
                FROM crawl_runs
                WHERE finished_at IS NOT NULL
                ORDER BY finished_at DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        return [
            {
                "run_id": r[0],
                "started_at": r[1],
                "finished_at": r[2],
                "total_seen": r[3],
                "added": r[4],
                "maintained": r[5],
                "removed": r[6],
            }
            for r in rows
        ]

    # === Job lifecycle ===

    def existing_job_uuids(self) -> set[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("SELECT job_uuid FROM jobs")
            return {r[0] for r in cur.fetchall()}

    def active_job_uuids(self) -> set[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("SELECT job_uuid FROM jobs WHERE is_active = TRUE")
            return {r[0] for r in cur.fetchall()}

    def active_job_uuids_for_source(self, job_source: str) -> set[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("SELECT job_uuid FROM jobs WHERE is_active = TRUE")
            return {r[0] for r in cur.fetchall()}

    def active_job_uuids_for_source_and_categories(
        self, job_source: str, categories: list[str]
    ) -> set[str]:
        """Get active job UUIDs whose primary category is in `categories`."""
        import json as _json
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("SELECT job_uuid, categories_json FROM jobs WHERE is_active = TRUE")
            rows = cur.fetchall()
        cats_set = set(categories)
        result: set[str] = set()
        for uuid, cat_json in rows:
            if cat_json:
                job_cats = _json.loads(cat_json) if isinstance(cat_json, str) else cat_json
                if job_cats and job_cats[0] in cats_set:
                    result.add(uuid)
        return result

    def get_job_uuids_needing_description_backfill(self, limit: int | None = None) -> list[str]:
        """Return active job UUIDs where description is NULL."""
        with self._cur() as cur:
            sql = """
                SELECT job_uuid FROM jobs
                WHERE is_active = TRUE
                  AND description IS NULL
                ORDER BY job_uuid
            """
            if limit is not None:
                sql += " LIMIT %s"
                cur.execute(sql, [limit])
            else:
                cur.execute(sql)
            return [r[0] for r in cur.fetchall()]

    def update_job_description(self, job_uuid: str, description: str) -> None:
        with self._cur() as cur:
            cur.execute("UPDATE jobs SET description = %s WHERE job_uuid = %s", [description, job_uuid])

    def update_llm_extracted_fields(
        self,
        job_uuid: str,
        *,
        min_years_experience: int | None,
        llm_fields_json: dict | None,
    ) -> None:
        with self._cur() as cur:
            cur.execute(
                "UPDATE jobs SET min_years_experience = %s, llm_fields_json = %s WHERE job_uuid = %s",
                [min_years_experience, json.dumps(llm_fields_json) if llm_fields_json else None, job_uuid],
            )

    def update_llm_extracted_fields_batch(
        self,
        rows: list[tuple[str, int | None, dict | None]],
    ) -> None:
        if not rows:
            return
        data = [
            (job_uuid, min_years, json.dumps(fields) if fields else None)
            for job_uuid, min_years, fields in rows
        ]
        with self._cur() as cur:
            execute_values(
                cur,
                """
                UPDATE jobs AS j
                SET min_years_experience = v.min_years,
                    llm_fields_json = v.fields
                FROM (VALUES %s) AS v(job_uuid, min_years, fields)
                WHERE j.job_uuid = v.job_uuid
                """,
                data,
                template="(%s, %s::integer, %s::text)",
                page_size=200,
            )

    # === Posting groups / reposts (SGSAL-024) ===

    def set_content_hashes(self, rows: list[tuple[str, str | None]]) -> None:
        if not rows:
            return
        with self._cur() as cur:
            execute_values(
                cur,
                """
                UPDATE jobs AS j SET content_hash = v.content_hash
                FROM (VALUES %s) AS v(job_uuid, content_hash)
                WHERE j.job_uuid = v.job_uuid
                """,
                rows,
                template="(%s, %s::text)",
                page_size=500,
            )

    def find_canonicals(self, hashes: list[str]) -> dict[str, str]:
        if not hashes:
            return {}
        with self._cur() as cur:
            # Require an existing embedding: a repost linked to a canonical that was never
            # embedded would skip embedding and leave the whole group without a vector;
            # instead such a repost starts a fresh canonical.
            cur.execute(
                """
                SELECT j.content_hash, j.job_uuid FROM jobs j
                 WHERE j.content_hash = ANY(%s) AND j.canonical_job_uuid = j.job_uuid
                   AND EXISTS (SELECT 1 FROM job_embeddings e WHERE e.job_uuid = j.job_uuid)
                """,
                [list(hashes)],
            )
            return {r[0]: r[1] for r in cur.fetchall()}

    def link_reposts(self, pairs: list[tuple[str, str]]) -> int:
        if not pairs:
            return 0
        updated = 0
        with self._cur() as cur:
            for i in range(0, len(pairs), 500):
                execute_values(
                    cur,
                    _LINK_REPOSTS_SQL,
                    pairs[i : i + 500],
                    template="(%s, %s)",
                    page_size=500,
                )
                updated += cur.rowcount or 0
        return updated

    def refresh_posting_groups(self) -> None:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY posting_groups")

    def get_posting_history(self, job_uuid: str) -> dict | None:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT pg.content_hash, pg.canonical_job_uuid, pg.latest_job_uuid, pg.repost_count,
                       pg.active_count, pg.first_posted, pg.last_posted, pg.reposts_90d,
                       pg.reposts_365d, pg.distinct_companies, pg.latest_salary_min,
                       pg.latest_salary_max, pg.min_salary_seen, pg.max_salary_seen, pg.occurrences,
                       c.title
                  FROM jobs j
                  JOIN posting_groups pg ON pg.content_hash = j.content_hash
                  JOIN jobs c ON c.job_uuid = pg.latest_job_uuid
                 WHERE j.job_uuid = %s
                """,
                [job_uuid],
            )
            row = cur.fetchone()
            if row is None:
                return None
            cols = [d[0] for d in cur.description]
            return dict(zip(cols, row))

    def get_most_reposted(self, days: int = 365, limit: int = 20) -> list[dict]:
        col = "reposts_90d" if int(days) == 90 else "reposts_365d"
        with self._cur() as cur:
            cur.execute(
                f"""
                SELECT pg.canonical_job_uuid, c.title,
                       COALESCE(c.company_canonical, c.company_name) AS company,
                       pg.distinct_companies, pg.repost_count, pg.{col} AS reposts_in_window,
                       pg.first_posted, pg.last_posted, pg.latest_salary_min, pg.latest_salary_max
                  FROM posting_groups pg
                  JOIN jobs c ON c.job_uuid = pg.latest_job_uuid
                 WHERE pg.{col} >= 2
                 ORDER BY pg.{col} DESC, pg.repost_count DESC, pg.last_posted DESC
                 LIMIT %s
                """,
                [int(limit)],
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def active_canonical_uuids(self) -> set[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("SELECT DISTINCT COALESCE(canonical_job_uuid, job_uuid) FROM jobs WHERE is_active = TRUE")
            return {r[0] for r in cur.fetchall()}

    # --- SGSAL-024 backfill helpers ---

    def iter_jobs_needing_hash(self, after_uuid: str, limit: int) -> list[tuple[str, str | None, str]]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT job_uuid, title, description FROM jobs
                 WHERE job_uuid > %s AND content_hash IS NULL
                   AND description IS NOT NULL AND btrim(description) <> ''
                 ORDER BY job_uuid LIMIT %s
                """,
                [after_uuid, int(limit)],
            )
            return [(r[0], r[1], r[2]) for r in cur.fetchall()]

    def assign_canonicals(self) -> int:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(_ASSIGN_CANONICALS_SQL)
            n = cur.rowcount or 0
            cur.execute(
                "UPDATE jobs SET canonical_job_uuid = job_uuid WHERE content_hash IS NULL AND canonical_job_uuid IS NULL"
            )
            return n + (cur.rowcount or 0)

    def copy_fields_from_canonicals(self) -> int:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(_COPY_FIELDS_SQL)
            return cur.rowcount or 0

    def noncanonical_embedded_uuids(self) -> list[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT e.job_uuid FROM job_embeddings e
                  JOIN jobs j ON j.job_uuid = e.job_uuid
                 WHERE j.canonical_job_uuid IS NOT NULL AND j.canonical_job_uuid <> j.job_uuid
                   -- Require the canonical to hold a vector, so deleting never drops a group's only one.
                   AND EXISTS (SELECT 1 FROM job_embeddings ce WHERE ce.job_uuid = j.canonical_job_uuid)
                """
            )
            return [r[0] for r in cur.fetchall()]

    def delete_embeddings_by_uuids(self, uuids: list[str]) -> int:
        if not uuids:
            return 0
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("DELETE FROM job_embeddings WHERE job_uuid = ANY(%s)", [list(uuids)])
            return cur.rowcount or 0

    def posting_group_stats(self) -> dict:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT count(*), coalesce(sum(repost_count), 0), coalesce(max(repost_count), 0),
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY reposts_365d),
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY reposts_365d)
                  FROM posting_groups
                """
            )
            g, m, mx, p50, p95 = cur.fetchone()
            return {"groups": int(g), "members": int(m), "max_repost_count": int(mx),
                    "p50_reposts_365d": float(p50 or 0), "p95_reposts_365d": float(p95 or 0)}

    def get_job_uuids_needing_rich_backfill(self, limit: int | None = None) -> list[str]:
        """Return job UUIDs where categories_json is NULL or empty."""
        with self._cur() as cur:
            sql = """
                SELECT job_uuid FROM jobs
                WHERE (categories_json IS NULL OR categories_json = '' OR categories_json = '[]')
                ORDER BY job_uuid
            """
            if limit is not None:
                sql += " LIMIT %s"
                cur.execute(sql, [limit])
            else:
                cur.execute(sql)
            return [r[0] for r in cur.fetchall()]

    def record_statuses(
        self,
        run_id: str,
        *,
        added: Iterable[str],
        maintained: Iterable[str],
        removed: Iterable[str],
    ) -> None:
        # Only store added/removed — maintained is ~70k rows/day and never queried.
        rows: list[tuple[str, str, str]] = []
        rows.extend((run_id, uuid, "added") for uuid in added)
        rows.extend((run_id, uuid, "removed") for uuid in removed)
        if not rows:
            return
        with self._cur() as cur:
            execute_values(
                cur,
                """
                INSERT INTO job_run_status(run_id, job_uuid, status) VALUES %s
                ON CONFLICT (run_id, job_uuid) DO UPDATE SET status = EXCLUDED.status
                """,
                rows,
            )

    def touch_jobs(self, *, run_id: str, job_uuids: Iterable[str]) -> None:
        uuids = list(job_uuids)
        for i in range(0, len(uuids), 500):
            chunk = uuids[i : i + 500]
            now = _utcnow()
            with self._cur() as cur:
                cur.execute(
                    "UPDATE jobs SET last_seen_run_id = %s, last_seen_at = %s, is_active = TRUE WHERE job_uuid = ANY(%s)",
                    (run_id, now, chunk),
                )

    def deactivate_jobs(self, *, run_id: str, job_uuids: Iterable[str]) -> None:
        uuids = list(job_uuids)
        for i in range(0, len(uuids), 500):
            chunk = uuids[i : i + 500]
            now = _utcnow()
            with self._cur() as cur:
                cur.execute(
                    "UPDATE jobs SET last_seen_run_id = %s, last_seen_at = %s, is_active = FALSE WHERE job_uuid = ANY(%s)",
                    (run_id, now, chunk),
                )

    def upsert_new_job_detail(
        self,
        *,
        run_id: str,
        job_uuid: str,
        title: str | None,
        company_name: str | None,
        location: str | None,
        job_url: str | None,
        skills: list[str] | None = None,
        raw_json: dict | None = None,
        categories: list[str] | None = None,
        employment_types: list[str] | None = None,
        position_levels: list[str] | None = None,
        salary_min: int | None = None,
        salary_max: int | None = None,
        posted_date: str | None = None,
        expiry_date: str | None = None,
        description: str | None = None,
    ) -> None:
        now = _utcnow()
        skills_json_str = json.dumps(skills) if skills else None
        categories_json_str = json.dumps(categories) if categories else None
        employment_types_json_str = json.dumps(employment_types) if employment_types else None
        position_levels_json_str = json.dumps(position_levels) if position_levels else None
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO jobs(job_uuid, first_seen_run_id, last_seen_run_id,
                                 is_active, first_seen_at, last_seen_at,
                                 title, company_name, location, job_url, skills_json,
                                 categories_json, employment_types_json, position_levels_json,
                                 salary_min, salary_max, posted_date, expiry_date,
                                 description)
                VALUES (%s, %s, %s, TRUE, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_uuid) DO UPDATE SET
                  last_seen_run_id      = EXCLUDED.last_seen_run_id,
                  is_active             = TRUE,
                  last_seen_at          = EXCLUDED.last_seen_at,
                  title                 = COALESCE(EXCLUDED.title, jobs.title),
                  company_name          = COALESCE(EXCLUDED.company_name, jobs.company_name),
                  location              = COALESCE(EXCLUDED.location, jobs.location),
                  job_url               = COALESCE(EXCLUDED.job_url, jobs.job_url),
                  skills_json           = COALESCE(EXCLUDED.skills_json, jobs.skills_json),
                  categories_json       = COALESCE(EXCLUDED.categories_json, jobs.categories_json),
                  employment_types_json = COALESCE(EXCLUDED.employment_types_json, jobs.employment_types_json),
                  position_levels_json  = COALESCE(EXCLUDED.position_levels_json, jobs.position_levels_json),
                  salary_min            = COALESCE(EXCLUDED.salary_min, jobs.salary_min),
                  salary_max            = COALESCE(EXCLUDED.salary_max, jobs.salary_max),
                  posted_date           = COALESCE(EXCLUDED.posted_date, jobs.posted_date),
                  expiry_date           = COALESCE(EXCLUDED.expiry_date, jobs.expiry_date),
                  description           = COALESCE(EXCLUDED.description, jobs.description)
                """,
                [
                    job_uuid, run_id, run_id,
                    now, now, title, company_name, location, job_url, skills_json_str,
                    categories_json_str, employment_types_json_str, position_levels_json_str,
                    salary_min, salary_max, posted_date, expiry_date,
                    description,
                ],
            )

    def get_job(self, job_uuid: str) -> dict | None:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT job_uuid, title, company_name, location, job_url,
                       is_active, first_seen_at, last_seen_at, skills_json, description
                FROM jobs WHERE job_uuid = %s
                """,
                [job_uuid],
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "job_uuid": row[0], "title": row[1], "company_name": row[2],
            "location": row[3], "job_url": row[4], "is_active": row[5],
            "first_seen_at": row[6], "last_seen_at": row[7],
            "skills": json.loads(row[8]) if row[8] else [],
            "description": row[9],
        }

    def get_active_job_count(self) -> int:
        with self._cur() as cur:
            cur.execute("SELECT COUNT(*) FROM jobs WHERE is_active = TRUE")
            row = cur.fetchone()
        return row[0] if row else 0

    def get_hot_jobs(
        self,
        min_pct: float = 20.0,
        category: str | None = None,
        position_level: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT
                  j.job_uuid,
                  j.title,
                  COALESCE(j.company_canonical, j.company_name) AS company_name,
                  j.salary_min,
                  j.salary_max,
                  LEAST(j.above_market_pct, %(pct_cap)s) AS above_market_pct,
                  j.job_url,
                  j.hot_jobs_cluster,
                  j.llm_fields_json,
                  j.categories_json,
                  j.position_levels_json,
                  j.posted_date,
                  c.label AS cluster_label
                FROM jobs j
                LEFT JOIN hot_jobs_cluster_centroids c ON c.cluster_id = j.hot_jobs_cluster
                WHERE j.is_active = TRUE
                  AND j.above_market_pct >= %(min_pct)s
                  AND (j.salary_max IS NULL OR j.salary_max <= 2 * j.salary_min)
                  AND (%(category)s IS NULL
                       OR j.categories_json ILIKE '%%' || %(category)s || '%%')
                  AND (%(position_level)s IS NULL
                       OR j.position_levels_json ILIKE '%%' || %(position_level)s || '%%')
                ORDER BY j.posted_date DESC NULLS LAST,
                         LEAST(j.above_market_pct, %(pct_cap)s) DESC
                LIMIT %(limit)s
                """,
                {
                    "min_pct": min_pct,
                    "pct_cap": HOT_JOBS_PCT_CAP,
                    "category": category,
                    "position_level": position_level,
                    "limit": limit,
                },
            )
            cols = [c.name for c in cur.description]
            rows = cur.fetchall()

        jobs = []
        for row in rows:
            r = dict(zip(cols, row))
            try:
                llm = json.loads(r["llm_fields_json"]) if r["llm_fields_json"] else {}
            except (json.JSONDecodeError, TypeError):
                llm = {}
            try:
                categories = json.loads(r["categories_json"]) if r["categories_json"] else []
            except (json.JSONDecodeError, TypeError):
                categories = []
            try:
                position_levels = json.loads(r["position_levels_json"]) if r["position_levels_json"] else []
            except (json.JSONDecodeError, TypeError):
                position_levels = []
            jobs.append({
                "job_uuid": r["job_uuid"],
                "title": r["title"],
                "company_name": r["company_name"],
                "salary_min": r["salary_min"],
                "salary_max": r["salary_max"],
                "above_market_pct": r["above_market_pct"],
                "job_url": r["job_url"],
                "cluster_label": r["cluster_label"],
                "categories": categories,
                "position_levels": position_levels,
                "inferred_seniority": llm.get("inferred_seniority"),
                "canonical_skills": llm.get("canonical_skills"),
                "posted_date": r["posted_date"].isoformat() if r["posted_date"] else None,
            })
        return jobs

    # === Embeddings cache (content_hash -> embedding) ===

    def get_embedding_by_content_hash(
        self, *, content_hash: str, model_name: str, embed_type: str
    ) -> list[float] | None:
        """Return cached embedding by content hash, or None."""
        try:
            with self._cur() as cur:
                cur.execute(
                    """
                    SELECT embedding_json FROM embeddings_cache
                    WHERE content_hash = %s AND model_name = %s AND embed_type = %s
                    """,
                    [content_hash, model_name, embed_type],
                )
                row = cur.fetchone()
        except psycopg2.ProgrammingError:
            return None  # table may not exist
        if not row:
            return None
        return json.loads(row[0])

    def upsert_embedding_cache(
        self, *, content_hash: str, model_name: str, embed_type: str, embedding: Sequence[float]
    ) -> None:
        """Store embedding in cache by content hash."""
        emb_list = [float(x) for x in embedding]
        emb_str = json.dumps(emb_list)
        try:
            with self._cur() as cur:
                cur.execute(
                    """
                    INSERT INTO embeddings_cache(content_hash, model_name, embed_type, embedding_json, dim, cached_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (content_hash, model_name, embed_type) DO UPDATE SET
                      embedding_json = EXCLUDED.embedding_json,
                      dim = EXCLUDED.dim,
                      cached_at = EXCLUDED.cached_at
                    """,
                    [content_hash, model_name, embed_type, emb_str, len(emb_list)],
                )
        except psycopg2.ProgrammingError:
            pass  # table may not exist

    # === Job embeddings ===

    def upsert_embedding(
        self, *, job_uuid: str, model_name: str, embedding: Sequence[float]
    ) -> None:
        now = _utcnow()
        emb_list = [float(x) for x in embedding]
        emb_str = json.dumps(emb_list)
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO job_embeddings(job_uuid, model_name, embedding, dim, embedded_at)
                VALUES (%s, %s, %s::vector, %s, %s)
                ON CONFLICT (job_uuid) DO UPDATE SET
                  model_name  = EXCLUDED.model_name,
                  embedding   = EXCLUDED.embedding,
                  dim         = EXCLUDED.dim,
                  embedded_at = EXCLUDED.embedded_at
                """,
                [job_uuid, model_name, emb_str, len(emb_list), now],
            )

    def upsert_embeddings_batch(
        self,
        *,
        model_name: str,
        rows: list[tuple[str, Sequence[float]]],
    ) -> None:
        if not rows:
            return
        now = _utcnow()
        data = [
            (uuid, model_name, json.dumps([float(x) for x in emb]), len(emb), now)
            for uuid, emb in rows
        ]
        chunk_size = 8
        with self._cur() as cur:
            for i in range(0, len(data), chunk_size):
                execute_values(
                    cur,
                    """
                    INSERT INTO job_embeddings(job_uuid, model_name, embedding, dim, embedded_at)
                    VALUES %s
                    ON CONFLICT (job_uuid) DO UPDATE SET
                      model_name  = EXCLUDED.model_name,
                      embedding   = EXCLUDED.embedding::vector,
                      dim         = EXCLUDED.dim,
                      embedded_at = EXCLUDED.embedded_at
                    """,
                    data[i : i + chunk_size],
                    template="(%s, %s, %s::vector, %s, %s)",
                )

    def get_active_job_embeddings(
        self,
        query_embedding: Sequence[float] | None = None,
        limit: int | None = None,
    ) -> list[tuple[str, str, list[float], dict]]:
        if query_embedding is not None and limit is not None and limit > 0:
            emb_str = json.dumps([float(x) for x in query_embedding])
            with self._cur() as cur:
                cur.execute(
                    f"""
                    SELECT j.job_uuid, j.title, e.embedding::text,
                           j.company_name, j.location, j.job_url,
                           j.first_seen_at, j.last_seen_at, j.skills_json
                      FROM job_embeddings e
                      JOIN jobs j ON j.job_uuid = e.job_uuid
                     WHERE e.embedding IS NOT NULL
                       AND {_ACTIVE_VECTOR_GATE.format(e='e')}
                     ORDER BY e.embedding::halfvec(768) <=> %s::halfvec(768) ASC
                     LIMIT %s
                    """,
                    [emb_str, limit],
                )
                rows = cur.fetchall()
        else:
            with self._cur() as cur:
                # Full scan: hashed semi-join on the active rows' vector owners
                # (same predicate as _ACTIVE_VECTOR_GATE).
                cur.execute(
                    """
                    SELECT j.job_uuid, j.title, e.embedding::text,
                           j.company_name, j.location, j.job_url,
                           j.first_seen_at, j.last_seen_at, j.skills_json
                      FROM job_embeddings e
                      JOIN jobs j ON j.job_uuid = e.job_uuid
                     WHERE e.embedding IS NOT NULL
                       AND e.job_uuid IN (
                           SELECT COALESCE(a.canonical_job_uuid, a.job_uuid)
                             FROM jobs a WHERE a.is_active = TRUE
                       )
                    """
                )
                rows = cur.fetchall()
        out: list[tuple[str, str, list[float], dict]] = []
        for uuid, title, emb_json, company_name, location, job_url, first_seen_at, last_seen_at, skills_json in rows:
            job_details = {
                "company_name": company_name,
                "location": location,
                "job_url": job_url,
                "first_seen_at": first_seen_at,
                "last_seen_at": last_seen_at,
                "skills": json.loads(skills_json) if skills_json else [],
            }
            out.append((uuid, title or "", json.loads(emb_json), job_details))
        return out

    def get_active_jobs_pool(
        self,
    ) -> list[tuple[str, Any, datetime | None]]:
        """Return (vector owner job_uuid, embedding, last_seen_at) for every vector that
        some active job owns or points at (SGSAL-024: an active repost shares its
        canonical's vector even when the canonical row itself has expired).
        last_seen_at is the latest among the vector's active members."""
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                # Full scan: aggregate the ~70k active rows by vector owner and join
                # the PK, rather than probing jobs once per vector (618k probes).
                # COALESCE(canonical, self) = owner is the same predicate as
                # _ACTIVE_VECTOR_GATE.
                """
                SELECT e.job_uuid, e.embedding, act.last_seen_at
                  FROM (
                      SELECT COALESCE(canonical_job_uuid, job_uuid) AS owner_uuid,
                             max(last_seen_at) AS last_seen_at
                        FROM jobs
                       WHERE is_active = TRUE
                       GROUP BY 1
                  ) act
                  JOIN job_embeddings e ON e.job_uuid = act.owner_uuid
                 WHERE e.embedding IS NOT NULL
                """,
            )
            rows = cur.fetchall()
        return [(r[0], r[1], r[2]) for r in rows if r[1] is not None]

    def get_active_job_ids_ranked(
        self,
        query_embedding: Sequence[float],
        limit: int = 5000,
    ) -> list[tuple[str, float, datetime | None]]:
        emb_str = json.dumps([float(x) for x in query_embedding])
        ef = min(max(limit, 100), 500)
        with self._transaction_cur() as cur:
            cur.execute(f"SET LOCAL hnsw.ef_search = {ef}")
            # SGSAL-024: gate on "some active member owns or points at the vector",
            # not on the owner's is_active; returns the vector owner's uuid and the
            # latest last_seen_at among the active members.
            cur.execute(
                f"""
                SELECT ranked.job_uuid, ranked.distance, act.last_seen_at
                  FROM (
                      SELECT e.job_uuid, (e.embedding::halfvec(768) <=> %s::halfvec(768)) AS distance
                        FROM job_embeddings e
                       WHERE e.embedding IS NOT NULL
                       ORDER BY distance ASC
                       LIMIT %s
                  ) ranked
                  {_ACTIVE_MEMBERS_LATERAL.format(e='ranked')}
                 ORDER BY ranked.distance ASC
                """,
                [emb_str, ef],
            )
            rows = cur.fetchall()
        return [(r[0], float(r[1]), r[2]) for r in rows]

    def get_all_embedded_job_ids_ranked(
        self,
        query_embedding: Sequence[float],
        limit: int = 5000,
    ) -> list[tuple[str, float, datetime | None]]:
        emb_str = json.dumps([float(x) for x in query_embedding])
        ef = min(max(limit, 100), 500)
        with self._transaction_cur() as cur:
            cur.execute(f"SET LOCAL hnsw.ef_search = {ef}")
            cur.execute(
                """
                SELECT j.job_uuid, ranked.distance, j.last_seen_at
                  FROM (
                      SELECT e.job_uuid, (e.embedding::halfvec(768) <=> %s::halfvec(768)) AS distance
                        FROM job_embeddings e
                       WHERE e.embedding IS NOT NULL
                       ORDER BY distance ASC
                       LIMIT %s
                  ) ranked
                  JOIN jobs j ON j.job_uuid = ranked.job_uuid
                 ORDER BY ranked.distance ASC
                """,
                [emb_str, ef],
            )
            rows = cur.fetchall()
        return [(r[0], float(r[1]), r[2]) for r in rows]

    def get_jobs_by_uuids(self, uuids: list[str]) -> list[dict]:
        if not uuids:
            return []
        with self._cur() as cur:
            cur.execute(
                """
                SELECT job_uuid, title, company_name, location, job_url, last_seen_at, skills_json,
                       role_cluster, predicted_tier, role_clusters_json, salary_min, salary_max, description,
                       role_family
                  FROM jobs WHERE job_uuid = ANY(%s)
                """,
                [uuids],
            )
            rows = cur.fetchall()
        by_id = {
            r[0]: {
                "job_uuid": r[0],
                "title": r[1] or "",
                "company_name": r[2],
                "location": r[3],
                "job_url": r[4],
                "last_seen_at": r[5],
                "skills": json.loads(r[6]) if r[6] else [],
                "role_cluster": r[7],
                "predicted_tier": r[8],
                "role_clusters": list(r[9]) if r[9] else None,
                "salary_min": r[10],
                "salary_max": r[11],
                "description": r[12],
                "role_family": r[13],
            }
            for r in rows
        }
        return [by_id[uid] for uid in uuids if uid in by_id]

    def get_job_uuids_for_filter(
        self,
        role_clusters: list[int] | None = None,
        predicted_tiers: list[str] | None = None,
    ) -> set[str] | None:
        if not role_clusters and not predicted_tiers:
            return None
        conditions = ["is_active = TRUE"]
        params: list = []
        if role_clusters:
            # Match primary cluster OR any multi-label cluster (array overlap &&)
            conditions.append("(role_cluster = ANY(%s) OR role_clusters_json && %s::integer[])")
            params.append(role_clusters)
            params.append(role_clusters)
        if predicted_tiers:
            conditions.append("predicted_tier = ANY(%s)")
            params.append(predicted_tiers)
        with self._cur() as cur:
            cur.execute(
                f"SELECT job_uuid FROM jobs WHERE {' AND '.join(conditions)}",
                params,
            )
            return {r[0] for r in cur.fetchall()}

    def get_job_uuids_with_salary_filter(
        self,
        salary_min: int | None = None,
        salary_max: int | None = None,
    ) -> set[str] | None:
        if salary_min is None and salary_max is None:
            return None
        conditions = ["is_active = TRUE", "salary_min IS NOT NULL"]
        params: list = []
        if salary_min is not None:
            conditions.append("salary_min >= %s")
            params.append(salary_min)
        if salary_max is not None:
            conditions.append("salary_min <= %s")
            params.append(salary_max)
        with self._cur() as cur:
            cur.execute(
                f"SELECT DISTINCT COALESCE(canonical_job_uuid, job_uuid) FROM jobs WHERE {' AND '.join(conditions)}",
                params,
            )
            return {r[0] for r in cur.fetchall()}

    # --- Jev role families ---

    def upsert_role_families(self, rows: list[tuple[int, str, str, str]]) -> None:
        if not rows:
            return
        with self._cur() as cur:
            execute_values(
                cur,
                """
                INSERT INTO role_families (id, key, display_name, description)
                VALUES %s
                ON CONFLICT (id) DO UPDATE SET
                  key = EXCLUDED.key,
                  display_name = EXCLUDED.display_name,
                  description = EXCLUDED.description
                """,
                rows,
            )

    def describe_columns(self, relation: str) -> set[str]:
        """Column names of a table or materialised view (read-only helper for tests/schema-diff)."""
        with self._cur() as cur:
            cur.execute(
                """
                SELECT a.attname FROM pg_attribute a
                  JOIN pg_class c ON c.oid = a.attrelid
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = 'public' AND c.relname = %s
                   AND a.attnum > 0 AND NOT a.attisdropped
                """,
                [relation],
            )
            return {r[0] for r in cur.fetchall()}

    def get_role_families(self) -> list[dict]:
        with self._cur() as cur:
            cur.execute("SELECT id, key, display_name, description FROM role_families ORDER BY id")
            return [
                {"id": r[0], "key": r[1], "display_name": r[2], "description": r[3]}
                for r in cur.fetchall()
            ]

    def batch_upsert_jev_classifications(
        self, rows: list[tuple[str, str, int, str, float, float]]
    ) -> None:
        if not rows:
            return
        with self._cur() as cur:
            execute_values(
                cur,
                """
                UPDATE jobs AS j
                SET role_family = v.role_family,
                    role_cluster = v.role_id,
                    predicted_tier = v.tier,
                    role_conf = v.role_conf,
                    tier_conf = v.tier_conf,
                    role_clusters_json = NULL
                FROM (VALUES %s) AS v(job_uuid, role_family, role_id, tier, role_conf, tier_conf)
                WHERE j.job_uuid = v.job_uuid
                """,
                rows,
                template="(%s, %s::text, %s::integer, %s::text, %s::real, %s::real)",
                page_size=200,
            )

    def get_active_jobs_missing_role_family(self, limit: int) -> list[dict]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT job_uuid, title, description, position_levels_json
                  FROM jobs
                 WHERE is_active = TRUE AND role_family IS NULL
                   AND (COALESCE(title, '') <> '' OR description IS NOT NULL)
                 ORDER BY job_uuid
                 LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        return [
            {
                "job_uuid": r[0],
                "title": r[1] or "",
                "description": r[2],
                "position_levels": json.loads(r[3]) if r[3] else [],
            }
            for r in rows
        ]

    def count_active_jobs_missing_role_family(self) -> int:
        with self._cur() as cur:
            # Rows with neither title nor description cannot be classified (Jev
            # returns None without a call); 1,962 such CAG ghost rows from the
            # 2026-03-09 crawl stalled the backfill on 2026-11-07. Both this count
            # and the selection above skip them so the two stay consistent.
            cur.execute(
                """
                SELECT count(*) FROM jobs
                 WHERE is_active = TRUE AND role_family IS NULL
                   AND (COALESCE(title, '') <> '' OR description IS NOT NULL)
                """
            )
            return int(cur.fetchone()[0])

    def prune_job_run_status(self, keep_days: int = 90) -> int:
        # Batched per run so no single statement holds ~1M row locks or a
        # long transaction while a crawl is inserting the current run's rows.
        deleted = 0
        while True:
            with self._cur() as cur:
                cur.execute(
                    """
                    DELETE FROM job_run_status
                     WHERE run_id IN (
                        SELECT run_id FROM crawl_runs
                         WHERE started_at < now() - make_interval(days => %s)
                           AND EXISTS (SELECT 1 FROM job_run_status s WHERE s.run_id = crawl_runs.run_id)
                         ORDER BY started_at
                         LIMIT 10
                     )
                    """,
                    [int(keep_days)],
                )
                n = cur.rowcount or 0
            deleted += n
            if n == 0:
                return deleted

    def assign_hot_jobs_scores(self, job_uuids: list[str]) -> None:
        if not job_uuids:
            return
        with self._cur() as cur:
            cur.execute(
                """
                UPDATE jobs j
                SET hot_jobs_cluster = (
                  SELECT c.cluster_id
                  FROM hot_jobs_cluster_centroids c
                  ORDER BY je.embedding <=> c.centroid
                  LIMIT 1
                )
                FROM job_embeddings je
                -- SGSAL-024: a repost is scored with its canonical's vector.
                WHERE je.job_uuid = COALESCE(j.canonical_job_uuid, j.job_uuid)
                  AND j.job_uuid = ANY(%s)
                """,
                [job_uuids],
            )
            cur.execute(
                """
                UPDATE jobs j
                SET above_market_pct = ROUND(
                  CAST((j.salary_min::float / p.salary_median - 1) * 100 AS numeric), 1
                )
                FROM hot_jobs_salary_profiles p
                WHERE j.job_uuid = ANY(%s)
                  AND j.hot_jobs_cluster = p.cluster_id
                  AND COALESCE(
                    (j.llm_fields_json::jsonb ->> 'inferred_seniority'),
                    'Unknown'
                  ) = p.seniority
                  AND p.viable = TRUE
                  AND j.salary_min IS NOT NULL
                """,
                [job_uuids],
            )

    def get_active_job_uuids_missing_hot_jobs_score(self, limit: int) -> list[str]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT j.job_uuid FROM jobs j
                WHERE j.is_active = TRUE
                  AND j.above_market_pct IS NULL
                  AND EXISTS (
                    SELECT 1 FROM job_embeddings je
                     WHERE je.job_uuid = COALESCE(j.canonical_job_uuid, j.job_uuid)
                  )
                ORDER BY j.posted_date DESC NULLS LAST
                LIMIT %(limit)s
                """,
                {"limit": limit},
            )
            return [r[0] for r in cur.fetchall()]

    def create_match_session(
        self, *, user_id: str, mode: str, ranked_ids: list[str], ttl_seconds: int = 7200
    ) -> str:
        import secrets
        from datetime import timedelta

        session_id = secrets.token_urlsafe(16)
        now = _utcnow()
        expires_at = now + timedelta(seconds=ttl_seconds)
        with self._cur() as cur:
            cur.execute(
                "DELETE FROM match_sessions WHERE user_id = %s AND expires_at < %s",
                [user_id, now],
            )
            cur.execute(
                """
                INSERT INTO match_sessions(session_id, user_id, mode, ranked_ids, total, created_at, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                [session_id, user_id, mode, json.dumps(ranked_ids), len(ranked_ids), now, expires_at],
            )
        return session_id

    def get_match_session(self, session_id: str, user_id: str) -> dict | None:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT session_id, ranked_ids, total
                  FROM match_sessions
                 WHERE session_id = %s AND user_id = %s AND expires_at > %s
                """,
                [session_id, user_id, _utcnow()],
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "session_id": row[0],
            "ranked_ids": json.loads(row[1]),
            "total": row[2],
        }

    def get_all_active_jobs(self) -> list[dict]:
        """Return the DISTINCT canonical rows (``COALESCE(canonical_job_uuid, job_uuid)``)
        of all active jobs, whatever the canonical row's own is_active (SGSAL-024).

        This is the full re-embed selection: vectors live on canonical rows only, and
        an expired canonical still serves its active reposts (same text by
        construction), so it is the row to re-embed; an active non-canonical never
        gets its own vector.
        """
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT c.job_uuid, c.title, c.skills_json, c.position_levels_json, c.description,
                       c.min_years_experience
                  FROM (SELECT DISTINCT COALESCE(canonical_job_uuid, job_uuid) AS cu
                          FROM jobs WHERE is_active = TRUE) m
                  JOIN jobs c ON c.job_uuid = m.cu
                """
            )
            rows = cur.fetchall()
        return [
            {
                "job_uuid": r[0],
                "title": r[1] or "",
                "skills": json.loads(r[2]) if r[2] else [],
                "position_levels": json.loads(r[3]) if r[3] else [],
                "description": r[4],
                "min_years_experience": r[5],
            }
            for r in rows
        ]

    def get_active_jobs_without_embeddings(self) -> list[dict]:
        """Return the DISTINCT canonical rows (``COALESCE(canonical_job_uuid, job_uuid)``)
        of active jobs whose canonical has no vector, whatever the canonical row's own
        is_active (SGSAL-024). An active repost of an expired, vectorless canonical
        is served by embedding that canonical (same text by construction).
        """
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT c.job_uuid, c.title, c.skills_json, c.position_levels_json, c.description,
                       c.min_years_experience
                  FROM (SELECT DISTINCT COALESCE(canonical_job_uuid, job_uuid) AS cu
                          FROM jobs WHERE is_active = TRUE) m
                  JOIN jobs c ON c.job_uuid = m.cu
                 WHERE NOT EXISTS (SELECT 1 FROM job_embeddings e WHERE e.job_uuid = m.cu)
                """
            )
            rows = cur.fetchall()
        return [
            {
                "job_uuid": r[0],
                "title": r[1] or "",
                "skills": json.loads(r[2]) if r[2] else [],
                "position_levels": json.loads(r[3]) if r[3] else [],
                "description": r[4],
                "min_years_experience": r[5],
            }
            for r in rows
        ]

    def get_active_jobs_embedded_since(self, days: int, *, missing_llm_only: bool = False) -> list[dict]:
        from datetime import timedelta
        cutoff = _utcnow() - timedelta(days=days)
        sql = (
            "SELECT j.job_uuid, j.title, j.skills_json, j.position_levels_json, j.description, j.employment_types_json"
            " FROM job_embeddings e JOIN jobs j ON j.job_uuid = e.job_uuid"
            " WHERE e.embedded_at >= %s AND " + _ACTIVE_VECTOR_GATE.format(e="e")
        )
        if missing_llm_only:
            # llm_fields_json is written even when the cleaner fails (all-null payload),
            # so "missing" means no skills AND no seniority rather than NULL row.
            sql += (
                " AND (j.llm_fields_json IS NULL OR ("
                "  (j.llm_fields_json::jsonb ->> 'canonical_skills') IS NULL"
                "  AND (j.llm_fields_json::jsonb ->> 'inferred_seniority') IS NULL))"
            )
        with self._cur() as cur:
            cur.execute(sql, [cutoff])
            rows = cur.fetchall()
        return [
            {
                "job_uuid": r[0],
                "title": r[1] or "",
                "skills": json.loads(r[2]) if r[2] else [],
                "position_levels": json.loads(r[3]) if r[3] else [],
                "description": r[4],
                "employment_types": json.loads(r[5]) if r[5] else [],
            }
            for r in rows
        ]

    def get_job_embeddings_for_uuids(
        self, uuids: list[str]
    ) -> list[tuple[str, list[float]]]:
        if not uuids:
            return []
        with self._cur() as cur:
            cur.execute(
                "SELECT job_uuid, embedding::text FROM job_embeddings WHERE job_uuid = ANY(%s) AND embedding IS NOT NULL",
                [uuids],
            )
            rows = cur.fetchall()
        return [(r[0], json.loads(r[1])) for r in rows]

    def get_embedding_model_name(self) -> str | None:
        with self._cur() as cur:
            cur.execute("SELECT model_name FROM job_embeddings LIMIT 1")
            row = cur.fetchone()
        return row[0] if row else None

    # === Users ===

    def get_user_by_id(self, user_id: str) -> dict | None:
        with self._cur() as cur:
            cur.execute(
                "SELECT user_id, email, role, created_at, last_login FROM users WHERE user_id = %s",
                [user_id],
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"user_id": row[0], "email": row[1], "role": row[2], "created_at": row[3], "last_login": row[4]}

    def upsert_user(self, *, user_id: str, email: str, role: str = "candidate") -> None:
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO users(user_id, email, role, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET
                  email = EXCLUDED.email,
                  role  = EXCLUDED.role
                """,
                [user_id, email, role, _utcnow()],
            )

    # === Profiles ===

    def create_profile(
        self,
        *,
        profile_id: str,
        user_id: str,
        raw_resume_text: str | None = None,
        expanded_profile_json: dict | None = None,
        skills_json: list[str] | None = None,
        experience_json: list[dict] | None = None,
    ) -> None:
        now = _utcnow()
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO candidate_profiles(profile_id, user_id, raw_resume_text,
                    expanded_profile_json, skills_json, experience_json, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    profile_id, user_id, raw_resume_text,
                    json.dumps(expanded_profile_json) if expanded_profile_json else None,
                    json.dumps(skills_json) if skills_json else None,
                    json.dumps(experience_json) if experience_json else None,
                    now, now,
                ],
            )

    def get_profile_by_user_id(self, user_id: str) -> dict | None:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT profile_id, user_id, raw_resume_text, expanded_profile_json,
                       skills_json, experience_json, created_at, updated_at
                FROM candidate_profiles WHERE user_id = %s
                """,
                [user_id],
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "profile_id": row[0], "user_id": row[1], "raw_resume_text": row[2],
            "expanded_profile_json": json.loads(row[3]) if row[3] else None,
            "skills_json": json.loads(row[4]) if row[4] else None,
            "experience_json": json.loads(row[5]) if row[5] else None,
            "created_at": row[6], "updated_at": row[7],
        }

    def get_profile_by_profile_id(self, profile_id: str) -> dict | None:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT profile_id, user_id, raw_resume_text, expanded_profile_json,
                       skills_json, experience_json, created_at, updated_at
                FROM candidate_profiles WHERE profile_id = %s
                """,
                [profile_id],
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "profile_id": row[0], "user_id": row[1], "raw_resume_text": row[2],
            "expanded_profile_json": json.loads(row[3]) if row[3] else None,
            "skills_json": json.loads(row[4]) if row[4] else None,
            "experience_json": json.loads(row[5]) if row[5] else None,
            "created_at": row[6], "updated_at": row[7],
        }

    def update_profile(
        self,
        *,
        profile_id: str,
        raw_resume_text: str | None = None,
        expanded_profile_json: dict | None = None,
        skills_json: list[str] | None = None,
        experience_json: list[dict] | None = None,
        resume_storage_path: str | None = None,
    ) -> None:
        now = _utcnow()
        updates = []
        values: list = []
        if raw_resume_text is not None:
            updates.append("raw_resume_text = %s")
            values.append(raw_resume_text)
        if expanded_profile_json is not None:
            updates.append("expanded_profile_json = %s")
            values.append(json.dumps(expanded_profile_json))
        if skills_json is not None:
            updates.append("skills_json = %s")
            values.append(json.dumps(skills_json))
        if experience_json is not None:
            updates.append("experience_json = %s")
            values.append(json.dumps(experience_json))
        if resume_storage_path is not None:
            updates.append("resume_storage_path = %s")
            values.append(resume_storage_path)
        updates.append("updated_at = %s")
        values.append(now)
        values.append(profile_id)
        with self._cur() as cur:
            cur.execute(
                f"UPDATE candidate_profiles SET {', '.join(updates)} WHERE profile_id = %s",
                values,
            )

    # === Candidate embeddings ===

    def upsert_candidate_embedding(
        self, *, profile_id: str, model_name: str, embedding: Sequence[float]
    ) -> None:
        now = _utcnow()
        emb_list = [float(x) for x in embedding]
        emb_str = json.dumps(emb_list)
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO candidate_embeddings(profile_id, model_name, embedding, dim, embedded_at)
                VALUES (%s, %s, %s::vector, %s, %s)
                ON CONFLICT (profile_id) DO UPDATE SET
                  model_name  = EXCLUDED.model_name,
                  embedding   = EXCLUDED.embedding,
                  dim         = EXCLUDED.dim,
                  embedded_at = EXCLUDED.embedded_at
                """,
                [profile_id, model_name, emb_str, len(emb_list), now],
            )

    def get_candidate_embedding(self, profile_id: str) -> list[float] | None:
        with self._cur() as cur:
            cur.execute(
                "SELECT embedding::text FROM candidate_embeddings WHERE profile_id = %s",
                [profile_id],
            )
            row = cur.fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def upsert_taste_embedding(
        self, *, profile_id: str, model_name: str, embedding: Sequence[float]
    ) -> None:
        taste_key = f"{profile_id}:taste"
        now = _utcnow()
        emb_list = [float(x) for x in embedding]
        emb_str = json.dumps(emb_list)
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO candidate_embeddings(profile_id, model_name, embedding, dim, embedded_at)
                VALUES (%s, %s, %s::vector, %s, %s)
                ON CONFLICT (profile_id) DO UPDATE SET
                  model_name  = EXCLUDED.model_name,
                  embedding   = EXCLUDED.embedding,
                  dim         = EXCLUDED.dim,
                  embedded_at = EXCLUDED.embedded_at
                """,
                [taste_key, model_name, emb_str, len(emb_list), now],
            )

    def get_taste_embedding(self, profile_id: str) -> list[float] | None:
        taste_key = f"{profile_id}:taste"
        with self._cur() as cur:
            cur.execute(
                "SELECT embedding::text FROM candidate_embeddings WHERE profile_id = %s",
                [taste_key],
            )
            row = cur.fetchone()
        return json.loads(row[0]) if row and row[0] else None

    # === Interactions ===

    def record_interaction(
        self, *, user_id: str, job_uuid: str, interaction_type: str
    ) -> None:
        now = _utcnow()
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO job_interactions(user_id, job_uuid, interaction_type, interacted_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, job_uuid, interaction_type)
                DO UPDATE SET interacted_at = EXCLUDED.interacted_at
                """,
                [user_id, job_uuid, interaction_type, now],
            )

    def get_interacted_jobs(self, user_id: str) -> set[str]:
        with self._cur() as cur:
            cur.execute(
                "SELECT DISTINCT job_uuid FROM job_interactions WHERE user_id = %s",
                [user_id],
            )
            return {r[0] for r in cur.fetchall()}

    def get_interested_job_uuids(self, user_id: str) -> list[str]:
        with self._cur() as cur:
            cur.execute(
                "SELECT job_uuid FROM job_interactions WHERE user_id = %s AND interaction_type = 'interested'",
                [user_id],
            )
            return [r[0] for r in cur.fetchall()]

    def get_not_interested_job_uuids(self, user_id: str) -> list[str]:
        with self._cur() as cur:
            cur.execute(
                "SELECT job_uuid FROM job_interactions WHERE user_id = %s AND interaction_type = 'not_interested'",
                [user_id],
            )
            return [r[0] for r in cur.fetchall()]

    def get_interested_jobs(self, user_id: str) -> list[dict]:
        """Return interested jobs with job details, ordered by interacted_at desc."""
        with self._cur() as cur:
            cur.execute(
                """
                SELECT j.job_uuid, j.title, j.company_name, j.location, j.job_url, j.last_seen_at, j.skills_json
                  FROM jobs j
                  JOIN job_interactions i ON i.job_uuid = j.job_uuid
                 WHERE i.user_id = %s AND i.interaction_type = 'interested'
                 ORDER BY i.interacted_at DESC
                """,
                [user_id],
            )
            rows = cur.fetchall()
        return [
            {
                "job_uuid": r[0],
                "title": r[1] or "",
                "company_name": r[2],
                "location": r[3],
                "job_url": r[4],
                "last_seen_at": r[5],
                "similarity_score": 1.0,
                "job_skills": json.loads(r[6]) if r[6] else [],
            }
            for r in rows
        ]

    def reset_profile_ratings(self, user_id: str) -> dict:
        """Reset job interactions and taste profile for a user (for testing)."""
        profile = self.get_profile_by_user_id(user_id)
        profile_id = profile["profile_id"] if profile else None
        taste_key = f"{profile_id}:taste" if profile_id else None

        with self._cur() as cur:
            cur.execute("DELETE FROM job_interactions WHERE user_id = %s", [user_id])
            interactions_deleted = cur.rowcount

            if taste_key:
                cur.execute("DELETE FROM candidate_embeddings WHERE profile_id = %s", [taste_key])
                taste_deleted = cur.rowcount
            else:
                taste_deleted = 0

            if profile_id:
                cur.execute("DELETE FROM matches WHERE profile_id = %s", [profile_id])
                matches_deleted = cur.rowcount
            else:
                matches_deleted = 0

        return {
            "interactions_deleted": interactions_deleted,
            "taste_deleted": taste_deleted,
            "matches_deleted": matches_deleted,
        }

    # === Discover ===

    def get_discover_stats(self, user_id: str) -> dict:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT
                  COUNT(*) FILTER (WHERE interaction_type = 'interested')     AS interested,
                  COUNT(*) FILTER (WHERE interaction_type = 'not_interested')  AS not_interested
                FROM job_interactions
                WHERE user_id = %s
                """,
                [user_id],
            )
            row = cur.fetchone()
        interested = row[0] if row else 0
        not_interested = row[1] if row else 0

        with self._cur() as cur:
            cur.execute(
                """
                SELECT COUNT(*)
                  FROM jobs j
                  JOIN job_embeddings e ON e.job_uuid = COALESCE(j.canonical_job_uuid, j.job_uuid)
                 WHERE j.is_active = TRUE
                   AND NOT EXISTS (
                         SELECT 1 FROM job_interactions i
                          WHERE i.user_id = %s
                            AND i.job_uuid = j.job_uuid
                            AND i.interaction_type IN ('interested', 'not_interested')
                       )
                """,
                [user_id],
            )
            unrated_row = cur.fetchone()
        unrated = unrated_row[0] if unrated_row else 0

        return {
            "interested": interested,
            "not_interested": not_interested,
            "unrated": unrated,
            "total_rated": interested + not_interested,
        }

    # === Dashboard ===

    def get_dashboard_summary(self) -> dict:
        """Pipeline reach vs. search reach.

        SGSAL-024: a job is *searchable* when a vector exists for it or for its canonical
        posting (``COALESCE(canonical_job_uuid, job_uuid)``); reposts share the canonical's
        vector, so joining on ``job_uuid`` alone would report every active repost as backlog.
        ``vectors_stored`` is the deduplicated vector count, always <= ``jobs_searchable_total``.
        """
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT
                  COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE j.is_active = TRUE) AS active,
                  COUNT(*) FILTER (WHERE j.is_active = FALSE) AS inactive,
                  COUNT(e.job_uuid) FILTER (WHERE j.is_active = TRUE) AS active_searchable,
                  COUNT(e.job_uuid) FILTER (WHERE j.is_active = FALSE) AS inactive_searchable
                FROM jobs j
                LEFT JOIN job_embeddings e ON e.job_uuid = COALESCE(j.canonical_job_uuid, j.job_uuid)
                """
            )
            row = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM job_embeddings")
            vectors_stored = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM jobs WHERE first_seen_at >= now() - interval '7 days'")
            new_this_week = cur.fetchone()[0]
        try:
            with self._cur() as cur:
                cur.execute("SELECT COUNT(*) FROM company_stats")
                companies_hiring = cur.fetchone()[0]
        except psycopg2.errors.UndefinedTable:
            companies_hiring = 0
        total = row[0] if row else 0
        active = row[1] if row else 0
        inactive = row[2] if row else 0
        active_searchable = row[3] if row else 0
        inactive_searchable = row[4] if row else 0

        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE is_active = TRUE
                  AND (categories_json IS NULL OR categories_json = '' OR categories_json = '[]')
                """
            )
            row = cur.fetchone()
        jobs_needing_backfill = row[0] if row else 0

        searchable_total = active_searchable + inactive_searchable
        return {
            # legacy keys (same names, canonical-aware values)
            "total_jobs": searchable_total,
            "active_jobs": active_searchable,
            "active_jobs_total": active,
            "inactive_jobs": inactive,
            "by_source": {"mcf": active_searchable},
            "jobs_with_embeddings": active_searchable,
            "inactive_jobs_with_embeddings": inactive_searchable,
            "jobs_needing_backfill": jobs_needing_backfill,
            # SGSAL-024 pipeline-vs-search reach
            "jobs_seen_total": total,
            "jobs_searchable_total": searchable_total,
            "vectors_stored": vectors_stored,
            # SGSAL-028 visitor tiles
            "companies_hiring": companies_hiring,
            "new_this_week": new_this_week,
        }

    def get_jobs_over_time_posted_and_removed(self, limit_days: int = 90) -> list[dict]:
        from datetime import timedelta

        cutoff = _utcnow().date() - timedelta(days=limit_days)

        with self._cur() as cur:
            cur.execute(
                """
                SELECT stat_date::date AS day,
                       SUM(added_count)::int AS added_count,
                       SUM(removed_count)::int AS removed_count
                FROM job_daily_stats
                WHERE stat_date >= %s AND category != 'Unknown'
                GROUP BY stat_date
                ORDER BY stat_date ASC
                """,
                [cutoff],
            )
            rows = cur.fetchall()

        return [
            {"date": str(r[0]), "added_count": r[1], "removed_count": r[2]}
            for r in rows
        ]

    def get_active_jobs_over_time(self, limit_days: int = 90) -> list[dict]:
        from datetime import timedelta

        cutoff = _utcnow().date() - timedelta(days=limit_days)

        with self._cur() as cur:
            cur.execute(
                """
                SELECT stat_date::date AS day, SUM(active_count)::int AS active_count
                FROM job_daily_stats
                WHERE stat_date >= %s AND category != 'Unknown'
                GROUP BY stat_date
                ORDER BY stat_date ASC
                """,
                [cutoff],
            )
            rows = cur.fetchall()

        return [{"date": str(r[0]), "active_count": r[1]} for r in rows]

    def backfill_job_daily_stats(self, limit_days: int = 365) -> dict:
        """One-time backfill of job_daily_stats from jobs table for historical dates."""
        from datetime import timedelta

        today = _utcnow().date()
        if limit_days <= 0:
            with self._cur() as cur:
                cur.execute(
                    """
                    SELECT MIN(LEAST(
                        COALESCE(posted_date::date, '9999-12-31'::date),
                        COALESCE(first_seen_at::date, '9999-12-31'::date),
                        COALESCE(last_seen_at::date, '9999-12-31'::date)
                    ))
                    FROM jobs
                    """
                )
                row = cur.fetchone()
            start_date = row[0] if row and row[0] and str(row[0]) != "9999-12-31" else today
        else:
            start_date = today - timedelta(days=limit_days)

        cat_ex = "COALESCE(NULLIF(TRIM(BOTH '\"' FROM (categories_json::jsonb->0)::text), ''), 'Unknown')"
        et_ex = "COALESCE(NULLIF(TRIM(BOTH '\"' FROM (employment_types_json::jsonb->0)::text), ''), 'Unknown')"
        pl_ex = "COALESCE(NULLIF(TRIM(BOTH '\"' FROM (position_levels_json::jsonb->0)::text), ''), 'Unknown')"

        total_rows = 0
        d = start_date
        while d <= today:
            with self._cur() as cur:
                cur.execute(
                    f"""
                    INSERT INTO job_daily_stats
                        (stat_date, category, employment_type, position_level, active_count, added_count, removed_count)
                    SELECT
                        %s AS stat_date,
                        {cat_ex} AS category,
                        {et_ex} AS employment_type,
                        {pl_ex} AS position_level,
                        COUNT(*) FILTER (
                            WHERE posted_date IS NOT NULL AND posted_date::date <= %s
                            AND (is_active = TRUE OR (last_seen_at IS NOT NULL AND last_seen_at::date > %s))
                        )::int AS active_count,
                        COUNT(*) FILTER (
                            WHERE (posted_date IS NOT NULL AND posted_date::date = %s)
                            OR (first_seen_at IS NOT NULL AND first_seen_at::date = %s)
                        )::int AS added_count,
                        COUNT(*) FILTER (
                            WHERE last_seen_at IS NOT NULL AND last_seen_at::date = %s AND is_active = FALSE
                        )::int AS removed_count
                    FROM jobs
                    GROUP BY 2, 3, 4
                    HAVING COUNT(*) FILTER (
                        WHERE posted_date IS NOT NULL AND posted_date::date <= %s
                        AND (is_active = TRUE OR (last_seen_at IS NOT NULL AND last_seen_at::date > %s))
                    ) > 0
                    OR COUNT(*) FILTER (
                        WHERE (posted_date IS NOT NULL AND posted_date::date = %s)
                        OR (first_seen_at IS NOT NULL AND first_seen_at::date = %s)
                    ) > 0
                    OR COUNT(*) FILTER (
                        WHERE last_seen_at IS NOT NULL AND last_seen_at::date = %s AND is_active = FALSE
                    ) > 0
                    ON CONFLICT (stat_date, category, employment_type, position_level)
                    DO UPDATE SET
                        active_count = EXCLUDED.active_count,
                        added_count = EXCLUDED.added_count,
                        removed_count = EXCLUDED.removed_count
                    """,
                    [d, d, d, d, d, d, d, d, d, d, d],
                )
                total_rows += cur.rowcount
            d += timedelta(days=1)

        return {"rows_upserted": total_rows, "date_start": str(start_date), "date_end": str(today)}

    def update_daily_stats(self, run_id: str) -> None:
        """Upsert today's aggregated stats by category x employment_type x position_level."""
        today = _utcnow().date()
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                    """
                    INSERT INTO job_daily_stats
                        (stat_date, category, employment_type, position_level, active_count, added_count, removed_count)
                    SELECT
                        %s AS stat_date,
                        COALESCE(
                            NULLIF(TRIM(BOTH '"' FROM (j.categories_json::jsonb->0)::text), ''),
                            'Unknown'
                        ) AS category,
                        COALESCE(
                            NULLIF(TRIM(BOTH '"' FROM (j.employment_types_json::jsonb->0)::text), ''),
                            'Unknown'
                        ) AS employment_type,
                        COALESCE(
                            NULLIF(TRIM(BOTH '"' FROM (j.position_levels_json::jsonb->0)::text), ''),
                            'Unknown'
                        ) AS position_level,
                        COUNT(*) FILTER (WHERE j.is_active = TRUE) AS active_count,
                        COUNT(*) FILTER (WHERE jrs.status = 'added') AS added_count,
                        COUNT(*) FILTER (WHERE jrs.status = 'removed') AS removed_count
                    FROM jobs j
                    LEFT JOIN job_run_status jrs ON jrs.job_uuid = j.job_uuid AND jrs.run_id = %s
                    GROUP BY 2, 3, 4
                    ON CONFLICT (stat_date, category, employment_type, position_level)
                    DO UPDATE SET
                        active_count  = EXCLUDED.active_count,
                        added_count   = job_daily_stats.added_count + EXCLUDED.added_count,
                        removed_count = job_daily_stats.removed_count + EXCLUDED.removed_count
                    """,
                    [today, run_id],
                )

    def refresh_dashboard_materialized_views(self) -> None:
        """Refresh mv_dashboard_daily_stats and mv_dashboard_category_trends.
        Call after crawl completion. Requires migration 005."""
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("SELECT refresh_dashboard_materialized_views()")

    def get_cache_metadata(self, key: str) -> dict | None:
        """Return {key, value_json, updated_at} or None. Requires migration 007."""
        try:
            with self._cur() as cur:
                cur.execute(
                    "SELECT key, value_json, updated_at FROM cache_metadata WHERE key = %s",
                    [key],
                )
                row = cur.fetchone()
        except psycopg2.ProgrammingError:
            return None
        if not row:
            return None
        val = row[1]
        if isinstance(val, str):
            val = json.loads(val) if val else None
        return {
            "key": row[0],
            "value_json": val,
            "updated_at": row[2],
        }

    def set_cache_metadata(self, key: str, value_json: dict) -> None:
        """Upsert cache_metadata row. Requires migration 007."""
        try:
            with self._cur() as cur:
                cur.execute(
                    """
                    INSERT INTO cache_metadata (key, value_json, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (key) DO UPDATE SET value_json = EXCLUDED.value_json, updated_at = NOW()
                    """,
                    [key, json.dumps(value_json)],
                )
        except psycopg2.ProgrammingError:
            pass

    def get_jobs_by_category(self, limit_days: int = 90, limit: int = 30) -> list[dict]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT category, SUM(active_count)::int AS count
                FROM job_daily_stats
                WHERE stat_date = (SELECT MAX(stat_date) FROM job_daily_stats)
                  AND category != 'Unknown'
                GROUP BY category
                ORDER BY count DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        if rows:
            return [{"category": r[0], "count": r[1]} for r in rows]
        # Fallback to jobs table if job_daily_stats is empty
        with self._cur() as cur:
            cur.execute(
                """
                SELECT
                    COALESCE(
                        NULLIF(TRIM(BOTH '"' FROM (categories_json::jsonb->0)::text), ''),
                        'Unknown'
                    ) AS category,
                    COUNT(*)::int AS count
                FROM jobs
                WHERE is_active = TRUE
                GROUP BY 1
                ORDER BY count DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        return [{"category": r[0], "count": r[1]} for r in rows]

    def get_category_trends(self, category: str, limit_days: int = 90) -> list[dict]:
        from datetime import timedelta

        cutoff = _utcnow().date() - timedelta(days=limit_days)
        today = _utcnow().date()

        with self._cur() as cur:
            try:
                cur.execute(
                    """
                    SELECT stat_date::date AS day,
                           active_count, added_count, removed_count
                    FROM mv_dashboard_category_trends
                    WHERE category = %s AND stat_date >= %s
                    ORDER BY stat_date ASC
                    """,
                    [category, cutoff],
                )
                rows = cur.fetchall()
            except psycopg2.ProgrammingError:
                try:
                    cur.execute(
                        """
                        SELECT stat_date::date AS day,
                               SUM(active_count)::int AS active_count,
                               SUM(added_count)::int AS added_count,
                               SUM(removed_count)::int AS removed_count
                        FROM job_daily_stats
                        WHERE category = %s AND stat_date >= %s
                        GROUP BY stat_date
                        ORDER BY stat_date ASC
                        """,
                        [category, cutoff],
                    )
                    rows = cur.fetchall()
                except Exception:
                    rows = []
            except Exception:
                rows = []

        if rows:
            return [
                {"date": str(r[0]), "active_count": r[1], "added_count": r[2], "removed_count": r[3]}
                for r in rows
            ]

        # Fallback: compute active count per day from jobs table for this category
        cat_extract = "COALESCE(NULLIF(TRIM(BOTH '\"' FROM (categories_json::jsonb->0)::text), ''), 'Unknown')"
        with self._cur() as cur:
            cur.execute(
                f"""
                WITH date_series AS (
                    SELECT generate_series(%s::date, %s::date, '1 day'::interval)::date AS d
                )
                SELECT ds.d::text AS date,
                    (SELECT COUNT(*)::int FROM jobs j
                     WHERE {cat_extract} = %s
                       AND j.posted_date IS NOT NULL
                       AND j.posted_date::date <= ds.d
                       AND (j.is_active = TRUE
                            OR (j.last_seen_at IS NOT NULL AND j.last_seen_at::date > ds.d))
                    ) AS active_count
                FROM date_series ds
                ORDER BY ds.d
                """,
                [cutoff, today, category],
            )
            rows = cur.fetchall()
        return [
            {"date": str(r[0]), "active_count": r[1], "added_count": 0, "removed_count": 0}
            for r in rows
        ]

    def get_category_stats(self, category: str) -> dict:
        bucket_order = [
            "$0-1k", "$1k-2k", "$2k-3k", "$3k-4k", "$4k-5k",
            "$5k-6k", "$6k-8k", "$8k-10k", "$10k+", "Not disclosed",
        ]

        # Single pass over filtered rows using a MATERIALIZED CTE
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                WITH filtered AS MATERIALIZED (
                    SELECT
                        COALESCE(NULLIF(TRIM(BOTH '"' FROM (employment_types_json::jsonb->0)::text), ''), 'Unknown') AS et,
                        COALESCE(NULLIF(TRIM(BOTH '"' FROM (position_levels_json::jsonb->0)::text), ''), 'Unknown') AS pl,
                        salary_min
                    FROM jobs
                    WHERE is_active = TRUE
                      AND COALESCE(NULLIF(TRIM(BOTH '"' FROM (categories_json::jsonb->0)::text), ''), 'Unknown') = %s
                )
                SELECT 'summary' AS kind, '' AS val,
                       COUNT(*)::text AS a,
                       COALESCE(ROUND(AVG(salary_min)::numeric, 0)::text, '') AS b
                FROM filtered
                UNION ALL
                SELECT 'et', et, cnt::text, ''
                FROM (
                    SELECT et, COUNT(*)::int AS cnt
                    FROM filtered WHERE et != 'Unknown'
                    GROUP BY et ORDER BY cnt DESC LIMIT 20
                ) t
                UNION ALL
                SELECT 'pl', pl, cnt::text, ''
                FROM (
                    SELECT pl, COUNT(*)::int AS cnt
                    FROM filtered WHERE pl != 'Unknown'
                    GROUP BY pl ORDER BY cnt DESC LIMIT 20
                ) t
                UNION ALL
                SELECT 'sal',
                       CASE
                           WHEN salary_min IS NULL THEN 'Not disclosed'
                           WHEN salary_min < 1000 THEN '$0-1k'
                           WHEN salary_min < 2000 THEN '$1k-2k'
                           WHEN salary_min < 3000 THEN '$2k-3k'
                           WHEN salary_min < 4000 THEN '$3k-4k'
                           WHEN salary_min < 5000 THEN '$4k-5k'
                           WHEN salary_min < 6000 THEN '$5k-6k'
                           WHEN salary_min < 8000 THEN '$6k-8k'
                           WHEN salary_min < 10000 THEN '$8k-10k'
                           ELSE '$10k+'
                       END,
                       COUNT(*)::text, ''
                FROM filtered GROUP BY 2
                """,
                [category],
            )
            rows = cur.fetchall()

        active_count = 0
        avg_salary = None
        employment_types: list[dict] = []
        position_levels: list[dict] = []
        by_bucket: dict[str, int] = {}

        for kind, val, a, b in rows:
            if kind == "summary":
                active_count = int(a) if a else 0
                avg_salary = int(float(b)) if b else None
            elif kind == "et":
                employment_types.append({"employment_type": val, "count": int(a)})
            elif kind == "pl":
                position_levels.append({"position_level": val, "count": int(a)})
            elif kind == "sal":
                by_bucket[val] = int(a)

        salary_buckets = [{"bucket": b, "count": by_bucket.get(b, 0)} for b in bucket_order]
        top_employment_type = employment_types[0]["employment_type"] if employment_types else None
        top_position_level = position_levels[0]["position_level"] if position_levels else None

        return {
            "active_count": active_count,
            "top_employment_type": top_employment_type,
            "top_position_level": top_position_level,
            "avg_salary": avg_salary,
            "employment_types": employment_types,
            "position_levels": position_levels,
            "salary_buckets": salary_buckets,
        }

    def get_jobs_by_employment_type(self, limit_days: int = 90, limit: int = 20) -> list[dict]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT employment_type, SUM(active_count)::int AS count
                FROM job_daily_stats
                WHERE stat_date = (SELECT MAX(stat_date) FROM job_daily_stats)
                  AND employment_type != 'Unknown'
                GROUP BY employment_type
                ORDER BY count DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        if rows:
            return [{"employment_type": r[0], "count": r[1]} for r in rows]
        # Fallback to jobs table if job_daily_stats is empty
        with self._cur() as cur:
            cur.execute(
                """
                SELECT
                    COALESCE(
                        NULLIF(TRIM(BOTH '"' FROM (employment_types_json::jsonb->0)::text), ''),
                        'Unknown'
                    ) AS employment_type,
                    COUNT(*)::int AS count
                FROM jobs
                WHERE is_active = TRUE
                GROUP BY 1
                ORDER BY count DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        return [{"employment_type": r[0], "count": r[1]} for r in rows]

    def get_jobs_by_position_level(self, limit_days: int = 90, limit: int = 20) -> list[dict]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT position_level, SUM(active_count)::int AS count
                FROM job_daily_stats
                WHERE stat_date = (SELECT MAX(stat_date) FROM job_daily_stats)
                  AND position_level != 'Unknown'
                GROUP BY position_level
                ORDER BY count DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        if rows:
            return [{"position_level": r[0], "count": r[1]} for r in rows]
        # Fallback to jobs table if job_daily_stats is empty
        with self._cur() as cur:
            cur.execute(
                """
                SELECT
                    COALESCE(
                        NULLIF(TRIM(BOTH '"' FROM (position_levels_json::jsonb->0)::text), ''),
                        'Unknown'
                    ) AS position_level,
                    COUNT(*)::int AS count
                FROM jobs
                WHERE is_active = TRUE
                GROUP BY 1
                ORDER BY count DESC
                LIMIT %s
                """,
                [limit],
            )
            rows = cur.fetchall()
        return [{"position_level": r[0], "count": r[1]} for r in rows]

    def get_salary_distribution(self) -> list[dict]:
        bucket_order = [
            "$0-1k", "$1k-2k", "$2k-3k", "$3k-4k", "$4k-5k",
            "$5k-6k", "$6k-8k", "$8k-10k", "$10k+", "Not disclosed",
        ]
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT
                    CASE
                        WHEN salary_min IS NULL THEN 'Not disclosed'
                        WHEN salary_min < 1000 THEN '$0-1k'
                        WHEN salary_min < 2000 THEN '$1k-2k'
                        WHEN salary_min < 3000 THEN '$2k-3k'
                        WHEN salary_min < 4000 THEN '$3k-4k'
                        WHEN salary_min < 5000 THEN '$4k-5k'
                        WHEN salary_min < 6000 THEN '$5k-6k'
                        WHEN salary_min < 8000 THEN '$6k-8k'
                        WHEN salary_min < 10000 THEN '$8k-10k'
                        ELSE '$10k+'
                    END AS bucket,
                    COUNT(*)::int AS count
                FROM jobs
                WHERE is_active = TRUE
                GROUP BY 1
                """
            )
            rows = cur.fetchall()
        by_bucket = {r[0]: r[1] for r in rows}
        return [{"bucket": b, "count": by_bucket.get(b, 0)} for b in bucket_order]

    # --- LLM-field analytics (jobs.llm_fields_json / jobs.role_family) ---

    # Monthly SGD midpoint of a disclosed range; NULL when the range is missing
    # or nonsense (0, inverted, or > 50k). Used by the median_salary aggregates.
    _SALARY_MID_SQL = (
        "CASE WHEN salary_min > 0 AND salary_max > 0 AND salary_max <= 50000"
        " AND salary_max >= salary_min THEN (salary_min + salary_max) / 2.0 END"
    )
    # canonical_skills as a jsonb array ('[]' when absent or not an array so
    # jsonb_array_elements_text never sees a scalar).
    _SKILLS_SQL = (
        "CASE WHEN jsonb_typeof(llm_fields_json::jsonb -> 'canonical_skills') = 'array'"
        " THEN llm_fields_json::jsonb -> 'canonical_skills' ELSE '[]'::jsonb END"
    )
    _SENIORITY_ORDER = ["Intern", "Entry", "Junior", "Mid", "Senior", "Lead", "Manager", "Director"]

    @staticmethod
    def _median_or_none(value: Any) -> int | None:
        return int(round(float(value))) if value is not None else None

    def get_seniority_breakdown(self) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                f"""
                SELECT s.seniority, COUNT(*)::int AS jobs,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY s.mid) AS median_salary
                FROM (
                    SELECT llm_fields_json::jsonb ->> 'inferred_seniority' AS seniority,
                           {self._SALARY_MID_SQL} AS mid
                    FROM jobs
                    WHERE is_active = TRUE AND llm_fields_json IS NOT NULL
                ) s
                WHERE s.seniority IS NOT NULL
                GROUP BY 1
                """
            )
            rows = cur.fetchall()
        by_name = {r[0]: r for r in rows}
        known = [by_name[s] for s in self._SENIORITY_ORDER if s in by_name]
        # Any value outside the known ladder goes last, by count desc.
        extra = sorted(
            (r for r in rows if r[0] not in self._SENIORITY_ORDER), key=lambda r: -r[1]
        )
        return [
            {"seniority": r[0], "jobs": r[1], "median_salary": self._median_or_none(r[2])}
            for r in known + extra
        ]

    def get_top_skills(self, limit: int = 25, role_family: str | None = None) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            # Group on lower(skill); display the most common spelling (mode()).
            cur.execute(
                f"""
                SELECT mode() WITHIN GROUP (ORDER BY t.skill) AS skill,
                       COUNT(DISTINCT t.job_uuid)::int AS jobs,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY t.mid) AS median_salary
                FROM (
                    SELECT j.job_uuid, j.mid, sk.skill
                    FROM (
                        SELECT job_uuid, {self._SALARY_MID_SQL} AS mid, {self._SKILLS_SQL} AS skills
                        FROM jobs
                        WHERE is_active = TRUE AND llm_fields_json IS NOT NULL
                          AND (%s::text IS NULL OR role_family = %s)
                    ) j
                    CROSS JOIN LATERAL jsonb_array_elements_text(j.skills) AS sk(skill)
                ) t
                WHERE btrim(t.skill) <> ''
                GROUP BY lower(btrim(t.skill))
                ORDER BY jobs DESC, skill ASC
                LIMIT %s
                """,
                [role_family, role_family, limit],
            )
            rows = cur.fetchall()
        return [
            {"skill": r[0], "jobs": r[1], "median_salary": self._median_or_none(r[2])}
            for r in rows
        ]

    def get_skills_trend(self, skills: list[str], weeks: int = 12) -> list[dict]:
        from datetime import date, timedelta

        labels: dict[str, str] = {}
        for s in skills:
            key = s.strip().lower()
            if key and key not in labels:
                labels[key] = s.strip()
        if not labels:
            return []
        # Start on the Monday `weeks` weeks ago so every bucket is a full ISO week.
        today = date.today()
        since = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                f"""
                SELECT date_trunc('week', t.d)::date AS week, lower(btrim(t.skill)) AS skill_key,
                       COUNT(DISTINCT t.job_uuid)::int AS jobs
                FROM (
                    SELECT j.job_uuid, j.d, sk.skill
                    FROM (
                        SELECT job_uuid,
                               COALESCE(posted_date, (first_seen_at AT TIME ZONE 'UTC')::date) AS d,
                               {self._SKILLS_SQL} AS skills
                        FROM jobs
                        -- expression must match idx_jobs_posted_or_seen_date (migration 020):
                        -- timestamptz::date is not IMMUTABLE, AT TIME ZONE 'UTC' is.
                        WHERE COALESCE(posted_date, (first_seen_at AT TIME ZONE 'UTC')::date) >= %s
                          AND llm_fields_json IS NOT NULL
                    ) j
                    CROSS JOIN LATERAL jsonb_array_elements_text(j.skills) AS sk(skill)
                ) t
                WHERE lower(btrim(t.skill)) = ANY(%s)
                GROUP BY 1, 2
                """,
                [since, list(labels)],
            )
            rows = cur.fetchall()
        counts = {(r[0], r[1]): r[2] for r in rows}
        out: list[dict] = []
        for i in range(weeks):
            week = since + timedelta(weeks=i)
            for key, label in labels.items():
                out.append({"week": week.isoformat(), "skill": label, "jobs": counts.get((week, key), 0)})
        return out

    def get_role_family_breakdown(self) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                f"""
                SELECT s.role_family, COALESCE(rf.display_name, s.role_family) AS display_name,
                       COUNT(*)::int AS jobs,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY s.mid) AS median_salary
                FROM (
                    SELECT role_family, {self._SALARY_MID_SQL} AS mid
                    FROM jobs
                    WHERE is_active = TRUE AND role_family IS NOT NULL
                ) s
                LEFT JOIN role_families rf ON rf.key = s.role_family
                GROUP BY 1, 2
                ORDER BY jobs DESC, display_name ASC
                """
            )
            rows = cur.fetchall()
        return [
            {
                "role_family": r[0],
                "display_name": r[1],
                "jobs": r[2],
                "median_salary": self._median_or_none(r[3]),
            }
            for r in rows
        ]

    _JOB_SALARY_COLS = (
        "job_uuid, title, company_name, company_canonical, content_hash, location, job_url, salary_min, salary_max, "
        "last_seen_at, is_active, description, min_years_experience, llm_fields_json"
    )

    def get_jobs_with_salary_by_uuids(
        self,
        job_uuids: list[str],
        *,
        compliant_ranges_only: bool = False,
        representative: bool = False,
        company_name: str | None = None,
    ) -> list[dict]:
        if not job_uuids:
            return []
        # EP compliance filter: salary_max must be <= 2 * salary_min.
        # Rows where either bound is NULL are always kept (no salary info to disqualify).
        compliance_clause = (
            " AND (rep.salary_min IS NULL OR rep.salary_max IS NULL OR rep.salary_max <= 2 * rep.salary_min)"
            if compliant_ranges_only
            else ""
        )
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cols = ", ".join(f"rep.{c.strip()}" for c in self._JOB_SALARY_COLS.split(","))
            if not representative:
                cur.execute(
                    f"SELECT {cols} FROM jobs rep WHERE rep.job_uuid = ANY(%s){compliance_clause}",
                    (job_uuids,),
                )
            else:
                # I2: a same-batch sibling repost links to a canonical whose LLM
                # fields were still NULL; the daily embed fills only the canonical,
                # so fall back to the canonical's fields for the representative.
                _from_canonical = {"llm_fields_json", "min_years_experience"}
                cols = ", ".join(
                    f"COALESCE(rep.{c}, c.{c}) AS {c}" if c in _from_canonical else f"rep.{c}"
                    for c in (x.strip() for x in self._JOB_SALARY_COLS.split(","))
                )
                if company_name is None:
                    rep_pick = "COALESCE(pg.latest_job_uuid, c.job_uuid)"
                    company_params: tuple = ()
                    company_lateral = ""
                else:
                    # Latest member *at this company*; falls back to the group's latest.
                    company_lateral = """
                      LEFT JOIN LATERAL (
                          SELECT m.job_uuid FROM jobs m
                           WHERE m.content_hash = c.content_hash
                             AND (m.company_canonical = %s
                                  OR (m.company_canonical IS NULL AND m.company_name = %s)
                                  OR m.company_canonical = (
                                      SELECT canonical_name FROM company_aliases
                                       WHERE raw_name = %s AND canonical_name IS NOT NULL
                                       LIMIT 1
                                  ))
                           ORDER BY m.is_active DESC,
                                    COALESCE(m.posted_date, (m.first_seen_at AT TIME ZONE 'UTC')::date) DESC,
                                    m.first_seen_at DESC
                           LIMIT 1
                      ) cm ON TRUE
                    """
                    rep_pick = "COALESCE(cm.job_uuid, pg.latest_job_uuid, c.job_uuid)"
                    company_params = (company_name, company_name, company_name)
                cur.execute(
                    f"""
                    SELECT {cols},
                           c.job_uuid AS canonical_job_uuid,
                           COALESCE(pg.repost_count, 1) AS repost_count,
                           COALESCE(pg.active_count, CASE WHEN c.is_active THEN 1 ELSE 0 END) AS active_count,
                           pg.first_posted, pg.last_posted,
                           COALESCE(pg.reposts_365d, 1) AS reposts_365d,
                           COALESCE(pg.distinct_companies, 1) AS distinct_companies,
                           pg.min_salary_seen, pg.max_salary_seen
                      FROM jobs c
                      LEFT JOIN posting_groups pg ON pg.content_hash = c.content_hash
                      {company_lateral}
                      JOIN jobs rep ON rep.job_uuid = {rep_pick}
                     WHERE c.job_uuid = ANY(%s){compliance_clause}
                    """,
                    (*company_params, job_uuids),
                )
            cols_out = [d[0] for d in cur.description]
            return [dict(zip(cols_out, row)) for row in cur.fetchall()]

    def get_distinct_companies(self) -> list[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT COALESCE(company_canonical, company_name) AS company
                FROM jobs
                WHERE company_name IS NOT NULL
                  AND COALESCE(company_canonical, company_name) NOT IN (
                      SELECT canonical_name FROM company_aliases WHERE is_excluded = TRUE
                  )
                GROUP BY company
                HAVING COUNT(*) >= 3 OR SUM(CASE WHEN is_active THEN 1 ELSE 0 END) >= 1
                ORDER BY 1
                """
            )
            return [r[0] for r in cur.fetchall()]

    def get_active_job_uuids_by_company(self, company_name: str, active_only: bool = True) -> set[str]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            active_clause = "is_active = TRUE AND " if active_only else ""
            cur.execute(
                f"""
                SELECT job_uuid FROM jobs
                WHERE {active_clause}(
                    company_canonical = %s
                    OR (company_canonical IS NULL AND company_name = %s)
                    OR company_canonical = (
                        SELECT canonical_name FROM company_aliases
                        WHERE raw_name = %s AND canonical_name IS NOT NULL
                        LIMIT 1
                    )
                )
                """,
                (company_name, company_name, company_name),
            )
            return {r[0] for r in cur.fetchall()}

    def get_company_jobs_ranked(
        self,
        query_embedding: Sequence[float],
        company_name: str,
        limit: int = 20,
    ) -> list[tuple[str, float, Any]]:
        emb_str = json.dumps([float(x) for x in query_embedding])
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT c.job_uuid, (e.embedding::halfvec(768) <=> %s::halfvec(768)) AS distance, c.last_seen_at
                  FROM (
                      SELECT DISTINCT COALESCE(j.canonical_job_uuid, j.job_uuid) AS cu
                        FROM jobs j
                       WHERE j.company_canonical = %s
                          OR (j.company_canonical IS NULL AND j.company_name = %s)
                          OR j.company_canonical = (
                              SELECT canonical_name FROM company_aliases
                               WHERE raw_name = %s AND canonical_name IS NOT NULL
                               LIMIT 1
                          )
                  ) m
                  JOIN job_embeddings e ON e.job_uuid = m.cu AND e.embedding IS NOT NULL
                  JOIN jobs c ON c.job_uuid = m.cu
                 ORDER BY distance ASC
                 LIMIT %s
                """,
                (emb_str, company_name, company_name, company_name, limit),
            )
            return [(r[0], float(r[1]), r[2]) for r in cur.fetchall()]

    def get_company_alias_map(self) -> dict[str, str]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT raw_name, canonical_name FROM company_aliases
                WHERE canonical_name IS NOT NULL
                  AND raw_name != canonical_name
                  AND is_excluded = FALSE
                  AND canonical_name NOT IN (
                      SELECT canonical_name FROM company_aliases WHERE is_excluded = TRUE
                  )
                """
            )
            return {r[0]: r[1] for r in cur.fetchall()}

    def get_all_jobs_by_company(self, company_name: str) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                "SELECT job_uuid, title, salary_min, salary_max, is_active, "
                "first_seen_at, last_seen_at, employment_types_json, "
                "position_levels_json, llm_fields_json, min_years_experience, "
                "job_url "
                "FROM jobs "
                "WHERE company_canonical = %s OR (company_canonical IS NULL AND company_name = %s)",
                (company_name, company_name),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def get_company_job_counts(self, company_name: str) -> dict:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                "SELECT count(*)::int, (count(*) FILTER (WHERE is_active))::int, min(first_seen_at) "
                "FROM jobs "
                "WHERE company_canonical = %s OR (company_canonical IS NULL AND company_name = %s)",
                (company_name, company_name),
            )
            total, active, first_seen = cur.fetchone()
            return {"total": total or 0, "active": active or 0, "first_seen": first_seen}

    def get_open_jobs_by_company(self, company_name: str) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                "SELECT job_uuid, title, salary_min, salary_max, first_seen_at, last_seen_at, "
                "employment_types_json, min_years_experience, job_url, "
                "COALESCE(role_family, 'other') AS role_family "
                "FROM jobs "
                "WHERE is_active = TRUE "
                "AND (company_canonical = %s OR (company_canonical IS NULL AND company_name = %s)) "
                "ORDER BY first_seen_at DESC NULLS LAST, job_uuid",
                (company_name, company_name),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def get_top_companies(self, limit: int = 20) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT company_canonical AS name, COUNT(*) AS active_count
                FROM jobs
                WHERE is_active = TRUE AND company_canonical IS NOT NULL
                  AND company_canonical NOT IN (
                      SELECT canonical_name FROM company_aliases WHERE is_excluded = TRUE
                  )
                GROUP BY 1 ORDER BY 2 DESC LIMIT %s
                """,
                (limit,),
            )
            return [{"name": r[0], "active_count": r[1]} for r in cur.fetchall()]

    # === Company stats (SGSAL-026) ===

    # Columns added by migrations 029 and 030 are read through to_jsonb(cs), which yields NULL on
    # a view that predates them, so every query here works before and after the view is upgraded.
    _HIRES_FOR_CLIENTS = "COALESCE((to_jsonb(cs)->>'hires_for_clients')::boolean, FALSE)"
    _EMPLOYER_TYPE = "(to_jsonb(cs)->>'employer_type')"
    _COMPANY_STATS_COLS = (
        "cs.company_key, cs.company, cs.active_count, cs.distinct_postings, cs.reposted_count, "
        "cs.multi_company_count, cs.max_repost_count, cs.median_salary, cs.salary_sample, "
        "cs.role_family_counts, cs.family_count, cs.top_family, cs.top_family_share, cs.category_counts, "
        "cs.total_seen, cs.first_seen, cs.last_seen, cs.ssic_code_2020, cs.ssic_description, cs.is_agency, "
        f"{_HIRES_FOR_CLIENTS} AS hires_for_clients, "
        "COALESCE((to_jsonb(cs)->>'nonstandard_pay_count')::int, 0) AS nonstandard_pay_count, "
        "COALESCE((to_jsonb(cs)->>'described_ads')::int, 0) AS described_ads, "
        "COALESCE((to_jsonb(cs)->>'ea_licence_ads')::int, 0) AS ea_licence_ads, "
        "COALESCE((to_jsonb(cs)->>'client_ads')::int, 0) AS client_ads, "
        f"{_EMPLOYER_TYPE} AS employer_type, "
        "to_jsonb(cs)->>'employer_basis' AS employer_basis"
    )
    # SGSAL-033: employer filter values -> WHERE clause. "direct" = hiring for itself (neither
    # an agency nor a firm that hires for clients), "agency" = either of those, "public" =
    # government or government-linked. Anything else means no filter.
    _EMPLOYER_TYPE_WHERE = {
        "direct": f"(cs.is_agency = FALSE AND NOT {_HIRES_FOR_CLIENTS})",
        "agency": f"(cs.is_agency = TRUE OR {_HIRES_FOR_CLIENTS})",
        "government": f"{_EMPLOYER_TYPE} = 'government'",
        "gov_linked": f"{_EMPLOYER_TYPE} = 'gov_linked'",
        "major": f"{_EMPLOYER_TYPE} = 'major'",
        "public": f"{_EMPLOYER_TYPE} IN ('government', 'gov_linked')",
    }
    # SGSAL-034: five categories that split every company exactly once, for tick-box filters.
    # A firm that hires for clients and carries no label counts with the agencies (fact 14).
    _EMPLOYER_CATEGORY_WHERE = {
        "government": f"{_EMPLOYER_TYPE} = 'government'",
        "gov_linked": f"{_EMPLOYER_TYPE} = 'gov_linked'",
        "major": f"{_EMPLOYER_TYPE} = 'major'",
        "agency": f"(cs.is_agency = TRUE OR ({_EMPLOYER_TYPE} IS NULL AND {_HIRES_FOR_CLIENTS}))",
        "other": f"(cs.is_agency = FALSE AND {_EMPLOYER_TYPE} IS NULL AND NOT {_HIRES_FOR_CLIENTS})",
    }
    _COMPANY_SORTS = {
        "openings": "COALESCE(%(family_count_expr)s, active_count) DESC",
        "distinct": "distinct_postings DESC",
        "repost_rate": "(reposted_count::float / NULLIF(active_count, 0)) DESC NULLS LAST",
        # Pay ranking only counts figures backed by _PAY_RANK_MIN_ADS salaried ads, so a
        # "$21,450 from 4 ads" row cannot lead; thinner rows follow in openings order.
        "median_salary": "(CASE WHEN %(pay_n_expr)s >= 10 THEN %(family_median_expr)s END) DESC NULLS LAST",
    }

    def upgrade_company_stats_view(self) -> bool:
        """Rebuild company_stats (and market_stats, which reads it) when the database still has
        a pre-030 definition (no employer_type column). One transaction: either both views are
        replaced or nothing changes. Returns True when it rebuilt."""
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('company_stats') "
                "AND attname IN ('hires_for_clients', 'employer_type') AND NOT attisdropped"
            )
            if len(cur.fetchall()) == 2:
                return False
            cur.execute(_COMPANY_LABELS_DDL)
            cur.execute("ALTER TABLE company_labels ENABLE ROW LEVEL SECURITY")
            cur.execute("DROP MATERIALIZED VIEW IF EXISTS market_stats")
            cur.execute("DROP MATERIALIZED VIEW IF EXISTS company_stats")
            cur.execute(_COMPANY_STATS_VIEW_SQL)
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_company_stats_key ON company_stats (company_key)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_company_stats_active ON company_stats (active_count DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_company_stats_employer_type ON company_stats (employer_type)")
            cur.execute(_MARKET_STATS_VIEW_SQL)
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_market_stats_key ON market_stats (dimension, key)")
            return True

    def link_company_name_variants(self, dry_run: bool = False) -> list[dict]:
        """Show spelling variants of one organisation as one company.

        Groups every displayed name (``COALESCE(company_canonical, company_name)``) by
        ``mcf.lib.companies.names.name_key``; in each group of 2+ the best spelling
        (``pick_display_name``) becomes ``company_canonical`` for all of the group's ads and the
        other spellings are recorded in ``company_aliases``. Job rows are never deleted. Safe to
        re-run: a name already pointing at its group's display name is left alone.

        Returns one dict per group changed: {"display", "merged": [names], "jobs": rows updated}.
        """
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                SELECT COALESCE(company_canonical, company_name)   AS name,
                       bool_or(company_canonical IS NOT NULL)      AS is_canonical,
                       (count(*) FILTER (WHERE is_active))::int    AS active,
                       count(*)::int                               AS total
                  FROM jobs
                 WHERE company_name IS NOT NULL
                 GROUP BY 1
                """
            )
            rows = [dict(zip(("name", "is_canonical", "active", "total"), r)) for r in cur.fetchall()]
            cur.execute("SELECT canonical_name FROM company_aliases WHERE is_excluded = TRUE")
            excluded = {r[0] for r in cur.fetchall()}

            groups: dict[str, list[dict]] = {}
            for r in rows:
                key = name_key(r["name"])
                if key and r["name"] not in excluded:
                    groups.setdefault(key, []).append(r)

            changed: list[dict] = []
            for members in groups.values():
                if len(members) < 2:
                    continue
                display = pick_display_name(members)
                losers = [m["name"] for m in members if m["name"] != display]
                updated = 0
                if not dry_run:
                    # every raw spelling behind a losing name now points at the display name
                    cur.execute(
                        """
                        INSERT INTO company_aliases (raw_name, canonical_name)
                        SELECT DISTINCT company_name, %s FROM jobs
                         WHERE company_name IS NOT NULL
                           AND (company_canonical = ANY(%s)
                                OR (company_canonical IS NULL AND company_name = ANY(%s)))
                        ON CONFLICT (raw_name) DO UPDATE SET canonical_name = EXCLUDED.canonical_name
                        """,
                        (display, losers, losers),
                    )
                    cur.execute(
                        "UPDATE company_aliases SET canonical_name = %s WHERE canonical_name = ANY(%s)",
                        (display, losers),
                    )
                    cur.execute(
                        # written as two indexable conditions (idx on company_canonical / company_name)
                        "UPDATE jobs SET company_canonical = %s WHERE company_name IS NOT NULL "
                        "AND (company_canonical = ANY(%s) OR (company_canonical IS NULL AND company_name = ANY(%s)))",
                        (display, losers, losers),
                    )
                    updated = cur.rowcount
                changed.append({"display": display, "merged": losers, "jobs": updated})
            return changed

    def refresh_company_stats(self) -> None:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY company_stats")

    def refresh_market_stats(self) -> None:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY market_stats")

    # === AI-assigned employer labels (SGSAL-036, migration 031) ===

    def ensure_company_label_schema(self) -> bool:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                "SELECT to_regclass('company_label_answers') IS NOT NULL, "
                "EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('company_labels') "
                "        AND attname = 'source' AND NOT attisdropped), "
                "COALESCE((SELECT pg_get_constraintdef(oid) LIKE '%%none%%' FROM pg_constraint "
                "           WHERE conrelid = to_regclass('company_labels') "
                "             AND conname = 'company_labels_label_check'), FALSE)"
            )
            if all(cur.fetchone()):
                return False
            cur.execute(_COMPANY_LABELS_DDL)
            cur.execute("ALTER TABLE company_labels ENABLE ROW LEVEL SECURITY")
            cur.execute(_COMPANY_LABEL_ANSWERS_SQL)
            return True

    def get_companies_to_label(self, limit: int | None = None) -> list[dict]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                """
                WITH todo AS (
                    SELECT cs.company_key, cs.company, cs.active_count, cs.total_seen,
                           cs.ssic_description, to_jsonb(cs)->'name_variants' AS variants
                      FROM company_stats cs
                      LEFT JOIN company_label_answers a ON a.company_key = cs.company_key
                     WHERE a.company_key IS NULL
                       AND NOT cs.is_agency
                       AND to_jsonb(cs)->>'employer_type' IS NULL
                     ORDER BY cs.total_seen DESC, cs.company_key
                     LIMIT %s
                ), names AS (
                    -- the spellings jobs carry for each company; both lookups below are indexed
                    SELECT t.company_key, v.name
                      FROM todo t
                      CROSS JOIN LATERAL jsonb_array_elements_text(
                          CASE WHEN jsonb_typeof(t.variants) = 'array' AND jsonb_array_length(t.variants) > 0
                               THEN t.variants ELSE jsonb_build_array(t.company) END
                      ) AS v(name)
                ), titles AS (
                    SELECT n.company_key, (array_agg(DISTINCT j.title))[1:5] AS titles
                      FROM names n
                      CROSS JOIN LATERAL (
                          (SELECT title FROM jobs
                            WHERE company_canonical = n.name AND is_active AND title IS NOT NULL LIMIT 5)
                          UNION ALL
                          (SELECT title FROM jobs
                            WHERE company_canonical IS NULL AND company_name = n.name
                              AND is_active AND title IS NOT NULL LIMIT 5)
                      ) j
                     GROUP BY n.company_key
                )
                SELECT t.company_key, t.company, t.active_count, t.total_seen, t.ssic_description,
                       t.variants, c.uen, ti.titles
                  FROM todo t
                  LEFT JOIN companies c ON c.company_key = t.company_key
                  LEFT JOIN titles ti ON ti.company_key = t.company_key
                 ORDER BY t.total_seen DESC, t.company_key
                """,
                (limit,),
            )
            return [
                {
                    "company_key": r[0], "company": r[1], "open_ads": r[2], "all_time_ads": r[3],
                    "ssic_description": r[4], "name_variants": list(r[5] or []), "uen": r[6],
                    "titles": list(r[7] or []),
                }
                for r in cur.fetchall()
            ]

    def save_company_label_answers(self, rows: list[dict]) -> int:
        values = {
            r["company_key"]: (
                r["company_key"], r["label"], r.get("parent_group") or None, r.get("basis") or None,
                float(r["confidence"]), r["model"],
            )
            for r in rows
            if r.get("company_key")
        }
        if not values:
            return 0
        with self._transaction_cur() as cur:
            execute_values(
                cur,
                """
                INSERT INTO company_label_answers (company_key, label, parent_group, basis, confidence, model)
                VALUES %s
                ON CONFLICT (company_key) DO UPDATE SET
                    label = EXCLUDED.label, parent_group = EXCLUDED.parent_group,
                    basis = EXCLUDED.basis, confidence = EXCLUDED.confidence,
                    model = EXCLUDED.model, labelled_at = now()
                """,
                list(values.values()),
                page_size=1000,
            )
        return len(values)

    def sync_ai_company_labels(self, threshold: float = 0.8, dry_run: bool = False) -> dict[str, list]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            # Company keys a curated row covers, resolved the way company_stats resolves them:
            # a name row is its own key; a UEN row covers every company whose ads carry that UEN.
            cur.execute(
                """
                SELECT match_key FROM company_labels WHERE source = 'curated' AND match_kind = 'name'
                UNION
                SELECT DISTINCT lower(COALESCE(j.company_canonical, j.company_name))
                  FROM company_labels l
                  JOIN companies c ON c.uen = l.match_key
                  JOIN jobs j ON lower(j.company_name) = c.company_key
                 WHERE l.source = 'curated' AND l.match_kind = 'uen' AND j.company_name IS NOT NULL
                """
            )
            curated = {r[0] for r in cur.fetchall() if r[0]}
            cur.execute("SELECT company_key, label, basis, confidence FROM company_label_answers")
            answers = cur.fetchall()
            cur.execute("SELECT match_key, label, basis FROM company_labels WHERE source = 'ai'")
            existing = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            plan = plan_ai_label_rows(answers, curated, existing, threshold)
            if dry_run:
                return plan
            if plan["delete"]:
                cur.execute(
                    "DELETE FROM company_labels WHERE source = 'ai' AND match_key = ANY(%s)", (plan["delete"],)
                )
            if plan["upsert"]:
                execute_values(
                    cur,
                    """
                    INSERT INTO company_labels (match_key, match_kind, label, basis, source)
                    VALUES %s
                    ON CONFLICT (match_key) DO UPDATE SET
                        label = EXCLUDED.label, basis = EXCLUDED.basis
                     WHERE company_labels.source = 'ai'
                    """,
                    [(k, "name", label, basis, "ai") for k, label, basis in plan["upsert"]],
                    page_size=1000,
                )
            return plan

    _MARKET_STATS_COLS = (
        "dimension, key, live, live_reposts, live_agency, live_multi_company, median_salary, salary_n, "
        "new_7d, new_prev_7d, new_28d, new_prev_28d, closed_7d, median_days_up, live_7d_ago, texts, computed_at"
    )

    def get_market_stats(self) -> list[dict]:
        try:
            with self._cur() as cur:
                cur.execute(f"SELECT {self._MARKET_STATS_COLS} FROM market_stats ORDER BY dimension, key")
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            return []
        for r in rows:
            if r.get("median_days_up") is not None:
                r["median_days_up"] = float(r["median_days_up"])
            if hasattr(r.get("computed_at"), "isoformat"):
                r["computed_at"] = r["computed_at"].isoformat()
        return rows

    def get_company_stats(
        self,
        *,
        family: str | None = None,
        category: str | None = None,
        q: str | None = None,
        q_also: Sequence[str] = (),
        agency: str = "all",
        employer_type: str | None = None,
        employer_types: Sequence[str] | None = None,
        min_active: int = 10,
        sort: str = "openings",
        limit: int = 50,
    ) -> dict:
        # employer_type supersedes the legacy agency argument (all | direct | agency).
        employer_filter = self._EMPLOYER_TYPE_WHERE.get(employer_type if employer_type is not None else agency)
        # SGSAL-034: a set of categories supersedes both; every category (or none known) = no filter.
        cats = sorted({c for c in (employer_types or ()) if c in self._EMPLOYER_CATEGORY_WHERE})
        if cats:
            employer_filter = (
                None
                if len(cats) == len(self._EMPLOYER_CATEGORY_WHERE)
                else "(" + " OR ".join(self._EMPLOYER_CATEGORY_WHERE[c] for c in cats) + ")"
            )
        family_expr = "(role_family_counts->>%(family)s)::int" if family else "NULL::int"
        family_median_expr = "(family_medians->>%(family)s)::int" if family else "NULL::int"
        family_n_expr = "(family_salary_n->>%(family)s)::int" if family else "NULL::int"
        order = self._COMPANY_SORTS.get(sort, self._COMPANY_SORTS["openings"]) % {
            "family_count_expr": family_expr,
            "family_median_expr": family_median_expr if family else "median_salary",
            "pay_n_expr": f"COALESCE({family_n_expr}, 0)" if family else "salary_sample",
        }
        # The openings floor applies to the chosen job type's openings when one is picked (SGSAL-030):
        # "10+ openings" under Data & AI means 10+ data openings, not 10 openings company-wide.
        where = [f"{family_expr} >= %(min_active)s" if family else "active_count >= %(min_active)s"]
        if family:
            where.append("role_family_counts ? %(family)s")
        if category:
            where.append("category_counts ? %(category)s")
        # Name search: the typed text anywhere in the name, any spelling recorded for the company
        # in company_aliases, or a known short name's full form (q_also, e.g. "NUH"). Best
        # matches first: the exact name, a short-name expansion, a name starting with the
        # text, a word starting with it, then the rest.
        also = [a.strip() for a in q_also if a and a.strip()]
        if q:
            where.append(
                "(company ILIKE ANY(%(q_pats)s::text[]) OR company_key IN ("
                "SELECT lower(canonical_name) FROM company_aliases "
                "WHERE raw_name ILIKE %(q_like)s AND canonical_name IS NOT NULL AND is_excluded = FALSE))"
            )
            order = (
                "(CASE WHEN company_key = lower(%(q_raw)s) THEN 0"
                " WHEN company ILIKE ANY(%(q_also_pats)s::text[]) THEN 1"
                " WHEN company ILIKE %(q_prefix)s THEN 2"
                " WHEN company ILIKE %(q_word)s THEN 3 ELSE 4 END), " + order
            )
        # employer filter: direct / agency keep the SGSAL-032 meaning (a firm that hires for
        # clients counts with the agencies); the other values read the employer type.
        if employer_filter:
            where.append(employer_filter)
        params = {
            "family": family,
            "category": category,
            "q_raw": q,
            "q_like": f"%{_like_escape(q)}%" if q else None,
            "q_prefix": f"{_like_escape(q)}%" if q else None,
            "q_word": f"% {_like_escape(q)}%" if q else None,
            "q_also_pats": [f"%{_like_escape(a)}%" for a in also] if q else [],
            "q_pats": [f"%{_like_escape(t)}%" for t in [q, *also]] if q else [],
            "min_active": max(1, int(min_active)),
            "limit": max(1, min(int(limit), 200)),
        }
        where_sql = " AND ".join(where)
        empty = {"rows": [], "total_matching": 0, "summary": {"companies": 0, "openings": 0, "median_salary": None}}
        try:
            with self._cur() as cur:
                cur.execute(
                    f"""
                    SELECT {self._COMPANY_STATS_COLS}, {family_expr} AS family_active_count,
                           {family_median_expr} AS family_median_salary,
                           {family_n_expr} AS family_salary_sample
                      FROM company_stats cs
                     WHERE {where_sql}
                     ORDER BY {order}, active_count DESC, company ASC
                     LIMIT %(limit)s
                    """,
                    params,
                )
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                cur.execute(
                    f"""
                    SELECT count(*)::int,
                           COALESCE(sum(COALESCE({family_expr}, active_count)), 0)::int,
                           (percentile_cont(0.5) WITHIN GROUP (ORDER BY median_salary))::int
                      FROM company_stats cs
                     WHERE {where_sql}
                    """,
                    params,
                )
                total, openings, median = cur.fetchone()
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            logger.warning("company_stats view missing or outdated - run scripts/migrations/030_employer_types.sql")
            return empty
        return {
            "rows": rows,
            "total_matching": total,
            "summary": {"companies": total, "openings": openings, "median_salary": median},
        }

    def get_company_stats_one(self, company_name: str) -> dict | None:
        try:
            with self._cur() as cur:
                cur.execute(
                    f"SELECT {self._COMPANY_STATS_COLS}, NULL::int AS family_active_count, "
                    "NULL::int AS family_median_salary, NULL::int AS family_salary_sample "
                    "FROM company_stats cs WHERE cs.company_key = lower(%s)",
                    (company_name,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                cols = [d[0] for d in cur.description]
                return dict(zip(cols, row))
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            return None

    def get_company_top_reposted(self, company_name: str, limit: int = 5) -> list[dict]:
        with self._cur() as cur:
            cur.execute(
                """
                SELECT pg.canonical_job_uuid, c.title, pg.repost_count, pg.reposts_365d,
                       pg.distinct_companies, pg.first_posted, pg.last_posted,
                       pg.latest_salary_min, pg.latest_salary_max
                  FROM (SELECT DISTINCT content_hash
                          FROM jobs
                         WHERE is_active = TRUE AND content_hash IS NOT NULL
                           AND (company_canonical = %s
                                OR (company_canonical IS NULL AND company_name = %s))) h
                  JOIN posting_groups pg ON pg.content_hash = h.content_hash
                  JOIN jobs c ON c.job_uuid = pg.latest_job_uuid
                 WHERE pg.repost_count >= 2
                 ORDER BY pg.repost_count DESC, pg.last_posted DESC
                 LIMIT %s
                """,
                (company_name, company_name, max(1, min(int(limit), 20))),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def get_company_benchmarks(self) -> dict:
        try:
            with self._cur() as cur:
                cur.execute(
                    """
                    SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY reposted_count::float / NULLIF(active_count, 0))
                      FROM company_stats WHERE active_count >= 10
                    """
                )
                row = cur.fetchone()
                return {"median_repost_rate": float(row[0]) if row and row[0] is not None else None}
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            return {"median_repost_rate": None}

    def get_posting_group_companies(self, content_hashes: list[str]) -> dict[str, list[str]]:
        if not content_hashes:
            return {}
        with self._cur() as cur:
            cur.execute(
                "SELECT content_hash, occurrences FROM posting_groups WHERE content_hash = ANY(%s)",
                (list(content_hashes),),
            )
            out: dict[str, list[str]] = {}
            for uuid, occ in cur.fetchall():
                names: list[str] = []
                for o in occ or []:
                    name = (o or {}).get("company")
                    if name and name not in names:
                        names.append(name)
                out[uuid] = names
            return out

    # === Company registry (SGSAL-028) ===

    def upsert_company(
        self,
        *,
        name: str,
        uen: str | None = None,
        ssic_code: str | None = None,
        ssic_code_2020: str | None = None,
        ssic_description: str | None = None,
        employee_count: int | None = None,
        source: str = "mcf",
    ) -> None:
        key = (name or "").strip().lower()
        if not key:
            return
        with self._transaction_cur() as cur:
            cur.execute(
                """
                INSERT INTO companies (company_key, name, uen, ssic_code, ssic_code_2020,
                                       ssic_description, employee_count, source, fetched_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (company_key) DO UPDATE SET
                    name             = EXCLUDED.name,
                    uen              = COALESCE(EXCLUDED.uen, companies.uen),
                    ssic_code        = COALESCE(EXCLUDED.ssic_code, companies.ssic_code),
                    ssic_code_2020   = COALESCE(EXCLUDED.ssic_code_2020, companies.ssic_code_2020),
                    ssic_description = COALESCE(EXCLUDED.ssic_description, companies.ssic_description),
                    employee_count   = COALESCE(EXCLUDED.employee_count, companies.employee_count),
                    source           = CASE WHEN companies.source = 'mcf' THEN 'mcf' ELSE EXCLUDED.source END,
                    fetched_at       = now()
                """,
                (key, name.strip(), uen, ssic_code, ssic_code_2020, ssic_description, employee_count, source),
            )

    def upsert_companies(self, rows: list[dict]) -> int:
        """Batch form of upsert_company for the crawl: one transaction, one statement.

        rows: dicts with name and optional uen / ssic_code / ssic_code_2020 / ssic_description /
        employee_count / source. Duplicate keys keep the first row with the most identifiers.
        """
        best: dict[str, dict] = {}
        for r in rows:
            key = (r.get("name") or "").strip().lower()
            if not key:
                continue
            score = sum(1 for k in ("uen", "ssic_code", "ssic_code_2020", "ssic_description") if r.get(k))
            if key not in best or score > best[key][0]:
                best[key] = (score, r)
        if not best:
            return 0
        values = [
            (key, r["name"].strip(), r.get("uen"), r.get("ssic_code"), r.get("ssic_code_2020"),
             r.get("ssic_description"), r.get("employee_count"), r.get("source") or "mcf")
            for key, (_, r) in best.items()
        ]
        with self._transaction_cur() as cur:
            execute_values(
                cur,
                """
                INSERT INTO companies (company_key, name, uen, ssic_code, ssic_code_2020,
                                       ssic_description, employee_count, source, fetched_at)
                VALUES %s
                ON CONFLICT (company_key) DO UPDATE SET
                    name             = EXCLUDED.name,
                    uen              = COALESCE(EXCLUDED.uen, companies.uen),
                    ssic_code        = COALESCE(EXCLUDED.ssic_code, companies.ssic_code),
                    ssic_code_2020   = COALESCE(EXCLUDED.ssic_code_2020, companies.ssic_code_2020),
                    ssic_description = COALESCE(EXCLUDED.ssic_description, companies.ssic_description),
                    employee_count   = COALESCE(EXCLUDED.employee_count, companies.employee_count),
                    source           = CASE WHEN companies.source = 'mcf' THEN 'mcf' ELSE EXCLUDED.source END,
                    fetched_at       = now()
                """,
                values,
                template="(%s, %s, %s, %s, %s, %s, %s, %s, now())",
                page_size=500,
            )
        return len(values)

    def get_companies_missing_registry(
        self, *, min_active: int = 1, limit: int = 20000, include_empty: bool = False
    ) -> list[tuple[str, str]]:
        """Active MCF companies with no registry row — or, with ``include_empty``, also rows that
        exist but carry no identifiers at all (a 404 from MCF or an older failed fetch)."""
        missing = (
            "(c.company_key IS NULL OR (c.uen IS NULL AND c.ssic_code IS NULL AND c.ssic_code_2020 IS NULL))"
            if include_empty
            else "c.company_key IS NULL"
        )
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(
                f"""
                SELECT min(j.company_name) AS name,
                       (array_agg(j.job_uuid ORDER BY j.last_seen_at DESC NULLS LAST))[1] AS sample_uuid
                  FROM jobs j
                  LEFT JOIN companies c ON c.company_key = lower(j.company_name)
                 WHERE j.is_active = TRUE AND j.company_name IS NOT NULL
                   AND j.job_uuid NOT LIKE 'cag:%%' AND {missing}
                 GROUP BY lower(j.company_name)
                HAVING count(*) >= %s
                 ORDER BY count(*) DESC
                 LIMIT %s
                """,
                (max(1, int(min_active)), max(1, int(limit))),
            )
            return [(r[0], r[1]) for r in cur.fetchall()]

    _AGENCY_SSIC_CLAUSE = "(c.ssic_code_2020 LIKE %s OR (c.ssic_code_2020 IS NULL AND c.ssic_code LIKE %s))"

    def get_employer_type_keys(self) -> dict[str, tuple[str, str | None]]:
        """Every spelling (canonical key and raw active-job company names) of each labelled
        company -> (employer_type, employer_basis), straight from ``company_stats`` so card
        tags and the companies page can never disagree. {} before migration 030."""
        try:
            with self._cur() as cur:
                cur.execute(
                    """
                    SELECT company_key, employer_type, employer_basis
                      FROM company_stats WHERE employer_type IS NOT NULL
                    UNION
                    SELECT DISTINCT lower(j.company_name), cs.employer_type, cs.employer_basis
                      FROM jobs j
                      JOIN company_stats cs
                        ON cs.company_key = lower(COALESCE(j.company_canonical, j.company_name))
                     WHERE j.is_active = TRUE AND j.company_name IS NOT NULL
                       AND cs.employer_type IS NOT NULL
                    """
                )
                out: dict[str, tuple[str, str | None]] = {}
                for key, etype, basis in cur.fetchall():
                    # a raw name that is also another company's canonical key keeps the canonical row
                    if key and key not in out:
                        out[key] = (etype, basis)
                return out
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            return {}

    def get_jobs_ranked_by_employer_types(
        self,
        query_embedding: Sequence[float],
        employer_types: Sequence[str],
        limit: int = 200,
    ) -> list[tuple[str, float, Any]]:
        types = sorted({t for t in employer_types if t})
        if not types:
            return []
        emb_str = json.dumps([float(x) for x in query_embedding])
        try:
            with self._transaction_cur() as cur:
                # Exact scan over these companies' OPEN postings (no HNSW; a few thousand vectors).
                # Measured 2026-12-11: ~0.2 s warm, but ~1.3 ms per vector on a cold cache, and
                # scanning their closed history too took 5-11 s cold — hence open-only and a
                # hard cap; the caller falls back to filtering the nearest ads on [].
                cur.execute("SET LOCAL statement_timeout = '6s'")
                # name_variants holds the exact spellings, so the two branches use
                # idx_jobs_company_canonical / idx_jobs_company_name (migration 018).
                cur.execute(
                    """
                    WITH names AS MATERIALIZED (
                        SELECT array_agg(DISTINCT v) AS v
                          FROM company_stats cs, unnest(cs.name_variants) AS v
                         WHERE cs.employer_type = ANY(%s)
                    )
                    SELECT c.job_uuid, (e.embedding::halfvec(768) <=> %s::halfvec(768)) AS distance, c.last_seen_at
                      FROM (
                          SELECT COALESCE(j.canonical_job_uuid, j.job_uuid) AS cu
                            FROM jobs j, names
                           WHERE j.company_canonical = ANY(names.v) AND j.is_active = TRUE
                          UNION
                          SELECT COALESCE(j.canonical_job_uuid, j.job_uuid) AS cu
                            FROM jobs j, names
                           WHERE j.company_canonical IS NULL AND j.company_name = ANY(names.v)
                             AND j.is_active = TRUE
                      ) m
                      JOIN job_embeddings e ON e.job_uuid = m.cu AND e.embedding IS NOT NULL
                      JOIN jobs c ON c.job_uuid = m.cu
                     ORDER BY distance ASC
                     LIMIT %s
                    """,
                    (types, emb_str, max(1, int(limit))),
                )
                return [(r[0], float(r[1]), r[2]) for r in cur.fetchall()]
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            return []
        except psycopg2.errors.QueryCanceled:
            logger.warning("scoped employer-type search timed out for %s", types)
            return []

    def refresh_employer_posting_vectors(self, rebuild: bool = False) -> dict[str, int]:
        with self._transaction_cur() as cur:
            cur.execute("SET LOCAL statement_timeout = 0")
            cur.execute(_EMPLOYER_POSTING_VECTORS_SQL)
            if rebuild:
                cur.execute("TRUNCATE employer_posting_vectors")
            # Every posting (vector owner) with an ad, open or closed, at a labelled employer.
            # name_variants holds the exact spellings, so both branches use the company indexes.
            cur.execute(
                """
                CREATE TEMP TABLE _epv ON COMMIT DROP AS
                WITH names AS MATERIALIZED (
                    SELECT DISTINCT v AS name, cs.employer_type AS t
                      FROM company_stats cs, unnest(cs.name_variants) AS v
                     WHERE cs.employer_type = ANY(%s)
                ), m AS (
                    SELECT COALESCE(j.canonical_job_uuid, j.job_uuid) AS cu, n.t
                      FROM jobs j JOIN names n ON j.company_canonical = n.name
                    UNION ALL
                    SELECT COALESCE(j.canonical_job_uuid, j.job_uuid) AS cu, n.t
                      FROM jobs j JOIN names n ON j.company_canonical IS NULL AND j.company_name = n.name
                )
                SELECT cu AS job_uuid, array_agg(DISTINCT t ORDER BY t) AS employer_types
                  FROM m GROUP BY cu
                """,
                (list(_LABELLED_EMPLOYER_TYPES),),
            )
            cur.execute("CREATE UNIQUE INDEX ON _epv (job_uuid)")
            cur.execute(
                "DELETE FROM employer_posting_vectors v "
                "WHERE NOT EXISTS (SELECT 1 FROM _epv w WHERE w.job_uuid = v.job_uuid)"
            )
            deleted = cur.rowcount
            cur.execute(
                "UPDATE employer_posting_vectors v SET employer_types = w.employer_types "
                "FROM _epv w WHERE w.job_uuid = v.job_uuid AND v.employer_types IS DISTINCT FROM w.employer_types"
            )
            updated = cur.rowcount
            cur.execute(
                """
                INSERT INTO employer_posting_vectors (job_uuid, embedding, employer_types)
                SELECT w.job_uuid, e.embedding::halfvec(768), w.employer_types
                  FROM _epv w
                  JOIN job_embeddings e ON e.job_uuid = w.job_uuid AND e.embedding IS NOT NULL
                 WHERE NOT EXISTS (SELECT 1 FROM employer_posting_vectors v WHERE v.job_uuid = w.job_uuid)
                """
            )
            inserted = cur.rowcount
            # after the first load: building on the loaded table beats row-by-row inserts
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_employer_posting_vectors_hnsw "
                "ON employer_posting_vectors USING hnsw (embedding halfvec_cosine_ops)"
            )
            cur.execute("SELECT count(*) FROM employer_posting_vectors")
            return {"inserted": inserted, "updated": updated, "deleted": deleted, "total": cur.fetchone()[0]}

    def get_employer_postings_ranked(
        self,
        query_embedding: Sequence[float],
        employer_types: Sequence[str],
        limit: int = 400,
    ) -> list[tuple[str, float]]:
        types = sorted({t for t in employer_types if t in _LABELLED_EMPLOYER_TYPES})
        if not types:
            return []
        emb_str = json.dumps([float(x) for x in query_embedding])
        limit = max(1, min(int(limit), 1000))
        try:
            with self._transaction_cur() as cur:
                cur.execute("SET LOCAL statement_timeout = '6s'")
                cur.execute(f"SET LOCAL hnsw.ef_search = {min(max(limit, 100), 1000)}")
                if len(types) < len(_LABELLED_EMPLOYER_TYPES):
                    # a subset (say government only) is a small share of the table: keep
                    # scanning the index until the limit is filled (pgvector 0.8+)
                    cur.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
                cur.execute(
                    """
                    SELECT v.job_uuid, (v.embedding <=> %s::halfvec(768)) AS distance
                      FROM employer_posting_vectors v
                     WHERE v.employer_types && %s::text[]
                     ORDER BY distance ASC
                     LIMIT %s
                    """,
                    (emb_str, types, limit),
                )
                return sorted(((r[0], float(r[1])) for r in cur.fetchall()), key=lambda r: r[1])
        except psycopg2.errors.UndefinedTable:
            return []  # not built yet: the caller keeps the previous behaviour
        except psycopg2.Error as e:
            logger.warning("labelled-employer posting search failed for %s: %s", types, e)
            return []

    def get_agency_company_keys(self) -> set[str]:
        """Every spelling (canonical key and raw job company names) of companies that
        ``company_stats.is_agency`` marks as agencies, so the checker's card tag and the
        companies page can never disagree about who is an agency."""
        try:
            with self._cur() as cur:
                cur.execute(
                    """
                    SELECT company_key FROM company_stats WHERE is_agency
                    UNION
                    SELECT DISTINCT lower(j.company_name)
                      FROM jobs j
                     WHERE j.is_active = TRUE AND j.company_name IS NOT NULL
                       AND lower(COALESCE(j.company_canonical, j.company_name))
                           IN (SELECT company_key FROM company_stats WHERE is_agency)
                    """
                )
                return {r[0] for r in cur.fetchall() if r[0]}
        except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            return set()

    # === Match recording ===

    def record_match(
        self,
        *,
        match_id: str,
        profile_id: str,
        job_uuid: str,
        similarity_score: float,
        match_type: str,
    ) -> None:
        with self._cur() as cur:
            cur.execute(
                """
                INSERT INTO matches(match_id, profile_id, job_uuid, similarity_score, match_type, created_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                [match_id, profile_id, job_uuid, similarity_score, match_type, _utcnow()],
            )
