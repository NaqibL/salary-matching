"""AI-assigned employer labels (SGSAL-036).

A model looks at one company at a time and answers ``government``, ``gov_linked``, ``major``,
``none`` or ``unknown``, with the parent group, a one-sentence factual basis and a confidence.
Every answer is stored (``company_label_answers``); only confident real labels are copied into
``company_labels`` (``plan_ai_label_rows``), where a curated row always wins.

    from mcf.lib.companies.labeller import make_company_labeller_from_env

    labeller = make_company_labeller_from_env()
    if labeller:
        answers = labeller.label_many([CompanyInput(key="visa", name="Visa"), ...])

Environment variables
---------------------
OPENROUTER_API_KEY       Required (same key as the cleaner and Jev).
COMPANY_LABEL_MODEL      Optional, default anthropic/claude-sonnet-5.5. A world-knowledge task:
                         the cleaner's small model is not suitable.
COMPANY_LABEL_ENABLED    Set to "0" to disable even when the key is present.
LLM_CLEAN_WORKERS        Reused as the default thread-pool size.

The first run over the 12,922 non-agency companies with open ads (2026-12-20) was done by
Claude Sonnet agents with the same instructions; see tickets/SGSAL-036.md.
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Iterable, Sequence

import httpx

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"

REAL_LABELS = ("government", "gov_linked", "major")
LABELS = REAL_LABELS + ("none", "unknown")
# Answers at or above this confidence become labels on the site.
DEFAULT_THRESHOLD = 0.8

INSTRUCTIONS = """You label companies that advertise jobs in Singapore (source: MyCareersFuture). The labels let a job seeker filter salary data down to government, government-linked and large or well-known employers, and drop the mass of small businesses. A wrong label is shown publicly, so accuracy matters more than coverage. Judge the company from your own knowledge; a word in a name is never enough.

Labels (exactly one):
- government: a ministry, department, organ of state or statutory board of the SINGAPORE government (e.g. Ministry of Education, GovTech, CPF Board, LTA, polytechnics, ITE), including schools run by the Ministry of Education. Foreign governments and embassies are "none".
- gov_linked: a Singapore public institution (public healthcare cluster or public hospital such as NUHS, SingHealth, NHG, Tan Tock Seng; autonomous university such as NUS, NTU, SMU), or a company MAJORITY-owned by the Singapore government or Temasek, including its subsidiaries (e.g. Singapore Airlines, SMRT, PSA, ST Engineering, Singtel and NCS, CapitaLand, Mediacorp, Surbana Jurong, Certis, ST Telemedia / STT GDC, SP Group, Changi Airport Group, MOH Holdings companies). A minority holding does not count: Keppel, Sembcorp, SATS, Seatrium and DBS are "major", not "gov_linked", and so are their subsidiaries. NTUC enterprises (FairPrice, Income) are "major".
- major: the organisation, OR THE GROUP IT BELONGS TO, meets at least one of: listed on a major stock exchange; about 1,000 or more employees worldwide; group revenue of about S$100 million or more; a name most Singapore residents would recognise. A small Singapore office or subsidiary of a large group counts (Visa, Micron, Mitsubishi, TikTok, Stripe, Bloomberg, McKinsey). Large local groups count (Grab, Shopee, ComfortDelGro, SBS Transit, Singapore Post, OCBC, UOB). Foreign state-owned companies (e.g. Bank of China) are "major".
- none: a small or medium business, or any organisation that meets none of the above. Most companies are "none": small consultancies, contractors, tuition centres, clinics, restaurants, trading firms, commission-sales "marketing" outfits.
- unknown: you do not know this organisation, or cannot tell which organisation the name refers to, and the registered activity does not settle it.

If two labels fit, the order is government, then gov_linked, then major.

