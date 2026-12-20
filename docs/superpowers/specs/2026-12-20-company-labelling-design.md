# Company labelling task — one AI-assigned employer label per company (SGSAL-036)

Date: 2026-12-20. Status: design, awaiting owner review. The owner asked for the open choices to
be decided; they are decided here and listed under "Decisions" so each can be overruled.

## Goal

A visitor to the salary checker should be able to cut the similar roles down to employers that
matter to them: government, government-linked, and large or well-known organisations. The labels
exist to shrink the search space, not to describe companies.

Today that filter hides almost everything. Labelled non-agency employers hold about 4% of open
ads (271 companies), because `gov_linked` and `major` are assigned only by matching published
lists. 12,956 companies with open ads carry no label, among them Micron, TikTok, Grab, Shopee,
Prudential, AIA, Visa and Mitsubishi (numbers from production, 2026-12-18).

This replaces list-matching with a labelling task: a model looks at each company on its own and
assigns one label from a complete set.

## Decisions

| # | Decision | Reason |
|---|---|---|
| 1 | The site keeps its five categories: Government, Government-linked, Major employers, Recruitment agencies, Other employers. No new chip. | The filter is for narrowing a search. Three "keep" categories and two "drop" categories do that; more chips do not make a search more accurate. |
| 2 | `major` now means "large or widely known employer", not "on one of four lists". | This is the category the owner is missing. The list rows stay as curated rows. |
| 3 | The model answers one of `government`, `gov_linked`, `major`, `none`, `unknown` for every company. | The owner wants government bodies labelled by the same task, not only company size. `none` and `unknown` are stored so a company is asked once, and both show as "Other employers". |
| 4 | Recruitment agencies keep their rule and are not sent to the model. | The agency rule rests on registration and licence facts and already works. |
| 5 | Curated rows always win over the model, and a curated row can now say `none` to block a label. | A wrong public label needs a one-line fix that survives every re-run. |
| 6 | Multinational versus local, industry, and head-count bands are not captured. | Nothing on the site would use them. |
| 7 | Model answers live in their own table; confident ones are copied into `company_labels`. `company_stats` is not redefined. | No view rebuild, and the confidence threshold can change without asking the model again. |
| 8 | Nothing is written to production until the owner has read a pilot of about 650 companies. | Labels are public. The pilot also picks the model and gives the real cost. |

## Label definitions (the wording the model is given)

- **government** — a ministry, department, organ of state or statutory board of the Singapore
  government, including schools run by the Ministry of Education. Foreign governments and
  embassies are `none`.
- **gov_linked** — a Singapore public institution (public healthcare cluster or hospital,
  autonomous university), or a company majority-owned by the Singapore government or Temasek,
  including its subsidiaries. A minority holding does not count.
- **major** — the organisation, or the group it belongs to, meets at least one of: listed on a
  major stock exchange; about 1,000 or more employees worldwide; group revenue of about
  S$100 million or more; a name most Singapore residents would recognise. A small Singapore
  office of a large group counts. Large private hospitals, charities and schools count on the
  same test.
- **none** — a small or medium business, or an organisation that meets none of the above.
- **unknown** — the model does not know this organisation, or cannot tell which organisation the
  name refers to. Recognising one word in the name is not knowing the company.

Order when two fit: government, then gov_linked, then major.

## What the model sees and returns

One company per call. Input: displayed name; every spelling (`company_stats.name_variants`,
`company_aliases`); UEN and its entity type; SSIC code and description; open and all-time ad
counts; up to five recent job titles. No job descriptions.

Output (JSON): `label`; `parent_group` (for example "Mitsubishi Corporation", empty when none);
`basis`, one sentence stating a checkable fact ("Part of Visa Inc., listed on the NYSE"), shown
to visitors on the tag; `confidence` from 0 to 1.

