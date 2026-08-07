"""Dedup has to survive the canonical-DB round trip.

`cloud_sync.with_db(read_only=True)` pulls a temp copy, never pushes it, and
unlinks it on the way out — so any DB write made inside a read-only window is
thrown away. These tests pin `deduplicate_db()` to a writable window, the same
lesson `walk.py` learned the expensive way (see the cache comment there).
"""
import shutil

import casita
from casita import cloud_sync, dedup, storage
from casita.models import Listing


def _duplicate_pair() -> list[Listing]:
    """Same building, same beds, same price, two sources — one property."""
    return [
        Listing(
            source="zillow", source_id="1", url="https://example.test/z/1",
            title="Sunny flat", address="100 Demo St",
            price=3000, beds=2, baths=1, lat=37.7749, lng=-122.4194,
        ),
        Listing(
            source="craigslist", source_id="2", url="https://example.test/c/2",
            title="Sunny flat", address="100 Demo St",
            price=3000, beds=2, baths=1, lat=37.7749, lng=-122.4194,
        ),
    ]


def _active_keys(db_path) -> set[str]:
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        return {
            row[0]
            for row in conn.execute("SELECT key FROM listings WHERE active=1")
        }


def _fake_canonical_db(monkeypatch, tmp_path, listings=None):
    """Stand in for GCS: pull copies the canonical file, push copies it back.

    Returns the canonical path. No network, no credentials, no bucket.
    """
    canonical = tmp_path / "canonical.sqlite"
    monkeypatch.setenv("CASITA_DB_PATH", str(canonical))
    with storage.connect() as conn:
        if listings:
            storage.upsert_run(conn, listings, succeeded_sources=["zillow", "craigslist"])

    pulls = []

    def pull_db(dest=None):
        local = tmp_path / f"pulled-{len(pulls)}.sqlite"
        shutil.copy2(canonical, local)
        pulls.append(local)
        return local, len(pulls)

    def push_db(local_path, generation):
        shutil.copy2(local_path, canonical)
        return generation + 1

    monkeypatch.setattr(cloud_sync, "pull_db", pull_db)
    monkeypatch.setattr(cloud_sync, "push_db", push_db)
    monkeypatch.setattr(cloud_sync, "set_publish_pending", lambda: None)
    return canonical


def _seeded_db(monkeypatch, tmp_path):
    """A plain local DB holding the duplicate pair. Returns the path."""
    db_path = tmp_path / "casita.sqlite"
    monkeypatch.setenv("CASITA_DB_PATH", str(db_path))
    with storage.connect() as conn:
        storage.upsert_run(
            conn, _duplicate_pair(), succeeded_sources=["zillow", "craigslist"]
        )
    return db_path


def test_deduplicate_db_in_read_only_window_is_discarded(monkeypatch, tmp_path):
    """The mechanism: a read-only window never pushes, so its writes vanish."""
    canonical = _fake_canonical_db(monkeypatch, tmp_path, _duplicate_pair())

    with cloud_sync.with_db(read_only=True):
        with storage.connect() as conn:
            assert dedup.deduplicate_db(conn) == 1
            # The pulled copy really was deduped — the loss happens on exit.
            assert len(storage.active_listings(conn)) == 1

    assert _active_keys(canonical) == {"zillow:1", "craigslist:2"}


def test_search_duplicate_across_sources_deactivates_secondary_in_canonical_db(
    monkeypatch, tmp_path
):
    """Dedup must land in the canonical DB, not only in the rendered page."""
    canonical = _fake_canonical_db(monkeypatch, tmp_path)
    listings = _duplicate_pair()

    async def fake_scrape(headless, concurrency, enrich_zillow):
        return listings, ["zillow", "craigslist"]

    monkeypatch.setattr(casita, "_scrape", fake_scrape)

    casita.search.callback(
        headless=True, concurrency=1, enrich_zillow=False,
        refresh_cache=False, local=False,
    )

    assert _active_keys(canonical) == {"zillow:1"}


def test_dedup_command_duplicates_from_an_older_db_deactivates_them(
    monkeypatch, tmp_path
):
    """Backfill path: canonical DBs written before the fix still hold both rows."""
    canonical = _fake_canonical_db(monkeypatch, tmp_path, _duplicate_pair())

    casita.dedup_cmd.callback(local=False)

    assert _active_keys(canonical) == {"zillow:1"}


def test_pending_duplicates_unmerged_pair_counts_the_secondary():
    assert dedup.pending_duplicates(_duplicate_pair()) == 1
    assert dedup.pending_duplicates(_duplicate_pair()[:1]) == 0


def test_deduplicate_db_status_on_both_duplicates_keeps_the_newest(
    monkeypatch, tmp_path
):
    """`UPDATE OR REPLACE` used to delete the primary's row on collision."""
    _seeded_db(monkeypatch, tmp_path)

    with storage.connect() as conn:
        # Primary is the newer row: a shortlist with a scheduled viewing.
        conn.execute(
            "INSERT INTO listing_status (listing_key, status, status_note, viewing_at, "
            "updated_at) VALUES ('craigslist:2', 'new', NULL, NULL, '2026-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO listing_status (listing_key, status, status_note, viewing_at, "
            "updated_at) VALUES ('zillow:1', 'shortlist', 'call back', "
            "'2026-03-02 17:00:00', '2026-02-01 00:00:00')"
        )

        assert dedup.deduplicate_db(conn) == 1

        rows = conn.execute(
            "SELECT listing_key, status, status_note, viewing_at FROM listing_status"
        ).fetchall()

    assert [tuple(r) for r in rows] == [
        ("zillow:1", "shortlist", "call back", "2026-03-02 17:00:00")
    ]


def test_deduplicate_db_newer_status_on_secondary_moves_onto_primary(
    monkeypatch, tmp_path
):
    _seeded_db(monkeypatch, tmp_path)

    with storage.connect() as conn:
        conn.execute(
            "INSERT INTO listing_status (listing_key, status, status_note, viewing_at, "
            "updated_at) VALUES ('zillow:1', 'new', NULL, NULL, '2026-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO listing_status (listing_key, status, status_note, viewing_at, "
            "updated_at) VALUES ('craigslist:2', 'viewing_scheduled', 'landlord texted', "
            "'2026-03-02 17:00:00', '2026-02-01 00:00:00')"
        )

        dedup.deduplicate_db(conn)

        rows = conn.execute(
            "SELECT listing_key, status, status_note, viewing_at FROM listing_status"
        ).fetchall()

    assert [tuple(r) for r in rows] == [
        ("zillow:1", "viewing_scheduled", "landlord texted", "2026-03-02 17:00:00")
    ]


def test_deduplicate_db_secondary_votes_and_actions_follow_the_primary(
    monkeypatch, tmp_path
):
    """Votes must keep scoring the surviving listing, and undo must still find its log."""
    _seeded_db(monkeypatch, tmp_path)

    with storage.connect() as conn:
        conn.execute(
            "INSERT INTO votes (listing_key, voter, direction) "
            "VALUES ('craigslist:2', 'reviewer_a', 'up')"
        )
        conn.execute(
            "INSERT INTO actions (listing_key, voter, kind, payload_json) "
            "VALUES ('craigslist:2', 'reviewer_a', 'vote', '{}')"
        )

        dedup.deduplicate_db(conn)

        assert storage.vote_scores(conn) == {"zillow:1": 1}
        orphans = conn.execute(
            "SELECT COUNT(*) FROM actions WHERE listing_key='craigslist:2'"
        ).fetchone()[0]

    assert orphans == 0
