"""Storage abstraction interface for job crawler."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Sequence


@dataclass(frozen=True)
class RunStats:
    """Statistics for a crawl run."""

    run_id: str
    started_at: datetime
    finished_at: datetime | None
    total_seen: int
    added: int
    maintained: int
    removed: int


class Storage(ABC):
    """Abstract storage interface.

    PostgresStore implements this interface. All DB access in routes goes through
    here — never import PostgresStore directly.
    """

    # === Crawl runs ===

    @abstractmethod
    def begin_run(self, *, kind: str, categories: Sequence[str] | None) -> RunStats: ...

    @abstractmethod
    def finish_run(
        self, run_id: str, *, total_seen: int, added: int, maintained: int, removed: int
    ) -> None: ...

    @abstractmethod
    def get_recent_runs(self, limit: int = 10) -> list[dict]: ...

    # === Job lifecycle ===

    @abstractmethod
    def existing_job_uuids(self) -> set[str]: ...

    @abstractmethod
    def active_job_uuids(self) -> set[str]: ...

    @abstractmethod
    def active_job_uuids_for_source(self, job_source: str) -> set[str]: ...

    @abstractmethod
    def active_job_uuids_for_source_and_categories(
        self, job_source: str, categories: list[str]
    ) -> set[str]: ...

    @abstractmethod
    def record_statuses(
        self,
        run_id: str,
        *,
        added: Iterable[str],
        maintained: Iterable[str],
        removed: Iterable[str],
    ) -> None: ...

    @abstractmethod
    def touch_jobs(self, *, run_id: str, job_uuids: Iterable[str]) -> None: ...

    @abstractmethod
    def deactivate_jobs(self, *, run_id: str, job_uuids: Iterable[str]) -> None: ...

    @abstractmethod
    def upsert_new_job_detail(
        self,
        *,
        run_id: str,
        job_uuid: str,
        title: str | None,
        company_name: str | None,
        location: str | None,
        job_url: str | None,
        skills: list[str] | None = None,
        raw_json: dict | None = None,
        categories: list[str] | None = None,
        employment_types: list[str] | None = None,
        position_levels: list[str] | None = None,
        salary_min: int | None = None,
        salary_max: int | None = None,
        posted_date: str | None = None,
        expiry_date: str | None = None,
        description: str | None = None,
    ) -> None: ...

    @abstractmethod
    def update_daily_stats(self, run_id: str) -> None:
        """Recompute job_daily_stats for today from the current active job roster."""
        ...

    def backfill_job_daily_stats(self, limit_days: int = 365) -> dict:
        """One-time backfill of job_daily_stats from jobs table for historical dates.

        Computes active_count, added_count, removed_count per (stat_date, category, employment_type, position_level)
        for each date in the range. Returns {rows_inserted, date_start, date_end}.
        """
        raise NotImplementedError

    def get_job_uuids_needing_description_backfill(self, limit: int | None = None) -> list[str]:
        """Return active MCF job UUIDs where description is NULL (need description backfill)."""
        raise NotImplementedError

    def update_job_description(self, job_uuid: str, description: str) -> None:
        """Set the description field for a single job row."""
        raise NotImplementedError

    def update_llm_extracted_fields(
        self,
        job_uuid: str,
        *,
        min_years_experience: int | None,
        llm_fields_json: dict | None,
    ) -> None:
        """Persist LLM-extracted fields for a job. Called by the embedder after the LLM pass."""
        raise NotImplementedError

    def update_llm_extracted_fields_batch(
        self,
        rows: list[tuple[str, int | None, dict | None]],
    ) -> None:
        """Persist LLM-extracted fields for many jobs in one round trip.

        ``rows`` are ``(job_uuid, min_years_experience, llm_fields_json)``.
        Default implementation loops over :meth:`update_llm_extracted_fields`;
        stores should override with a single statement.
        """
        for job_uuid, min_years, fields in rows:
            self.update_llm_extracted_fields(
                job_uuid, min_years_experience=min_years, llm_fields_json=fields
            )

    def get_job_uuids_needing_rich_backfill(self, limit: int | None = None) -> list[str]:
        """Return MCF job UUIDs where categories_json is NULL or empty (need backfill).
        Used by backfill-rich-fields to populate rich metadata from the MCF API."""
        raise NotImplementedError

    @abstractmethod
    def get_job(self, job_uuid: str) -> dict | None: ...

    @abstractmethod
    def get_active_job_count(self) -> int: ...

    def get_hot_jobs(
        self,
        min_pct: float = 20.0,
        category: str | None = None,
        position_level: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Active jobs paying >= min_pct above their peer-group (hot_jobs_cluster
        x seniority) median salary, ordered by above_market_pct desc."""
        raise NotImplementedError

    # === Job classifications (Jev role families, SGSAL-022) ===

    def upsert_role_families(self, rows: list[tuple[int, str, str, str]]) -> None:
        """Seed/refresh the role_families lookup: (id, key, display_name, description)."""
        raise NotImplementedError

    def get_role_families(self) -> list[dict]:
        """Return [{id, key, display_name, description}] sorted by id."""
        raise NotImplementedError

    def batch_upsert_jev_classifications(
        self, rows: list[tuple[str, str, int, str, float, float]]
    ) -> None:
        """Persist Jev output for a batch of jobs.

        rows: (job_uuid, role_family_key, role_family_id, predicted_tier, role_conf, tier_conf).
        Also writes role_family_id into role_cluster and clears the stale
        KMeans multi-label role_clusters_json so the matches filters stay consistent.
        """
        raise NotImplementedError

    def get_active_jobs_missing_role_family(self, limit: int) -> list[dict]:
        """Active jobs with role_family IS NULL: job_uuid, title, description, position_levels."""
        raise NotImplementedError

    def count_active_jobs_missing_role_family(self) -> int:
        raise NotImplementedError

    # --- Retention ---

    def prune_job_run_status(self, keep_days: int = 90) -> int:
        """Delete job_run_status rows of crawl runs started more than keep_days ago.

        Only the current run's rows are ever read (daily stats), so this is pure
        housekeeping. Returns the number of rows deleted.
        """
        raise NotImplementedError

    def describe_columns(self, relation: str) -> set[str]:
        """Column names of a table/view. Used by tests and /schema-diff."""
        raise NotImplementedError

    def assign_hot_jobs_scores(self, job_uuids: list[str]) -> None:
        """Assign hot_jobs_cluster (nearest centroid) and above_market_pct for a
        batch of jobs, entirely server-side against hot_jobs_cluster_centroids /
        hot_jobs_salary_profiles.

        Separate from role_cluster/predicted_tier (the matching taxonomy) —
        this is the k=23 peer-group clustering used only by the hot-jobs page.
        """
        raise NotImplementedError

    def get_active_job_uuids_missing_hot_jobs_score(self, limit: int) -> list[str]:
        """Return active job UUIDs with an embedding but no above_market_pct yet,
        newest posted first. /hot-jobs only ever surfaces recent listings, so
        this is a recency-ordered catch-up, not a full backlog drain — jobs
        that fall outside the newest slice are irrelevant to the page and are
        deliberately left unscored.
        """
        raise NotImplementedError

    # === Job embeddings ===

    @abstractmethod
    def upsert_embedding(
        self, *, job_uuid: str, model_name: str, embedding: Sequence[float]
    ) -> None: ...

    def upsert_embeddings_batch(
        self,
        *,
        model_name: str,
        rows: list[tuple[str, Sequence[float]]],
    ) -> None:
        """Upsert multiple embeddings in one round-trip. rows = [(job_uuid, embedding), ...]"""
        for job_uuid, embedding in rows:
            self.upsert_embedding(job_uuid=job_uuid, model_name=model_name, embedding=embedding)

    @abstractmethod
    def get_active_job_embeddings(
        self,
        query_embedding: Sequence[float] | None = None,
        limit: int | None = None,
    ) -> list[tuple[str, str, list[float], dict]]: ...

    @abstractmethod
    def get_all_active_jobs(self) -> list[dict]:
        """Return the DISTINCT canonical rows (COALESCE(canonical_job_uuid, job_uuid)) of
        all active jobs, whatever the canonical row's own is_active (SGSAL-024: vectors
        live on canonical rows, and an expired canonical serves its active reposts).
        Used as the full re-embed selection."""
        ...

    def get_active_jobs_without_embeddings(self) -> list[dict]:
        """Return the DISTINCT canonical rows (COALESCE(canonical_job_uuid, job_uuid)) of
        active jobs whose canonical has no row in job_embeddings, whatever the canonical
        row's own is_active (SGSAL-024)."""
        raise NotImplementedError

    def get_active_jobs_embedded_since(self, days: int, *, missing_llm_only: bool = False) -> list[dict]:
        """Return active jobs whose embedding was written within the last `days` days.

        With ``missing_llm_only`` only jobs whose LLM-extracted fields are empty
        (no canonical skills and no inferred seniority) are returned — used to
        repair a window where the cleaner failed but the embed still ran.
        """
        raise NotImplementedError

    @abstractmethod
    def get_job_embeddings_for_uuids(
        self, uuids: list[str]
    ) -> list[tuple[str, list[float]]]: ...

    @abstractmethod
    def get_embedding_model_name(self) -> str | None: ...

    def get_active_jobs_pool(
        self,
    ) -> list[tuple[str, Any, datetime | None]]:
        """Return (job_uuid, embedding, last_seen_at) for every vector that some active
        job owns or points at (SGSAL-024: reposts share their canonical's vector, so
        the owner itself may be inactive). job_uuid is the vector owner; last_seen_at
        is the latest among the active members.
        Used by active_jobs_pool_cache for in-memory similarity computation."""
        raise NotImplementedError

    @abstractmethod
    def get_active_job_ids_ranked(
        self,
        query_embedding: Sequence[float],
        limit: int = 5000,
    ) -> list[tuple[str, float, datetime | None]]:
        """Return (job_uuid, cosine_distance, last_seen_at) sorted by distance ASC.

        Active gate (SGSAL-024): a vector is included when some active job owns it
        or points at it; job_uuid is the vector owner and last_seen_at the latest
        among its active members."""
        ...

    def get_all_embedded_job_ids_ranked(
        self,
        query_embedding: Sequence[float],
        limit: int = 5000,
    ) -> list[tuple[str, float, datetime | None]]:
        """Return (job_uuid, cosine_distance, last_seen_at) sorted ASC for ALL jobs
        with embeddings — active AND inactive. Used for salary percentile pools only."""
        raise NotImplementedError

    @abstractmethod
    def get_jobs_by_uuids(self, uuids: list[str]) -> list[dict]:
        """Return full job dicts for each uuid; output order matches input order."""
        ...

    def get_job_uuids_for_filter(
        self,
        role_clusters: list[int] | None = None,
        predicted_tiers: list[str] | None = None,
    ) -> set[str] | None:
        """Return set of active job UUIDs matching the given role/tier filters.
        Returns None if no filters are specified (caller should skip filtering)."""
        raise NotImplementedError

    def get_job_uuids_with_salary_filter(
        self,
        salary_min: int | None = None,
        salary_max: int | None = None,
    ) -> set[str] | None:
        """Return UUIDs of active jobs whose salary_min is within [salary_min, salary_max].
        Returns None if no salary bounds are specified (caller skips filtering).
        Only jobs with non-null salary_min are included when any bound is given."""
        raise NotImplementedError

    @abstractmethod
    def create_match_session(
        self,
        *,
        user_id: str,
        mode: str,
        ranked_ids: list[str],
        ttl_seconds: int = 7200,
    ) -> str:
        """Store ranked_ids, return new session_id."""
        ...

    @abstractmethod
    def get_match_session(self, session_id: str, user_id: str) -> dict | None:
        """Return {session_id, ranked_ids, total} or None if not found/expired."""
        ...

    # === Users ===

    @abstractmethod
    def get_user_by_id(self, user_id: str) -> dict | None: ...

    @abstractmethod
    def upsert_user(self, *, user_id: str, email: str, role: str = "candidate") -> None: ...

    # === Profiles ===

    @abstractmethod
    def create_profile(
        self,
        *,
        profile_id: str,
        user_id: str,
        raw_resume_text: str | None = None,
        expanded_profile_json: dict | None = None,
        skills_json: list[str] | None = None,
        experience_json: list[dict] | None = None,
    ) -> None: ...

    @abstractmethod
    def get_profile_by_user_id(self, user_id: str) -> dict | None: ...

    @abstractmethod
    def get_profile_by_profile_id(self, profile_id: str) -> dict | None: ...

    @abstractmethod
    def update_profile(
        self,
        *,
        profile_id: str,
        raw_resume_text: str | None = None,
        expanded_profile_json: dict | None = None,
        skills_json: list[str] | None = None,
        experience_json: list[dict] | None = None,
        resume_storage_path: str | None = None,
    ) -> None: ...

    # === Candidate embeddings ===

    @abstractmethod
    def upsert_candidate_embedding(
        self, *, profile_id: str, model_name: str, embedding: Sequence[float]
    ) -> None: ...

    @abstractmethod
    def get_candidate_embedding(self, profile_id: str) -> list[float] | None: ...

    @abstractmethod
    def upsert_taste_embedding(
        self, *, profile_id: str, model_name: str, embedding: Sequence[float]
    ) -> None: ...

    @abstractmethod
    def get_taste_embedding(self, profile_id: str) -> list[float] | None: ...

    # === Interactions ===

    @abstractmethod
    def record_interaction(
        self, *, user_id: str, job_uuid: str, interaction_type: str
    ) -> None: ...

    @abstractmethod
    def get_interacted_jobs(self, user_id: str) -> set[str]: ...

    @abstractmethod
    def get_interested_job_uuids(self, user_id: str) -> list[str]: ...

    @abstractmethod
    def get_not_interested_job_uuids(self, user_id: str) -> list[str]: ...

    def get_interested_jobs(self, user_id: str) -> list[dict]:
        """Return interested jobs with job details, ordered by interacted_at desc (most recent first).
        Each dict has job fields plus similarity_score=1 for Match display."""
        raise NotImplementedError

    # === Discover ===

    @abstractmethod
    def get_discover_stats(self, user_id: str) -> dict: ...

    # === Dashboard ===

    @abstractmethod
    def get_dashboard_summary(self) -> dict:
        """Summary tiles. Searchable = a vector exists for the job or its canonical posting
        (SGSAL-024). Keys: total_jobs (= jobs_searchable_total), active_jobs (searchable active),
        active_jobs_total, inactive_jobs, jobs_with_embeddings, inactive_jobs_with_embeddings,
        jobs_needing_backfill, jobs_seen_total, jobs_searchable_total, vectors_stored."""
        ...

    def get_jobs_over_time_posted_and_removed(self, limit_days: int = 90) -> list[dict]:
        """Added and removed counts per day from job_daily_stats (primary source only).
        Returns list of {date, added_count, removed_count}. Empty if job_daily_stats has no data."""
        raise NotImplementedError

    def get_active_jobs_over_time(self, limit_days: int = 90) -> list[dict]:
        """Total active jobs per day from job_daily_stats (primary source only).
        Returns list of {date, active_count}. Empty if job_daily_stats has no data."""
        raise NotImplementedError

    @abstractmethod
    def get_jobs_by_category(self, limit_days: int = 90, limit: int = 30) -> list[dict]: ...

    def get_category_trends(self, category: str, limit_days: int = 90) -> list[dict]:
        """Trend data for a category from job_daily_stats. Returns [{date, active_count, added_count, removed_count}]."""
        raise NotImplementedError

    @abstractmethod
    def get_jobs_by_employment_type(self, limit_days: int = 90, limit: int = 20) -> list[dict]: ...

    @abstractmethod
    def get_jobs_by_position_level(self, limit_days: int = 90, limit: int = 20) -> list[dict]: ...

    @abstractmethod
    def get_salary_distribution(self) -> list[dict]: ...

    # --- LLM-field analytics (jobs.llm_fields_json / jobs.role_family) ---

    @abstractmethod
    def get_seniority_breakdown(self) -> list[dict]:
        """Active jobs grouped by LLM-inferred seniority.

        Returns [{seniority, jobs, median_salary}] ordered Intern -> Director.
        Only rows with ``inferred_seniority`` present are counted; median_salary
        is percentile_cont(0.5) of (salary_min+salary_max)/2 over valid ranges,
        or None when no job in the group discloses a usable salary.
        """
        ...

    @abstractmethod
    def get_top_skills(self, limit: int = 25, role_family: str | None = None) -> list[dict]:
        """Most-mentioned ``canonical_skills`` across active jobs, case-folded.

        Returns [{skill, jobs, median_salary}] sorted by jobs desc. ``role_family``
        (a role_families.key) restricts to that family when given.
        """
        ...

    @abstractmethod
    def get_skills_trend(self, skills: list[str], weeks: int = 12) -> list[dict]:
        """Weekly count of jobs (posted in the last ``weeks`` weeks, active or not)
        mentioning each skill (case-insensitive). Returns [{week, skill, jobs}]
        with a row for every (week, skill) pair, zero-filled, ordered by week then skill.
        """
        ...

    @abstractmethod
    def get_role_family_breakdown(self) -> list[dict]:
        """Active jobs grouped by Jev role_family (NULLs excluded).

        Returns [{role_family, display_name, jobs, median_salary}] sorted by jobs desc.
        """
        ...

    def get_charts_static(self, cat_limit: int = 30, et_limit: int = 20, pl_limit: int = 20) -> dict:
        """Bundle the four time-range-independent chart datasets into a single call."""
        return {
            "jobs_by_category": self.get_jobs_by_category(limit=cat_limit),
            "jobs_by_employment_type": self.get_jobs_by_employment_type(limit=et_limit),
            "jobs_by_position_level": self.get_jobs_by_position_level(limit=pl_limit),
            "salary_distribution": self.get_salary_distribution(),
        }

    @abstractmethod
    def get_jobs_with_salary_by_uuids(
        self,
        job_uuids: list[str],
        *,
        compliant_ranges_only: bool = False,
        representative: bool = False,
        company_name: str | None = None,
    ) -> list[dict]:
        """Return job rows (title, company_name, location, job_url, salary_min/max,
        last_seen_at, is_active, description, min_years_experience, llm_fields_json).

        Args:
            job_uuids: UUIDs to fetch. With ``representative=True`` these are
                *canonical* UUIDs (what the similarity queries return).
            compliant_ranges_only: drop rows where salary_max > 2 * salary_min
                (benchmark pools only, never display cards). NULL bounds are kept.
            representative: return the group's **latest occurrence** (active
                preferred) instead of the canonical row, plus the group facts
                ``canonical_job_uuid, repost_count, active_count, first_posted,
                last_posted, reposts_365d, distinct_companies, min_salary_seen,
                max_salary_seen``. UUIDs without a group return themselves with
                ``repost_count = 1``.
            company_name: with ``representative=True``, pick the latest occurrence
                among members at this company (company tab of the checker).
        """

    # === Posting groups / reposts (SGSAL-024) ===

    @abstractmethod
    def set_content_hashes(self, rows: list[tuple[str, str | None]]) -> None:
        """Write (job_uuid, content_hash) pairs. content_hash comes from
        ``mcf.lib.pipeline.posting_key.posting_key`` and is None for text-less jobs."""

    @abstractmethod
    def find_canonicals(self, hashes: list[str]) -> dict[str, str]:
        """Map content_hash -> canonical job_uuid for hashes whose canonical row
        (``canonical_job_uuid = job_uuid``) already has an embedding. Unknown hashes are absent."""

    @abstractmethod
    def link_reposts(self, pairs: list[tuple[str, str]]) -> int:
        """Set ``canonical_job_uuid`` for each (job_uuid, canonical_job_uuid) pair and
        copy LLM fields + Jev labels from the canonical where the job's are NULL.
        Self-pairs are allowed (they only set the pointer). Returns rows updated."""

    @abstractmethod
    def refresh_posting_groups(self) -> None:
        """REFRESH MATERIALIZED VIEW CONCURRENTLY posting_groups. Call at crawl end."""

    @abstractmethod
    def get_posting_history(self, job_uuid: str) -> dict | None:
        """The posting group (incl. ``occurrences`` list) that ``job_uuid`` belongs to, or None."""

    @abstractmethod
    def get_most_reposted(self, days: int = 365, limit: int = 20) -> list[dict]:
        """Posting groups ordered by reposts in the window (``days`` is 90 or 365)."""

    @abstractmethod
    def active_canonical_uuids(self) -> set[str]:
        """``COALESCE(canonical_job_uuid, job_uuid)`` of every active job (checker gates)."""

    # --- SGSAL-024 backfill helpers (scripts/backfill_posting_keys.py) ---

    @abstractmethod
    def iter_jobs_needing_hash(self, after_uuid: str, limit: int) -> list[tuple[str, str | None, str]]:
        """(job_uuid, title, description) for jobs with a non-blank description and no
        content_hash yet, job_uuid > after_uuid, ordered by job_uuid."""

    @abstractmethod
    def assign_canonicals(self) -> int:
        """Set canonical_job_uuid where NULL: per hash prefer an existing canonical that has an embedding, then a
        v2-embedded row, then any embedded row, then the earliest seen. Text-less rows
        point at themselves. Returns rows updated."""

    @abstractmethod
    def copy_fields_from_canonicals(self) -> int:
        """For non-canonical members, fill NULL LLM fields / Jev labels from the canonical."""

    @abstractmethod
    def noncanonical_embedded_uuids(self) -> list[str]:
        """job_uuids that have an embedding but are not their group's canonical, and whose canonical already holds an embedding."""

    @abstractmethod
    def delete_embeddings_by_uuids(self, uuids: list[str]) -> int:
        """Delete job_embeddings rows for the given uuids (batched by caller). Returns rows deleted."""

    @abstractmethod
    def posting_group_stats(self) -> dict:
        """{groups, members, max_repost_count, p50_reposts_365d, p95_reposts_365d} from posting_groups."""

    @abstractmethod
    def get_distinct_companies(self) -> list[str]:
        """Return sorted list of distinct company_name values from active jobs."""
        ...

    @abstractmethod
    def get_active_job_uuids_by_company(self, company_name: str, active_only: bool = True) -> set[str]:
        """Return UUIDs of jobs from the given company. Defaults to active jobs only."""
        ...

    @abstractmethod
    def get_company_jobs_ranked(
        self,
        query_embedding: Sequence[float],
        company_name: str,
        limit: int = 20,
    ) -> list[tuple[str, float, Any]]:
        """Return (job_uuid, cosine_distance, last_seen_at) for all embedded jobs from the given company, ranked by similarity. Includes active and historical."""
        ...

    @abstractmethod
    def get_company_alias_map(self) -> dict[str, str]:
        """Return mapping of raw_name → canonical_name for all non-self aliases."""
        ...

    @abstractmethod
    def get_all_jobs_by_company(self, company_name: str) -> list[dict]:
        """Return all jobs (active and inactive) for the given company."""
        ...

    @abstractmethod
    def get_company_job_counts(self, company_name: str) -> dict:
        """{"total": int, "active": int, "first_seen": datetime | None} for the company's ads."""
        ...

    @abstractmethod
    def get_open_jobs_by_company(self, company_name: str) -> list[dict]:
        """The company's open ads, newest first, with the columns the company profile shows
        (job_uuid, title, salary_min/max, first/last_seen_at, employment_types_json,
        min_years_experience, job_url, role_family)."""
        ...

    @abstractmethod
    def get_top_companies(self, limit: int = 20) -> list[dict]:
        """Return top companies by active job count as [{name, active_count}]."""
        ...

    # === Company stats (SGSAL-026, company_stats materialised view) ===

    @abstractmethod
    def upgrade_company_stats_view(self) -> bool:
        """Rebuild company_stats and market_stats when the database predates migration 030.
        Call at crawl end before the refreshes. Returns True when it rebuilt."""

    @abstractmethod
    def link_company_name_variants(self, dry_run: bool = False) -> list[dict]:
        """Merge spelling variants of one organisation (same ``name_key``) under one display
        name by setting ``jobs.company_canonical`` and recording ``company_aliases``. Never
        deletes rows; safe to re-run. Call at crawl end before the view refreshes.
        Returns [{"display", "merged", "jobs"}] for the groups it changed."""

    @abstractmethod
    def refresh_company_stats(self) -> None:
        """REFRESH MATERIALIZED VIEW CONCURRENTLY company_stats. Call at crawl end after posting_groups."""

    # === AI-assigned employer labels (SGSAL-036, migration 031) ===

    @abstractmethod
    def ensure_company_label_schema(self) -> bool:
        """Create ``company_label_answers`` and add ``company_labels.source`` (and the ``none``
        label) when missing. Safe to repeat. Returns True when it changed the schema."""

    @abstractmethod
    def get_companies_to_label(self, limit: int | None = None) -> list[dict]:
        """Companies in ``company_stats`` that are not agencies, carry no label and have no
        stored answer, most ads first: [{"company_key", "company", "open_ads", "all_time_ads",
        "ssic_description", "name_variants", "uen", "titles"}]."""

    @abstractmethod
    def save_company_label_answers(self, rows: list[dict]) -> int:
        """Upsert answers by ``company_key``: {"company_key", "label", "parent_group", "basis",
        "confidence", "model"}. Returns the number of rows written."""

    @abstractmethod
    def sync_ai_company_labels(self, threshold: float = 0.8, dry_run: bool = False) -> dict[str, list]:
        """Rewrite the ``source = 'ai'`` rows of ``company_labels`` from the stored answers:
        one row per company with a government / gov_linked / major answer at or above
        ``threshold``, a basis, and no curated row (curated rows are never touched and always
        win). Returns {"upsert": [(key, label, basis)], "delete": [key]}; with ``dry_run``
        nothing is written. Refresh ``company_stats`` afterwards."""

    @abstractmethod
    def refresh_employer_posting_vectors(self, rebuild: bool = False) -> dict[str, int]:
        """Bring ``employer_posting_vectors`` in step with ``company_stats``: one row per
        posting (vector owner) that has an ad, open or closed, at a government,
        government-linked or major employer. Creates the table and its index when missing.
        Run after ``refresh_company_stats``. ``rebuild`` empties it first (needed after vectors
        are re-embedded). Returns {"inserted", "updated", "deleted", "total"}."""

    @abstractmethod
    def get_employer_postings_ranked(
        self,
        query_embedding: Sequence[float],
        employer_types: Sequence[str],
        limit: int = 400,
    ) -> list[tuple[str, float]]:
        """(vector-owner job uuid, cosine distance) of the postings nearest to the query among
        those with an ad at the given labelled employer types, open and closed, nearest first.
        [] when the table has not been built or the search fails."""

    # === Market stats (SGSAL-030, market_stats materialised view) ===

    @abstractmethod
    def refresh_market_stats(self) -> None:
        """REFRESH MATERIALIZED VIEW CONCURRENTLY market_stats. Call at crawl end after company_stats."""

    @abstractmethod
    def get_market_stats(self) -> list[dict]:
        """Every row of ``market_stats`` (dimension/key long format, migration 028); [] when the view
        does not exist yet. Dimensions: total/all, family/<role_family>, poster/direct|agency,
        bucket/1|2|3-5|6-10|11+ (``texts`` = distinct ad texts, ``live`` = live ads carrying them)."""

    @abstractmethod
    def get_company_stats(
        self,
        *,
        family: str | None = None,
        category: str | None = None,
        q: str | None = None,
        q_also: Sequence[str] = (),
        agency: str = "all",
        employer_type: str | None = None,
        employer_types: Sequence[str] | None = None,
        min_active: int = 10,
        sort: str = "openings",
        limit: int = 50,
    ) -> dict:
        """Filtered, sorted company_stats rows.

        ``q`` is a name search: it matches the text anywhere in the company name or in any
        spelling recorded in ``company_aliases``; ``q_also`` adds further name fragments (the
        full form of a short name). With ``q`` the best name matches come first. Sorting by
        ``median_salary`` ranks only figures backed by 10+ salaried ads; thinner rows follow.

        ``employer_type`` (SGSAL-033) is ``all`` | ``direct`` (hiring for itself) | ``agency``
        (agency or a firm that hires for clients) | ``government`` | ``gov_linked`` | ``public``
        (government or gov_linked) | ``major``; unknown values mean no filter. When it is None
        the legacy ``agency`` argument applies.

        ``employer_types`` (SGSAL-034) is any set of ``government`` | ``gov_linked`` | ``major`` |
        ``agency`` (agency, or an unlabelled firm that hires for clients) | ``other`` (none of
        those). The five split every company exactly once; a non-empty set supersedes
        ``employer_type`` and ``agency``, and all five together mean no filter.

        Returns {"rows": [...], "total_matching": int, "summary": {"companies", "openings",
        "median_salary"}}. Each row carries every view column plus ``family_active_count``
        (that family's openings when ``family`` is given, else None). ``agency`` is
        ``all`` | ``direct`` | ``agency``; ``sort`` is ``openings`` | ``repost_rate`` |
        ``median_salary``. With ``family`` set, rows also carry ``family_median_salary`` and
        ``family_salary_sample``. ``agency`` filters on ``is_agency`` (SSIC 78, from the companies
        registry). Empty result when the view does not exist yet."""

    @abstractmethod
    def get_company_stats_one(self, company_name: str) -> dict | None:
        """The company_stats row whose key is lower(company_name), or None."""

    @abstractmethod
    def get_company_top_reposted(self, company_name: str, limit: int = 5) -> list[dict]:
        """The company's active posting groups with repost_count >= 2, most reposted first."""

    @abstractmethod
    def get_company_benchmarks(self) -> dict:
        """{"median_repost_rate": float | None} over companies with 10+ openings (context for profiles)."""

    @abstractmethod
    def get_posting_group_companies(self, content_hashes: list[str]) -> dict[str, list[str]]:
        """content_hash -> distinct (canonical) company names across the posting group's occurrences."""

    # === Company registry (SGSAL-028, companies table) ===

    @abstractmethod
    def upsert_company(
        self,
        *,
        name: str,
        uen: str | None = None,
        ssic_code: str | None = None,
        ssic_code_2020: str | None = None,
        ssic_description: str | None = None,
        employee_count: int | None = None,
        source: str = "mcf",
    ) -> None:
        """Insert or refresh the registry row keyed by lower(name). Non-null fields win."""

    @abstractmethod
    def get_companies_missing_registry(
        self, *, min_active: int = 1, limit: int = 20000, include_empty: bool = False
    ) -> list[tuple[str, str]]:
        """[(company_name, sample MCF job_uuid)] for active MCF companies with no registry row
        (``include_empty``: also rows with no UEN/SSIC at all)."""

    @abstractmethod
    def upsert_companies(self, rows: list[dict]) -> int:
        """Batch upsert for the crawl; returns the number of distinct companies written."""

    @abstractmethod
    def get_employer_type_keys(self) -> dict[str, tuple[str, str | None]]:
        """lower(name) and lower(company_canonical) of every labelled company ->
        (employer_type, employer_basis); employer_type is agency | government | gov_linked | major
        (SGSAL-033, from company_stats). {} when the view predates migration 030."""

    @abstractmethod
    def get_jobs_ranked_by_employer_types(
        self,
        query_embedding: Sequence[float],
        employer_types: Sequence[str],
        limit: int = 200,
    ) -> list[tuple[str, float, Any]]:
        """Nearest OPEN postings among companies of the given employer types only:
        [(vector-owner job_uuid, cosine distance, last_seen_at)], closest first. [] before
        migration 029 or when the scan exceeds its time cap (callers then filter the nearest ads)."""

    @abstractmethod
    def get_agency_company_keys(self) -> set[str]:
        """lower(name) AND lower(company_canonical) of every registered employment agency (SSIC 78xxx)."""

    def reset_profile_ratings(self, user_id: str) -> dict:
        """Reset job interactions and taste profile for a user (for testing).
        Returns counts of deleted rows. Override in store implementations."""
        raise NotImplementedError

    # === Match recording ===

    @abstractmethod
    def record_match(
        self,
        *,
        match_id: str,
        profile_id: str,
        job_uuid: str,
        similarity_score: float,
        match_type: str,
    ) -> None: ...

    # === Cache metadata ===

    def get_cache_metadata(self, key: str) -> dict | None:
        """Return {key, value_json, updated_at} or None. Postgres only."""
        raise NotImplementedError

    def set_cache_metadata(self, key: str, value_json: dict) -> None:
        """Upsert cache_metadata row. Postgres only."""
        raise NotImplementedError

    def update_crawl_completed_timestamp(self) -> None:
        """Update crawl_completed_at in cache_metadata. Postgres only."""
        try:
            from datetime import datetime, timezone

            self.set_cache_metadata("crawl_completed_at", {"ts": datetime.now(timezone.utc).isoformat()})
        except NotImplementedError:
            pass

    # === Lifecycle ===

    @abstractmethod
    def close(self) -> None: ...
