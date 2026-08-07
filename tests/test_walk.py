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


# ---------- which anchor a group collapses to ----------
#
# The card, the score, and the ranking brief all name one anchor per group.
# `nearest` is the plain minimum; `preferred_or_nearest` lets the favorite for
# the listing's market take the row when the ranker cannot tell the two apart.

_BAKER, _CHINA, _OCEAN = walk.BEACHES[0], walk.BEACHES[1], walk.BEACHES[2]
_MUIR, _STINSON = walk.BEACHES[3], walk.BEACHES[4]
_ARSICAULT, _ARIZMENDI = walk.BAKERIES[0], walk.BAKERIES[2]
_EQUATOR = walk.BAKERIES[5]


def _map(listing, pairs):
    return {(listing.key, a.name): m for a, m in pairs}


def test_preferred_or_nearest_tie_inside_a_bucket_names_the_preferred_anchor():
    # 17 and 19 minutes are the same answer to _walk_bonus (both bucket 2).
    travel = _map(_SF, [(_CHINA, 17), (_BAKER, 19), (_OCEAN, 44)])

    assert walk.nearest(travel, _SF.key, walk.BEACHES)[0] is _CHINA
    assert walk.preferred_or_nearest(travel, _SF, walk.BEACHES) == (_BAKER, 19)


def test_preferred_or_nearest_real_distance_advantage_keeps_the_nearest_anchor():
    # 9 minutes beats 19 by two whole buckets — a genuine advantage, kept.
    travel = _map(_SF, [(_CHINA, 9), (_BAKER, 19)])

    assert walk.preferred_or_nearest(travel, _SF, walk.BEACHES) == (_CHINA, 9)


def test_preferred_or_nearest_one_bucket_apart_keeps_the_nearest_anchor():
    # 20 vs 21 is one minute, but it straddles a bucket edge: the ranker
    # scores 20 above 21, so the preference does not get to override it.
    travel = _map(_SF, [(_CHINA, 20), (_BAKER, 21)])

    assert walk.preferred_or_nearest(travel, _SF, walk.BEACHES) == (_CHINA, 20)


def test_preferred_or_nearest_past_the_last_bucket_keeps_the_nearest_anchor():
    # Both are past the last graded step, so both score -3 — but "too far" is
    # not an equivalence class, and a 106-minute walk is not a 60-minute one.
    travel = _map(_SF, [(_ARIZMENDI, 60), (_ARSICAULT, 106)])

    assert walk.preferred_or_nearest(travel, _SF, walk.BAKERIES) == (_ARIZMENDI, 60)


def test_preferred_or_nearest_group_without_a_preference_matches_nearest():
    travel = _map(_SF, [(a, 12 + i) for i, a in enumerate(walk.TRAILS)])

    assert walk.preferred_or_nearest(travel, _SF, walk.TRAILS) == \
        walk.nearest(travel, _SF.key, walk.TRAILS)


# ---------- favorites are stated per market, so they are scoped per market ----

def test_preferred_or_nearest_marin_listing_prefers_the_marin_beach_over_baker():
    # The Sausalito shape: Baker is genuinely the closest beach by drive, but
    # the Marin favorites are Muir and Stinson. Same bucket, so Muir takes it.
    travel = _map(_MARIN, [(_BAKER, 11), (_CHINA, 12), (_MUIR, 14), (_STINSON, 25)])

    assert walk.nearest(travel, _MARIN.key, walk.BEACHES)[0] is _BAKER
    assert walk.preferred_or_nearest(travel, _MARIN, walk.BEACHES) == (_MUIR, 14)


def test_preferred_or_nearest_sf_listing_still_prefers_baker_over_the_marin_beaches():
    # The mirror image: Muir and Stinson are not SF favorites, so an SF
    # listing keeps Baker even when they are cached in the same bucket.
    travel = _map(_SF, [(_CHINA, 17), (_BAKER, 19), (_MUIR, 18), (_STINSON, 20)])

    assert walk.preferred_or_nearest(travel, _SF, walk.BEACHES) == (_BAKER, 19)


def test_preferred_or_nearest_marin_bakery_row_does_not_prefer_arsicault():
    # The policy names an SF bakery favorite and deliberately names no Marin
    # one, so a Marin bakery row is plain nearest even on a bucket tie.
    travel = _map(_MARIN, [(_EQUATOR, 12), (_ARSICAULT, 13)])

    assert walk.preferred_or_nearest(travel, _MARIN, walk.BAKERIES) == (_EQUATOR, 12)


def test_preferred_or_nearest_marin_listing_takes_the_closer_of_two_favorites():
    travel = _map(_MARIN, [(_OCEAN, 18), (_MUIR, 19), (_STINSON, 20)])

    assert walk.preferred_or_nearest(travel, _MARIN, walk.BEACHES) == (_MUIR, 19)


def test_market_of_north_of_the_bridge_is_marin():
    assert walk.market_of(_MARIN) == walk.MARIN
    assert walk.market_of(_SF) == walk.SF


def test_preferred_or_nearest_uncached_preferred_anchor_keeps_the_nearest_anchor():
    travel = _map(_SF, [(_CHINA, 17)])

    assert walk.preferred_or_nearest(travel, _SF, walk.BEACHES) == (_CHINA, 17)


def test_preferred_or_nearest_without_any_cached_anchor_returns_none():
    assert walk.preferred_or_nearest({}, _SF, walk.BEACHES) is None


def test_distance_bucket_beyond_the_last_step_returns_none():
    assert walk.distance_bucket(10, sweet_spot=10) == 0
    assert walk.distance_bucket(30, sweet_spot=10) == 3
    assert walk.distance_bucket(31, sweet_spot=10) is None
    assert walk.distance_bucket(None) is None


def test_walk_bonus_across_the_scale_matches_the_original_thresholds():
    """The buckets moved to walk.py; the points they are worth must not."""
    from casita.rank import _walk_bonus

    expected = {None: 0, 1: 15, 10: 15, 11: 10, 15: 10, 16: 5, 20: 5,
                21: 1, 30: 1, 31: -3, 200: -3}
    assert {m: _walk_bonus(m, sweet_spot=10) for m in expected} == expected
