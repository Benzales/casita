"""Walking-time estimates from a listing to named anchors.

Four anchor groups:
  - BEACHES: Baker / China / Ocean / Muir / Stinson — "nearest beach".
  - BAKERIES: Arsicault, b. patisserie, Arizmendi, and the Marin picks.
  - TRAILS: park entrances and trailheads (aliased as PRESIDIO_GATES).
  - SF_CENTER: the Ferry Building — "how far am I from the city?".

Real walking times via Google Routes API (computeRouteMatrix) when
GOOGLE_MAPS_API_KEY is set; falls back to haversine × 1.3 ÷ 4.5 km/h
when the key is missing or the call fails. Results cached in a dedicated
local DB (~/.casita/routes_cache.sqlite, table `walk_cache`) keyed
by rounded lat/lng — re-runs are free, including the publisher daemon's
read-only renders (issue #4).

Each group collapses to one anchor for display and for the ranking brief.
`nearest` is the plain minimum; `preferred_or_nearest` is what callers should
use — it names the favorite for the listing's market (SF or Marin) when that
favorite is close enough that the ranker cannot tell the two apart.

Cached rows record their `source`. An 'api' row is final. A 'haversine' row
is only a straight-line guess, so it is re-fetched once the Routes API is
available — otherwise the first key-less run would freeze that estimate
forever and adding a key later would change nothing.
"""
import math
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent.parent / ".env")


# The two markets this search covers. Preferences are stated per market, so
# anchors carry the markets that prefer them and the selector asks the listing
# which market it is in.
SF = "sf"
MARIN = "marin"


@dataclass(frozen=True)
class Anchor:
    name: str
    short: str
    lat: float
    lng: float
    # Google Maps signals — surfaced on the card so the user can judge the
    # anchor at a glance. None for non-business anchors (trailheads, beaches).
    rating: float | None = None
    rating_count: int | None = None
    # Google Places place_id — drives the maps deep-link to the actual place
    # panel (reviews/hours/photos) rather than a generic search.
    place_id: str | None = None
    # Markets that call this anchor a favorite (see the PREFERENCES block in
    # llm.py). Scoped rather than a plain flag because the policy is scoped:
    # Baker is the SF beach and Muir / Stinson are the Marin ones, so a
    # Sausalito listing must not be handed Baker as its "preferred" beach.
    # Only breaks ties inside a distance bucket — see preferred_or_nearest.
    preferred_in: tuple[str, ...] = ()


# preferred_in marks the beaches the ranking prompt calls out by name, in the
# market it names them for: Baker for SF listings, Muir / Stinson for Marin.
# From Sausalito, Baker is often the closest beach — but it is not the Marin
# favorite, and it does not get to borrow the tie-break that belongs to Muir.
BEACHES: list[Anchor] = [
    Anchor("Baker Beach",   "Baker Beach",   37.7935, -122.4836, place_id="ChIJp_hAi_yGhYARGdXAfU1rPYs", preferred_in=(SF,)),
    Anchor("China Beach",   "China Beach",   37.7895, -122.4910, place_id="ChIJDSFWGgCHhYAR3kcTq2vIdVQ"),
    Anchor("Ocean Beach",   "Ocean Beach",   37.7693, -122.5117, place_id="ChIJY8btaZSHhYAR_GctC494Hoo"),
    Anchor("Muir Beach",    "Muir Beach",    37.8607, -122.5760, place_id="ChIJ7zeudX6FhYARq7-NVf7dhgk", preferred_in=(MARIN,)),
    Anchor("Stinson Beach", "Stinson Beach", 37.9006, -122.6446, place_id="ChIJLZ_NrZKThYARujlCxy63w78", preferred_in=(MARIN,)),
]

