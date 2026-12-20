"""SGSAL-036: AI-assigned employer labels. Pure functions, canned model replies and file checks;
nothing here writes to a database or calls an external API."""

import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from mcf.lib.companies.labeller import (  # noqa: E402
    DEFAULT_THRESHOLD,
    INSTRUCTIONS,
    CompanyInput,
    CompanyLabeller,
    build_payload,
    company_facts,
    make_company_labeller_from_env,
    parse_answer,
    plan_ai_label_rows,
    uen_entity_type,
)

MIGRATION = ROOT / "scripts" / "migrations" / "031_company_label_answers.sql"
ANSWERS_CSV = ROOT / "scripts" / "seeds" / "company_ai_answers.csv"


def _sql(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


# --- schema -----------------------------------------------------------------------------------


def test_schema_constant_matches_migration():
    from mcf.lib.storage.postgres_store import _COMPANY_LABEL_ANSWERS_SQL

    sql = _sql(MIGRATION)
    statements = sql[sql.index("CREATE TABLE IF NOT EXISTS company_label_answers") :].strip()
    assert _COMPANY_LABEL_ANSWERS_SQL.replace("\r\n", "\n").strip() == statements


def test_migration_is_additive_and_keeps_the_views():
    sql = _sql(MIGRATION)
    code = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    assert "MATERIALIZED VIEW" not in code and "DROP TABLE" not in code and "DELETE" not in code
    assert "CHECK (label IN ('government', 'gov_linked', 'major', 'none'))" in code
    assert "CHECK (source IN ('curated', 'ai'))" in code


def test_the_view_ranks_only_real_labels_so_a_none_row_gives_no_label():
    """company_stats needs no change: `none` falls through the CASE and is filtered out."""
    view = _sql(ROOT / "scripts" / "migrations" / "030_employer_types.sql")
    assert "WHEN 'government' THEN 1 WHEN 'gov_linked' THEN 2 WHEN 'major' THEN 3 END" in view
    assert "FILTER (WHERE cur_rank IS NOT NULL)" in view


def test_label_schema_is_not_applied_on_every_start():
    """ensure_schema runs when the API starts; the 031 statements must stay out of it."""
    src = (ROOT / "src" / "mcf" / "lib" / "storage" / "postgres_store.py").read_text(encoding="utf-8")
    body = src[src.index("def ensure_schema(self)") : src.index("def ensure_company_label_schema(self)")]
    assert "_COMPANY_LABEL_ANSWERS_SQL" not in body


def test_sync_and_loader_never_touch_the_other_source():
    store = (ROOT / "src" / "mcf" / "lib" / "storage" / "postgres_store.py").read_text(encoding="utf-8")
    sync = store[store.index("def sync_ai_company_labels") :]
    sync = sync[: sync.index("\n    def ", 10) if "\n    def " in sync[10:] else len(sync)]
    assert "DELETE FROM company_labels WHERE source = 'ai'" in sync
    assert "WHERE company_labels.source = 'ai'" in sync
    loader = (ROOT / "scripts" / "load_company_labels.py").read_text(encoding="utf-8")
    assert "DELETE FROM company_labels WHERE source = 'curated'" in loader
    assert "sync_ai_company_labels" in loader


# --- answers ----------------------------------------------------------------------------------


def test_parse_answer_reads_a_json_reply():
    a = parse_answer('{"label": "major", "parent_group": "Visa Inc.", "basis": "Part of Visa Inc.,  listed on the NYSE", "confidence": 0.97}')
    assert (a.label, a.parent_group, a.basis, a.confidence) == ("major", "Visa Inc.", "Part of Visa Inc., listed on the NYSE", 0.97)


def test_parse_answer_tolerates_text_around_the_object():
    a = parse_answer('Here you go:\n```json\n{"label": "none", "parent_group": "", "basis": "small tuition centre", "confidence": 0.7}\n```')
    assert a.label == "none" and a.confidence == 0.7


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "no json here",
        "{not json}",
        '{"label": "agency", "basis": "x", "confidence": 0.9}',          # not one of the labels
        '{"label": "major", "basis": "x", "confidence": "high"}',         # confidence not a number
        '{"label": "major", "basis": "x", "confidence": 1.4}',            # out of range
        '{"label": "major", "basis": "", "confidence": 0.9}',             # a label needs a basis
        '{"label": "gov_linked", "confidence": 0.9}',
        "[1, 2]",
    ],
)
def test_parse_answer_rejects_unusable_replies(raw):
    assert parse_answer(raw) is None


def test_none_and_unknown_need_no_basis():
    assert parse_answer({"label": "unknown", "confidence": 0.3}).basis == ""
    assert parse_answer({"label": "NONE", "confidence": 0.8, "basis": None}).label == "none"


# --- which answers become labels --------------------------------------------------------------

