"""Production composition and ports, with offline sources."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import official_catalog as catalog, steam_store
from radar_backend.jobs import official_followers as job
from radar_backend.publication import database_intents

NOW = datetime(2026, 10, 9, 11, tzinfo=timezone(timedelta(hours=8)))


def result(appid=123, **changes):
    row = {"appid": appid, "name": "Verified game", "official_followers": 6000,
           "official_checked_at_taipei": NOW.isoformat(), "release_date": "2026-10-20",
           "store_date_exact": True, "release_display_precision": "date_full",
           "official_source": "Steam Community XML memberCount"}
    row.update(changes)
    return row


def detail():
    return {"exact": True, "status": "date_full", "release_start": "2026-10-21",
            "release_display_provider": "Steam IStoreBrowseService/GetItems",
            "release_date_timezone": "Asia/Taipei", "release_time_utc": "2026-10-20T23:00:00Z"}


def test_job_services_run_the_real_store_catalog_and_dispatch_ports(monkeypatch):
    fetch = Mock(return_value={123: detail(), 456: detail()})
    monkeypatch.setattr(steam_store, "fetch_store_release_details", fetch)
    monkeypatch.setattr(steam_store, "excluded_appids", lambda: set())
    monkeypatch.setattr(steam_store, "is_disallowed", lambda row, blocked: False)
    monkeypatch.setattr(job, "clock", lambda: NOW)
    session = SimpleNamespace(headers={})
    monkeypatch.setattr(job.requests, "Session", lambda: session)
    services = job.default_services(job.default_paths())
    post = Mock(return_value=SimpleNamespace(status_code=204))
    monkeypatch.setattr(job.requests, "post", post)  # Resolve after factory creation.
    monkeypatch.setenv("CONTENT_BACKEND_REPOSITORY", "example/content")
    monkeypatch.setenv("CONTENT_BACKEND_TOKEN", "offline-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/steam")
    # Every dispatch saves its intent first (tests/test_primary_steam_flow.py runs the real store).
    persist = Mock(side_effect=lambda *_: post.call_count)
    monkeypatch.setattr(database_intents, "persist_dispatch_state", persist)
    row, master = result(), {"games": []}
    assert services.verify_store_date_for_result(row, session) is True
    # The announced day is one day off the release time: Taiwan's day, with the announced day kept.
    assert row["release_date"] == "2026-10-21" and row["release_date_conflict"] is False
    assert row["release_store_date"] == "2026-10-20"
    assert services.upsert_qualified_master(master, row) is True
    checkpoint = {"official_results": {"123": row}}
    assert services.dispatch_content_event(checkpoint, row) == "dispatched"
    assert services.retry_pending_content_dispatches(checkpoint) == 0
    checkpoint["official_results"]["456"] = result(456, store_date_exact=False)
    assert services.reverify_pending_store_dates(checkpoint, master) == 1
    assert [row["appid"] for row in master["games"]] == [123, 456]
    assert post.call_count == 2
    # Saved once before and once after each request.
    assert persist.call_count == 4
    assert fetch.call_args.kwargs == {"today": NOW.date(), "interval": 0.5}
    payload = post.call_args.kwargs["json"]
    assert payload["event_type"] == "steam_game_qualified"
    assert payload["client_payload"]["source_repository"] == "example/steam"


@pytest.mark.parametrize("followers", [True, 4999])
def test_ineligible_promotion_does_not_read_ledger_or_clock(monkeypatch, followers):
    ledger = Mock(side_effect=AssertionError("No ledger before qualification"))
    monkeypatch.setattr(steam_store, "excluded_appids", ledger)
    monkeypatch.setattr(catalog, "_clock", Mock(side_effect=AssertionError("No clock")))
    master = {"games": [{"appid": 9, "unknown": "preserved"}]}
    before = deepcopy(master)
    assert catalog.upsert_qualified_master(master, result(official_followers=followers)) is False
    assert master == before
    ledger.assert_not_called()


def test_malformed_adult_ledger_stops_promotion_without_mutation(monkeypatch):
    ledger = Mock(side_effect=ValueError("Malformed exclusion ledger"))
    monkeypatch.setattr(steam_store, "excluded_appids", ledger)
    master = {"games": []}
    with pytest.raises(ValueError, match="Malformed exclusion ledger"):
        catalog.upsert_qualified_master(master, result())
    assert master == {"games": []}
