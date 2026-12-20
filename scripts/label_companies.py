"""Give every company an employer label answer (SGSAL-036).

Two modes, both resumable and safe to repeat:

  uv run python scripts/label_companies.py                    # ask the model about companies
                                                              # that have no answer yet
  uv run python scripts/label_companies.py --limit 20 --dry-run
  uv run python scripts/label_companies.py --from-csv scripts/seeds/company_ai_answers.csv --dry-run
  uv run python scripts/label_companies.py --from-csv scripts/seeds/company_ai_answers.csv

Each run stores the answers in company_label_answers, copies the confident ones into
company_labels (curated rows always win) and refreshes company_stats when a label changed, so
the checker's employer filter, the card tags and the companies page pick them up.

Needs DATABASE_URL; the model mode also needs OPENROUTER_API_KEY and exits quietly without it.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from collections import Counter
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mcf.lib.companies.labeller import (  # noqa: E402
    DEFAULT_THRESHOLD,
    LABELS,
    REAL_LABELS,
    CompanyInput,
    make_company_labeller_from_env,
    parse_answer,
)

CSV_MODEL = "claude-sonnet (agent run 2026-12-20)"


class AnswerFileError(ValueError):
    """The CSV is not loadable; nothing was written."""


def read_answers_csv(path: Path | str, model: str = CSV_MODEL) -> list[dict]:
    """Validated rows of an answers CSV (company_key, label, confidence, parent_group, basis)."""
    rows: list[dict] = []
    seen: set[str] = set()
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = [c for c in ("company_key", "label", "confidence", "basis") if c not in (reader.fieldnames or [])]
        if missing:
            raise AnswerFileError(f"missing column(s): {', '.join(missing)}")
        for line, raw in enumerate(reader, start=2):
            key = (raw["company_key"] or "").strip().lower()
            if not key:
                raise AnswerFileError(f"line {line}: empty company_key")
            if key in seen:
                raise AnswerFileError(f"line {line}: duplicate company_key {key!r}")
            seen.add(key)
            answer = parse_answer(
                {"label": raw["label"], "confidence": raw["confidence"], "basis": raw["basis"],
                 "parent_group": raw.get("parent_group")}
            )
            if answer is None:
                raise AnswerFileError(
                    f"line {line}: not a usable answer (label one of {list(LABELS)}, confidence 0-1, "
                    f"a basis for {list(REAL_LABELS)})"
                )
            rows.append({
                "company_key": key, "label": answer.label, "parent_group": answer.parent_group,
                "basis": answer.basis, "confidence": answer.confidence, "model": model,
            })
    return rows


def _summary(rows: list[dict], threshold: float) -> str:
    counts = Counter(r["label"] for r in rows)
    confident = sum(1 for r in rows if r["label"] in REAL_LABELS and r["confidence"] >= threshold)
    return (f"{len(rows):,} answers ({', '.join(f'{k} {counts[k]:,}' for k in LABELS if counts[k])}); "
            f"{confident:,} are a label at confidence >= {threshold}")


def _store_and_sync(store, rows: list[dict], threshold: float, refresh: bool) -> None:
    written = store.save_company_label_answers(rows)
    plan = store.sync_ai_company_labels(threshold=threshold)
    print(f"stored {written:,} answers; company_labels: {len(plan['upsert']):,} AI rows written, "
          f"{len(plan['delete']):,} removed")
    if refresh and (plan["upsert"] or plan["delete"]):
        t0 = time.perf_counter()
        store.refresh_company_stats()
        print(f"refreshed company_stats ({time.perf_counter() - t0:.0f} s)")
        t0 = time.perf_counter()
        counts = store.refresh_employer_posting_vectors()
        print(f"employer posting vectors: {counts} ({time.perf_counter() - t0:.0f} s)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from-csv", help="load answers from this CSV instead of asking the model")
    ap.add_argument("--limit", type=int, default=500, help="most companies to ask about in one run (default 500)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                    help=f"confidence an answer needs to become a label (default {DEFAULT_THRESHOLD})")
    ap.add_argument("--no-refresh", action="store_true", help="do not refresh company_stats afterwards")
    ap.add_argument("--dry-run", action="store_true", help="write nothing")
    a = ap.parse_args()

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")

    if a.from_csv:
        try:
            rows = read_answers_csv(a.from_csv)
        except AnswerFileError as e:
            print(f"Not loaded: {e}", file=sys.stderr)
            return 1
        print(f"{a.from_csv}: {_summary(rows, a.threshold)}")
        if a.dry_run:
            print("Dry run: nothing written.")
            return 0

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    from mcf.lib.storage.postgres_store import PostgresStore

    labeller = None
    if not a.from_csv:
        labeller = make_company_labeller_from_env()
        if labeller is None:
            print("OPENROUTER_API_KEY missing or COMPANY_LABEL_ENABLED=0: nothing to do")
            return 0

    store = PostgresStore(url)
    try:
        if not a.dry_run and store.ensure_company_label_schema():
            print("applied migration 031 (company_label_answers, company_labels.source)")
        if a.from_csv:
            _store_and_sync(store, rows, a.threshold, refresh=not a.no_refresh)
            return 0

        todo = store.get_companies_to_label(limit=a.limit)
        print(f"companies without an answer: {len(todo):,} in this run (limit {a.limit}, model {labeller.model}"
              f"{', DRY RUN' if a.dry_run else ''})")
        if not todo:
            return 0
        t0 = time.perf_counter()
        answers = labeller.label_many(
            [
                CompanyInput(
                    key=c["company_key"], name=c["company"], other_spellings=c["name_variants"],
                    registered_activity=c["ssic_description"], uen=c["uen"], open_ads=c["open_ads"],
                    all_time_ads=c["all_time_ads"], recent_job_titles=c["titles"],
                )
                for c in todo
            ],
            workers=a.workers,
        )
        rows = [
            {"company_key": c["company_key"], "label": ans.label, "parent_group": ans.parent_group,
             "basis": ans.basis, "confidence": ans.confidence, "model": labeller.model}
            for c, ans in zip(todo, answers) if ans is not None
        ]
        failed = len(todo) - len(rows)
        cost = sum(ans.cost_usd for ans in answers if ans is not None)
        print(f"{_summary(rows, a.threshold)}; {failed} failed, ${cost:.3f}, {time.perf_counter() - t0:.0f} s")
        for c, ans in zip(todo, answers):
            if ans is not None and ans.label in REAL_LABELS:
                print(f"  {ans.label:10} {ans.confidence:.2f}  {c['company'][:45]:45} | {ans.basis}")
        if a.dry_run:
            print("Dry run: nothing written.")
            return 0
        if failed and failed >= max(20, len(todo) // 2):
            print(f"too many failures ({failed}); storing nothing", file=sys.stderr)
            return 1
        _store_and_sync(store, rows, a.threshold, refresh=not a.no_refresh)
        return 0
    finally:
        if labeller is not None:
            labeller.close()
        store.close()


if __name__ == "__main__":
    sys.exit(main())
