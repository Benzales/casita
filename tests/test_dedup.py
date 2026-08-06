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
