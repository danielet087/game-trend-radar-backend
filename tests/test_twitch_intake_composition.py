"""Direct intake composition and historical call-time dependencies."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import official_catalog, twitch_intake as intake
from radar_backend.domain import steam_retry
from radar_backend.jobs import publish_steam


NOW = datetime(2026, 10, 9, 9, tzinfo=timezone.utc)
SHA = "a" * 40


def snapshot(frontend):
    enrollment = {"source": "igdb_first_release_date", "observed_at": "2026-10-08T08:00:00Z",
                  "viewer_count": 8000, "min_viewers": 7000}
    tracking = {"schema_version": 1, "games": {"22": {"game_id": "22", "igdb_id": "33",
        "tracking_sources": {"twitch_new": {"source": "twitch_new", "status": "active",
            "expires_at": "2026-10-28T00:00:00Z", "enrollment": enrollment}}}}}
    discovery = {"schema_version": 1, "steam_source_id": "777", "games": {"22": {
        "twitch_game_id": "22", "igdb_id": "33", "active": True, "status": "matched",
        "method": "twitch_igdb_external_steam_v1", "checked_at": "2026-10-08T09:00:00Z",
        "twitch_enrollment": enrollment, "steam_appids": ["123"], "links": [{
            "external_game_id": "444", "external_game_source": "777", "uid": "123",
            "steam_appid": "123", "game": "33"}]}}}
    for name, value in (("twitch_tracking.json", tracking), ("twitch_steam_discovery.json", discovery),
                        ("steam_upcoming.json", {"count": 0, "games": []})):
        path = frontend / "data" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")


def metadata():
    instant = datetime(2026, 10, 20, 7, tzinfo=timezone.utc)
    item = {"appid": 123, "success": 1, "name": "Verified game", "content_descriptorids": [],
            "release": {"coming_soon_display": "date_full", "is_coming_soon": True,
                        "steam_release_date": int(instant.timestamp())}}
    details = {"steam_appid": 123, "type": "game", "name": "Verified game",
               "release_date": {"date": "2026 年 10 月 20 日", "coming_soon": True},
               "content_descriptors": {"ids": []}}
    return item, details


@pytest.mark.parametrize("count", [None, 0, 120])
def test_canonical_collect_and_queue_keep_real_counts_separate_from_pending_metadata(tmp_path, monkeypatch, count):
    monkeypatch.setattr(intake, "excluded_appids", lambda: set())
    frontend = tmp_path / "frontend"
    snapshot(frontend)
    item, details = metadata()
    responses = iter(({"response": {"store_items": [item]}}, {"123": {"success": True, "data": details}}))
    get = Mock(side_effect=lambda *a, **kw: SimpleNamespace(
        status_code=200, json=lambda: next(responses), raise_for_status=lambda: None))
    session = SimpleNamespace(headers={}, get=get)
    sleep = Mock()
    caches = [] if count is None else [{"games": {"123": {"followers": count,
                                                        "checked_at": "2026-10-08T08:00:00Z"}}}]
    batch = intake.collect(frontend, SHA, {"games": []}, {}, session=session, now=NOW,
                           caches=caches, monotonic=lambda: 100, sleep=sleep)
    assert batch["active_twitch_appids"] == [123] and get.call_count == 2
    assert [call.kwargs["timeout"] for call in get.call_args_list] == [25, 25]
    sleep.assert_called_once_with(1.5)
    normal = {"appid": 123, "name": "Normal", "group_id64": "999", "unknown": {"kept": True}}
    original = {"pending_candidates": {"123": normal}, "official_results": {}, "cursor": 17}
    master, state, checkpoint = intake.apply_queue_batch({"games": []}, {}, original, batch)
    assert original["pending_candidates"]["123"] == normal and checkpoint["cursor"] == 17
    if count is None:
        record, = master["games"]
        assert record["followers"] is None and record["follower_checked_at"] is None
        assert batch["follower_candidates"] == [] and state["games"]["123"]["status"] == "accepted"
        assert "123" not in checkpoint["pending_candidates"]
        assert official_catalog.is_twitch_queue_candidate(checkpoint["twitch_admitted_candidates"]["123"], now=NOW)
        assert checkpoint["official_results"] == {}

    else:
        assert batch["follower_candidates"] == [] and master["games"][0]["followers"] == count
        assert master["games"][0]["follower_checked_at"] == "2026-10-08T08:00:00Z"
        assert checkpoint == original and state["games"]["123"]["status"] == "accepted"
        assert official_catalog.cached_follower(123, caches, NOW) == (count, "2026-10-08T08:00:00Z")


def test_dispatch_receipt_job_uses_canonical_apply_and_writes_only_import_state(monkeypatch, tmp_path):
    monkeypatch.setattr(intake, "excluded_appids", lambda: set())
    batch_path = tmp_path / "receipt.json"
    batch = {"schema_version": 1, "generated_at": intake.stamp(NOW), "records": [],
             "state_updates": {"123": {"updated_at": intake.stamp(NOW), "status": "accepted",
                                       "content_signature": "same", "content_dispatch": {"status": "dispatched"}}}}
    master, state, checkpoint = {"games": []}, {}, {"pending_candidates": {}, "cursor": 17}
    values = {batch_path: batch, intake.MASTER: master, intake.STATE: state, intake.CHECKPOINT: checkpoint}
    monkeypatch.setattr(publish_steam, "read_json", lambda path, **kw: deepcopy(values[path]))
    save = Mock()
    monkeypatch.setattr(publish_steam, "write_json", save)
    assert publish_steam.main(["apply-dispatch-batch", "--batch", str(batch_path)]) == 0
    save.assert_called_once()
    assert save.call_args.args[0] == intake.STATE
    assert save.call_args.args[1]["games"]["123"]["content_dispatch"]["status"] == "dispatched"
    assert master == {"games": []} and checkpoint == {"pending_candidates": {}, "cursor": 17}


@pytest.mark.parametrize("header", ["0", "15", "-1", "bad", None, "Sun, 11 Oct 2026 09:00:00 GMT"])
@pytest.mark.parametrize("prior,attempt,backoff", [({}, 1, 300),
    ({"attempts": 0, "retry_attempts": 0}, 1, 300),
    ({"attempts": 2, "retry_attempts": 2}, 3, 1200),
    ({"attempts": True, "retry_attempts": True}, 1, 300)])
def test_retry_rules_preserve_header_and_backoff_receipts(header, prior, attempt, backoff):
    server_seconds = {"0": 0, "15": 15, "Sun, 11 Oct 2026 09:00:00 GMT": 172800}
    seconds = server_seconds.get(header, backoff)
    expected = {"retry_at": intake.stamp(NOW + timedelta(seconds=seconds)),
                "observed_at": intake.stamp(NOW), "retry_seconds": seconds,
                "retry_source": "steam_retry_after" if header in server_seconds else "default_backoff",
                "retry_after": header, "attempts": attempt}
    transient = {"retry_at": intake.stamp(NOW + timedelta(seconds=backoff)),
                 "retry_attempts": attempt, "retry_source": "transient_backoff"}
    assert steam_retry.rate_limit_policy("steam_store_browse", header, NOW, prior) == expected
    assert steam_retry.transient_retry_policy(prior, NOW) == transient
