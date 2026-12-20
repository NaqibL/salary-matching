---
id: SGSAL-036
project: salary-matching
title: Company labelling task — one AI-assigned employer label per company (government, government-linked, major, none)
status: in-progress
priority: high
type: feature
labels: [data, llm, product, pipeline]
created: 2026-12-18
updated: 2026-12-20
depends_on: [SGSAL-035]
blocks: []
---

## Why (owner, 2026-12-18)

The employer labels exist for one job: on the salary checker, let a visitor comparing jobs cut
out the bulk of small / SME companies and see roles from employers they recognise. SGSAL-033
to 035 do not deliver that, because the `major` label was built as **list-matching**: a company
is `major` only when it sits on the Straits Times Index, the Fortune Global 500 (2025), the
MAS full-bank list or, since SGSAL-035, a Big Four accounting network. Nobody ever judged a
company on its own merits.

Owner's words: "AIA, AIG, Netflix, Visa etc are all recognisable, big companies … we probably
need a proper data labelling task, where the AI takes a look at a company one by one, and labels
them accurately … I primarily don't want the bulk of small or SME companies. Recognisable
companies like Mitsubishi need to be labelled."

Status (2026-12-20): **built; labels and the vectors table are in production; the code is
committed on branch `sgsal-036-company-labels`, not merged or deployed.** Design:
`docs/superpowers/specs/2026-12-20-company-labelling-design.md` (where it differs from
"Proposed design" below, the spec wins).

- Labelling: 65 Claude Sonnet agents answered for all 12,922 non-agency companies with open
  ads; result in `scripts/seeds/company_ai_answers.csv`. At confidence 0.8 it adds 1,177
  labelled companies (1,160 major, 14 government-linked, 3 government); labelled employers go
  from 6% to 18% of open ads outside agencies. Against the 262 existing labels: 247 labelled,
  236 the same label. Every must-catch name with 20+ ads is labelled; every trap is `none`.
- Code (branch `sgsal-036-company-labels`, uncommitted): migration 031, four `Storage` methods,
  `mcf.lib.companies.labeller`, `scripts/label_companies.py`, loader change, daily workflow
  step, site copy and Findings entry, `tests/test_company_labels.py`.
- Pay range (owner request 2026-12-20, "build that so the pay range is limited too"): with an
  employer filter the range, percentile and verdict now come from ads at the chosen employers,
  open and closed. Needs `employer_posting_vectors` (migration 032, about 45k rows), built by
  `refresh_employer_posting_vectors()`. Decisions made: closed ads count exactly as they do
  without a filter; pool of 100 nearest postings; similarity within 0.05 of the unfiltered
  pool's weakest ad; under 20 salaried ads the range falls back to all employers and says so.
- Production, run 2026-12-20 with the owner's go-ahead for each step: migration 031 applied;
  12,922 answers loaded; 1,182 AI rows synced into `company_labels`; `company_stats` refreshed
  (major 1,329 companies / 6,157 open ads, gov_linked 77 / 1,089, government 17 / 217, agency
  991, no label 11,483); `employer_posting_vectors` built (45,143 rows, 180 MB).
- Live checks after the run: Micron, TikTok, Visa, Shopee labelled with a basis; Micron
  Electrical, Ministry of Football, Keppel Club unlabelled; the labelled-employer search returns
  400 rows in about 0.6 s; a real checker run with the tick-box set gives Data Analyst 82 ads,
  median 5,500 (all employers: 100 ads, 5,000) and falls back to all employers when under 20
  ads (Preschool Teacher, government + government-linked only).
- Left: merge and deploy (API and frontend). Until then the live site shows the new labels on
  the cards and the tick-box covers them, but the pay range is still unfiltered. The daily
  labelling step starts with the first workflow run after the merge.
- Open owner decisions: (1) town councils (answered government / gov_linked at 0.5–0.65, so
  not labelled); (2) a read-through of the 446 new labels with 20+ ads; (3) the four misses to
  add to the curated CSV (NCS LINE, China Construction Realty, Vanguard Healthcare, STT GDC as
  gov_linked); (4) closed ads of labelled employers that have no open ad today are not counted,
  because `company_stats` only lists companies with an open ad.

## Where things stand (production, 2026-12-18, after SGSAL-035)

| Employer type | Companies with open ads | Open ads |
|---|---|---|
| agency | 1,007 | 23,198 |
| other (no label) | 12,956 | 40,658 |
| major | 190 | 1,309 |
| gov_linked | 67 | 1,054 |
| government | 14 | 211 |

- Labelled non-agency employers hold about 4% of open ads and about 3% of all 833,255 ads ever
  seen. The checker's "Government and major employers only" tick-box (SGSAL-035) therefore
  hides almost everything, including many household names.
- Size of the job: 12,956 unlabelled companies with open ads. 5,206 of them have 10+ ads ever
  and carry 88% of unlabelled ads (233,616 of 264,084); 917 have 50+ ads (144,713 ads); 3,918
  have 3 or fewer. `companies` (the UEN/SSIC registry) has 23,364 rows; `jobs` holds 45,165
  distinct company keys ever.