BAKERIES: list[Anchor] = [
    # Curated via Places API. SF threshold: ≥4.7★ AND ≥1,500 reviews. Marin
    # threshold: ≥4.5★ AND ≥100 reviews. Bakeries + cafes-with-pastries only.
    # place_id values drive the maps deep-link to the actual place panel.
    # Arsicault is the SF favorite. The prompt states no Marin favorite — the
    # Marin bar is deliberately "don't over-penalize", not a pick — so Marin
    # bakery rows stay on plain nearest rather than inventing one here.
    Anchor("Arsicault Bakery (Inner Richmond)",  "Arsicault",     37.7834, -122.4593, 4.8, 3148, "ChIJJ09d9DmHhYARkrToDt9JCy8", preferred_in=(SF,)),
    # Cinderella dropped — too close to Arsicault and a notch below.
    Anchor("b. patisserie (Lower Pac Heights)",  "b. patisserie", 37.7878, -122.4408, 4.7, 2870, "ChIJ59WgYcmAhYARu5gLD0FVpw4"),
    Anchor("Arizmendi Bakery (Inner Sunset)",    "Arizmendi",     37.7634, -122.4664, 4.7, 1972, "ChIJMdUfNVyHhYAR7pvCohDZC70"),
    # Marin — bakeries with real pastries (croissants) or quality coffee shops
    # that serve them. Bob's Donuts dropped — donuts, not croissants.
    Anchor("Le Marais Bakery (Mill Valley)",     "Le Marais",     37.9039, -122.5419, 4.5,  325, "ChIJM1n1oviRhYARrY83h6TQtSc"),
    Anchor("Madrona Bakery (Mill Valley)",       "Madrona",       37.9059, -122.5495, 4.7,  119, "ChIJt3Lx4LCRhYARWGAHgm0sQJU"),
    Anchor("Equator Coffees (Mill Valley)",      "Equator MV",    37.8817, -122.5244, 4.6,  581, "ChIJ3Qt5gHKQhYAR1lasgUpcLIY"),
    Anchor("Emporio Rulli (Larkspur)",           "Emporio Rulli", 37.9354, -122.5352, 4.6,  409, "ChIJ77I5OniahYAR5ZpjxedUINQ"),
]

# Trail access — using named places (not street corners) so map links land on
# something useful: park entrances and trailheads with reviews/photos.
# No preferred trailhead: the brief names a favorite beach and a favorite
# bakery but is deliberately silent here, so trails stay purely nearest-wins.
TRAILS: list[Anchor] = [
    Anchor("Mountain Lake Park (Inner Richmond entry)", "Mountain Lake Park",
           37.7873, -122.4697, place_id="ChIJqfCTeBiHhYARt_0t7D65SWU"),
    Anchor("Inspiration Point (Presidio)",   "Inspiration Pt",
           37.7922, -122.4584, place_id="ChIJweecq2aHhYARQBcuiGtSqNY"),
    Anchor("Presidio Tunnel Tops",           "Tunnel Tops",
           37.8029, -122.4563, place_id="ChIJXfbP6YmAhYARX1lrFe54-tY"),
    Anchor("Lover's Lane (Presidio entry)",  "Lover's Lane",
           37.7873, -122.4530, place_id="ChIJ0YqOXS2HhYARxXrmOhmY7-Y"),
    Anchor("Dipsea Trailhead (Mill Valley)", "Dipsea Trailhead",
           37.9050, -122.5481, place_id="ChIJcaTo5GuQhYAR2IyBgkDEPPM"),
    Anchor("Tennessee Valley Trailhead",     "Tennessee Valley",
           37.8666, -122.5364, place_id="ChIJgdjluGKFhYARdFab_W53d1I"),
]
PRESIDIO_GATES = TRAILS

# Downtown SF — for Marin listings this is the "how far am I from the city?"
# lever. For SF listings, it's how close to downtown / ferry / BART.
SF_CENTER: list[Anchor] = [
    Anchor("Ferry Building (Embarcadero)", "Ferry Bldg",
           37.7956, -122.3933, place_id="ChIJWTGPjmaAhYARxz6l1hOj92w"),
]

_WALK_SPEED_KMH = 4.5
_GRID_FACTOR = 1.30
_DRIVE_SPEED_KMH = 45.0
_DRIVE_GRID_FACTOR = 1.20
_ROUTES_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"


def _haversine_km(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    R = 6371.0
    dlat = math.radians(b_lat - a_lat)
    dlng = math.radians(b_lng - a_lng)
    s = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(a_lat))
        * math.cos(math.radians(b_lat))
        * math.sin(dlng / 2) ** 2
    )
    return 2 * R * math.asin(math.sqrt(s))


def _haversine_minutes(lat: float, lng: float, anchor: Anchor) -> int:
    km = _haversine_km(lat, lng, anchor.lat, anchor.lng) * _GRID_FACTOR
    return max(1, round((km / _WALK_SPEED_KMH) * 60))


