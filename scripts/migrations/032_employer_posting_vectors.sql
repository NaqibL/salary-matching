-- SGSAL-036: vectors of every posting (open and closed) that has an ad at a labelled employer
-- (government, government-linked, major), so the checker can rank "ads at these employers
-- only" with its own small HNSW index and compute the pay range from them.
--
-- Derived data: filled and kept in step by Storage.refresh_employer_posting_vectors(), which
-- runs at crawl end after company_stats is refreshed and creates this table when missing. It
-- can be dropped and rebuilt at any time. About 45,000 rows (roughly 80 MB plus an index of
-- similar size) on 2026-12-20.
--
-- The HNSW index is created by the refresh after the first load (building it on the loaded
-- table is much faster than inserting into it row by row):
--   CREATE INDEX IF NOT EXISTS idx_employer_posting_vectors_hnsw
--       ON employer_posting_vectors USING hnsw (embedding halfvec_cosine_ops);

CREATE TABLE IF NOT EXISTS employer_posting_vectors (
    job_uuid        TEXT PRIMARY KEY,
    embedding       halfvec(768) NOT NULL,
    employer_types  TEXT[] NOT NULL
);
ALTER TABLE employer_posting_vectors ENABLE ROW LEVEL SECURITY;
