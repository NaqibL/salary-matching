"""SGSAL-033: ensure_schema constants stay identical to migration 030 (company_stats v4 plus
employer types); guards for the rules carried over from migrations 027 and 029."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "scripts" / "migrations" / "030_employer_types.sql"
M027 = ROOT / "scripts" / "migrations" / "027_company_stats_v3.sql"
M028 = ROOT / "scripts" / "migrations" / "028_market_stats.sql"
M029 = ROOT / "scripts" / "migrations" / "029_company_stats_v4.sql"
VIEW_START = "CREATE MATERIALIZED VIEW IF NOT EXISTS company_stats AS"
VIEW_END = "WHERE a.active_count > 0"


def _between(sql: str, start: str, end: str) -> str:
    i = sql.index(start)
    return sql[i : sql.index(end, i) + len(end)]


def _sql(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_company_stats_constant_matches_migration():
    from mcf.lib.storage.postgres_store import _COMPANY_STATS_VIEW_SQL

    expected = _between(_sql(MIGRATION), VIEW_START, VIEW_END)
    assert _COMPANY_STATS_VIEW_SQL.replace("\r\n", "\n").strip() == expected


def test_company_labels_constant_matches_migration():
    from mcf.lib.storage.postgres_store import _COMPANY_LABELS_DDL

    expected = _between(_sql(MIGRATION), "CREATE TABLE IF NOT EXISTS company_labels (", "\n)")
    assert _COMPANY_LABELS_DDL.replace("\r\n", "\n").strip() == expected


def test_market_stats_statement_is_unchanged_from_028():
    start, end = "CREATE MATERIALIZED VIEW IF NOT EXISTS market_stats AS", "UNION ALL SELECT *, now() FROM bucket"
    assert _between(_sql(MIGRATION), start, end) == _between(_sql(M028), start, end)


def test_registered_agency_rule_is_unchanged_from_027():
    start, end = "(c.ssic_code_2020 LIKE '78%'", "AS agency_row"
    assert _between(_sql(MIGRATION), start, end) == _between(_sql(M027), start, end)


def test_everything_before_the_final_select_of_v4_is_kept():
    """Migration 030 only adds to v4: the pay-kind, ad-text and public-body expressions and
    every CTE up to the aggregate are the same text, apart from the added label columns."""
    v4 = _between(_sql(M029), VIEW_START, VIEW_END)
    new = _between(_sql(MIGRATION), VIEW_START, VIEW_END)
    stop = "AS agency_row"
    assert _between(new, VIEW_START, stop) == _between(v4, VIEW_START, stop)
    for line in _between(v4, "), fam AS (", "AS registered_agency").splitlines():
        assert line.rstrip(",") in new or line in new, line
    for col in ("hires_for_clients", "nonstandard_pay_count", "described_ads", "ea_licence_ads", "client_ads"):
        assert col in new


def test_market_stats_is_dropped_before_company_stats():
    sql = _sql(MIGRATION)
    assert sql.index("DROP MATERIALIZED VIEW IF EXISTS market_stats") < sql.index("DROP MATERIALIZED VIEW IF EXISTS company_stats")
    assert sql.index("CREATE TABLE IF NOT EXISTS company_labels") < sql.index(VIEW_START)


def test_public_bodies_are_never_name_tagged():
    """The name rule must be fenced by the public-body SSIC exclusion and the ministry guard."""
    sql = _sql(MIGRATION)
    assert "!~ '^(72|84|85|86|91|94)'" in sql
    assert "!~* 'ministry'" in sql
    assert "c.source = 'mcf' AND c.ssic_code_2020 IS NOT NULL" in sql


def test_ad_text_rules_never_flag_public_bodies():
    """The licence-number and client-wording rules both exclude public bodies."""
    sql = _sql(MIGRATION)
    assert "(g.registered_agency OR (g.ea_licence_ads >= 2 AND NOT g.public_body)) AS is_agency" in sql
    assert "NOT a.public_body\n        AND a.described_ads >= 10" in sql


def test_typical_pay_counts_standard_ads_only():
    assert _sql(MIGRATION).count("pay_kind = 'standard'") >= 3  # company median, its sample, per-family medians


def test_employer_type_never_from_a_name_keyword_a_broad_uen_or_the_job_source():
    """Government comes from a GA UEN or a curated row: GB/GS UENs also cover the Law Society
    and independent schools, names are never matched by keyword, and the job source is not a rule."""
    sql = _sql(MIGRATION)
    assert "GA|GB" not in sql and "GS)" not in sql
    assert "cag" not in sql.lower()
    assert "'^[ST]\\d{2}GA'" in sql
    labels = _between(sql, "AS gov_uen_row", "FROM jobs j")
    assert "~" not in labels
    final = _between(sql, "AS employer_type", VIEW_END)
    assert "~" not in final and "~" not in _between(sql, "CASE WHEN a.is_agency THEN 'agency'", "AS employer_type")


def test_crawl_links_names_and_upgrades_the_view_before_refreshing():
    src = (ROOT / "src" / "mcf" / "lib" / "pipeline" / "incremental_crawl.py").read_text(encoding="utf-8")
    assert src.index("store.link_company_name_variants()") < src.index("store.refresh_posting_groups()")
    assert src.index("store.upgrade_company_stats_view()") < src.index("store.refresh_company_stats()")
