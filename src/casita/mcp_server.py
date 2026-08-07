"""Read-only MCP tools over the casita database (`casita mcp`).

The search produces more state than the CLI comfortably exposes: a ranked
listing table, a photo review, a funnel status, a vote history, and a route
cache. Answering "what is still under six thousand with a yard" or "why is
this one ranked first" meant remembering which verb and which flag. This
module speaks the Model Context Protocol on stdio instead, so an MCP client
(Claude Code, Claude Desktop) can ask in a sentence.

**Every tool here reads. None of them write.** No scraping, no enrichment,
no publishing, no votes, no eliminations. That is the whole design decision:
a chat client turns one sentence into a tool call, and the mutating verbs
either cost money (Routes, Gemini, Firebase) or move the funnel forward in a
way that is hard to notice and easy to repeat. The read-only half is the
half worth handing to a model; the half that spends money stays behind a
typed command.

The rule is enforced structurally rather than by convention:

  - every database is opened through `anchors.listings_connection`, a
    `file:...?mode=ro` SQLite URI, so a stray INSERT raises instead of
    landing
  - `storage.connect()` is never used — it runs `CREATE TABLE` and the
    column migrations, which are writes
  - each tool is registered with `read_only_hint=True` so a client can see
    the promise without reading this file

Route joining is `anchors.build_listing_report`, the same code behind
`casita anchors --listing`, so the two views of a listing's routes cannot
drift apart.

It is also credentials-free. With no `casita.db` yet, the tools answer from
the committed demo fixture, so `casita mcp` is useful on a fresh clone.
"""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import anchors, dedup, listing_page, storage
from .models import Listing
from .rank import ELIMINATED_STATUSES, rank

# The packaged fixture, and the repo copy `make check` keeps byte-identical to
# it. Either one means the answer describes sample data, not a real search.
DEMO_FIXTURE = Path(__file__).parent / "fixtures" / "demo.sqlite"
_FIXTURE_COPIES = (DEMO_FIXTURE, Path(__file__).parent.parent.parent / "fixtures" / "demo.sqlite")

# Columns added by storage._migrate. We deliberately do not run migrations
# (they write), so a database older than the current schema is reported
# rather than half-read.
_REQUIRED_COLUMNS = frozenset({"llm_rank", "llm_severity", "dog_policy", "visual_summary"})

# How much listing prose to hand back. Enough to judge a place, short enough
# that twenty of them still fit in a client's context.
_DESCRIPTION_LIMIT = 1200


class ListingNotFound(anchors.InspectionError):
    """No listing matched the identifier the caller passed."""


class MCPUnavailable(Exception):
    """The optional `mcp` SDK is not installed."""


# ---------- where the data lives ----------


def database_path() -> Path:
    """Listings DB: `$CASITA_DB_PATH`, then `./casita.db`, then the fixture.

    The fixture fallback is what makes this server answerable on a fresh
    clone. An explicit `$CASITA_DB_PATH` is never second-guessed — if the
    caller named a file, a missing file is an error, not a reason to
    silently answer about somewhere else.
    """
    if os.environ.get("CASITA_DB_PATH"):
        return Path(os.environ["CASITA_DB_PATH"])
    default = storage.db_path()
    return default if default.exists() else DEMO_FIXTURE


def route_cache_path() -> Path:
    """Route cache: `$CASITA_ROUTE_CACHE_DB`, then `~/.casita/routes_cache.sqlite`.

    Falls back to the listings database when that has no routes in it, since
    the demo fixture carries `walk_cache` and `listings` in one file. This is
    `anchors.listings_path` run in the other direction: that command starts
    from a cache and looks for listings, this server starts from listings and
    looks for a cache.
    """
    cache = anchors.cache_path()
    if cache.exists() and anchors._has_table(cache, "walk_cache"):
        return cache
    return database_path()


def is_demo_fixture(path: Path) -> bool:
    """Whether `path` is the committed sample data rather than a real search."""
    resolved = path.resolve()
    return any(resolved == copy.resolve() for copy in _FIXTURE_COPIES)


