import sqlite3
from dataclasses import dataclass

from casita import walk


@dataclass
class _Listing:
    key: str
    lat: float
    lng: float


def _use_temp_cache(monkeypatch, tmp_path):
    """Point the route cache at a scratch DB, never the committed fixture."""
    monkeypatch.setenv("CASITA_ROUTE_CACHE_DB", str(tmp_path / "routes.sqlite"))
    monkeypatch.setattr(walk, "_cache_connection", None)
    monkeypatch.setattr(walk, "_cache_connection_path", None)
    monkeypatch.setattr(walk, "_attempted", set())


def _enable_api(monkeypatch, minutes):
    """Enable the Routes API path with a dummy key and a spy in place of the
    network call. Returns the list of (origins, destinations) calls made."""
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "fake-key")
    monkeypatch.delenv("CASITA_ROUTES_OFFLINE", raising=False)
    calls = []

    def fake_call(origins, destinations, *, mode="walk"):
        calls.append((list(origins), list(destinations), mode))
        return [[minutes] * len(destinations) for _ in origins]

    monkeypatch.setattr(walk, "_call_routes_api", fake_call)
    return calls


def _enable_api_that_declines(monkeypatch):
    """Same, but the API answers nothing — the 'no route found' / transient
    failure case, which falls back to haversine."""
    return _enable_api(monkeypatch, minutes=None)


def _go_offline(monkeypatch):
    monkeypatch.setenv("CASITA_ROUTES_OFFLINE", "1")

    def fail(*a, **kw):
        raise AssertionError("routes api called while offline")

    monkeypatch.setattr(walk, "_call_routes_api", fail)


def test_routes_api_disabled_without_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.delenv("CASITA_ROUTES_OFFLINE", raising=False)

    assert walk._routes_api_enabled() is False


def test_routes_api_disabled_when_offline(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "fake-key")
    monkeypatch.setenv("CASITA_ROUTES_OFFLINE", "1")

    assert walk._routes_api_enabled() is False


def test_routes_api_enabled_with_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "fake-key")
    monkeypatch.delenv("CASITA_ROUTES_OFFLINE", raising=False)

    assert walk._routes_api_enabled() is True


