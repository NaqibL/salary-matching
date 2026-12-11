---
id: SGSAL-034
project: salary-matching
title: Employer category filter — tick any mix of employer types on the checker and the companies page
status: done
priority: high
type: feature
labels: [frontend, api, product]
created: 2026-12-11
updated: 2026-12-11
depends_on: [SGSAL-033]
blocks: []
---

## Summary

SGSAL-033 gave every company an employer type and one single-choice select per page
(checker: all / direct / government & government-linked / major; companies: all / government &
government-linked / major, plus a "hide agencies" tick-box). This ticket turns that into one
filter with five categories that can be combined freely, on both pages:

| Category | Who |
|---|---|
| `government` | ministries, departments, organs of state, statutory boards |
| `gov_linked` | public institutions and majority government/Temasek-owned companies |
| `major` | STI, Fortune Global 500, full-bank groups |
| `agency` | recruitment agencies (on the companies page also unlabelled firms hiring for clients) |
| `other` | every employer with none of those labels |

The five split every company exactly once (14,421 = 15 + 63 + 171 + 992 + 13,180 on 2026-12-11).
No migration: everything reads the `company_stats` columns of migration 030.

## What changed

- **Storage** — `get_company_stats(employer_types=[...])`; a non-empty set supersedes
  `employer_type` / `agency`; all five (or only unknown names) = no filter.
- **API** — `GET /api/companies/stats?employer_types=government,major` (comma-separated) and
  `POST /api/lowball/check` body field `employer_types: [...]`. The older `employer_type`
  values keep working on both.
- **Checker** — an "Employers" row of five chips in the similar-roles filter bar; any
  combination, none = every employer. A change refetches the cards (600 ms after the last tick,
  so several ticks are one request; the endpoint allows 10 a minute). The choice carries over
  to the next search. **The pay range, percentile and verdict never change** — they are
  computed from the unscoped pool, as in SGSAL-033. A set made only of labelled categories uses
  the exact scan of those employers' open roles (capped at 6 s); a set that includes agencies
  or other employers filters the 500 nearest ads.
- **Companies page** — five tick-boxes under the search row replace the select and the
  "hide agencies" tick-box. Default: everything except agencies (same list as before). URL:
  `?employers=government,major`, `all`, `none`; the older `?employer=public|major` and
  `?agencies=show` links still work. A name search still looks at every type.

## Known difference between the two pages

On the companies page an unlabelled firm that hires for clients is listed with the agencies
(fact 14). On checker cards such a firm carries no label, so it falls under "Other employers".

## Checks (2026-12-11, local server against production data)

- Companies: the five categories sum to the unfiltered total; default set = 13,429 (the old
  "direct" list); `government,gov_linked` = 78 (the old "public" view).
- Checker ("Data Analyst", $5,000): every tested set returned 20 cards, all inside the chosen
  categories; median $5,000 and percentile 54.5 identical across all sets; 1.6–5.2 s per call;
  no scoped-scan timeouts.
- Tests: `tests/test_company_stats.py` (categories split every company once; combine; supersede)
  and `tests/test_lowball_cache.py` (cache key).
- Not done: a click-through in a browser (the browser extension was not connected).

## Shipped 2026-12-11

`master` at `2a8cc6f`, Railway deployment `3a3fd505` (success). Live API: government 15,
gov_linked 63, major 171, agency 992, other 13,180; default set 13,429. Live checker ("Data
Analyst", $5,000): unfiltered, `government+major`, `other`, `agency` and the default set each
returned 20 in-category cards with median $5,000 and percentile 54.5. One `other` call right
after the deploy got no response within 180 s on the client while the server logged 200; two
repeats took 0.8 s and 2.1 s. Not reproduced, cause unknown. Vercel pages and the stats proxy
return 200 with the new parameter. Still no browser click-through.