How to decide:
1. Identify the exact organisation, using the name, other spellings, registered activity, UEN entity type and job titles together.
2. Beware look-alike names. These are all "none": "Micron Electrical Pte. Ltd." (an electrical contractor, not Micron Technology), "Ministry of Football", "Casket Fairprice", "Ascendas Import and Export Trading", "Citiwall Engineering", "Keppel Club". If the registered activity or job titles do not fit the famous company, it is not that company.
3. For "major" and "gov_linked" you must be able to name the parent group or say what the organisation itself is. If you cannot, answer "none" (clearly a small business) or "unknown".
4. A small business you have never heard of whose registered activity and job titles look like an ordinary SME is "none" with moderate confidence (0.6-0.8), not "unknown". Use "unknown" when it could plausibly be part of something large and you cannot tell.
5. Charities, schools, clubs and hotels: "major" only when you know the organisation is large (about 1,000+ staff) or a household name, or it belongs to a large group (a Hyatt or Hilton hotel). If you do not know its size, answer "none" with confidence around 0.5.
6. Franchisees, dealers and distributors of a famous brand are judged on their own size, not the brand's.
7. UEN entity types: GA government agency, GB statutory board, GS government-aided or independent school, FC foreign company branch, LL limited liability partnership, SS society, CC charity. They are hints, not rules.

Reply with ONE JSON object and nothing else:
{"label": "major", "parent_group": "Visa Inc.", "basis": "Part of Visa Inc., listed on the NYSE", "confidence": 0.97}
- parent_group: the ultimate group or owner; "" when the company stands alone or the label is none / unknown.
- basis: for government / gov_linked / major, one short sentence stating a checkable fact that a visitor will see ("Statutory board under the Ministry of Transport", "Subsidiary of Temasek-owned SMRT Corporation", "Part of Mitsubishi Corporation, listed in Tokyo"). A fact, never a judgement such as "well-known". For none / unknown, a few words.
- confidence: 0 to 1, your real probability that the label is right."""


@dataclass(frozen=True)
class CompanyInput:
    key: str                                   # company_stats.company_key
    name: str
    other_spellings: Sequence[str] = field(default_factory=tuple)
    registered_activity: str | None = None     # SSIC description
    uen: str | None = None
    open_ads: int = 0
    all_time_ads: int = 0
    recent_job_titles: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class CompanyAnswer:
    label: str
    parent_group: str
    basis: str
    confidence: float
    cost_usd: float = 0.0


def uen_entity_type(uen: str | None) -> str | None:
    """The entity-type part of a UEN, as a hint for the model (never a rule on its own)."""
    if not uen:
        return None
    m = re.match(r"^[STR]\d{2}([A-Z]{2})\d{4}[A-Z]$", uen)
    if m:
        return m.group(1)
    if re.match(r"^\d{9}[A-Z]$", uen):
        return "local company"
    if re.match(r"^\d{8}[A-Z]$", uen):
        return "business (sole proprietor / partnership)"
    return None


def company_facts(company: CompanyInput) -> dict:
    """What the model is shown about one company. No job descriptions."""
    facts: dict = {"name": company.name}
    other = [s for s in company.other_spellings if s and s != company.name][:4]
    if other:
        facts["other_spellings"] = other
    if company.registered_activity:
        facts["registered_activity"] = company.registered_activity
    entity = uen_entity_type(company.uen)
    if entity:
        facts["uen_entity_type"] = entity
    facts["open_ads"] = int(company.open_ads or 0)
    facts["all_time_ads"] = int(company.all_time_ads or 0)
    titles = [t[:70] for t in company.recent_job_titles if t][:5]
    if titles:
        facts["recent_job_titles"] = titles
    return facts


def build_payload(company: CompanyInput, model: str = DEFAULT_MODEL) -> dict:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": INSTRUCTIONS},
            {"role": "user", "content": json.dumps(company_facts(company), ensure_ascii=False)},
        ],
        "temperature": 0.0,
        "max_tokens": 300,
    }


def parse_answer(raw: str | dict | None, cost_usd: float = 0.0) -> CompanyAnswer | None:
    """One model reply -> CompanyAnswer; None when it is not a usable answer.

    A real label with no basis is not usable: the basis is what a visitor sees on the tag.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return None
        try:
            raw = json.loads(m.group(0))
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    label = str(raw.get("label") or "").strip().lower()
    if label not in LABELS:
        return None
    try:
        confidence = float(raw.get("confidence"))
    except (TypeError, ValueError):
        return None
    if not 0.0 <= confidence <= 1.0:
        return None
    basis = " ".join(str(raw.get("basis") or "").split())
    if label in REAL_LABELS and not basis:
        return None
    parent = " ".join(str(raw.get("parent_group") or "").split())
    return CompanyAnswer(label=label, parent_group=parent, basis=basis, confidence=confidence, cost_usd=cost_usd)