def test_ensure_cache_migrates_mode_into_primary_key(tmp_path):
    db_path = tmp_path / "routes.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE walk_cache (
                from_lat REAL, from_lng REAL,
                to_lat REAL, to_lng REAL,
                mode TEXT NOT NULL DEFAULT 'walk',
                minutes INTEGER NOT NULL,
                source TEXT NOT NULL,
                ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (from_lat, from_lng, to_lat, to_lng)
            )"""
        )
        conn.execute(
            "INSERT INTO walk_cache "
            "(from_lat, from_lng, to_lat, to_lng, mode, minutes, source) "
            "VALUES (1, 2, 3, 4, 'walk', 10, 'api')"
        )
        walk._ensure_cache(conn)

        pk_cols = {row[1] for row in conn.execute("PRAGMA table_info(walk_cache)") if row[5]}
        assert "mode" in pk_cols

        conn.execute(
            "INSERT INTO walk_cache "
            "(from_lat, from_lng, to_lat, to_lng, mode, minutes, source) "
            "VALUES (1, 2, 3, 4, 'drive', 5, 'api')"
        )
        count = conn.execute(
            "SELECT COUNT(*) FROM walk_cache WHERE from_lat=1 AND from_lng=2"
        ).fetchone()[0]
        assert count == 2


# ---------- haversine rows are upgraded once the API is available ----------

_SF = _Listing("sf-1", 37.7800, -122.4600)
_MARIN = _Listing("marin-1", 37.9000, -122.5400)
_WALK_ANCHORS = walk.BEACHES + walk.BAKERIES + walk.PRESIDIO_GATES
_DRIVE_ANCHORS = walk.BEACHES + walk.BAKERIES + walk.TRAILS + walk.SF_CENTER


def _seed(listing, anchors, minutes, source, mode="walk"):
    for a in anchors:
        walk._cache_put(listing.lat, listing.lng, a.lat, a.lng, minutes, source, mode=mode)


def _sources(listing, anchors, mode="walk"):
    return {
        walk._cache_lookup(listing.lat, listing.lng, a.lat, a.lng, mode=mode)[1]
        for a in anchors
    }


def test_populate_for_haversine_rows_with_api_enabled_upgrades_them(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    _seed(_SF, _WALK_ANCHORS, 99, "haversine")
    calls = _enable_api(monkeypatch, minutes=7)

    result = walk.populate_for([_SF])

    assert len(calls) == 1
    assert len(calls[0][1]) == len(_WALK_ANCHORS)
    assert _sources(_SF, _WALK_ANCHORS) == {"api"}
    assert set(result.values()) == {7}


def test_populate_for_haversine_rows_when_offline_serves_cached_value(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    _seed(_SF, _WALK_ANCHORS, 99, "haversine")
    _go_offline(monkeypatch)

    result = walk.populate_for([_SF])

    assert _sources(_SF, _WALK_ANCHORS) == {"haversine"}
    assert set(result.values()) == {99}


def test_populate_for_api_rows_with_api_enabled_skips_refetch(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    _seed(_SF, _WALK_ANCHORS, 12, "api")
    calls = _enable_api(monkeypatch, minutes=7)

    result = walk.populate_for([_SF])

    assert calls == []
    assert set(result.values()) == {12}


def test_populate_for_mixed_row_with_api_enabled_fetches_only_the_haversine_pair(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    _seed(_SF, _WALK_ANCHORS, 12, "api")
    stale = _WALK_ANCHORS[3]
    _seed(_SF, [stale], 99, "haversine")
    calls = _enable_api(monkeypatch, minutes=7)

    result = walk.populate_for([_SF])

    assert len(calls) == 1
    assert calls[0][1] == [(stale.lat, stale.lng)]
    assert result[(_SF.key, stale.name)] == 7


def test_populate_drive_for_marin_haversine_rows_with_api_enabled_upgrades_them(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    _seed(_MARIN, _DRIVE_ANCHORS, 99, "haversine", mode="drive")
    calls = _enable_api(monkeypatch, minutes=7)

    result = walk.populate_drive_for_marin([_MARIN])

    assert [c[2] for c in calls] == ["drive"]
    assert _sources(_MARIN, _DRIVE_ANCHORS, mode="drive") == {"api"}
    assert set(result.values()) == {7}


def test_populate_drive_for_marin_haversine_rows_when_offline_serves_cached_value(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    _seed(_MARIN, _DRIVE_ANCHORS, 99, "haversine", mode="drive")
    _go_offline(monkeypatch)

    result = walk.populate_drive_for_marin([_MARIN])

    assert _sources(_MARIN, _DRIVE_ANCHORS, mode="drive") == {"haversine"}
    assert set(result.values()) == {99}


def test_populate_drive_for_marin_declined_route_in_same_run_is_not_retried(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    calls = _enable_api_that_declines(monkeypatch)

    walk.populate_drive_for_marin([_MARIN])
    assert len(calls) == 1
    assert _sources(_MARIN, _DRIVE_ANCHORS, mode="drive") == {"haversine"}

    # A render populates drive times more than once. The haversine rows just
    # written must not be re-billed until the next run.
    walk.populate_drive_for_marin([_MARIN])

    assert len(calls) == 1


def test_populate_drive_for_bakeries_with_drive_map_reuses_it(monkeypatch, tmp_path):
    _use_temp_cache(monkeypatch, tmp_path)
    calls = _enable_api(monkeypatch, minutes=7)
    drive_map = walk.populate_drive_for_marin([_MARIN])

    def fail(*a, **kw):
        raise AssertionError("drive map re-populated instead of reused")

    monkeypatch.setattr(walk, "populate_drive_for_marin", fail)
    best = walk.populate_drive_for_bakeries([_MARIN], drive_map)

    assert len(calls) == 1
    assert best[_MARIN.key][1] == 7