Look-alike names are the main risk. "Micron Electrical Pte. Ltd." is not Micron Technology;
"Ministry of Football", "Casket Fairprice", "Ascendas Import and Export Trading", "Citiwall
Engineering" and "Keppel Club" are not what their names suggest. Guards: the SSIC description is
in the input, `parent_group` is required for a `major` answer, and several traps are worked
examples in the prompt and rows in the check file.

## How a company gets its label

First match wins:

1. Agency rule (CLAUDE.md fact 14) → `agency`.
2. Curated row in `scripts/seeds/company_labels.csv` → its label, or no label when it says
   `none`.
3. UEN entity type `GA` → `government`.
4. Model answer of `government`, `gov_linked` or `major` with confidence at or above the
   threshold (starting value 0.8, fixed after the pilot) → that label.
5. Otherwise no label ("Other employers").

Rules that stay: never a name keyword on its own, never UEN `GB`/`GS` alone, never the job
source.

## Storage (migration 031, additive)

- New table `company_label_answers`, one row per `company_key`: `label`, `parent_group`,
  `basis`, `confidence`, `model`, `prompt_version`, `labelled_at`. Holds every answer, including
  `none` and `unknown`.
- `company_labels` gains `source` (`curated` | `ai`, default `curated`), and its label check
  also allows `none`. The view ranks only the three real labels, so a `none` row has no effect
  on `company_stats`; it exists to block step 4.
- `Storage.sync_ai_company_labels(threshold)` rewrites the `source = 'ai'` rows of
  `company_labels` from the answers table: one row per company with a confident real label and
  no curated row. It is idempotent and runs after each labelling run and after the curated
  loader.
- `scripts/load_company_labels.py` inserts, updates and deletes `source = 'curated'` rows only
  (today it deletes every key missing from the CSV), accepts `none`, and calls the sync.
- `company_stats` already joins `company_labels`, so the checker chips, the tick-box, the card
  tags and the companies page pick the labels up at the next refresh.

Rejected: reading the answers table from a new `company_stats` definition. It states the
precedence in one place, but it needs another view rebuild and the threshold would be baked into
the view.

## Code

| Unit | Purpose |
|---|---|
| `src/mcf/lib/companies/labeller.py` | Instructions, `CompanyInput`, `CompanyAnswer`, `parse_answer`, `plan_ai_label_rows` (which answers become labels), `CompanyLabeller.label_many` on a thread pool through OpenRouter. Model from `COMPANY_LABEL_MODEL`. |
| `scripts/label_companies.py` | Daily runner (`--limit`, `--workers`, `--threshold`, `--dry-run`) and `--from-csv` to load a file of answers. Stores answers, syncs labels, refreshes `company_stats` when a label changed. |
| `scripts/seeds/company_ai_answers.csv` | The 12,922 answers of the first run (below). |
| `Storage` ABC + `PostgresStore` | `ensure_company_label_schema`, `get_companies_to_label`, `save_company_label_answers`, `sync_ai_company_labels`. |
| `scripts/load_company_labels.py` | Touches `source = 'curated'` rows only, accepts `none`, re-syncs the AI rows after a load. |
| `tests/test_company_labels.py` | Parsing and the client on canned replies (no network), the label plan (curated wins, `none` blocks, threshold), the answers file (must-catch names labelled, traps not), schema constant equals the migration. |
| `.github/workflows/daily-embed.yml` | A step after the role-family step labels companies that have no answer; exits quietly without `OPENROUTER_API_KEY`; cannot fail the workflow. |

Migration 031 is applied by `ensure_company_label_schema()`, which only the two label scripts
call. It is deliberately not part of `ensure_schema()`: that runs whenever the API or a test
builds a store.

Companies asked: every non-agency company in `company_stats` with no label and no stored answer,
largest first. Companies with no open ad have no `company_stats` row and are not asked (see
"Not in scope").

## First run (2026-12-20)

