"""Load the curated employer labels (SGSAL-033) from scripts/seeds/company_labels.csv.

The CSV is the source of truth for the curated rows (``source = 'curated'``): they are upserted
on match_key and curated keys no longer in the file are deleted. AI-assigned rows
(``source = 'ai'``, SGSAL-036) are never edited here; after a load they are re-synced so that a
curated row always wins. A row may carry the label ``none``: the company then gets no label and
the AI answer for it is ignored. The whole file is validated before the database is touched;
one bad row aborts.

    uv run python scripts/load_company_labels.py --dry-run     # print the diff, write nothing
    uv run python scripts/load_company_labels.py               # apply

Afterwards: REFRESH MATERIALIZED VIEW CONCURRENTLY company_stats (or wait for the next crawl).
The `company` column is for human review only and is not loaded.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

DEFAULT_CSV = Path(__file__).parent / "seeds" / "company_labels.csv"
LABELS = {"government", "gov_linked", "major", "none"}
KINDS = {"uen", "name"}
REQUIRED = ("match_key", "match_kind", "label", "basis", "source_url")


class LabelFileError(ValueError):
    """The CSV is not loadable; nothing was written."""


def parse_labels(path: Path | str) -> list[dict]:
    """Validated rows of the CSV. Raises LabelFileError naming the first bad line."""
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
        if missing:
            raise LabelFileError(f"missing column(s): {', '.join(missing)}")
        rows: list[dict] = []
        seen: set[str] = set()
        for line, raw in enumerate(reader, start=2):
            kind = (raw["match_kind"] or "").strip()
            key = (raw["match_key"] or "").strip()
            key = key.upper() if kind == "uen" else key.lower()
            label = (raw["label"] or "").strip()
            basis = (raw["basis"] or "").strip()
            if not key:
                raise LabelFileError(f"line {line}: empty match_key")
            if kind not in KINDS:
                raise LabelFileError(f"line {line}: match_kind must be one of {sorted(KINDS)}, got {kind!r}")
            if label not in LABELS:
                raise LabelFileError(f"line {line}: label must be one of {sorted(LABELS)}, got {label!r}")
            if not basis:
                raise LabelFileError(f"line {line}: empty basis")
            if key in seen:
                raise LabelFileError(f"line {line}: duplicate match_key {key!r}")
            seen.add(key)
            rows.append({
                "match_key": key, "match_kind": kind, "label": label, "basis": basis,
                "source_url": (raw["source_url"] or "").strip() or None,
            })
    return rows


def diff_labels(rows: list[dict], existing: dict[str, tuple]) -> dict[str, list]:
    """existing: match_key -> (match_kind, label, basis, source_url)."""
    wanted = {r["match_key"]: (r["match_kind"], r["label"], r["basis"], r["source_url"]) for r in rows}
    return {
        "insert": sorted(k for k in wanted if k not in existing),
        "update": sorted(k for k in wanted if k in existing and existing[k] != wanted[k]),
        "delete": sorted(k for k in existing if k not in wanted),
    }


_RESOLVE_SQL = """
SELECT l.match_key, cs.company, cs.active_count, cs.is_agency
  FROM (SELECT unnest(%s::text[]) AS match_key, unnest(%s::text[]) AS match_kind) l
  LEFT JOIN LATERAL (
        SELECT s.company, s.active_count, s.is_agency
          FROM company_stats s
         WHERE (l.match_kind = 'name' AND s.company_key = l.match_key)
            OR (l.match_kind = 'uen' AND s.company_key IN (
                    SELECT lower(COALESCE(j.company_canonical, j.company_name))
                      FROM companies c JOIN jobs j ON lower(j.company_name) = c.company_key
                     WHERE c.uen = l.match_key AND j.is_active))
         ORDER BY s.active_count DESC LIMIT 1) cs ON TRUE
