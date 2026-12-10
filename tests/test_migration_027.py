"""SGSAL-028: the agency rule of migration 027. The ensure_schema constant now mirrors migration 029
(tests/test_migration_029.py), which must carry the same rule."""

from pathlib import Path

MIGRATION = Path(__file__).resolve().parent.parent / "scripts" / "migrations" / "027_company_stats_v3.sql"

def test_public_bodies_are_never_name_tagged():
    """The name rule must be fenced by the public-body SSIC exclusion and the ministry guard."""
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "!~ '^(72|84|85|86|91|94)'" in sql
    assert "!~* 'ministry'" in sql
    assert "c.source = 'mcf' AND c.ssic_code_2020 IS NOT NULL" in sql