The owner dropped the planned pilot and asked for the labelling to be done directly by a cheaper
Claude model. 65 Claude Sonnet agents each labelled a file of up to 200 companies with the
instructions that are now in `labeller.py`; nothing was written to the database. The 262
companies that already carried a label were mixed in with their labels hidden, as an answer key.

| | |
|---|---|
| Companies answered | 12,922 of 12,922 (none 10,681, major 1,755, unknown 362, gov_linked 99, government 25) |
| Agreement with the 262 existing labels, at confidence 0.8 | 247 labelled, 236 with the same label |
| Where it differed | 15 said gov_linked for Keppel / Sembcorp / SATS companies (an error in the first version of the instructions, corrected for the later files; the curated rows win anyway); 7 right but under 0.8; 4 real misses |
| New labels at 0.8 | 1,177 companies (1,160 major, 14 gov_linked, 3 government) |
| Open ads at a labelled non-agency employer | 2,472 → 7,468 of 42,094 (6% → 18%) |
| Must-catch list (20+ ads) | all labelled |
| Look-alike traps | all `none` |
| Labelled-employer open-role scan with the larger set | 0.6–1.8 s on production (cap 6 s) |

Known limits: answers come from the model's memory with no web lookups; town councils came back
government / gov_linked at 0.5–0.65 and are therefore not labelled; a few bases describe the
company rather than cite a listing or an owner.

## Phases

1. **Build (done on branch `sgsal-036-company-labels`).** Everything in "Code", site copy,
   Findings entry, docs.
2. **Production (each step confirmed by name first).** Apply migration 031; load the 12,922
   answers; sync the confident ones into `company_labels`; refresh `company_stats`; build
   `employer_posting_vectors`.
3. **Deploy.** Merge; the daily step then answers for new companies through OpenRouter
   (default `anthropic/claude-sonnet-5.5`, a few dozen companies a day).

## Pay range under an employer filter (added 2026-12-20)

Owner: "build that so the pay range is limited too … we are basically trying to give an accurate
salary estimate based on a large number of jobs."

| Question | Decision |
|---|---|
| Which ads | Postings with an ad at the chosen employers, open and closed. Closed ads count as they do in the unfiltered range. |
| How many | The 100 nearest (`top_k*5`), the same size as the unfiltered pool, with the same salary rules (stated, max at most twice min). |
| How similar | Within 0.05 cosine similarity of the weakest ad in the unfiltered pool, so a niche role does not pull in loosely related ads. |
| Too few | Under 20 salaried ads: the range uses all employers and the page says so. |
| Speed | A table of the labelled employers' posting vectors with its own HNSW index (`employer_posting_vectors`, migration 032). Filtering a deep scan of the main index took 11–13 s per search on production. |
| Agencies / unlabelled in the filter | Plentiful among the 500 nearest; the range uses those. |

## Done when

- Every must-catch company with an open ad is labelled with a sensible basis, and no trap is.
- With "Government and major employers only" ticked, Data Analyst, Software Engineer,
  Accountant, Nurse and Sales Executive each fill 20 cards.
- The share of open ads at labelled employers is reported before and after.
- A labelled-only checker search stays inside its 6-second cap with the larger label set
  (`get_jobs_ranked_by_employer_types`); if it does not, that is fixed before release.
- A company first seen in the daily crawl has an answer the next day without anyone running a
  script.

## Not in scope

- **Percentiles.** The employer filter restricts the cards only (facts 15 and 16). With far more
  labelled ads, a pay range for labelled employers only becomes possible; that is a separate
  owner decision and ticket.
- Companies with no open ad: `company_stats` keeps open companies only, so their closed ads show
  as "Other" on cards. Unchanged here.
- Near-duplicate company names and sister-company merging (fact 14).

## Rules this changes

CLAUDE.md fact 15 says `gov_linked` and `major` are curated only and each row cites a published
list. After this ticket: curated rows win, and otherwise the label is AI-assigned with a stated
basis. Company names, registration details and a few job titles are sent to the model provider;
all are public, and the crawl already sends job text to the same provider.