def plan_ai_label_rows(
    answers: Iterable[tuple[str, str, str | None, float]],
    curated_keys: set[str],
    existing: dict[str, tuple[str, str]],
    threshold: float = DEFAULT_THRESHOLD,
) -> dict[str, list]:
    """Which ``company_labels`` rows with ``source = 'ai'`` should exist.

    answers: (company_key, label, basis, confidence) for every stored answer.
    curated_keys: company keys a curated row already covers (whatever it says, ``none``
    included); those never get an AI row, so the curated list always wins.
    existing: match_key -> (label, basis) of the AI rows there now.

    Returns {"upsert": [(match_key, label, basis)], "delete": [match_key]}; rows that are
    already right are left out of both.
    """
    wanted: dict[str, tuple[str, str]] = {}
    for key, label, basis, confidence in answers:
        basis = (basis or "").strip()
        if (
            key
            and label in REAL_LABELS
            and basis
            and confidence is not None
            and float(confidence) >= threshold
            and key not in curated_keys
        ):
            wanted[key] = (label, basis)
    return {
        "upsert": sorted((k, v[0], v[1]) for k, v in wanted.items() if existing.get(k) != v),
        "delete": sorted(k for k in existing if k not in wanted),
    }


class CompanyLabeller:
    """Thread-safe client; one call per company, None on failure (the company is asked again
    on the next run because no answer is stored)."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        timeout: float = 60.0,
        retries: int = 2,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self._retries = retries
        self._client = httpx.Client(timeout=timeout, transport=transport)

    def label(self, company: CompanyInput) -> CompanyAnswer | None:
        if not (company.name or "").strip():
            return None
        payload = build_payload(company, model=self.model)
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        last_err = ""
        for attempt in range(self._retries + 1):
            try:
                resp = self._client.post(OPENROUTER_URL, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    cost = float((data.get("usage") or {}).get("cost") or 0.0)
                    answer = parse_answer(data["choices"][0]["message"]["content"], cost_usd=cost)
                    if answer is not None:
                        return answer
                    last_err = f"HTTP 200 unparseable: {resp.text[:200]}"
                else:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    if 400 <= resp.status_code < 500 and resp.status_code != 429:
                        break  # not retryable
            except Exception as exc:  # noqa: BLE001
                last_err = repr(exc)
            if attempt < self._retries:
                time.sleep(1.5 * (attempt + 1))
        print(f"Warning: company labelling failed for {company.name!r} ({last_err}); left unanswered.")
        return None

    def label_many(self, companies: Iterable[CompanyInput], workers: int | None = None) -> list[CompanyAnswer | None]:
        companies = list(companies)
        if not companies:
            return []
        if workers is None:
            workers = _default_workers()
        if workers <= 1 or len(companies) == 1:
            return [self.label(c) for c in companies]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(self.label, companies))

    def close(self) -> None:
        self._client.close()


def _default_workers() -> int:
    raw = os.getenv("LLM_CLEAN_WORKERS", "").strip()
    try:
        return max(1, int(raw)) if raw else 8
    except ValueError:
        return 8


def make_company_labeller_from_env() -> CompanyLabeller | None:
    """Build a CompanyLabeller from env; None when no key or explicitly disabled."""
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return None
    if os.getenv("COMPANY_LABEL_ENABLED", "1").strip().lower() in ("0", "false", "no"):
        return None
    model = os.getenv("COMPANY_LABEL_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return CompanyLabeller(api_key=api_key, model=model)
