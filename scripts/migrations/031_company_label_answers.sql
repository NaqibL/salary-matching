-- scripts/migrations/031_company_label_answers.sql
-- SGSAL-036: AI-assigned employer labels. Additive: no view is redefined.
--   company_label_answers  one row per company the labelling task has looked at, whatever the
--                          answer (government | gov_linked | major | none | unknown).
--   company_labels         gains `source` (curated | ai). AI rows are a copy of the confident
--                          answers, rewritten by Storage.sync_ai_company_labels(); curated rows
--                          come from scripts/seeds/company_labels.csv and always win. A curated
--                          row may now say `none`: it gives no label and stops an AI one.
-- company_stats (migration 030) already joins company_labels and ranks only government,
-- gov_linked and major, so a `none` row has no effect there and AI rows show at the next refresh.
--
-- Applied by Storage.ensure_company_label_schema() (called by the label scripts) or by hand with
-- this file; both are safe to repeat.

CREATE TABLE IF NOT EXISTS company_label_answers (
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
    CHECK (label IN ('government', 'gov_linked', 'major', 'none'));
