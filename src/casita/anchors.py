"""Inspect the routing anchor sets behind `walk.py`.

Anchors are the curated places every listing is routed to: beaches,
bakeries, trailheads, and the Ferry Building. Until now the only way to see
what was in a set was to open `walk.py` and read the literals, which says
nothing about whether the cached minutes behind an anchor are real Google
answers or straight-line haversine guesses.

This module answers three questions per anchor, and `casita anchors` prints
them:

  - what is in the set (name, rating, whether it has a place_id)
  - which populate function consumes the group it belongs to
  - what the route cache already holds for it (row count, median minutes,
    api-vs-haversine split)

`casita anchors --listing <slug-or-key>` switches to a single listing and
shows every cached route for it. The card only ever shows one anchor per
group — `walk.preferred_or_nearest` collapses the rest — so a listing with 18
cached distances renders as three rows. The collapsed rows are the
interesting ones: they are where "21 min to a trail" turns out to mean one
entrance out of six, and where the beach on the card is Baker rather than the
China Beach that is one indistinguishable minute closer.

It is read-only by construction: every database is opened with SQLite's
`mode=ro` URI, and it never calls the Routes API or populates a route.
"""
import sqlite3
import statistics
from dataclasses import dataclass
from pathlib import Path

from . import storage, walk
from .models import Listing
from .walk import Anchor


class InspectionError(Exception):
    """A database this command wants to read is missing or unreadable."""


class CacheUnavailable(InspectionError):
    """The route cache file is missing, or holds no walk_cache table."""


class ListingsUnavailable(InspectionError):
    """The listings database is missing, or holds no listings table."""


# Which populate function consumes each group, and in which travel mode.
#
# `populate_for` (walk) deliberately leaves SF_CENTER out while
# `populate_drive_for_marin` includes it: the median walking time from an SF
# listing to the Ferry Building is around two hours, a number that would mean
# nothing on a card. The Ferry Building is a drive-time anchor on purpose.
# This table is information about the design, not a rule to enforce.
GROUPS: list[tuple[str, list[Anchor], tuple[str, ...]]] = [
    ("beaches", walk.BEACHES, ("walk", "drive")),
    ("bakeries", walk.BAKERIES, ("walk", "drive")),
    ("trails", walk.TRAILS, ("walk", "drive")),
    ("sf center", walk.SF_CENTER, ("drive",)),
]

# Mode → the function that populates it, for the legend under the table.
POPULATED_BY = {
    "walk": "populate_for",
    "drive": "populate_drive_for_marin",
}


@dataclass
class AnchorStats:
    """Everything the route cache knows about one anchor."""

    rows: int = 0
    api: int = 0
    haversine: int = 0
    median_walk: int | None = None
    median_drive: int | None = None


@dataclass
class AnchorEntry:
    group: str
    modes: tuple[str, ...]
    anchor: Anchor
    stats: AnchorStats


@dataclass
class Report:
    path: Path
    entries: list[AnchorEntry]
    total_rows: int
    # Cached destinations that no longer line up with any current anchor —
    # usually an anchor that was retired or nudged to a better coordinate.
    retired_destinations: int


def cache_path(override: str | Path | None = None) -> Path:
    """--cache wins, then CASITA_ROUTE_CACHE_DB, then the default cache."""
    return Path(override) if override else walk._cache_db_path()


def _read_only(path: Path) -> sqlite3.Connection:
    """Open a database that this command may only ever read."""
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _read_rows(path: Path) -> list[tuple[float, float, float, float, str, str, int]]:
    """(from_lat, from_lng, to_lat, to_lng, mode, source, minutes) for every route."""
    if not path.exists():
        raise CacheUnavailable(f"no route cache at {path}")
    conn = _read_only(path)
    try:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(walk_cache)")]
        if not columns:
            raise CacheUnavailable(f"{path} has no walk_cache table")
        # Caches older than the drive-time work have no `mode` column;
        # walk._ensure_cache migrates them, but this command is read-only and
        # must not, so read the legacy shape as the walk rows it holds.
        mode = "mode" if "mode" in columns else "'walk'"
        return conn.execute(
            "SELECT from_lat, from_lng, to_lat, to_lng, "
            f"{mode}, source, minutes FROM walk_cache"
        ).fetchall()
    except sqlite3.DatabaseError as e:
        raise CacheUnavailable(f"{path} has no readable walk_cache table ({e})") from e
    finally:
        conn.close()


def _median(values: list[int]) -> int | None:
    return round(statistics.median(values)) if values else None


def build_report(path: Path) -> Report:
    """Group every cached route row under the anchor it points at."""
    rows = _read_rows(path)

    minutes_by_key: dict[tuple[float, float, str], list[int]] = {}
    sources_by_dest: dict[tuple[float, float], dict[str, int]] = {}
    for _from_lat, _from_lng, to_lat, to_lng, mode, source, minutes in rows:
        dest = (walk._rnd(to_lat), walk._rnd(to_lng))
        minutes_by_key.setdefault((*dest, mode), []).append(minutes)
        counts = sources_by_dest.setdefault(dest, {})
        counts[source] = counts.get(source, 0) + 1

    entries: list[AnchorEntry] = []
    matched: set[tuple[float, float]] = set()
    for group, group_anchors, modes in GROUPS:
        for a in group_anchors:
            dest = (walk._rnd(a.lat), walk._rnd(a.lng))
            matched.add(dest)
            counts = sources_by_dest.get(dest, {})
            entries.append(AnchorEntry(
                group=group,
                modes=modes,
                anchor=a,
                stats=AnchorStats(
                    rows=sum(counts.values()),
                    api=counts.get("api", 0),
                    haversine=counts.get("haversine", 0),
                    median_walk=_median(minutes_by_key.get((*dest, "walk"), [])),
                    median_drive=_median(minutes_by_key.get((*dest, "drive"), [])),
                ),
            ))

    return Report(
        path=path,
        entries=entries,
        total_rows=len(rows),
        retired_destinations=len(set(sources_by_dest) - matched),
    )


