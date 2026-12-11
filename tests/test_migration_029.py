"""SGSAL-032: ensure_schema constants stay identical to migration 029; rule guards."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "scripts" / "migrations" / "029_employer_types.sql"
M027 = ROOT / "scripts" / "migrations" / "027_company_stats_v3.sql"
M028 = ROOT / "scripts" / "migrations" / "028_market_stats.sql"


def _between(sql: str, start: str, end: str) -> str:
    i = sql.index(start)
    return sql[i : sql.index(end, i) + len(end)]


def _sql(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_company_stats_constant_matches_migration():
    from mcf.lib.storage.postgres_store import _COMPANY_STATS_VIEW_SQL

    expected = _between(_sql(MIGRATION), "CREATE MATERIALIZED VIEW IF NOT EXISTS company_stats AS", "WHERE a.active_count > 0")
    assert _COMPANY_STATS_VIEW_SQL.replace("\r\n", "\n").strip() == expected


def test_company_labels_constant_matches_migration():
    from mcf.lib.storage.postgres_store import _COMPANY_LABELS_DDL

    expected = _between(_sql(MIGRATION), "CREATE TABLE IF NOT EXISTS company_labels (", "\n)")
    assert _COMPANY_LABELS_DDL.replace("\r\n", "\n").strip() == expected


def test_market_stats_statement_is_unchanged_from_028():
    start, end = "CREATE MATERIALIZED VIEW IF NOT EXISTS market_stats AS", "UNION ALL SELECT *, now() FROM bucket"
    assert _between(_sql(MIGRATION), start, end) == _between(_sql(M028), start, end)


def test_agency_rule_is_unchanged_from_027():
    start, end = "(c.ssic_code_2020 LIKE '78%'", "AS agency_row"
    assert _between(_sql(MIGRATION), start, end) == _between(_sql(M027), start, end)


def test_market_stats_is_dropped_before_company_stats():
    sql = _sql(MIGRATION)
    assert sql.index("DROP MATERIALIZED VIEW IF EXISTS market_stats") < sql.index("DROP MATERIALIZED VIEW IF EXISTS company_stats")
    assert sql.index("CREATE TABLE IF NOT EXISTS company_labels") < sql.index("CREATE MATERIALIZED VIEW IF NOT EXISTS company_stats")


def test_no_name_keyword_or_broad_uen_rule():
    """Government comes from a GA UEN or a curated row, never from the job source: GB/GS UENs also cover
    the Law Society and independent schools, and names are never matched by keyword."""
    sql = _sql(MIGRATION)
    assert "GA|GB" not in sql and "GS)" not in sql
    assert "cag" not in sql.lower()
    assert "'^[ST]\\d{2}GA'" in sql
    tail = sql[sql.index("AS agency_row") :]
    assert "~*" not in _between(tail, "AS agency_row", "WHERE a.active_count > 0")