ANSWERS = [
    ("visa", "major", "Part of Visa Inc., listed on the NYSE", 0.97),
    ("ascott", "gov_linked", "Part of CapitaLand Investment", 0.9),
    ("some school", "major", "International school", 0.55),          # below the threshold
    ("micron electrical pte. ltd.", "none", "electrical contractor", 0.97),
    ("mystery", "unknown", "not recognised", 0.3),
    ("no basis", "major", "", 0.95),                                  # nothing to show a visitor
    ("keppel management", "gov_linked", "Part of Keppel", 0.9),      # the curated list says major
]


def test_only_confident_real_labels_without_a_curated_row_are_written():
    plan = plan_ai_label_rows(ANSWERS, curated_keys={"keppel management"}, existing={})
    assert plan == {
        "upsert": [
            ("ascott", "gov_linked", "Part of CapitaLand Investment"),
            ("visa", "major", "Part of Visa Inc., listed on the NYSE"),
        ],
        "delete": [],
    }


def test_a_curated_none_row_blocks_the_ai_label():
    plan = plan_ai_label_rows(ANSWERS, curated_keys={"visa"}, existing={"visa": ("major", "Part of Visa Inc., listed on the NYSE")})
    assert "visa" in plan["delete"]
    assert all(row[0] != "visa" for row in plan["upsert"])


def test_sync_is_idempotent_and_follows_changed_answers():
    existing = {
        "ascott": ("gov_linked", "Part of CapitaLand Investment"),   # unchanged: left alone
        "visa": ("major", "old basis"),                              # basis changed: rewritten
        "gone": ("major", "No longer answered major"),               # no such answer now: removed
    }
    plan = plan_ai_label_rows(ANSWERS, curated_keys=set(), existing=existing)
    assert ("visa", "major", "Part of Visa Inc., listed on the NYSE") in plan["upsert"]
    assert all(row[0] != "ascott" for row in plan["upsert"])
    assert plan["delete"] == ["gone"]
    after = {**{k: v for k, v in existing.items() if k not in plan["delete"]},
             **{k: (label, basis) for k, label, basis in plan["upsert"]}}
    assert plan_ai_label_rows(ANSWERS, set(), after) == {"upsert": [], "delete": []}


def test_threshold_is_inclusive_and_adjustable():
    answers = [("a", "major", "Listed on the SGX", DEFAULT_THRESHOLD), ("b", "major", "Listed on the SGX", 0.79)]
    assert [r[0] for r in plan_ai_label_rows(answers, set(), {})["upsert"]] == ["a"]
    assert [r[0] for r in plan_ai_label_rows(answers, set(), {}, threshold=0.7)["upsert"]] == ["a", "b"]


# --- what the model is shown ------------------------------------------------------------------


def test_company_facts_carry_registration_hints_and_no_descriptions():
    c = CompanyInput(
        key="micron electrical pte. ltd.", name="MICRON ELECTRICAL PTE. LTD.",
        other_spellings=["MICRON ELECTRICAL PTE. LTD.", "Micron Electrical"],
        registered_activity="ELECTRICAL WORKS", uen="199012345K", open_ads=2, all_time_ads=9,
        recent_job_titles=["Electrician", "x" * 200],
    )
    facts = company_facts(c)
    assert facts["other_spellings"] == ["Micron Electrical"]
    assert facts["registered_activity"] == "ELECTRICAL WORKS"
    assert facts["uen_entity_type"] == "local company"
    assert len(facts["recent_job_titles"][1]) == 70
    assert "description" not in json.dumps(facts)


@pytest.mark.parametrize(
    "uen, expected",
    [("T08GB0007E", "GB"), ("T08GA0012J", "GA"), ("S62FC1469F", "FC"), ("199702110H", "local company"),
     ("53206643W", "business (sole proprietor / partnership)"), (None, None), ("garbage", None)],
)
def test_uen_entity_type(uen, expected):
    assert uen_entity_type(uen) == expected


def test_instructions_name_the_traps_and_ask_for_facts():
    for trap in ("Micron Electrical", "Ministry of Football", "Casket Fairprice", "Keppel Club"):
        assert trap in INSTRUCTIONS
    assert "never a judgement" in INSTRUCTIONS
    assert "A minority holding does not count" in INSTRUCTIONS
    payload = build_payload(CompanyInput(key="visa", name="Visa"), model="some/model")
    assert payload["model"] == "some/model" and payload["temperature"] == 0.0
    assert json.loads(payload["messages"][1]["content"])["name"] == "Visa"


# --- the client -------------------------------------------------------------------------------


def _reply(content: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"choices": [{"message": {"content": content}}], "usage": {"cost": 0.002}})


def test_labeller_returns_the_parsed_answer_and_cost():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _reply('{"label": "major", "parent_group": "Visa Inc.", "basis": "Part of Visa Inc.", "confidence": 0.97}')

    labeller = CompanyLabeller("key", transport=httpx.MockTransport(handler))
    answer = labeller.label(CompanyInput(key="visa", name="Visa"))
    assert answer.label == "major" and answer.cost_usd == 0.002
    assert seen[0]["messages"][0]["content"] == INSTRUCTIONS


