import asyncio
import sqlite3

import pytest
from click.testing import CliRunner

import casita
from casita import anchors, mcp_server, walk
from casita.rank import ELIMINATED_STATUSES


# Verbs that cost money or move the funnel. None of them may appear in the
# tool surface — that is the whole point of the server.
MUTATING_VERBS = [
    "search", "enrich", "publish", "ingest", "vote", "eliminate",
    "undo", "backfill", "add", "note", "solve", "deploy", "sync", "write",
]


@pytest.fixture
def demo_db(tmp_path, monkeypatch):
    """A throwaway copy of the fixture, wired up the way `casita mcp --db` is."""
    import shutil

    db = tmp_path / "demo.sqlite"
    shutil.copy2(casita.DEMO_FIXTURE, db)
    monkeypatch.setenv("CASITA_DB_PATH", str(db))
    monkeypatch.setenv("CASITA_ROUTE_CACHE_DB", str(db))
    return db


def _first_key(**filters) -> str:
    return mcp_server.list_listings(limit=1, **filters)["listings"][0]["key"]


def test_database_path_prefers_environment_then_demo_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "chosen.sqlite"))
    assert mcp_server.database_path() == tmp_path / "chosen.sqlite"

    monkeypatch.delenv("CASITA_DB_PATH")
    monkeypatch.setattr(mcp_server.storage, "db_path", lambda: tmp_path / "absent.sqlite")
    assert mcp_server.database_path() == mcp_server.DEMO_FIXTURE
    assert mcp_server.is_demo_fixture(mcp_server.database_path())


def test_latest_run_counts_pending_duplicates_without_merging_them(demo_db):
    before = demo_db.read_bytes()

    result = mcp_server.latest_run()

    assert result["pending_duplicates"] >= 0
    assert demo_db.read_bytes() == before  # counted, never merged


def test_read_only_connection_rejects_writes(demo_db):
    with mcp_server.read_only(demo_db) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE listings SET price = 1")


def test_read_only_missing_database_raises_database_unavailable(tmp_path):
    with pytest.raises(anchors.ListingsUnavailable):
        with mcp_server.read_only(tmp_path / "nope.sqlite"):
            pass


def test_read_only_stale_schema_raises_database_unavailable(tmp_path):
    db = tmp_path / "stale.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE listings (key TEXT PRIMARY KEY, price INTEGER)")

    with pytest.raises(anchors.ListingsUnavailable, match="predates columns"):
        with mcp_server.read_only(db):
            pass


def test_list_listings_with_price_ceiling_returns_only_cheaper_listings(demo_db):
    result = mcp_server.list_listings(max_price=5000, limit=100)

    assert result["matched"] > 0
    assert all(L["price"] <= 5000 for L in result["listings"])
    assert result["database"] == str(demo_db)


def test_list_listings_any_dogs_excludes_no_dog_and_small_only_policies(demo_db):
    result = mcp_server.list_listings(dog_policy="any_dogs", limit=200)

    assert result["matched"] > 0
    assert {L["dog_policy"] for L in result["listings"]} <= {"large_ok", "dogs_ok"}


def test_list_listings_active_status_hides_eliminated_leads(demo_db):
    active = mcp_server.list_listings(status="active", limit=500)
    eliminated = mcp_server.list_listings(status="eliminated", limit=500)

    assert eliminated["matched"] > 0
    active_keys = {L["key"] for L in active["listings"]}
    assert active_keys.isdisjoint({L["key"] for L in eliminated["listings"]})
    assert all(L["status"] in ELIMINATED_STATUSES for L in eliminated["listings"])


def test_list_listings_neighborhood_filter_matches_case_insensitively(demo_db):
    result = mcp_server.list_listings(neighborhood="RICHMOND", limit=100)

    assert result["matched"] > 0
    for L in result["listings"]:
        haystack = f"{L['neighborhood'] or ''} {L['address'] or ''}".lower()
        assert "richmond" in haystack