# ---------- one listing, every anchor ----------


@dataclass
class ListingRoute:
    """One cached route row, joined back to the anchor it points at."""

    group: str
    anchor: Anchor
    mode: str
    minutes: int
    source: str
    # True when this is the row the card keeps for its group — the closest
    # anchor, or a preferred one tied with it. Named for what it means rather
    # than for the minimum, because walk.preferred_or_nearest is allowed to
    # keep a favorite that is not the nearest.
    on_card: bool = False


@dataclass
class ListingReport:
    path: Path
    listing: Listing
    routes: list[ListingRoute]
    # Anchors with no cached row for this listing at all.
    uncached: list[Anchor]


def listings_path(cache: Path, override: str | Path | None = None) -> Path:
    """Where to look for listings.

    --listings wins. Otherwise, if the route cache happens to also carry a
    listings table, use it — that is what makes
    `--listing X --cache fixtures/demo.sqlite` work on a fresh clone, since
    the fixture holds both tables. Otherwise fall back to the main DB, which
    is the normal split: listings in CASITA_DB_PATH, routes in the cache.
    """
    if override:
        return Path(override)
    if cache.exists() and _has_table(cache, "listings"):
        return cache
    return storage.db_path()


def _has_table(path: Path, table: str) -> bool:
    conn = _read_only(path)
    try:
        return bool(conn.execute("PRAGMA table_info(" + table + ")").fetchall())
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()


def listings_connection(path: Path) -> sqlite3.Connection:
    """Read-only listings connection shaped like storage.connect()'s.

    Deliberately not storage.connect(): that opens read-write and applies
    migrations, which would rewrite whatever database it was pointed at —
    including the committed fixture.
    """
    if not path.exists():
        raise ListingsUnavailable(f"no listings database at {path}")
    conn = _read_only(path)
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("PRAGMA table_info(listings)").fetchall():
            raise ListingsUnavailable(f"{path} has no listings table")
    except sqlite3.DatabaseError as e:
        conn.close()
        raise ListingsUnavailable(f"{path} has no readable listings table ({e})") from e
    return conn


def load_listing(conn: sqlite3.Connection, key: str) -> Listing | None:
    row = conn.execute("SELECT * FROM listings WHERE key=?", (key,)).fetchone()
    return storage._row_to_listing(row) if row else None


def build_listing_report(path: Path, listing: Listing) -> ListingReport:
    """Every cached route from one listing, including the ones the card hides."""
    if listing.lat is None or listing.lng is None:
        raise InspectionError(f"{listing.key} has no coordinates — nothing to route")

    origin = (walk._rnd(listing.lat), walk._rnd(listing.lng))
    cached: dict[tuple[float, float, str], tuple[int, str]] = {}
    for from_lat, from_lng, to_lat, to_lng, mode, source, minutes in _read_rows(path):
        if (walk._rnd(from_lat), walk._rnd(from_lng)) != origin:
            continue
        cached[(walk._rnd(to_lat), walk._rnd(to_lng), mode)] = (minutes, source)

    routes: list[ListingRoute] = []
    uncached: list[Anchor] = []
    for group, group_anchors, _modes in GROUPS:
        found: list[ListingRoute] = []
        for a in group_anchors:
            dest = (walk._rnd(a.lat), walk._rnd(a.lng))
            hit = False
            for mode in ("walk", "drive"):
                row = cached.get((*dest, mode))
                if row is None:
                    continue
                hit = True
                found.append(ListingRoute(group, a, mode, row[0], row[1]))
            if not hit:
                uncached.append(a)
        # The card collapses each group per travel mode — whichever map it was
        # handed. Ask walk for the survivor rather than re-deriving it here, so
        # this column cannot drift from what the page actually renders.
        for mode in ("walk", "drive"):
            same_mode = [r for r in found if r.mode == mode]
            if not same_mode:
                continue
            minutes = {(listing.key, r.anchor.name): r.minutes for r in same_mode}
            chosen = walk.preferred_or_nearest(minutes, listing.key, group_anchors)
            for r in same_mode:
                r.on_card = r.anchor.name == chosen[0].name
        found.sort(key=lambda r: (r.mode, r.minutes))
        routes.extend(found)

    return ListingReport(path=path, listing=listing, routes=routes, uncached=uncached)


# ---------- display helpers (kept here so the CLI stays thin) ----------


def format_rating(a: Anchor) -> str:
    if a.rating is None:
        return "—"
    if a.rating_count is None:
        return f"{a.rating}★"
    return f"{a.rating}★ {a.rating_count}"


def format_minutes(minutes: int | None) -> str:
    return f"{minutes}m" if minutes is not None else "—"


def format_split(stats: AnchorStats) -> str:
    """api-vs-haversine share of the cached rows behind this anchor."""
    if not stats.rows:
        return "—"
    return f"{stats.api}/{stats.haversine}"