def _haversine_drive_minutes(lat: float, lng: float, anchor: Anchor) -> int:
    km = _haversine_km(lat, lng, anchor.lat, anchor.lng) * _DRIVE_GRID_FACTOR
    return max(1, round((km / _DRIVE_SPEED_KMH) * 60))


# ---------- cache (rounded coords as key) ----------
#
# Lives in a dedicated local DB, NOT the canonical GCS DB. The
# publisher daemon renders via with_db(read_only=True) — anything written
# to the pulled temp copy is discarded, so an in-DB cache re-paid the full
# Routes matrix on every publish (issue #4, ~$200 in 3 days). Route times
# are derived, location-keyed data; local runs are the only Routes consumer.

_DEFAULT_CACHE_DB = Path.home() / ".casita" / "routes_cache.sqlite"
_cache_connection: sqlite3.Connection | None = None
_cache_connection_path: Path | None = None


def _cache_db_path() -> Path:
    return Path(os.environ.get("CASITA_ROUTE_CACHE_DB", str(_DEFAULT_CACHE_DB)))


def _cache_conn() -> sqlite3.Connection:
    global _cache_connection, _cache_connection_path
    path = _cache_db_path()
    if _cache_connection is None or _cache_connection_path != path:
        if _cache_connection is not None:
            _cache_connection.close()
        path.parent.mkdir(parents=True, exist_ok=True)
        _cache_connection = sqlite3.connect(path)
        _cache_connection_path = path
        _ensure_cache(_cache_connection)
    return _cache_connection


def _ensure_cache(conn: sqlite3.Connection) -> None:
    create_sql = """CREATE TABLE IF NOT EXISTS walk_cache (
            from_lat REAL, from_lng REAL,
            to_lat REAL, to_lng REAL,
            mode TEXT NOT NULL DEFAULT 'walk',  -- 'walk' or 'drive'
            minutes INTEGER NOT NULL,
            source TEXT NOT NULL,   -- 'api' or 'haversine'
            ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (from_lat, from_lng, to_lat, to_lng, mode)
        )"""
    conn.execute(create_sql)
    # If table was created before the mode column existed, add it.
    info = conn.execute("PRAGMA table_info(walk_cache)").fetchall()
    cols = [r[1] for r in info]
    if "mode" not in cols:
        conn.execute("ALTER TABLE walk_cache ADD COLUMN mode TEXT NOT NULL DEFAULT 'walk'")
        info = conn.execute("PRAGMA table_info(walk_cache)").fetchall()

    # Older caches may have `mode` as a column but not as part of the primary
    # key, which lets walk and drive rows overwrite each other for the same
    # coordinate pair. Rebuild once into the current schema.
    pk_cols = {r[1] for r in info if r[5]}
    if "mode" not in pk_cols:
        conn.execute("ALTER TABLE walk_cache RENAME TO walk_cache_old")
        conn.execute(create_sql)
        conn.execute(
            """INSERT OR REPLACE INTO walk_cache
               (from_lat, from_lng, to_lat, to_lng, mode, minutes, source, ts)
               SELECT from_lat, from_lng, to_lat, to_lng,
                      COALESCE(mode, 'walk'), minutes, source, ts
               FROM walk_cache_old"""
        )
        conn.execute("DROP TABLE walk_cache_old")
    conn.commit()


def _rnd(x: float) -> float:
    # ~10m grid — good enough to dedupe API calls without losing accuracy.
    return round(x, 4)


def _cache_lookup(
    fl: float, fn: float, tl: float, tn: float,
    mode: str = "walk",
) -> tuple[int, str] | None:
    """Returns (minutes, source) for a cached pair, or None if not cached."""
    row = _cache_conn().execute(
        "SELECT minutes, source FROM walk_cache "
        "WHERE from_lat=? AND from_lng=? AND to_lat=? AND to_lng=? AND mode=?",
        (_rnd(fl), _rnd(fn), _rnd(tl), _rnd(tn), mode),
    ).fetchone()
    return (row[0], row[1]) if row else None


def _cache_get(
    fl: float, fn: float, tl: float, tn: float,
    mode: str = "walk",
) -> int | None:
    row = _cache_lookup(fl, fn, tl, tn, mode)
    return row[0] if row else None