"""


def load(csv_path: Path | str, database_url: str, *, dry_run: bool, resolve: bool = False) -> dict[str, list]:
    import psycopg2
    from psycopg2.extras import execute_values

    rows = parse_labels(csv_path)
    conn = psycopg2.connect(database_url)
    try:
        if dry_run:
            conn.set_session(readonly=True)
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('company_labels') IS NOT NULL")
            exists = cur.fetchone()[0]
            existing: dict[str, tuple] = {}
            if exists:
                # before migration 031 there is no source column and every row is curated
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('company_labels') "
                    "AND attname = 'source' AND NOT attisdropped)"
                )
                curated_only = " WHERE source = 'curated'" if cur.fetchone()[0] else ""
                cur.execute("SELECT match_key, match_kind, label, basis, source_url FROM company_labels" + curated_only)
                existing = {r[0]: tuple(r[1:]) for r in cur.fetchall()}
            elif not dry_run:
                raise LabelFileError("company_labels does not exist: apply scripts/migrations/030_employer_types.sql first")
            diff = diff_labels(rows, existing)
            if resolve:
                cur.execute("SET statement_timeout = 0")
                cur.execute(_RESOLVE_SQL, ([r["match_key"] for r in rows], [r["match_kind"] for r in rows]))
                diff["resolved"] = cur.fetchall()
            if not dry_run:
                execute_values(
                    cur,
                    """
                    INSERT INTO company_labels (match_key, match_kind, label, basis, source_url, source) VALUES %s
                    ON CONFLICT (match_key) DO UPDATE SET
                        match_kind = EXCLUDED.match_kind, label = EXCLUDED.label,
                        basis = EXCLUDED.basis, source_url = EXCLUDED.source_url, source = 'curated'
                    """,
                    [(r["match_key"], r["match_kind"], r["label"], r["basis"], r["source_url"], "curated") for r in rows],
                )
                if diff["delete"]:
                    cur.execute(
                        "DELETE FROM company_labels WHERE source = 'curated' AND match_key = ANY(%s)",
                        (diff["delete"],),
                    )
                conn.commit()
        return diff
    finally:
        conn.close()


def main() -> int:
    from dotenv import load_dotenv

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--csv", default=str(DEFAULT_CSV))
    ap.add_argument("--dry-run", action="store_true", help="print the diff and what each row resolves to; write nothing")
    args = ap.parse_args()
    load_dotenv()
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    try:
        parse_labels(args.csv)  # validate before the schema step below touches the database
        store = None
        if not args.dry_run:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
            from mcf.lib.storage.postgres_store import PostgresStore

            store = PostgresStore(url)
            if store.ensure_company_label_schema():
                print("applied migration 031 (company_label_answers, company_labels.source)")
        diff = load(args.csv, url, dry_run=args.dry_run, resolve=args.dry_run)
        if store is not None:
            plan = store.sync_ai_company_labels()
            print(f"AI rows re-synced: {len(plan['upsert'])} written, {len(plan['delete'])} removed")
            store.close()
    except LabelFileError as e:
        print(f"Not loaded: {e}", file=sys.stderr)
        return 1
    for k in ("insert", "update", "delete"):
        print(f"{k}: {len(diff[k])}")
        for key in diff[k][:20]:
            print(f"  {key}")
    if args.dry_run:
        unmatched = [r[0] for r in diff.get("resolved", []) if r[1] is None]
        tagged_agency = [(r[0], r[1]) for r in diff.get("resolved", []) if r[3]]
        print(f"rows with no company currently live: {len(unmatched)}")
        for key in unmatched:
            print(f"  {key}")
        print(f"rows resolving to a recruitment agency (label will not apply): {len(tagged_agency)}")
        for key, name in tagged_agency:
            print(f"  {key}  {name}")
        for key, name, live, _ in sorted((r for r in diff["resolved"] if r[1]), key=lambda r: -r[2])[:25]:
            print(f"  {live:>5}  {name}  ({key})")
        print("Dry run: nothing written.")
    else:
        print("Loaded. Refresh company_stats to apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
