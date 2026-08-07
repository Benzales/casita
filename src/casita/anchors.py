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

It is read-only by construction: it opens the cache with SQLite's `mode=ro`
URI, never calls the Routes API, and never populates a missing route.
"""
import sqlite3
import statistics
from dataclasses import dataclass
from pathlib import Path

from . import walk
from .walk import Anchor


class CacheUnavailable(Exception):
    """The route cache file is missing, or holds no walk_cache table."""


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


def _read_rows(path: Path) -> list[tuple[float, float, str, str, int]]:
    """(to_lat, to_lng, mode, source, minutes) for every cached route."""
    if not path.exists():
        raise CacheUnavailable(f"no route cache at {path}")
    # mode=ro so inspecting a committed fixture can never write to it.
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(walk_cache)")]
        if not columns:
            raise CacheUnavailable(f"{path} has no walk_cache table")
        # Caches older than the drive-time work have no `mode` column;
        # walk._ensure_cache migrates them, but this command is read-only and
        # must not, so read the legacy shape as the walk rows it holds.
        mode = "mode" if "mode" in columns else "'walk'"
        return conn.execute(
            f"SELECT to_lat, to_lng, {mode}, source, minutes FROM walk_cache"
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
    for to_lat, to_lng, mode, source, minutes in rows:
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