def test_list_listings_limit_caps_rows_without_hiding_the_match_count(demo_db):
    result = mcp_server.list_listings(limit=3)

    assert len(result["listings"]) == 3
    assert result["returned"] == 3
    assert result["matched"] > 3


def test_get_listing_by_key_and_by_source_id_resolve_to_one_listing(demo_db):
    key = _first_key(max_price=6000)
    source_id = key.split(":", 1)[1]

    assert mcp_server.get_listing(key)["key"] == key
    assert mcp_server.get_listing(source_id)["key"] == key


def test_get_listing_unknown_identifier_raises_listing_not_found(demo_db):
    with pytest.raises(mcp_server.ListingNotFound):
        mcp_server.get_listing("definitely-not-a-listing")


def test_get_listing_omits_landlord_phone_and_email(demo_db):
    detail = mcp_server.get_listing(_first_key())

    assert set(detail["contact"]) == {"name", "note", "url"}
    assert "photo_review" in detail and "funnel" in detail


def test_get_listing_description_is_redacted_like_the_public_site(demo_db):
    phone = "415" + "-555" + "-1212"
    with sqlite3.connect(demo_db) as conn:
        key = conn.execute("SELECT key FROM listings WHERE active=1 LIMIT 1").fetchone()[0]
        conn.execute("UPDATE listings SET description = ? WHERE key = ?",
                     (f"Call {phone} to view", key))

    assert mcp_server.get_listing(key)["description"] == "Call [redacted] to view"


def test_listing_routes_returns_cached_minutes_and_their_provenance(demo_db):
    routes = mcp_server.listing_routes("zillow:2093694960")

    assert routes["routes"]
    assert all(r["source"] in {"api", "haversine"} for r in routes["routes"])
    assert all(r["minutes"] > 0 for r in routes["routes"])


def test_listing_routes_marks_only_the_route_the_card_keeps(demo_db):
    routes = mcp_server.listing_routes("zillow:2093694960")

    on_card = routes["on_card"]
    assert 0 < len(on_card) < len(routes["routes"])
    assert on_card == [r for r in routes["routes"] if r["on_card"]]
    # One row per group and mode, and it is the row walk.preferred_or_nearest
    # picks — usually the minimum, but a preferred anchor tied inside a
    # scoring bucket takes it instead.
    assert len({(r["group"], r["mode"]) for r in on_card}) == len(on_card)
    for kept in on_card:
        siblings = [r["minutes"] for r in routes["routes"]
                    if r["group"] == kept["group"] and r["mode"] == kept["mode"]]
        assert walk.distance_bucket(kept["minutes"]) == walk.distance_bucket(min(siblings))


def test_listing_routes_preferred_anchor_inside_a_bucket_is_the_marked_row(demo_db):
    """The marked row is not simply the minimum — this listing proves it."""
    routes = mcp_server.listing_routes("zillow:2103004834")

    beaches = [r for r in routes["routes"] if r["group"] == "beaches"]
    marked = [r for r in beaches if r["on_card"]]

    assert [(r["anchor"], r["minutes"]) for r in marked] == [("Baker Beach", 19)]
    # China Beach is two minutes closer and still loses the row.
    assert min(r["minutes"] for r in beaches) == 17


def test_listing_routes_matches_the_anchors_listing_command(demo_db):
    """The MCP view and `casita anchors --listing` are the same report.

    Compares which rows are marked, not just how many exist: the two views
    would still agree on counts if only one of them had been taught the
    preference rule.
    """
    key = "zillow:2103004834"
    routes = mcp_server.listing_routes(key)

    conn = anchors.listings_connection(demo_db)
    try:
        listing = anchors.load_listing(conn, key)
    finally:
        conn.close()
    report = anchors.build_listing_report(demo_db, listing)

    assert len(routes["routes"]) == len(report.routes)
    assert routes["uncached"] == [a.short for a in report.uncached]
    assert [(r["anchor"], r["mode"], r["minutes"]) for r in routes["on_card"]] == \
        [(r.anchor.short, r.mode, r.minutes) for r in report.routes if r.on_card]