@contextmanager
def read_only(path: Path):
    """Open the listings database for reading only, and close it after.

    `anchors.listings_connection` does the `mode=ro` open and the
    missing-table check; the extra check here is for columns rather than
    tables. Every tool reads rows through `storage._row_to_listing`, which
    assumes the migrated schema, and this server must never run the
    migrations that would supply it — they write.
    """
    conn = anchors.listings_connection(path)
    try:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
        missing = _REQUIRED_COLUMNS - columns
        if missing:
            raise anchors.ListingsUnavailable(
                f"{path} predates columns {sorted(missing)} — run `casita show` "
                f"once to migrate it, then retry"
            )
        yield conn
    finally:
        conn.close()


def _resolve(conn: sqlite3.Connection, listing: str) -> str:
    key = storage.lookup_listing_key(conn, listing)
    if key is None:
        raise ListingNotFound(
            f"no listing matches {listing!r} — pass a key like 'zillow:63095237', "
            f"a listing-page slug, or the trailing source id"
        )
    return key


# ---------- row shaping ----------


def _summary(L: Listing, status: str | None, votes: int) -> dict:
    return {
        "key": L.key,
        "source": L.source,
        "address": L.address,
        "neighborhood": L.hood,
        "price": L.price,
        "beds": L.beds,
        "baths": L.baths,
        "sqft": L.sqft,
        "dog_policy": L.dog_policy,
        "has_yard": L.has_yard,
        "laundry": L.laundry,
        "parking": L.parking,
        "llm_rank": L.llm_rank,
        "llm_severity": L.llm_severity,
        "llm_reason": L.llm_reason,
        "status": status,
        "votes": votes,
        "url": L.url or None,
    }


def _route(r: "anchors.ListingRoute") -> dict:
    return {
        "group": r.group,
        "anchor": r.anchor.short,
        "name": r.anchor.name,
        "mode": r.mode,
        "minutes": r.minutes,
        "source": r.source,
        "on_card": r.on_card,
    }


def _redacted(text: str | None) -> str | None:
    """Scrub contact details out of prose, then cap the length.

    `listing_page._scrub` is the same redaction the published site applies:
    phone numbers and email addresses become `[redacted]`. Landlord contact
    details stay in the database for the CLI; they do not travel to an MCP
    client.
    """
    text = listing_page._scrub(text)
    if text and len(text) > _DESCRIPTION_LIMIT:
        return text[:_DESCRIPTION_LIMIT].rstrip() + "…"
    return text


ANY_DOGS = "any_dogs"


def _dog_clause(dog_policy: str) -> tuple[str, list]:
    if dog_policy == ANY_DOGS:
        return " AND l.dog_policy IN ('large_ok','dogs_ok')", []
    return " AND l.dog_policy = ?", [dog_policy]


# ---------- the tools ----------


