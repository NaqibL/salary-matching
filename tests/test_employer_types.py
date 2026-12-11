"""SGSAL-033: curated label file, loader validation and the checker's card tagging (no DB needed
except the dry-run test, which is skipped without DATABASE_URL)."""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from load_company_labels import DEFAULT_CSV, LabelFileError, diff_labels, load, parse_labels  # noqa: E402

HEADER = "match_key,match_kind,label,basis,source_url,company\n"


def _csv(tmp_path, body: str) -> Path:
    p = tmp_path / "labels.csv"
    p.write_text(HEADER + body, encoding="utf-8")
    return p


def test_seed_file_is_valid_and_normalised():
    rows = parse_labels(DEFAULT_CSV)
    assert len(rows) >= 100
    assert {r["label"] for r in rows} == {"government", "gov_linked", "major"}
    for r in rows:
        assert r["basis"]
        assert r["match_key"] == (r["match_key"].upper() if r["match_kind"] == "uen" else r["match_key"].lower())


def test_seed_file_has_no_judgement_words():
    text = DEFAULT_CSV.read_text(encoding="utf-8").lower()
    for word in ("best", "reputable", "top employer", "prestigious"):
        assert word not in text


@pytest.mark.parametrize(
    "body, message",
    [
        ("T08GB0001A,uen,agency,Some basis,,X\n", "label must be one of"),
        ("T08GB0001A,uen,government,,,X\n", "empty basis"),
        ("T08GB0001A,registry,government,Statutory board,,X\n", "match_kind must be one of"),
        (",name,major,Some basis,,X\n", "empty match_key"),
        ("acme,name,major,Basis,,X\nACME,name,major,Basis,,X\n", "duplicate match_key"),
    ],
)
def test_bad_rows_abort_the_whole_file(tmp_path, body, message):
    with pytest.raises(LabelFileError, match=message):
        parse_labels(_csv(tmp_path, "nus,name,gov_linked,Autonomous university,,NUS\n" + body))


def test_missing_column_is_rejected(tmp_path):
    p = tmp_path / "labels.csv"
    p.write_text("match_key,label\nnus,gov_linked\n", encoding="utf-8")
    with pytest.raises(LabelFileError, match="missing column"):
        parse_labels(p)


def test_diff_inserts_updates_and_deletes():
    rows = [
        {"match_key": "a", "match_kind": "name", "label": "major", "basis": "B", "source_url": None},
        {"match_key": "b", "match_kind": "name", "label": "major", "basis": "new", "source_url": None},
    ]
    existing = {"b": ("name", "major", "old", None), "c": ("name", "major", "B", None)}
    assert diff_labels(rows, existing) == {"insert": ["a"], "update": ["b"], "delete": ["c"]}


def test_dry_run_writes_nothing():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set")
    import psycopg2

    def count() -> int | None:
        conn = psycopg2.connect(url)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('company_labels') IS NOT NULL")
                if not cur.fetchone()[0]:
                    return None
                cur.execute("SELECT count(*), max(added_at) FROM company_labels")
                return cur.fetchone()
        finally:
            conn.close()

    before = count()
    diff = load(DEFAULT_CSV, url, dry_run=True)
    assert set(diff) >= {"insert", "update", "delete"}
    assert count() == before


def test_cards_carry_employer_type_and_basis():
    from mcf.api.routes.lowball import _build_similar_jobs, _row_employer

    keys = {
        "nus": ("gov_linked", "Autonomous university (publicly funded)"),
        "acme staffing pte. ltd.": ("agency", None),
    }
    rows = [
        {"job_uuid": "a", "title": "Analyst", "company_name": "National University of Singapore", "company_canonical": "NUS"},
        {"job_uuid": "b", "title": "Analyst", "company_name": "ACME STAFFING PTE. LTD.", "company_canonical": None},
        {"job_uuid": "c", "title": "Analyst", "company_name": "MINISTRY OF FOOTBALL PRIVATE LIMITED", "company_canonical": None},
    ]
    assert _row_employer(rows[0], keys) == ("gov_linked", "Autonomous university (publicly funded)")
    cards = {c["job_uuid"]: c for c in _build_similar_jobs(rows, {"a": 0.9, "b": 0.8, "c": 0.7}, 10, employer_keys=keys)}
    assert cards["a"]["employer_type"] == "gov_linked" and cards["a"]["employer_basis"]
    assert cards["b"]["employer_type"] == "agency"
    assert cards["c"]["employer_type"] is None and cards["c"]["employer_basis"] is None


def test_employer_type_is_part_of_the_cache_key():
    from mcf.api.routes.lowball import LowballCheckRequest, lowball_cache_key

    base = dict(title="Data analyst", description="SQL and dashboards")
    assert lowball_cache_key(LowballCheckRequest(**base)) != lowball_cache_key(
        LowballCheckRequest(**base, employer_type="public")
    )
    with pytest.raises(Exception):
        LowballCheckRequest(**base, employer_type="agency")
