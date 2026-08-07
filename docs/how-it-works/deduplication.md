---
icon: lucide/git-merge
---

# Deduplication

Deduplication lives in `src/casita/dedup.py`.

Casita pulls the same rental from multiple sources, so it needs one card per
property instead of one card per website. The dedup layer clusters likely
matches, keeps a primary listing, and preserves links back to the secondary
sources.

## Match Rules

Two listings are treated as different when both have prices and differ by more
than 20%, or when both have bed counts and the counts disagree.

After those guards, Casita considers listings to be the same property when:

- the source key is identical
- both listings have coordinates within 80 meters
- the normalized street addresses match

Address normalization is intentionally small and rental-site-specific. It strips
Craigslist cross-street suffixes such as `near ...`, removes San Francisco
location suffixes, drops unit and floor markers, collapses punctuation, and
normalizes common street-type words like `avenue` to `ave`.

## Merge Order

Clusters are sorted by source priority:

1. Zillow
2. Redfin
3. Zumper
4. Craigslist
5. Manual entries

The primary listing keeps its existing values. Missing fields are filled from
secondary listings, so structured sources can provide clean facts while
Craigslist can still contribute useful text such as dog policy or laundry
details.

## Where It Runs

There are two dedup paths:

- `dedupe()` runs in memory during search, before ranking newly scraped results.
- `deduplicate_db()` runs at the end of `casita search`, right after the upsert,
  so duplicates that arrived in separate scrape runs still collapse into one
  active listing.

The database pass has to run inside a write window. `publish` and the publisher
daemon render from a read-only pull of the canonical database, and that copy is
discarded instead of pushed back, so a dedup pass there would produce a correct
page and no lasting record of the merge. Rendering only counts what is still
unmerged, via `pending_duplicates()`, and prints a warning.

`casita dedup` runs the database pass on its own, in a write window. It exists
mostly as a backfill for databases written before dedup moved out of the
renderer, where the merges never persisted.

The database pass marks secondary listings inactive, moves conversations,
attachments, votes, and the undo log to the primary listing, and records
secondary source URLs in `raw_json.also_on`. Listing pages render those
alternate URLs as additional source links.

Funnel status is the one row that cannot simply be re-keyed, because
`listing_status` is keyed by listing and both duplicates may already have a
row. Casita keeps whichever row was updated most recently and drops the other,
so merging never downgrades a shortlisted listing with a scheduled viewing back
to whatever the duplicate said.

## Ways This Could Go Further

The current approach is O(n²), which is fine for the small personal search
space. A larger crawler would probably want a spatial index, better address
parsing, and snapshot tests for difficult cross-source matches.
