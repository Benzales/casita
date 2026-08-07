# Casita

[![Documentation](https://img.shields.io/badge/docs-casita-0b6e4f?style=for-the-badge)](https://matin.github.io/casita/)

Casita is a personal rental-search tool published as a public repo.

It started as a small script for a time-boxed San Francisco rental search with
two large dogs: scrape Zillow, Craigslist, Zumper, and Redfin; enrich the
listings; rank them; and render a static page that was easier to review than
four open browser tabs.

This is not a product or service. It is published as-is, under MIT, as a
personal-use codebase for an interview loop. The interesting part is what a
candidate chooses to improve.

## Demo

The demo is credentials-free and uses a sanitized SQLite fixture with cached
route times and precomputed LLM enrichment.

```bash
uv sync
uv run playwright install chromium
uv run casita demo
```

Then open <http://127.0.0.1:8765/>.

The demo does not scrape, call Vertex, deploy to Firebase, read GCS, or call the
Google Maps Routes API. It does use Playwright's local Chromium browser to
render Open Graph preview images from listing photos and facts. Live `search` /
`enrich` / `publish` paths still exist for private use and are controlled by
environment variables; see `.env.example`.

## What It Does

- Scrapes active rental listings from Zillow, Craigslist, Zumper, and Redfin.
- Normalizes listing facts into SQLite.
- Classifies dog policy and enriches details from listing pages.
- Uses Gemini for fact extraction, photo review, share blurbs, and ranking.
- Computes walking and driving times to curated SF / Marin anchors.
- Renders a static, mobile-friendly site with index and detail pages.
- Records votes and passes so future ranking can learn from reviewer feedback.

The domain assumptions are intentionally personal: large dogs, San Francisco
walkability, Marin driving context, trails, beaches, and good bakeries nearby.
That is the point of a personal tool.

## Changes In This Fork

### Features

**[#3 Add `casita anchors` to make routing anchor sets inspectable](https://github.com/Benzales/casita/pull/3)**

Why: the 19 curated anchors and the quality of their cached routes were only
legible by opening `walk.py` and reading literals.

Example: `casita anchors --listing central-richmond-2103004834` shows that
listing has 18 cached distances while the card displays 3, and that every one
of them is a straight-line estimate rather than a real Google answer.

**[#4 Add a read-only MCP server over the local database](https://github.com/Benzales/casita/pull/4)**

Why: answering a question about the search meant knowing which CLI verb and
which flags to reach for.

Example: ask "which dog-friendly listings under $6k are within 20 minutes of a
trail" instead of composing filters. Read-only by construction, so a question
can never trigger a scrape, a spend, or a vote.

**[#5 Let the preferred anchor win ties the ranker already calls a tie](https://github.com/Benzales/casita/pull/5)**

Why: the ranking prompt names Baker Beach and Arsicault as favorites, but
`nearest()` picked purely by minutes, so those preferences were unreachable
whenever another anchor was a minute closer.

Example: a listing 17 minutes from China Beach and 19 from Baker displayed
China, though the ranker scores both identically. The tie-break margin comes
from the ranker's own score buckets, so no new threshold was invented.
Preferences are scoped by market: Baker for San Francisco, Muir and Stinson
for Marin.

### Bugs

**[#1 Re-fetch haversine route rows once the Routes API is available](https://github.com/Benzales/casita/pull/1)**

Why: a straight-line fallback was cached indistinguishably from a real route
and counted as a cache hit, so the fetch was skipped forever.

Example: setting `GOOGLE_MAPS_API_KEY` after an offline run upgraded 0 of the
1,170 guessed rows. The `source` column recording 'api' vs 'haversine' was
written on every insert and never read.

**[#2 Run cross-source dedup in a write window, which publish was discarding](https://github.com/Benzales/casita/pull/2)**

Why: dedup ran inside a read-only pull whose writes were thrown away, so the
canonical database never learned about a duplicate it had already found.

Example: one property listed on both Zillow and Craigslist stayed active
forever, so `enrich` re-paid Vertex for the duplicate on every run. Fixing it
exposed two latent data-loss bugs that persisting the writes would have made
permanent.

### Chores

**[#6 Document what this fork changed, and stop the validator tripping on worktrees](https://github.com/Benzales/casita/pull/6)**

Why: the work had no record outside `git log`, and `make check` failed on any
tree containing agent worktrees.

Example: `validate_public.py` walks the whole repo and exempts only its own
canonical path, so each worktree's copy reported that file's own pattern
literals as leaks.

## Docs

The [documentation site](https://matin.github.io/casita/) explains the systems
without turning them into assigned tasks. To run it locally instead:

```bash
uv run zensical serve
```

Start at `docs/index.md`, or run `uv run zensical build` to generate the site.

## Checks

```bash
make check
```

This compiles the Python modules, runs the pytest suite, runs the public leak
validator, builds the docs, builds the Python package artifacts, and checks
that the CLI imports.

## Contributing

Read `CONTRIBUTING.md`. The short version: fork the repo, pick something you
think makes Casita better, and explain why you chose it.
