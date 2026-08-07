import sqlite3

import pytest
from click.testing import CliRunner

import casita
from casita import anchors, storage, walk
from casita.models import Listing


def _seed_cache(path, rows):
    """rows: (to_lat, to_lng, mode, source, minutes) — origins are synthetic."""
    with sqlite3.connect(path) as conn:
        walk._ensure_cache(conn)
        for i, (to_lat, to_lng, mode, source, minutes) in enumerate(rows):
            conn.execute(
                "INSERT OR REPLACE INTO walk_cache "
                "(from_lat, from_lng, to_lat, to_lng, mode, minutes, source) "
                "VALUES (?,?,?,?,?,?,?)",
                (37.0 + i / 1000, -122.0, walk._rnd(to_lat), walk._rnd(to_lng),
                 mode, minutes, source),
            )
        conn.commit()


def test_build_report_with_seeded_cache_returns_per_anchor_stats(tmp_path):
    db = tmp_path / "routes.sqlite"
    baker = walk.BEACHES[0]
    _seed_cache(db, [
        (baker.lat, baker.lng, "walk", "api", 10),
        (baker.lat, baker.lng, "walk", "api", 20),
        (baker.lat, baker.lng, "walk", "haversine", 30),
        (baker.lat, baker.lng, "drive", "api", 5),
    ])

    report = anchors.build_report(db)
    by_short = {e.anchor.short: e for e in report.entries}

    assert len(report.entries) == 19
    assert report.total_rows == 4
    assert report.retired_destinations == 0
    stats = by_short["Baker Beach"].stats
    assert (stats.rows, stats.api, stats.haversine) == (4, 3, 1)
    assert stats.median_walk == 20
    assert stats.median_drive == 5
    assert by_short["Ocean Beach"].stats.rows == 0


def test_build_report_unknown_destination_counts_as_retired(tmp_path):
    db = tmp_path / "routes.sqlite"
    _seed_cache(db, [(37.1234, -122.4321, "walk", "api", 42)])

    report = anchors.build_report(db)

    assert report.retired_destinations == 1
    assert all(e.stats.rows == 0 for e in report.entries)


def test_build_report_legacy_cache_without_mode_column_reads_as_walk(tmp_path):
    """Caches predating the drive work have no `mode` column. walk._ensure_cache
    migrates them; this command is read-only, so it reads the legacy shape
    instead of reporting the table as unreadable.
    """
    db = tmp_path / "legacy.sqlite"
    baker = walk.BEACHES[0]
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE TABLE walk_cache (
                from_lat REAL, from_lng REAL,
                to_lat REAL, to_lng REAL,
                minutes INTEGER NOT NULL,
                source TEXT NOT NULL,
                ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (from_lat, from_lng, to_lat, to_lng)
            )"""
        )
        conn.execute(
            "INSERT INTO walk_cache (from_lat, from_lng, to_lat, to_lng, minutes, source) "
            "VALUES (?,?,?,?,?,?)",
            (37.0, -122.0, walk._rnd(baker.lat), walk._rnd(baker.lng), 12, "api"),
        )
        conn.commit()

    report = anchors.build_report(db)
    stats = {e.anchor.short: e.stats for e in report.entries}["Baker Beach"]

    assert report.total_rows == 1
    assert stats.median_walk == 12
    assert stats.median_drive is None
    assert (stats.rows, stats.api) == (1, 1)


def test_anchors_command_legacy_cache_renders_table(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE TABLE walk_cache (
                from_lat REAL, from_lng REAL,
                to_lat REAL, to_lng REAL,
                minutes INTEGER NOT NULL,
                source TEXT NOT NULL,
                ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (from_lat, from_lng, to_lat, to_lng)
            )"""
        )
        conn.commit()

    result = CliRunner().invoke(casita.cli, ["anchors", "--cache", str(db)])

    assert result.exit_code == 0
    assert "Baker Beach" in result.output
    assert "no readable walk_cache" not in result.output


def test_build_report_missing_cache_raises_cache_unavailable(tmp_path):
    with pytest.raises(anchors.CacheUnavailable):
        anchors.build_report(tmp_path / "nope.sqlite")


def test_build_report_cache_without_table_raises_cache_unavailable(tmp_path):
    db = tmp_path / "empty.sqlite"
    sqlite3.connect(db).close()

    with pytest.raises(anchors.CacheUnavailable):
        anchors.build_report(db)


def test_build_report_reading_cache_leaves_file_unmodified(tmp_path):
    db = tmp_path / "routes.sqlite"
    baker = walk.BEACHES[0]
    _seed_cache(db, [(baker.lat, baker.lng, "walk", "api", 10)])
    before = db.read_bytes()

    anchors.build_report(db)

    assert db.read_bytes() == before


