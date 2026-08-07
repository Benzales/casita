---
icon: lucide/map
---

# Routing

Routing lives in `src/casita/walk.py`.

Casita computes walking or driving minutes from each listing to curated anchors:
beaches, trailheads, bakeries, and the Ferry Building. For SF listings the
times are walking times. For Marin listings the times are drive times, because
walking to SF anchors from Mill Valley or Sausalito would distort the ranking.

The core functions are:

- `populate_for` for walking times to SF anchors
- `populate_drive_for_marin` for drive times from Marin listings
- `_call_routes_api` for Google Routes `computeRouteMatrix`
- `_cache_get` / `_cache_put` for the SQLite route cache
- `src/casita/anchors.py` for the read-only `casita anchors` inspection view

Route rows are cached by rounded coordinates in a `walk_cache` table. The demo
points the route cache at the fixture copy, so it renders from committed cached
rows instead of calling the paid API.

Each row records whether its minutes came from the API or from the haversine
fallback. An API row is final and is never re-fetched. A haversine row is only
a straight-line guess, so it is re-fetched and upgraded the next time the API
is available — otherwise a run without a key would freeze that estimate
forever. With no key, or with `CASITA_ROUTES_OFFLINE=1`, haversine rows are
served as-is and nothing is fetched.

## Inspecting the anchor sets

`casita anchors` prints the 19 curated anchors and what the route cache already
holds for each one, so the sets are readable without opening `walk.py`:

```bash
uv run casita anchors --cache fixtures/demo.sqlite
```

```text
  anchor               group       rating      pid   routed       rows   walk   drive   api/hav
 ──────────────────────────────────────────────────────────────────────────────────────────────
  Baker Beach          beaches     —           ✓     walk+drive   292    67m    18m     200/92
  Arsicault            bakeries    4.8★ 3148   ✓     walk+drive   292    52m    19m     200/92
  Mountain Lake Park   trails      —           ✓     walk+drive   292    57m    18m     200/92
  Ferry Bldg           sf center   —           ✓     drive        43     —      27m     16/27
```

Per anchor: the group it belongs to, its Google rating and review count when it
has one, whether it carries a `place_id` for the maps deep-link, which populate
function consumes its group, how many cached route rows point at it, the median
cached minutes per travel mode, and how many of those rows are real Routes
answers versus haversine fallback.

The `routed` column is information about the design, not a warning. `walk` means
`populate_for` sends walking routes to that group; `drive` means
`populate_drive_for_marin` sends drive routes. The Ferry Building is drive-only
on purpose — a median *walking* time of about two hours from an SF listing would
be a nonsense number on a card.

Without `--cache` the command reads `CASITA_ROUTE_CACHE_DB`, then the default
`~/.casita/routes_cache.sqlite`. It is read-only in both directions: it opens the
cache with SQLite's `mode=ro`, never calls the Routes API, and never populates a
missing route. A missing or empty cache prints a short message instead of failing,
and a cache old enough to predate the `mode` column is read as the walk rows it
holds rather than migrated in place.

## Seeing what the card drops

`walk.preferred_or_nearest` collapses each anchor group to a single member, so
a listing with 18 cached distances renders as three rows on the card.
`--listing` shows all of them:

```bash
uv run casita anchors --listing central-richmond-2103004834 --cache fixtures/demo.sqlite
```

```text
  anchor               group      mode   minutes   source      card
 ────────────────────────────────────────────────────────────────────────
  China Beach          beaches    walk   17m       haversine
  Baker Beach                     walk   19m       haversine   ◀ on card
  Ocean Beach                     walk   52m       haversine
  ...
  Mountain Lake Park   trails     walk   21m       haversine   ◀ on card
  Inspiration Pt                  walk   40m       haversine
  Lover's Lane                    walk   46m       haversine
  Tunnel Tops                     walk   55m       haversine
  ...
18 cached routes · the card shows 3 (walk.preferred_or_nearest keeps one per group, per mode)
```

The `card` column marks the row that survives the collapse. The rest is what the
card discards, and it changes the reading: this listing is 21 minutes from one
Presidio entrance and 40–55 from every other one, so "21 min trail" is a better
number than the listing's trail access really is. The beach row shows the other
half of the rule: Baker Beach takes the row at 19 minutes even though China
Beach is 17, because Baker is the preferred beach and two minutes is a gap the
ranker already scores as a tie. See
[Ranking](ranking.md#which-anchor-gets-named) for where that margin comes from.

`--listing` takes a slug (`central-richmond-2103004834`) or a
`source:source_id` key (`zillow:2103004834`). Listings and routes normally live
in two different databases, so it resolves the listings source in three steps:
`--listings PATH` if given, else the `--cache` file when it also carries a
`listings` table, else the main DB at `CASITA_DB_PATH`. The fixture holds both
tables, which is why the demo command above needs only `--cache`. Both databases
are opened `mode=ro` — notably *not* through `storage.connect()`, which would
apply migrations and write to whatever it was pointed at.

!!! warning "Google Maps cost"

    Live route calculations use the paid Google Maps Routes API when
    `GOOGLE_MAPS_API_KEY` is set. The demo path is free because it renders from
    cached `walk_cache` rows in the fixture. Set `CASITA_ROUTES_OFFLINE=1` to
    force cached or haversine fallback behavior even when a Maps key exists.

## Ways This Could Go Further

Routing is one of the richest parts of the system. `casita anchors` covers the
inspection half of that. A future version could explain why a route matters on
the card, or make cache behavior more testable without changing the personal
assumptions.