def list_listings(
    max_price: int | None = None,
    min_price: int | None = None,
    min_beds: float | None = None,
    dog_policy: str | None = None,
    has_yard: bool | None = None,
    neighborhood: str | None = None,
    status: str = "active",
    max_rank: int | None = None,
    limit: int = 20,
) -> dict:
    """List rental listings in review order — the same order the review site uses.

    Review order is not price order: listings in the active funnel come
    first, then up-voted favorites, then the LLM ranking, then unranked new
    arrivals, then filtered ones, with eliminated leads at the bottom.

    Filters (all optional, all combined with AND):
      max_price / min_price: monthly rent in whole dollars.
      min_beds: minimum bedroom count; 2.5 and similar half-values occur.
      dog_policy: one of "large_ok", "dogs_ok", "small_only", "no_dogs" for
        an exact match, or "any_dogs" for anything a large dog can live in
        (large_ok or dogs_ok).
      has_yard: true for listings with private outdoor space.
      neighborhood: case-insensitive substring, matched against the resolved
        neighborhood and the address (e.g. "richmond", "mill valley").
      status: "active" (default — excludes declined and passed leads),
        "eliminated" (only those), or "all".
      max_rank: keep only listings whose llm_rank is at most this. Rank 1 is
        the best fit; unranked listings are dropped by this filter.
      limit: how many to return after ordering (default 20).

    Returns the filtered count, the returned rows, and the database read.
    """
    where = "WHERE l.active = 1"
    args: list = []
    if max_price is not None:
        where += " AND l.price IS NOT NULL AND l.price <= ?"
        args.append(max_price)
    if min_price is not None:
        where += " AND l.price IS NOT NULL AND l.price >= ?"
        args.append(min_price)
    if min_beds is not None:
        where += " AND l.beds IS NOT NULL AND l.beds >= ?"
        args.append(min_beds)
    if dog_policy:
        clause, extra = _dog_clause(dog_policy)
        where += clause
        args.extend(extra)
    if has_yard is not None:
        where += " AND COALESCE(l.has_yard, 0) = ?"
        args.append(int(has_yard))
    if neighborhood:
        where += (" AND (LOWER(COALESCE(l.neighborhood_resolved, l.neighborhood, '')) LIKE ?"
                  " OR LOWER(COALESCE(l.address, '')) LIKE ?)")
        pattern = f"%{neighborhood.lower()}%"
        args.extend([pattern, pattern])
    eliminated = ",".join(f"'{s}'" for s in sorted(ELIMINATED_STATUSES))
    if status == "active":
        where += f" AND (s.status IS NULL OR s.status NOT IN ({eliminated}))"
    elif status == "eliminated":
        where += f" AND s.status IN ({eliminated})"
    if max_rank is not None:
        where += " AND l.llm_rank IS NOT NULL AND l.llm_rank <= ?"
        args.append(max_rank)

    path = database_path()
    with read_only(path) as conn:
        rows = conn.execute(
            "SELECT l.*, s.status AS funnel_status FROM listings l "
            "LEFT JOIN listing_status s ON s.listing_key = l.key " + where,
            args,
        ).fetchall()
        statuses = {r["key"]: r["funnel_status"] for r in rows}
        votes = storage.vote_scores(conn)
        listings = [storage._row_to_listing(r) for r in rows]

    ordered = rank(listings, status_map=statuses, vote_scores=votes)
    return {
        "database": str(path),
        "matched": len(ordered),
        "returned": min(limit, len(ordered)),
        "listings": [
            _summary(L, statuses.get(L.key), votes.get(L.key, 0))
            for L in ordered[:limit]
        ],
    }


def get_listing(listing: str) -> dict:
    """Everything known about one listing: facts, photo review, funnel state.

    `listing` accepts a listing key ("zillow:63095237"), a review-site slug
    ("inner-richmond-63095237-a1b2c3"), or just the trailing source id.

    Includes the scraped facts, the ranker's verdict and one-line reason,
    Gemini's read of the photos (light, view, condition, outdoor space), the
    funnel status and next action, and the vote tally. Landlord phone
    numbers and email addresses are not returned and free text is redacted
    the same way the published site redacts it — use the CLI for those.
    """
    path = database_path()
    with read_only(path) as conn:
        key = _resolve(conn, listing)
        row = conn.execute("SELECT * FROM listings WHERE key = ?", (key,)).fetchone()
        L = storage._row_to_listing(row)
        status = storage.status_for(conn, key)
        conversation = storage.conversation_state(conn, key)
        votes = storage.vote_scores(conn).get(key, 0)
        detail = _summary(L, status["status"] if status else None, votes)

    detail.update({
        "database": str(path),
        "title": L.title,
        "description": _redacted(L.description),
        "yard_note": L.yard_note,
        "pets_allowed": L.pets_allowed,
        "lat": L.lat,
        "lng": L.lng,
        "first_seen": str(row["first_seen"]) if row["first_seen"] else None,
        "last_seen": str(row["last_seen"]) if row["last_seen"] else None,
        "photo_count": len(L.photos),
        "photo_review": {
            "light": L.light_quality,
            "view": L.view_quality,
            "condition": L.condition_quality,
            "outdoor_visible": L.outdoor_visible,
            "other_visible": L.other_visible,
            "summary": L.visual_summary,
        },
        "contact": {
            "name": L.contact_name,
            "note": L.contact_note,
            "url": L.contact_url,
        },
        "funnel": {
            "status": status["status"] if status else None,
            "note": _redacted(status["status_note"]) if status else None,
            "viewing_at": status["viewing_at"] if status else None,
            "next_action": conversation["next_action"] if conversation else None,
            "interaction_count": conversation["interaction_count"] if conversation else 0,
        },
    })
    return detail