def test_labeller_gives_none_on_a_bad_reply_and_does_not_retry_a_client_error(monkeypatch):
    monkeypatch.setattr("mcf.lib.companies.labeller.time.sleep", lambda s: None)
    calls = []

    def bad_json(request):
        calls.append(1)
        return _reply("I cannot answer that")

    assert CompanyLabeller("key", retries=1, transport=httpx.MockTransport(bad_json)).label(CompanyInput(key="x", name="X")) is None
    assert len(calls) == 2
    calls.clear()

    def unauthorised(request):
        calls.append(1)
        return httpx.Response(401, text="bad key")

    assert CompanyLabeller("key", retries=2, transport=httpx.MockTransport(unauthorised)).label(CompanyInput(key="x", name="X")) is None
    assert len(calls) == 1


def test_label_many_keeps_order():
    def handler(request):
        name = json.loads(json.loads(request.content)["messages"][1]["content"])["name"]
        label = "major" if name == "Visa" else "none"
        return _reply(json.dumps({"label": label, "parent_group": "", "basis": "b", "confidence": 0.9}))

    labeller = CompanyLabeller("key", transport=httpx.MockTransport(handler))
    names = ["Corner Shop", "Visa", "Tuition Centre", "Visa"]
    out = labeller.label_many([CompanyInput(key=n.lower(), name=n) for n in names], workers=3)
    assert [a.label for a in out] == ["none", "major", "none", "major"]


def test_no_labeller_without_a_key_or_when_disabled(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert make_company_labeller_from_env() is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("COMPANY_LABEL_ENABLED", "0")
    assert make_company_labeller_from_env() is None
    monkeypatch.setenv("COMPANY_LABEL_ENABLED", "1")
    monkeypatch.setenv("COMPANY_LABEL_MODEL", "some/model")
    assert make_company_labeller_from_env().model == "some/model"


# --- the answers file and the curated loader --------------------------------------------------


def test_answers_file_is_valid_and_catches_the_known_names():
    from label_companies import read_answers_csv

    rows = {r["company_key"]: r for r in read_answers_csv(ANSWERS_CSV)}
    assert len(rows) > 12000
    for key in ("micron", "tiktok", "visa", "prudential", "shopee", "singapore post", "sbs transit"):
        assert rows[key]["label"] == "major" and rows[key]["confidence"] >= DEFAULT_THRESHOLD, key
    for trap in ("micron electrical pte. ltd.", "ministry of football private limited", "casket fairprice pte. ltd.",
                 "ascendas import and export trading", "keppel club"):
        assert rows[trap]["label"] == "none", trap


def test_answers_file_bases_are_not_judgements():
    from label_companies import read_answers_csv

    shown = [r["basis"].lower() for r in read_answers_csv(ANSWERS_CSV)
             if r["label"] in ("government", "gov_linked", "major") and r["confidence"] >= DEFAULT_THRESHOLD]
    # "best" and "popular" are left out: they occur in company names (Best World, Popular Holdings)
    for word in ("prestigious", "reputable", "top employer", "well-known", "well known", "renowned"):
        assert not any(word in b for b in shown), word
    assert all(len(b) <= 120 for b in shown)


@pytest.mark.parametrize(
    "body, message",
    [
        ("visa,agency,0.9,,x\n", "not a usable answer"),
        ("visa,major,0.9,,\n", "not a usable answer"),
        ("visa,major,high,,x\n", "not a usable answer"),
        (",major,0.9,,x\n", "empty company_key"),
        ("visa,major,0.9,,x\nVISA,none,0.9,,x\n", "duplicate company_key"),
    ],
)
def test_bad_answer_rows_abort_the_file(tmp_path, body, message):
    from label_companies import AnswerFileError, read_answers_csv

    p = tmp_path / "answers.csv"
    p.write_text("company_key,label,confidence,parent_group,basis\nok,none,0.8,,small firm\n" + body, encoding="utf-8")
    with pytest.raises(AnswerFileError, match=message):
        read_answers_csv(p)


def test_curated_file_may_block_a_label_with_none(tmp_path):
    from load_company_labels import parse_labels

    p = tmp_path / "labels.csv"
    p.write_text(
        "match_key,match_kind,label,basis,source_url,company\n"
        "keppel club,name,none,A members' club; not part of Keppel Ltd,,Keppel Club\n",
        encoding="utf-8",
    )
    assert parse_labels(p)[0]["label"] == "none"


def test_daily_workflow_labels_new_companies_without_failing_the_embed():
    wf = (ROOT / ".github" / "workflows" / "daily-embed.yml").read_text(encoding="utf-8")
    step = wf[wf.index("scripts/label_companies.py") - 400 : wf.index("scripts/label_companies.py") + 300]
    assert "continue-on-error: true" in step and "OPENROUTER_API_KEY" in step
    assert wf.index("scripts/backfill_role_families.py") < wf.index("scripts/label_companies.py")
