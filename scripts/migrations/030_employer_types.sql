-- scripts/migrations/030_employer_types.sql
-- SGSAL-033: one employer_type per company (agency | government | gov_linked | major | NULL),
-- on top of company_stats v4 (migration 029_company_stats_v4.sql), whose columns and rules are
-- all kept: full-time-monthly "typical pay", the licence-number agency rule, hires_for_clients.
--   company_labels  curated rows, loaded from scripts/seeds/company_labels.csv by
--                   scripts/load_company_labels.py (match by UEN, or by lower(canonical name)).
--   company_stats   v4 plus employer_type, employer_basis and name_variants. is_agency is the
--                   v4 rule unchanged and always equals employer_type = 'agency'.
--   market_stats    unchanged statement from migration 028; it joins company_stats, so it has
--                   to be dropped and recreated around the rebuild.
-- Rules: the agency rule wins; government = UEN entity type GA or a curated row;
-- gov_linked and major are curated only. Never a name keyword, never the job source.
--
-- Applied automatically at the end of the next crawl (Storage.upgrade_company_stats_view, one
-- transaction) once the code is deployed, or by hand with this file (about 1-2 min). Code on
-- either side of the migration keeps working: new columns are read through to_jsonb(cs).
-- Afterwards run the loader (if company_labels is empty) and REFRESH company_stats + market_stats.

CREATE TABLE IF NOT EXISTS company_labels (
    match_key   TEXT PRIMARY KEY,
    match_kind  TEXT NOT NULL CHECK (match_kind IN ('uen', 'name')),
    label       TEXT NOT NULL CHECK (label IN ('government', 'gov_linked', 'major')),
    basis       TEXT NOT NULL,
    source_url  TEXT,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE company_labels ENABLE ROW LEVEL SECURITY;

DROP MATERIALIZED VIEW IF EXISTS market_stats;
DROP MATERIALIZED VIEW IF EXISTS company_stats;

CREATE MATERIALIZED VIEW IF NOT EXISTS company_stats AS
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
 WHERE a.active_count > 0;

CREATE UNIQUE INDEX IF NOT EXISTS idx_company_stats_key ON company_stats (company_key);
CREATE INDEX IF NOT EXISTS idx_company_stats_active ON company_stats (active_count DESC);
CREATE INDEX IF NOT EXISTS idx_company_stats_employer_type ON company_stats (employer_type);

CREATE MATERIALIZED VIEW IF NOT EXISTS market_stats AS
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
UNION ALL SELECT *, now() FROM bucket;

CREATE UNIQUE INDEX IF NOT EXISTS idx_market_stats_key ON market_stats (dimension, key);