def listing_routes(listing: str) -> dict:
    """Cached travel times from one listing to the curated anchors.

    Anchors are the places every listing is routed to: beaches, bakeries,
    trailheads, and the Ferry Building. This reads the route cache only — it
    never calls the paid Google Routes API, so an uncached anchor comes back
    in `uncached` rather than as a charge.

    `source` is "api" for a real Routes answer and "haversine" for the
    straight-line fallback, which is worth knowing before trusting a number.
    `on_card` marks the one route per group and mode that survives
    `walk.preferred_or_nearest` — the review card shows those and drops the
    rest, so a listing with eighteen cached distances renders as three rows.
    The dropped ones are where "21 min to a trail" turns out to mean one
    trailhead out of six, or where the beach on the card is the preferred
    Baker rather than the China Beach that is two minutes closer. `on_card`
    is therefore not always the group minimum, and reading it as one will
    disagree with the card.
    """
    db = database_path()
    with read_only(db) as conn:
        key = _resolve(conn, listing)
        L = anchors.load_listing(conn, key)
    if L.lat is None or L.lng is None:
        return {
            "listing": key,
            "address": L.address,
            "note": "listing has no coordinates, so it is never routed",
            "routes": [],
            "uncached": [],
        }

    cache = route_cache_path()
    report = anchors.build_listing_report(cache, L)
    return {
        "listing": key,
        "address": L.address,
        "route_cache": str(cache),
        "on_card": [_route(r) for r in report.routes if r.on_card],
        "routes": [_route(r) for r in report.routes],
        "uncached": [a.short for a in report.uncached],
    }


def route_anchors() -> dict:
    """The curated route anchors and what the route cache holds for each.

    One row per anchor: which group it belongs to (beaches, bakeries,
    trails, sf center), its Google rating when it has one, which travel
    modes are routed to it, how many cached route rows point at it, the
    median cached minutes per mode, and how many of those rows are real
    Routes answers versus haversine fallback. This is the same report
    `casita anchors` prints.

    Useful for "which anchors am I actually being measured against" and for
    spotting an anchor whose numbers are all straight-line guesses.
    """
    path = route_cache_path()
    report = anchors.build_report(path)
    return {
        "route_cache": str(report.path),
        "total_cached_rows": report.total_rows,
        "retired_destinations": report.retired_destinations,
        "anchors": [
            {
                "group": e.group,
                "anchor": e.anchor.short,
                "name": e.anchor.name,
                "rating": e.anchor.rating,
                "rating_count": e.anchor.rating_count,
                "has_place_id": bool(e.anchor.place_id),
                "routed_modes": list(e.modes),
                "cached_rows": e.stats.rows,
                "median_walk_minutes": e.stats.median_walk,
                "median_drive_minutes": e.stats.median_drive,
                "api_rows": e.stats.api,
                "haversine_rows": e.stats.haversine,
            }
            for e in report.entries
        ],
    }


def listing_history(listing: str) -> dict:
    """The decision trail for one listing: votes, funnel changes, messages.

    Answers "when did we pass on this and why" and "who up-voted it".
    Returns every vote with its reason, the recorded actions log, and a
    timeline of landlord messages reduced to direction, sender, timestamp,
    and the extracted one-line summary — the raw message bodies stay in the
    database.
    """
    path = database_path()
    with read_only(path) as conn:
        key = _resolve(conn, listing)
        votes = [
            {
                "voter": r["voter"],
                "direction": r["direction"],
                "reason": _redacted(r["reason"]),
                "at": str(r["ts"]),
            }
            for r in conn.execute(
                "SELECT voter, direction, reason, ts FROM votes "
                "WHERE listing_key = ? ORDER BY ts",
                (key,),
            )
        ]
        actions = [
            {
                "kind": r["kind"],
                "voter": r["voter"],
                "at": str(r["ts"]),
                "undone": bool(r["undone"]),
            }
            for r in conn.execute(
                "SELECT kind, voter, ts, undone FROM actions "
                "WHERE listing_key = ? ORDER BY ts",
                (key,),
            )
        ]
        conversation = storage.conversation_state(conn, key)
        messages = [
            {
                "direction": r["direction"],
                "channel": r["channel"],
                "sender": r["sender"],
                "at": str(r["ts"]),
            }
            for r in storage.interactions_for(conn, key)
        ]
        status = storage.status_for(conn, key)
    return {
        "listing": key,
        "database": str(path),
        "net_votes": sum(1 if v["direction"] == "up" else -1 for v in votes),
        "votes": votes,
        "actions": actions,
        "messages": messages,
        "status": {
            "status": status["status"] if status else None,
            "note": _redacted(status["status_note"]) if status else None,
            "updated_at": str(status["updated_at"]) if status else None,
        },
        "next_action": conversation["next_action"] if conversation else None,
    }


