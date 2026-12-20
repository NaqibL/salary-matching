"""SGSAL-036: an employer filter narrows the checker's pay range as well as its cards.
Pure functions and file checks; nothing here writes to a database."""

from pathlib import Path

from mcf.api.routes.lowball import (
    _RANGE_MIN_ADS,
    LowballResult,
    _compute_lowball,
    _is_compliant_range,
    _scoped_salary_pool,
)

ROOT = Path(__file__).resolve().parent.parent


def _job(i: int, lo=5000, hi=7000, **extra) -> dict:
    return {"job_uuid": f"j{i}", "canonical_job_uuid": f"j{i}", "salary_min": lo, "salary_max": hi, **extra}


def test_schema_constant_matches_migration_032():
    from mcf.lib.storage.postgres_store import _EMPLOYER_POSTING_VECTORS_SQL

    sql = (ROOT / "scripts" / "migrations" / "032_employer_posting_vectors.sql").read_text(encoding="utf-8")
    sql = sql.replace("\r\n", "\n")
    assert _EMPLOYER_POSTING_VECTORS_SQL.strip() == sql[sql.index("CREATE TABLE IF NOT EXISTS") :].strip()


def test_vectors_table_is_built_at_crawl_end_not_on_start():
    src = (ROOT / "src" / "mcf" / "lib" / "storage" / "postgres_store.py").read_text(encoding="utf-8")
    body = src[src.index("def ensure_schema(self)") : src.index("def ensure_company_label_schema(self)")]
    assert "_EMPLOYER_POSTING_VECTORS_SQL" not in body
    crawl = (ROOT / "src" / "mcf" / "lib" / "pipeline" / "incremental_crawl.py").read_text(encoding="utf-8")
    assert crawl.index("store.refresh_company_stats()") < crawl.index("store.refresh_employer_posting_vectors()")


def test_compliant_range_rule():
    assert _is_compliant_range({"salary_min": 4000, "salary_max": 8000})
    assert _is_compliant_range({"salary_min": 4000, "salary_max": None})
    assert not _is_compliant_range({"salary_min": 4000, "salary_max": 8001})
    assert not _is_compliant_range({"salary_min": None, "salary_max": 8000})


def test_pool_takes_the_nearest_ads_with_a_usable_salary():
    rows = [_job(i) for i in range(60)]
    scores = {f"j{i}": 0.9 - i * 0.001 for i in range(60)}
    pool = _scoped_salary_pool(rows, scores, size=40)
    assert [j["job_uuid"] for j in pool] == [f"j{i}" for i in range(40)]


def test_pool_drops_ads_below_the_similarity_floor_and_bad_ranges():
    rows = [_job(i) for i in range(30)] + [_job(100, lo=3000, hi=9000), _job(101, lo=None, hi=None)]
    scores = {f"j{i}": 0.9 if i < 25 else 0.6 for i in range(30)} | {"j100": 0.95, "j101": 0.95}
    pool = _scoped_salary_pool(rows, scores, size=100, floor=0.8)
    assert len(pool) == 25 and all(scores[j["job_uuid"]] >= 0.8 for j in pool)
    assert not {"j100", "j101"} & {j["job_uuid"] for j in pool}


def test_too_few_ads_means_no_scoped_range():
    rows = [_job(i) for i in range(_RANGE_MIN_ADS - 1)]
    scores = {j["job_uuid"]: 0.9 for j in rows}
    assert _scoped_salary_pool(rows, scores, size=100) is None
    rows.append(_job(99))
    scores["j99"] = 0.9
    assert len(_scoped_salary_pool(rows, scores, size=100)) == _RANGE_MIN_ADS


# --- the whole computation on a stand-in store --------------------------------------------------