def _cache_put(fl, fn, tl, tn, minutes: int, source: str, mode: str = "walk") -> None:
    _cache_conn().execute(
        "INSERT OR REPLACE INTO walk_cache "
        "(from_lat,from_lng,to_lat,to_lng,mode,minutes,source) VALUES (?,?,?,?,?,?,?)",
        (_rnd(fl), _rnd(fn), _rnd(tl), _rnd(tn), mode, minutes, source),
    )
    _cache_conn().commit()


# ---------- Routes API ----------


def _routes_api_enabled() -> bool:
    return os.environ.get("CASITA_ROUTES_OFFLINE") != "1" and bool(os.environ.get("GOOGLE_MAPS_API_KEY"))


def _needs_api_fetch(cached: tuple[int, str] | None) -> bool:
    """Should this pair be sent to the Routes API?

    Uncached pairs always. Haversine pairs only when the API is available:
    they are straight-line guesses standing in for an answer we could not
    afford or could not reach, and serving one forever means adding a key
    later never improves the number. Rows already sourced from the API are
    never re-fetched, so the upgrade is paid for exactly once.

    Offline (no key, or CASITA_ROUTES_OFFLINE=1) this reduces to the old
    behavior: a haversine row is a cache hit and nothing is fetched.
    """
    if cached is None:
        return True
    return cached[1] != "api" and _routes_api_enabled()


def _call_routes_api(
    origins: list[tuple[float, float]], destinations: list[tuple[float, float]],
    *, mode: str = "walk",
) -> list[list[int | None]]:
    """Returns matrix[i][j] = travel minutes from origins[i] to destinations[j]."""
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
    if not _routes_api_enabled() or not api_key:
        return [[None] * len(destinations) for _ in origins]
    travel_mode = "DRIVE" if mode == "drive" else "WALK"
    body = {
        "origins": [{"waypoint": {"location": {"latLng": {"latitude": la, "longitude": ln}}}} for la, ln in origins],
        "destinations": [{"waypoint": {"location": {"latLng": {"latitude": la, "longitude": ln}}}} for la, ln in destinations],
        "travelMode": travel_mode,
    }
    # No routingPreference: omitting it bills the Essentials SKU instead of
    # traffic-aware Pro — static drive context doesn't need live traffic (#4).
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "originIndex,destinationIndex,duration,condition",
    }
    try:
        r = httpx.post(_ROUTES_URL, json=body, headers=headers, timeout=15)
        r.raise_for_status()
        rows = r.json()
    except Exception as e:
        print(f"  routes api err: {e}")
        return [[None] * len(destinations) for _ in origins]

    out: list[list[int | None]] = [[None] * len(destinations) for _ in origins]
    for entry in rows:
        i = entry.get("originIndex")
        j = entry.get("destinationIndex")
        if i is None or j is None or entry.get("condition") != "ROUTE_EXISTS":
            continue
        dur = entry.get("duration", "")  # e.g. "1234s"
        if dur.endswith("s"):
            try:
                seconds = int(dur[:-1])
                out[i][j] = max(1, round(seconds / 60))
            except ValueError:
                pass
    return out


# ---------- cache filling ----------

# Pairs already sent to the paid API in this process. A pair the API declines
# to answer is written back as 'haversine', which _needs_api_fetch would
# happily queue again — and a single render populates drive times more than
# once (rank_listings and _render_site both ask). Without this, one run pays
# twice for every route the API cannot answer. Such a pair is retried on the
# next run, not this one.
_attempted: set[tuple[str, float, float, float, float]] = set()


def _unique_origins(listings) -> list[tuple[float, float]]:
    """One (lat, lng) per distinct rounded coordinate — the API is billed per
    element, and two listings in the same building are the same origin."""
    origins: list[tuple[float, float]] = []
    seen: set[tuple[float, float]] = set()
    for L in listings:
        if L.lat is None or L.lng is None:
            continue
        key = (_rnd(L.lat), _rnd(L.lng))
        if key not in seen:
            seen.add(key)
            origins.append((L.lat, L.lng))
    return origins