- Known recognisable employers that are unlabelled today (open ads / all-time ads): Micron
  124 / 2,021, TikTok 117 / 741, ByteDance 92 / 576, Applied Materials 37 / 345,
  STMicroelectronics 46 / 242, GlobalFoundries 14 / 192, Parkway Hospitals 20 / 189, Prudential
  13 / 128, SPH Media 19 / 126, Grab 10 / 124, Raffles Hospital 12 / 123, Stripe 4 / 119, Dyson
  7 / 103, Shopee 4 / 90, Seagate 9 / 86, Income Insurance 15 / 85, NTUC FairPrice 7 / 71,
  Rolls-Royce 3 / 66, Bloomberg 2 / 64, SBS Transit 5 / 53, Infineon 6 / 51, BCG, Bain,
  McKinsey, Capgemini, AIA, AIG, Netflix, Visa, Olam, Mitsubishi, Hyundai E&C, Singapore Post,
  ComfortDelGro. Use these as a must-catch test list.
- The top of the unlabelled list by open ads is the noise to keep out: commission-sales
  "marketing" outfits (Waveworks, Elevateh Org, Strike Talents, Ascend Marketing Solutions …),
  small consultancies, tuition centres, cleaning firms.

## Proposed design

### The question asked of each company

"Is this company, or the group it belongs to, a large established organisation rather than an
SME?" Proposed test: Singapore's own SME line turned around — the **group** has annual revenue
above S$100 million **and** more than 200 staff. (Enterprise Singapore defines an SME as group
revenue up to S$100 million or group employment up to 200.) Group level matters: a 30-person
Singapore branch of Visa is "large".

Still to settle with the owner: whether well-known but not-large organisations (a famous
restaurant group, a large charity, a private hospital, a private school) count. The owner's
phrase is "recognisable"; the size test is the part that can be checked.

### Input per company

Displayed name and every spelling (`company_stats.name_variants`, `company_aliases`), UEN and
its entity type, SSIC code and description (`companies`), open and all-time ad counts, and
possibly three or four recent job titles. No job descriptions.

### Output per company

`size` = `large` | `sme` | `unknown`; `parent_group` (for example "Mitsubishi Corporation");
`reason` (one sentence, a fact, not a judgement); `confidence` 0–1. Only confident `large`
answers become labels. `sme` and `unknown` stay unlabelled but are stored, so a company is not
asked about twice.

### Who labels

A strong general model through the existing OpenRouter key — this is a world-knowledge task
and the cleaner model (`google/gemma-4-26b-a4b-it`) is too small for it. Pick the model in the
pilot. A second pass with web search for `unknown` or mid-confidence answers on companies with
many ads is an option if the pilot shows a gap.

### Shape of the code

- `scripts/label_company_sizes.py`, resumable, same pattern as
  `scripts/backfill_role_families.py`: reads companies with no stored answer, labels them on a
  thread pool, writes in batches, `--limit`, `--dry-run`, `--min-ads`.
- A step in `.github/workflows/daily-embed.yml` after the role-family step, so companies that
  appear in the daily crawl get an answer. Without `OPENROUTER_API_KEY` the step is skipped.
- Classifier module beside `src/mcf/lib/embeddings/jev_classifier.py` (or under
  `src/mcf/lib/companies/`), with the prompt, the response parsing and unit tests on canned
  responses. Tests make no external calls (project rule).
- All database access through the `Storage` ABC.

### Where the labels are stored — two options

1. **Reuse `company_labels`** (recommended to try first). Add a `source` column
   (`curated` | `ai`) plus `parent_group`, `confidence`, `model`, `labelled_at`. AI rows are
   written as `label = 'major'`, `match_kind = 'name'`, `match_key = company_key`, basis such as
   "Part of the Mitsubishi group". `company_stats` already joins this table, so the checker
   tick-box, the Employers chips, the card tags and the companies page pick the labels up with
   no view change. **`scripts/load_company_labels.py` must then only insert / update / delete
   rows with `source = 'curated'`** — today it deletes every key that is not in the CSV.
   Curated rows win on a key clash. `sme` / `unknown` answers need a home too (the `label` check
   constraint allows only the three labels), so either widen the constraint and make the view
   ignore them, or keep answers in a separate table and copy only `large` ones across.
2. **A separate `company_size_labels` table** and a new `company_stats` definition (migration
   031) that reads it. Cleaner separation, but another view rebuild; remember the lesson from
   SGSAL-026: apply column-changing view migrations right before the deploy, and extend
   `Storage.upgrade_company_stats_view()` and the `to_jsonb(cs)` reads.

Precedence stays as in CLAUDE.md fact 15: agency → government → gov_linked → major. An agency
is never relabelled.

### Open product question: one category or two

Either AI labels join `major` (simplest, the tick-box works as is), or they form a sixth
category, for example `large`, next to the list-based `major`. Six categories would touch
`frontend/lib/employerCategories.ts`, `_CARD_CATEGORIES` / `_LABELLED` in
`src/mcf/api/routes/lowball.py`, `_EMPLOYER_CATEGORY_WHERE` in `postgres_store.py`, and the
"five categories split every company exactly once" tests. Recommended: join `major` and rewrite
its description as "a large, established employer"; the basis on each tag says why.