DEMO_LISTING_SLUG = "central-richmond-2103004834"
DEMO_LISTING_KEY = "zillow:2103004834"


def _seed_listing(path, *, key="zillow:1", lat=37.78, lng=-122.46, address="1 Demo St"):
    with sqlite3.connect(path) as conn:
        conn.executescript(storage.SCHEMA)
        storage._migrate(conn)  # same shape a real DB has after storage.connect()
        conn.execute(
            "INSERT INTO listings (key, source, source_id, url, title, address, "
            "neighborhood, lat, lng, first_seen, last_seen, active) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
            (key, "zillow", key.split(":")[1], "", "Demo", address, "demo", lat, lng,
             "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
        conn.commit()


def test_build_listing_report_marks_the_card_row_per_group_and_mode(tmp_path):
    db = tmp_path / "routes.sqlite"
    lat, lng = 37.78, -122.46
    china, baker = walk.BEACHES[1], walk.BEACHES[0]
    trail = walk.TRAILS[0]
    _seed_cache(db, [])
    with sqlite3.connect(db) as conn:
        for anchor, mode, minutes, source in [
            (china, "walk", 17, "api"),
            (baker, "walk", 19, "api"),
            (trail, "walk", 21, "haversine"),
            (baker, "drive", 8, "api"),
        ]:
            conn.execute(
                "INSERT OR REPLACE INTO walk_cache "
                "(from_lat, from_lng, to_lat, to_lng, mode, minutes, source) "
                "VALUES (?,?,?,?,?,?,?)",
                (walk._rnd(lat), walk._rnd(lng), walk._rnd(anchor.lat),
                 walk._rnd(anchor.lng), mode, minutes, source),
            )
        conn.commit()

    L = Listing(source="zillow", source_id="1", url="", lat=lat, lng=lng)
    report = anchors.build_listing_report(db, L)
    on_card = {(r.group, r.mode): r.anchor.short for r in report.routes if r.on_card}

    assert len(report.routes) == 4
    # China is 2 minutes closer, which lands in the same scoring bucket as
    # Baker — so the preferred beach takes the row and China is the collapse.
    assert on_card[("beaches", "walk")] == "Baker Beach"
    assert on_card[("beaches", "drive")] == "Baker Beach"
    assert on_card[("trails", "walk")] == "Mountain Lake Park"
    assert [r.anchor.short for r in report.routes if not r.on_card] == ["China Beach"]
    assert walk.SF_CENTER[0] in report.uncached


def test_build_listing_report_without_cached_rows_returns_empty_routes(tmp_path):
    db = tmp_path / "routes.sqlite"
    _seed_cache(db, [])

    L = Listing(source="zillow", source_id="1", url="", lat=37.78, lng=-122.46)
    report = anchors.build_listing_report(db, L)

    assert report.routes == []
    assert len(report.uncached) == 19


def test_build_listing_report_without_coordinates_raises_inspection_error(tmp_path):
    db = tmp_path / "routes.sqlite"
    _seed_cache(db, [])

    with pytest.raises(anchors.InspectionError):
        anchors.build_listing_report(db, Listing(source="zillow", source_id="1", url=""))


def test_listings_path_prefers_override_then_cache_then_main_db(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_DB_PATH", str(tmp_path / "main.sqlite"))
    combined = tmp_path / "combined.sqlite"
    _seed_listing(combined)
    routes_only = tmp_path / "routes.sqlite"
    _seed_cache(routes_only, [])

    assert anchors.listings_path(combined, tmp_path / "flag.sqlite") == tmp_path / "flag.sqlite"
    assert anchors.listings_path(combined) == combined
    assert anchors.listings_path(routes_only) == tmp_path / "main.sqlite"


def test_listings_connection_missing_database_raises_listings_unavailable(tmp_path):
    with pytest.raises(anchors.ListingsUnavailable):
        anchors.listings_connection(tmp_path / "nope.sqlite")


def test_listings_connection_reading_listings_leaves_file_unmodified(tmp_path):
    db = tmp_path / "listings.sqlite"
    _seed_listing(db)
    before = db.read_bytes()

    conn = anchors.listings_connection(db)
    try:
        assert anchors.load_listing(conn, "zillow:1").address == "1 Demo St"
    finally:
        conn.close()

    assert db.read_bytes() == before


def test_anchors_command_listing_on_demo_fixture_shows_collapsed_anchors(monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")

    result = CliRunner().invoke(casita.cli, [
        "anchors", "--listing", DEMO_LISTING_SLUG, "--cache", str(casita.DEMO_FIXTURE),
    ])

    assert result.exit_code == 0
    # Baker Beach is what the card shows — 19m against China Beach's 17m, a
    # gap the ranker scores identically. China is what the collapse hides.
    assert "China Beach" in result.output
    assert "Baker Beach" in result.output
    assert "◀ on card" in result.output
    assert "18 cached routes · the card shows 3" in result.output


def test_anchors_command_listing_accepts_source_key(monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")

    result = CliRunner().invoke(casita.cli, [
        "anchors", "--listing", DEMO_LISTING_KEY, "--cache", str(casita.DEMO_FIXTURE),
    ])

    assert result.exit_code == 0
    assert "18 cached routes" in result.output


def test_anchors_command_listing_reading_fixture_leaves_it_unmodified():
    before = casita.DEMO_FIXTURE.read_bytes()

    result = CliRunner().invoke(casita.cli, [
        "anchors", "--listing", DEMO_LISTING_SLUG, "--cache", str(casita.DEMO_FIXTURE),
    ])

    assert result.exit_code == 0
    assert casita.DEMO_FIXTURE.read_bytes() == before


def test_anchors_command_unknown_listing_reports_message(tmp_path):
    db = tmp_path / "combined.sqlite"
    _seed_listing(db)
    _seed_cache(db, [])

    result = CliRunner().invoke(casita.cli, ["anchors", "--listing", "ghost", "--cache", str(db)])

    assert result.exit_code == 0
    assert "no listing matches" in result.output


def test_anchors_command_listing_without_coordinates_reports_message(tmp_path):
    db = tmp_path / "combined.sqlite"
    _seed_listing(db, lat=None, lng=None)
    _seed_cache(db, [])

    result = CliRunner().invoke(casita.cli, [
        "anchors", "--listing", "zillow:1", "--cache", str(db),
    ])

    assert result.exit_code == 0
    assert "no coordinates" in result.output


def test_anchors_command_listing_with_separate_listings_database(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    listings_db = tmp_path / "listings.sqlite"
    routes_db = tmp_path / "routes.sqlite"
    baker = walk.BEACHES[0]
    _seed_listing(listings_db, lat=37.78, lng=-122.46)
    _seed_cache(routes_db, [(baker.lat, baker.lng, "walk", "api", 19)])
    # Give the seeded row the listing's origin so it joins.
    with sqlite3.connect(routes_db) as conn:
        conn.execute("UPDATE walk_cache SET from_lat=?, from_lng=?",
                     (walk._rnd(37.78), walk._rnd(-122.46)))
        conn.commit()

    result = CliRunner().invoke(casita.cli, [
        "anchors", "--listing", "zillow:1",
        "--cache", str(routes_db), "--listings", str(listings_db),
    ])

    assert result.exit_code == 0
    assert "Baker Beach" in result.output
    assert "1 cached routes · the card shows 1" in result.output


def test_cache_path_prefers_option_then_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CASITA_ROUTE_CACHE_DB", str(tmp_path / "env.sqlite"))

    assert anchors.cache_path(tmp_path / "flag.sqlite") == tmp_path / "flag.sqlite"
    assert anchors.cache_path(None) == tmp_path / "env.sqlite"


def test_sf_center_group_is_drive_only():
    """The Ferry Building is a drive anchor by design — walking there from an
    SF listing is a ~2 hour number. This asserts the documented shape.
    """
    modes = {group: modes for group, _, modes in anchors.GROUPS}

    assert modes["sf center"] == ("drive",)
    assert modes["beaches"] == ("walk", "drive")


def test_anchors_command_on_demo_fixture_lists_every_anchor(monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")  # the table is written for a real terminal

    result = CliRunner().invoke(
        casita.cli, ["anchors", "--cache", str(casita.DEMO_FIXTURE)]
    )

    assert result.exit_code == 0
    assert "Baker Beach" in result.output
    assert "Ferry Bldg" in result.output
    assert "19 anchors" in result.output
    assert "populate_drive_for_marin" in result.output


def test_anchors_command_missing_cache_reports_message(tmp_path):
    result = CliRunner().invoke(
        casita.cli, ["anchors", "--cache", str(tmp_path / "nope.sqlite")]
    )

    assert result.exit_code == 0
    assert "no route cache" in result.output


def test_anchors_command_empty_cache_reports_message(tmp_path):
    db = tmp_path / "routes.sqlite"
    _seed_cache(db, [])

    result = CliRunner().invoke(casita.cli, ["anchors", "--cache", str(db)])

    assert result.exit_code == 0
    assert "cache is empty" in result.output