def _fill_cache(origins, anchors, *, mode: str, fallback) -> None:
    """Cache a minutes value for every (origin, anchor) pair that needs one.

    Pairs already answered by the API are skipped; missing pairs, and
    haversine pairs when the API is available, are fetched. Anything the API
    declines to answer falls back to `fallback(lat, lng, anchor)`.
    """
    # Group origins by the exact anchors they still need, so an origin whose
    # row is half 'api' is only billed for the half that isn't.
    groups: dict[tuple[int, ...], list[tuple[float, float]]] = {}
    upgrades = 0
    for fl, fn in origins:
        needed = []
        for j, a in enumerate(anchors):
            cached = _cache_lookup(fl, fn, a.lat, a.lng, mode=mode)
            if not _needs_api_fetch(cached):
                continue
            if _routes_api_enabled():
                pair = (mode, _rnd(fl), _rnd(fn), _rnd(a.lat), _rnd(a.lng))
                if pair in _attempted:
                    continue
                _attempted.add(pair)
            needed.append(j)
            if cached is not None:
                upgrades += 1
        if needed:
            groups.setdefault(tuple(needed), []).append((fl, fn))
    if not groups:
        return

    elements = sum(len(o) * len(need) for need, o in groups.items())
    label = "routes api" if _routes_api_enabled() else "routes fallback"
    suffix = f", {upgrades} upgrading haversine rows" if upgrades else ""
    print(f"  {label} ({mode}): {elements} matrix elements{suffix}")

    for needed, group_origins in groups.items():
        dests = [anchors[j] for j in needed]
        destinations = [(a.lat, a.lng) for a in dests]
        # Routes API caps a call at 25 origins, 25 destinations, 625 elements.
        per_call = max(1, min(25, 625 // len(destinations)))
        for start in range(0, len(group_origins), per_call):
            chunk = group_origins[start:start + per_call]
            matrix = _call_routes_api(chunk, destinations, mode=mode)
            for i, (fl, fn) in enumerate(chunk):
                for j, a in enumerate(dests):
                    mins, source = matrix[i][j], "api"
                    if mins is None:
                        mins, source = fallback(fl, fn, a), "haversine"
                    _cache_put(fl, fn, a.lat, a.lng, mins, source, mode=mode)


def _collect(listings, anchors, *, mode: str) -> dict[tuple[str, str], int]:
    """Read the cache into {(listing.key, anchor.name): minutes}."""
    result: dict[tuple[str, str], int] = {}
    for L in listings:
        if L.lat is None or L.lng is None:
            continue
        for a in anchors:
            m = _cache_get(L.lat, L.lng, a.lat, a.lng, mode=mode)
            if m is not None:
                result[(L.key, a.name)] = m
    return result


# ---------- public ----------


def is_marin(L) -> bool:
    """Mill Valley / Marin side of the bridge — north of 37.84."""
    return L.lat is not None and L.lng is not None and L.lat > 37.84


def market_of(L) -> str:
    """Which market's stated preferences apply to this listing.

    Derived from the same north-of-37.84 test that decides walk-vs-drive
    routing, so an anchor's market can never disagree with the mode the card
    is rendering. A listing without coordinates is never routed at all; it
    falls out as SF and nothing looks at it.
    """
    return MARIN if is_marin(L) else SF


def populate_drive_for_marin(listings) -> dict[tuple[str, str], int]:
    """For Marin listings, compute DRIVE time to every SF anchor (trails,
    beaches, bakeries, SF center). Returns {(listing.key, anchor.name): minutes}.

    Walking 25+ minutes to Baker Beach is nonsensical from Mill Valley — they'd
    drive. This populates the matrix so the renderer can show drive-time rows.
    """
    marin = [L for L in listings if is_marin(L)]
    if not marin:
        return {}

    anchors = BEACHES + BAKERIES + TRAILS + SF_CENTER
    _fill_cache(
        _unique_origins(marin), anchors,
        mode="drive", fallback=_haversine_drive_minutes,
    )
    return _collect(marin, anchors, mode="drive")


def populate_drive_for_bakeries(listings, drive_map=None):
    """Kept for backwards compatibility — summarizes the nearest bakery by
    drive time. New callers should use populate_drive_for_marin directly so
    they get all anchors.

    Pass an already-populated `drive_map` when you have one; that keeps this
    from walking the whole cache a second time in the same render.
    """
    if drive_map is None:
        drive_map = populate_drive_for_marin(listings)
    out: dict[str, tuple[Anchor, int]] = {}
    for L in listings:
        if not is_marin(L):
            continue
        best = preferred_or_nearest(drive_map, L, BAKERIES)
        if best:
            out[L.key] = best
    return out


def populate_for(listings) -> dict[tuple[str, str], int]:
    """Ensure every (listing, anchor) pair has a cached minutes value.

    Returns a dict keyed by (listing.key, anchor.name) → minutes.
    """
    anchors = BEACHES + BAKERIES + PRESIDIO_GATES
    _fill_cache(
        _unique_origins(listings), anchors,
        mode="walk", fallback=_haversine_minutes,
    )
    return _collect(listings, anchors, mode="walk")


def minutes_to(walk_map: dict[tuple[str, str], int], listing_key: str, anchor: Anchor) -> int | None:
    return walk_map.get((listing_key, anchor.name))


def nearest(walk_map: dict[tuple[str, str], int], listing_key: str, anchors: list[Anchor]) -> tuple[Anchor, int] | None:
    best: tuple[Anchor, int] | None = None
    for a in anchors:
        m = walk_map.get((listing_key, a.name))
        if m is None:
            continue
        if best is None or m < best[1]:
            best = (a, m)
    return best


# ---------- distance buckets, and the preference they let us honor ----------
#
# rank._walk_bonus scores travel time in steps, not minutes: "a 5-min walk
# should clearly beat 20-min, but 20 vs 25 is noise." Those steps are the only
# statement anywhere in the codebase about when two travel times are the same
# answer, which makes them the natural — and the only non-arbitrary — margin
# for preferring one anchor over another.
#
# The edges live here rather than in rank.py so that the dependency keeps
# pointing the way it already does (rank imports walk, never the reverse) and
# so this module needs no imports to answer a question about its own distances.
# rank.py owns what a bucket is worth in points; walk.py owns where the
# boundaries fall.
_BUCKET_EDGES = (0, 5, 10, 20)  # minutes past the sweet spot


def distance_bucket(minutes: int | None, *, sweet_spot: int = 10) -> int | None:
    """Which equivalence class a travel time falls in. Lower = closer.

    None means the scale has stopped resolving: either there is no time at
    all, or it is far enough past the sweet spot that the ranker gives up
    grading it. Two None results are not equal — 40 minutes and 100 minutes
    are both "too far", which is not the same as being the same walk.
    """
    if minutes is None:
        return None
    for i, edge in enumerate(_BUCKET_EDGES):
        if minutes <= sweet_spot + edge:
            return i
    return None


def preferred_or_nearest(
    travel_map: dict[tuple[str, str], int],
    listing,
    anchors: list[Anchor],
    *,
    sweet_spot: int = 10,
) -> tuple[Anchor, int] | None:
    """The anchor to name for this group — nearest, unless a favorite ties it.

    The household has favorites (Baker in SF, Muir / Stinson in Marin,
    Arsicault in SF) that plain `nearest` can never surface: one minute in
    China Beach's favor hides Baker from the card, the detail page, and the
    ranking brief alike. So a preferred anchor wins when it lands in the same
    distance bucket as the closest one — a tie the ranker itself already
    scores identically.

    A real distance advantage is never overridden: if the closest anchor sits
    in a strictly better bucket, it stays. Groups with no favorite in this
    listing's market — trails anywhere, bakeries in Marin — behave exactly
    like `nearest`.

    Takes the listing rather than its key because the favorites are stated per
    market and the market comes from the listing's coordinates. Every caller
    already has the listing in hand, and deriving the market here means it
    cannot drift from the walk-vs-drive choice the same caller just made.
    Works on any map keyed by (listing key, anchor name), so drive-routed
    Marin listings get the same treatment against their own favorites.
    """
    market = market_of(listing)
    best = nearest(travel_map, listing.key, anchors)
    if best is None or market in best[0].preferred_in:
        return best
    bucket = distance_bucket(best[1], sweet_spot=sweet_spot)
    if bucket is None:
        # The nearest anchor is already past the last graded step. Nothing out
        # there is "equivalent" in any useful sense, so leave the honest
        # minimum alone rather than naming a favorite twice as far away.
        return best
    ties: list[tuple[Anchor, int]] = []
    for a in anchors:
        m = travel_map.get((listing.key, a.name))
        if market not in a.preferred_in or m is None:
            continue
        if distance_bucket(m, sweet_spot=sweet_spot) == bucket:
            ties.append((a, m))
    # More than one favorite can tie (Muir and Stinson both do, from Marin);
    # the closer favorite gets the row.
    return min(ties, key=lambda t: t[1]) if ties else best
