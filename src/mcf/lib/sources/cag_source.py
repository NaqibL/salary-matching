"""Careers@Gov (Singapore) job source implementation.

Uses the Algolia search index to list job IDs and fetch full job details.
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from typing import Sequence

import httpx

from mcf.lib.sources.base import NormalizedJob, clean_description

# ---------------------------------------------------------------------------
# API constants
# ---------------------------------------------------------------------------

_ALGOLIA_INDEX = "job_index"


def _get_algolia_headers() -> dict:
    app_id = os.environ.get("CAG_ALGOLIA_APP_ID")
    api_key = os.environ.get("CAG_ALGOLIA_API_KEY")
    if not app_id or not api_key:
        raise RuntimeError(
            "CAG crawl requires CAG_ALGOLIA_APP_ID and CAG_ALGOLIA_API_KEY env vars. "
            "Find these in the Careers@Gov Algolia config."
        )
    return {
        "x-algolia-application-id": app_id,
        "x-algolia-api-key": api_key,
        "Referer": "https://jobs.careers.gov.sg/",
        "Content-Type": "application/json",
    }


def _get_algolia_urls() -> tuple[str, str]:
    app_id = os.environ.get("CAG_ALGOLIA_APP_ID")
    if not app_id:
        raise RuntimeError(
            "CAG crawl requires CAG_ALGOLIA_APP_ID env var."
        )
    base = f"https://{app_id.lower()}-dsn.algolia.net/1/indexes/{_ALGOLIA_INDEX}"
    return f"{base}/query", f"{base}/"

_SOURCE_ID = "cag"
_PREFIX = f"{_SOURCE_ID}:"

# Keywords for partitioning: Algolia search returns max 1000 per query.
# Multiple keyword searches + dedupe yields ~99%+ of jobs (index has no facets).
_LIST_KEYWORDS = [
    "",
    "engineer",
    "manager",
    "officer",
    "director",
    "analyst",
    "executive",
    "assistant",
    "specialist",
    "administrator",
    "consultant",
    "coordinator",
    "developer",
    "designer",
    "technician",
    "inspector",
    "supervisor",
    "lead",
    "head",
    "principal",
    "senior",
    "junior",
    "research",
    "policy",
    "legal",
    "finance",
    "human",
    "communications",
    "operations",
    "project",
    "programme",
    "data",
    "digital",
    "cyber",
    "security",
    "health",
    "education",
    "social",
    "environment",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _strip_html(html: str) -> str:
    """Remove HTML tags and normalise whitespace."""
    if not html:
        return ""
    text = html.replace("\u00a0", " ")
    text = _TAG_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()


def _parse_object_id(object_id: str) -> tuple[str, str | None]:
    """Split an Algolia objectID into (raw_job_id, posting_uuid_or_None).

    Handles all formats returned by the Algolia index:
    - ``"{JobId}_{PostingUuid}"``     e.g. ``"15219929_005056a3-d347-..."``
    - ``"{JobId}/{PostingUuid}"``     e.g. ``"HRP:12243518/005056a3-d347-..."``
    - ``"{SYSTEM}:{id}"``             e.g. ``"GREENHOUSE:4764906101"``
      (no posting UUID — ATS systems like Greenhouse, Workday, etc.)
    """
    if "_" in object_id:
        sep = object_id.index("_")
        return object_id[:sep], object_id[sep + 1:]
    elif "/" in object_id:
        sep = object_id.index("/")
        return object_id[:sep], object_id[sep + 1:]
    else:
        # ATS systems like GREENHOUSE, WORKDAY, etc. — only have a bare job ID
        return object_id, None


def _numeric_job_id(raw_job_id: str) -> str:
    """Extract the numeric portion from a raw job ID.

    ``"HRP:12243518"`` → ``"12243518"``
    ``"15219929"``     → ``"15219929"``
    """
    return raw_job_id.split(":")[-1]


def _build_description(raw: dict) -> str | None:
    """Build a cleaned text description from available Algolia fields."""
    candidates = (
        "description",
        "job_description",
        "Jobdesc",
        "responsibilities",
        "requirements",
        "Jobreq",
        "Jobres",
    )
    parts = []
    for key in candidates:
        val = raw.get(key) or ""
        stripped = _strip_html(str(val)) if val else ""
        if stripped:
            parts.append(stripped)
    combined = " ".join(parts)
    return clean_description(combined) or None


# ---------------------------------------------------------------------------
# CareersGovJobSource
# ---------------------------------------------------------------------------


class CareersGovJobSource:
    """Job source for the Careers@Gov (Singapore) portal.

    Both listing and detail fetching use the public Algolia search index so
    no separate OData endpoint is required.

    The ``job_uuid`` for every CAG job is prefixed with ``"cag:"``
    (e.g. ``"cag:15219929_005056a3-d347-1fe1-80df-725f7689c286"`` or
    ``"cag:HRP:12243518/005056a3-d347-1fe1-85dc-4a2e60cc828a"``) so that
    it does not collide with MCF UUIDs in the database.
    """

    def __init__(self, rate_limit: float = 5.0) -> None:
        """Create a new CareersGovJobSource.

        Args:
            rate_limit: Maximum Algolia requests per second for detail fetching.
        """
        self.rate_limit = rate_limit
        self._min_interval = 1.0 / rate_limit if rate_limit > 0 else 0.0
        self._last_request_time: float = 0.0

    @property
    def source_id(self) -> str:
        return _SOURCE_ID

    # ------------------------------------------------------------------
    # Rate limiting
    # ------------------------------------------------------------------

    def _wait(self) -> None:
        if self._min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_time
        if elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)
        self._last_request_time = time.monotonic()

    # ------------------------------------------------------------------
    # list_job_ids
    # ------------------------------------------------------------------

    def list_job_ids(
        self,
        *,
        categories: Sequence[str] | None = None,  # ignored for CAG
        limit: int | None = None,
        on_progress=None,
    ) -> list[str]:
        """List Careers@Gov job IDs via Algolia keyword partitioning.

        Algolia search returns max 1000 hits per query. We run multiple
        searches with different job-title keywords and deduplicate to
        retrieve ~99%+ of the index.

        Returns IDs in prefixed ``job_uuid`` form: ``"cag:{objectID}"``.

        The ``categories`` parameter is accepted for protocol compatibility but
        ignored — Careers@Gov does not use the same category taxonomy as MCF.
        """
        seen: set[str] = set()
        job_uuids: list[str] = []

        search_url, _ = _get_algolia_urls()
        with httpx.Client(headers=_get_algolia_headers(), timeout=30.0) as client:
            for i, keyword in enumerate(_LIST_KEYWORDS):
                payload = {
                    "query": keyword,
                    "hitsPerPage": 1000,
                    "page": 0,
                    "attributesToRetrieve": ["objectID"],
                }
                response = client.post(search_url, json=payload)
                response.raise_for_status()
                data = response.json()

                for hit in data.get("hits", []):
                    object_id = hit.get("objectID")
                    if not object_id or object_id in seen:
                        continue
                    seen.add(object_id)
                    job_uuids.append(f"{_PREFIX}{object_id}")

                    if limit and len(job_uuids) >= limit:
                        break

                if on_progress:
                    try:
                        on_progress(len(job_uuids))
                    except Exception:
                        pass

                if limit and len(job_uuids) >= limit:
                    break

        return job_uuids

    # ------------------------------------------------------------------
    # get_job_detail
    # ------------------------------------------------------------------

    def get_job_detail(self, job_uuid: str) -> NormalizedJob:
        """Fetch full job detail from Algolia by objectID.

        Args:
            job_uuid: Prefixed ID in the form ``"cag:{objectID}"``
                (as returned by :meth:`list_job_ids`).

        Returns:
            A :class:`NormalizedJob` populated from the Algolia response.
        """
        object_id = job_uuid.removeprefix(_PREFIX)

        raw_job_id, posting_uuid = _parse_object_id(object_id)
        numeric_id = _numeric_job_id(raw_job_id)

        # HRP jobs have a posting UUID; other ATS systems (Greenhouse, etc.) do not.
        # URL for HRP is known; for others we'll try to get it from Algolia data.
        job_url: str | None = None
        # Only HRP ids map onto a known public URL; other ATS ids (WORKABLE:org/code) also
        # contain a "/" but have no Careers@Gov page we can derive.
        if posting_uuid and (":" not in raw_job_id or raw_job_id.startswith("HRP:")):
            # Careers@Gov moved to jobs.careers.gov.sg; www.jobs.gov.sg no longer resolves.
            job_url = f"https://jobs.careers.gov.sg/jobs/hrp/{numeric_id}/{posting_uuid}"

        # Fetch all attributes for this object from Algolia
        encoded_id = urllib.parse.quote(object_id, safe="")
        _, object_url_base = _get_algolia_urls()
        algolia_url = f"{object_url_base}{encoded_id}"

        self._wait()
        with httpx.Client(headers=_get_algolia_headers(), timeout=30.0) as client:
            response = client.get(algolia_url)
            response.raise_for_status()
            raw = response.json()

        # For non-HRP jobs fall back to any URL field in the Algolia response
        if not job_url:
            job_url = (
                raw.get("job_url")
                or raw.get("url")
                or raw.get("apply_url")
                or raw.get("application_url")
                or None
            )

        # Current index fields are title / agency / employmentType (seen 2026-12);
        # the older names are kept as fallbacks.
        title = raw.get("title") or raw.get("job_title") or raw.get("Jobtitle") or None
        company_name = (
            raw.get("agency")
            or raw.get("agency_name")
            or raw.get("Agncy")
            or raw.get("agencytitle")
            or None
        )
        location_raw = raw.get("location") or raw.get("LocationTxt") or ""
        location = _strip_html(str(location_raw)) or "Singapore"

        # Skills — Algolia may return a list or a comma-separated string
        raw_skills = raw.get("skills") or raw.get("job_skills") or []
        if isinstance(raw_skills, str):
            skills: list[str] = [s.strip() for s in raw_skills.split(",") if s.strip()]
        elif isinstance(raw_skills, list):
            skills = [str(s).strip() for s in raw_skills if s]
        else:
            skills = []

        description_snippet = _build_description(raw)
        employment_type = str(raw.get("employmentType") or "").strip()

        return NormalizedJob(
            source_id=_SOURCE_ID,
            external_id=object_id,
            title=title,
            company_name=company_name,
            location=location,
            job_url=job_url,
            skills=skills,
            employment_types=[employment_type] if employment_type else [],
            description=description_snippet,
        )