class _Store:
    """200 ads; up to `labelled_ads` of them (every fourth) are at a labelled employer that
    pays twice as much."""

    def __init__(self, labelled_ads: int, table_built: bool = True):
        self.rows = {}
        for i in range(200):
            major = i % 4 == 0 and i // 4 < labelled_ads
            self.rows[f"j{i}"] = {
                "job_uuid": f"j{i}", "canonical_job_uuid": f"j{i}", "title": "Analyst",
                "company_name": "Big Co" if major else f"Small {i}", "company_canonical": None,
                "salary_min": 9000 if major else 4500, "salary_max": 11000 if major else 5500,
                "is_active": i % 2 == 0, "repost_count": 1, "active_count": 1 if i % 2 == 0 else 0,
            }
        self.labelled = [u for u, r in self.rows.items() if r["company_name"] == "Big Co"]
        self.table_built = table_built

    def get_all_embedded_job_ids_ranked(self, vector, limit=500):
        return [(f"j{i}", i * 0.001, None) for i in range(200)]

    def get_jobs_with_salary_by_uuids(self, uuids, compliant_ranges_only=False, representative=False, company_name=None):
        return [dict(self.rows[u]) for u in uuids if u in self.rows]

    def get_employer_type_keys(self):
        return {"big co": ("major", "Listed on the SGX")}

    def get_employer_postings_ranked(self, vector, types, limit=400):
        if not self.table_built:
            return []
        return [(u, int(u[1:]) * 0.001) for u in self.labelled]

    def get_jobs_ranked_by_employer_types(self, vector, types, limit=200):
        return [(u, int(u[1:]) * 0.001, None) for u in self.labelled if self.rows[u]["is_active"]]

    def get_direct_employers_for_postings(self, *a, **k):
        return {}

    def __getattr__(self, name):  # anything else the cards ask for
        return lambda *a, **k: {}


class _Embedder:
    def embed_text(self, text):
        return [0.0] * 768


def _check(store, employer_types=None) -> LowballResult:
    import mcf.api.routes.lowball as lowball
    from mcf.api.routes.lowball import LowballCheckRequest

    lowball._EMPLOYER_CACHE.update({"keys": {}, "at": 0.0})
    body = LowballCheckRequest(title="Analyst", description="Analyse data " * 20, salary=6000, employer_types=employer_types)
    try:
        return _compute_lowball(body, store, _Embedder())
    finally:
        lowball._EMPLOYER_CACHE.update({"keys": {}, "at": 0.0})


def test_no_filter_keeps_the_all_employer_range():
    out = _check(_Store(labelled_ads=50))
    assert out.range_scope is None and out.cards_scope is None
    assert out.market_p50 == 5000


def test_labelled_filter_moves_the_range_the_verdict_and_the_cards():
    out = _check(_Store(labelled_ads=50), ["government", "gov_linked", "major"])
    assert out.cards_scope == out.range_scope == "government,gov_linked,major"
    assert out.market_p50 == 10000 and out.verdict == "lowballed"
    assert out.salary_coverage >= _RANGE_MIN_ADS
    assert out.similar_jobs and all(j["employer_type"] == "major" for j in out.similar_jobs)
    assert any(not j.get("is_active") for j in out.similar_jobs) or len(out.similar_jobs) == 20


def test_too_few_ads_at_the_chosen_employers_falls_back_to_all_employers():
    out = _check(_Store(labelled_ads=8), ["major"])
    assert out.cards_scope == "major" and out.range_scope is None
    assert out.market_p50 == 5000
    assert out.similar_jobs and all(j["employer_type"] == "major" for j in out.similar_jobs)


def test_before_the_table_is_built_the_range_is_unchanged():
    out = _check(_Store(labelled_ads=50, table_built=False), ["major"])
    assert out.cards_scope == "major" and out.range_scope is None and out.market_p50 == 5000


def test_excluding_agencies_and_unlabelled_also_narrows_the_range():
    out = _check(_Store(labelled_ads=50), ["other"])
    assert out.range_scope == "other" and out.market_p50 == 5000
    out = _check(_Store(labelled_ads=50), ["major", "agency"])
    assert out.range_scope == "major,agency" and out.market_p50 == 10000