def test_listing_routes_without_coordinates_explains_the_empty_answer(demo_db):
    with sqlite3.connect(demo_db) as conn:
        key = conn.execute("SELECT key FROM listings WHERE active=1 LIMIT 1").fetchone()[0]
        conn.execute("UPDATE listings SET lat = NULL, lng = NULL WHERE key = ?", (key,))

    routes = mcp_server.listing_routes(key)

    assert routes["routes"] == []
    assert "no coordinates" in routes["note"]


def test_route_anchors_matches_the_anchors_command_report(demo_db):
    result = mcp_server.route_anchors()
    report = anchors.build_report(demo_db)

    assert len(result["anchors"]) == len(report.entries)
    assert result["total_cached_rows"] == report.total_rows
    assert {a["group"] for a in result["anchors"]} == {e.group for e in report.entries}


def test_listing_history_reports_votes_and_omits_raw_message_bodies(demo_db):
    with sqlite3.connect(demo_db) as conn:
        key = conn.execute(
            "SELECT listing_key FROM votes GROUP BY listing_key LIMIT 1"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO interactions (listing_key, direction, channel, sender, body) "
            "VALUES (?, 'in', 'text', 'Leasing Office', ?)",
            (key, "SECRET BODY that must not leave the database"),
        )

    history = mcp_server.listing_history(key)

    assert history["votes"]
    assert history["messages"] == [{
        "direction": "in", "channel": "text",
        "sender": "Leasing Office", "at": history["messages"][0]["at"],
    }]
    assert "SECRET BODY" not in str(history)


def test_latest_run_reports_freshness_and_inventory(demo_db):
    result = mcp_server.latest_run()

    assert result["latest_run"]["total_seen"] > 0
    assert result["active_listings"] > 100
    assert result["ranked_listings"] <= result["active_listings"]
    assert sum(result["by_source"].values()) == result["active_listings"]
    assert result["is_demo_fixture"] is False  # a tmp copy, not the committed file


def test_every_tool_call_leaves_the_database_unmodified(demo_db):
    key = _first_key()
    before = demo_db.read_bytes()

    mcp_server.list_listings(limit=50)
    mcp_server.get_listing(key)
    mcp_server.listing_routes(key)
    mcp_server.listing_history(key)
    mcp_server.route_anchors()
    mcp_server.latest_run()

    assert demo_db.read_bytes() == before


def test_build_server_registers_every_tool_as_read_only(demo_db):
    tools = asyncio.run(mcp_server.build_server().list_tools())

    assert {t.name for t in tools} == {fn.__name__ for fn in mcp_server.TOOLS}
    assert all(t.annotations.read_only_hint for t in tools)
    assert all(t.annotations.destructive_hint is False for t in tools)
    assert all(t.description for t in tools)


def test_build_server_exposes_no_mutating_verb(demo_db):
    tools = asyncio.run(mcp_server.build_server().list_tools())

    for verb in MUTATING_VERBS:
        assert not any(verb in t.name for t in tools), f"{verb} is reachable over MCP"


def test_build_server_tool_schemas_describe_their_filters(demo_db):
    tools = {t.name: t for t in asyncio.run(mcp_server.build_server().list_tools())}

    schema = tools["list_listings"].input_schema
    assert {"max_price", "min_beds", "dog_policy", "status"} <= set(schema["properties"])
    assert schema.get("required", []) == []
    assert tools["get_listing"].input_schema["required"] == ["listing"]


def test_calling_a_tool_through_the_server_returns_listing_content(demo_db):
    server = mcp_server.build_server()

    result = asyncio.run(server.call_tool("list_listings", {"max_price": 5000, "limit": 2}))

    assert result.is_error is False
    assert "listings" in result.content[0].text


def test_mcp_command_list_tools_prints_the_read_only_surface(demo_db):
    result = CliRunner().invoke(casita.cli, ["mcp", "--list-tools", "--db", str(demo_db)])

    assert result.exit_code == 0
    assert "list_listings" in result.output
    assert "MUTATES" not in result.output
    assert "6 tools" in result.output