def latest_run() -> dict:
    """When the search last ran, and what the database holds right now.

    Returns the most recent run (start, finish, listings seen, new
    listings), plus the current inventory: active listings, how many carry
    an LLM rank, the split by source, and the split by funnel status. Start
    here to find out whether the data is fresh enough to trust.

    `pending_duplicates` counts the same property still listed twice across
    sources. It is a count, not a merge — merging is `casita dedup`, which
    writes, and so is not reachable from here.
    """
    path = database_path()
    with read_only(path) as conn:
        run = storage.latest_run(conn)
        pending = dedup.pending_duplicates(storage.active_listings(conn))
        active = conn.execute(
            "SELECT COUNT(*) FROM listings WHERE active = 1"
        ).fetchone()[0]
        ranked = conn.execute(
            "SELECT COUNT(*) FROM listings WHERE active = 1 AND llm_rank IS NOT NULL"
        ).fetchone()[0]
        by_source = {
            r["source"]: r["n"]
            for r in conn.execute(
                "SELECT source, COUNT(*) AS n FROM listings WHERE active = 1 "
                "GROUP BY source ORDER BY n DESC"
            )
        }
        by_status = {
            r["status"]: r["n"]
            for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM listing_status "
                "GROUP BY status ORDER BY n DESC"
            )
        }
    return {
        "database": str(path),
        "is_demo_fixture": is_demo_fixture(path),
        "route_cache": str(route_cache_path()),
        "latest_run": None if run is None else {
            "id": run["id"],
            "started_at": str(run["started_at"]),
            "finished_at": str(run["finished_at"]) if run["finished_at"] else None,
            "total_seen": run["total_seen"],
            "new_count": run["new_count"],
        },
        "active_listings": active,
        "ranked_listings": ranked,
        "pending_duplicates": pending,
        "by_source": by_source,
        "by_funnel_status": by_status,
    }


# The whole tool surface. Read-only by construction — nothing that scrapes,
# enriches, publishes, votes, eliminates, ingests, or undoes belongs here.
TOOLS = [
    list_listings,
    get_listing,
    listing_routes,
    listing_history,
    route_anchors,
    latest_run,
]

INSTRUCTIONS = """\
Read-only access to a personal rental search: scraped listings, an LLM
ranking, Gemini's read of the listing photos, a lightweight funnel status,
a vote history, and a cache of walking and driving times to curated
anchors (beaches, bakeries, trailheads, the Ferry Building).

Start with latest_run to see how fresh the data is and whether it is the
committed demo fixture. Use list_listings to filter and get_listing for one
place in full. None of these tools change anything: searching, enriching,
ranking, voting, and publishing all stay in the casita CLI.\
"""


# ---------- server assembly ----------


def _version() -> str:
    """Package version, for the client's server-info line."""
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("casita")
    except PackageNotFoundError:  # pragma: no cover - running from a source tree
        return "0.0.0"


def build_server():
    """Register every tool on an MCPServer, annotated as read-only.

    `read_only_hint` is the machine-readable half of the promise the module
    docstring makes; `mode=ro` connections are the half that enforces it.
    """
    try:
        from mcp.server import MCPServer
        from mcp.types import ToolAnnotations
    except ModuleNotFoundError as e:  # pragma: no cover - depends on install extras
        raise MCPUnavailable(
            "the MCP SDK is not installed — run `uv sync --extra mcp` "
            "(or `pip install 'casita[mcp]'`) and retry"
        ) from e

    server = MCPServer(name="casita", instructions=INSTRUCTIONS, version=_version())
    annotations = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    for fn in TOOLS:
        server.add_tool(fn, annotations=annotations)
    return server


def serve(transport: str = "stdio") -> None:
    """Run the server. Blocks until the client disconnects."""
    build_server().run(transport)