## Accuracy guards

- **Look-alike names** are the main risk: "MICRON ELECTRICAL PTE. LTD." and "MICRON
  SEMICONDUCTOR ASIA" are different companies; "MINISTRY OF FOOTBALL", "CASKET FAIRPRICE",
  "ASCENDAS IMPORT AND EXPORT TRADING", "CITIWALL ENGINEERING" and "Keppel Club" are not what
  their names suggest. The SSIC description and the required `parent_group` answer are there to
  catch these; put several of them in the prompt's examples and in the test set.
- **Pilot before the full run:** about 300 companies — the 150 largest unlabelled by all-time
  ads, the must-catch list above, the look-alike traps, and a random 100. The owner reviews the
  output (a CSV or a page) and the precision / recall on the known names decides the model, the
  confidence threshold and whether the definition needs changing. The pilot also gives the real
  cost; the full run is expected to be a few dollars but this has not been measured.
- **After the full run:** list every AI-labelled company with 20+ ads for a human read-through,
  and keep a short "never label" / "always label" override list in the curated CSV.
- A wrong label is public: the basis is shown on the card tag and the companies page.

## Rules this changes (owner decision needed)

- CLAUDE.md fact 15 says `major` is "curated only" and that each row cites a basis from a
  published list. AI-assigned labels reverse that. The parts that should stay: never tag from a
  name keyword alone, never from the job source, agencies keep their rule.
- Copy rule (fact 10): names facts, never judgements. "Part of the Visa group" is a fact;
  "well-known" is a judgement. Decide the wording of the label, the tag tooltip, the checker
  tick-box ("Government and major employers only" today) and the Findings glossary entry, and
  say on the site that these labels are AI-assigned.
- Company names go to the model provider. They are public registry data and the crawl already
  sends job text to OpenRouter, but it is a new kind of data sent out.

## Suggested order of work

1. Owner approves the definition, one category vs two, and the pilot.
2. Classifier module + prompt + unit tests; pilot script that writes a CSV only (no database
   writes).
3. Owner reviews the pilot; settle model and threshold.
4. Storage (option 1 or 2), migration, loader change, `Storage` methods, tests.
5. Full run on companies with open ads, then on the rest of `company_stats`; refresh
   `company_stats`; read-through of the 20+ ad list.
6. Daily workflow step; copy changes; CLAUDE.md, CHANGELOG.md and Findings entry; bump the
   checker banner key.
7. Live checks: the must-catch list is labelled, the traps are not, a checker search with the
   tick-box on returns 20 cards for common roles.

## Done when

- Every company on the must-catch list that has an open ad is labelled, with a sensible basis.
- None of the look-alike traps is labelled.
- In a random sample of 100 AI-labelled companies the owner finds at most a handful wrong
  (target to agree after the pilot).
- With the checker tick-box on, common searches (Data Analyst, Software Engineer, Accountant,
  Nurse, Sales Executive) fill 20 cards, and the share of open ads at labelled employers is
  reported before and after.
- New companies from the daily crawl get an answer without anyone running a script.

## Related, not part of this ticket

Two limits found in SGSAL-035 make any label less useful and may be worth doing alongside:

- `company_stats` keeps only companies with an open ad, so a labelled employer with nothing
  open today has no row and its closed ads count as "other" on checker cards.
- A labelled-only checker search looks at closed ads only among the 500 nearest; beyond those,
  `get_jobs_ranked_by_employer_types` scans open roles only (the closed-history scan took
  5–11 s cold on 2026-12-11). With thousands of labelled companies the exact scan itself may
  get slow and the 6 s cap may start to bite — measure it after the full run.

Also still open from SGSAL-035: AIA, AIG, Olam, Netflix, Visa, Mitsubishi Heavy Industries and
Changi Airport Planners and Engineers were left out of the curated CSV because their list
membership or ownership was not checked. This ticket would cover them.

## Pointers

- Curated labels: `scripts/seeds/company_labels.csv` (322 rows),
  `scripts/load_company_labels.py`, table and view in `scripts/migrations/030_employer_types.sql`
- View upgrade and label reads: `src/mcf/lib/storage/postgres_store.py`
  (`upgrade_company_stats_view`, `get_employer_type_keys`, `get_jobs_ranked_by_employer_types`,
  `get_company_stats`)
- Checker cards: `src/mcf/api/routes/lowball.py` (`_employer_keys`, hourly cache;
  `_compute_lowball`)
- Frontend: `frontend/lib/employerCategories.ts`, `frontend/app/lowball/LowballContent.tsx`,
  `frontend/app/components/EmployerTag.tsx`, `frontend/content/findings.ts`
- LLM pattern to copy: `src/mcf/lib/embeddings/jev_classifier.py`,
  `scripts/backfill_role_families.py`, `.github/workflows/daily-embed.yml`
- History: `tickets/SGSAL-033.md`, `tickets/SGSAL-034.md`, `tickets/SGSAL-035.md`
