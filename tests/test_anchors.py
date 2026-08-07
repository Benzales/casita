import sqlite3

import pytest
from click.testing import CliRunner

import casita
from casita import anchors, walk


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
