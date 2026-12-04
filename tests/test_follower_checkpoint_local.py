"""The follower checkpoint outside the database mode, and the rules both modes share.

The GitHub Contents transport to the ``steam-state`` branch went away on
2026-12-04 (tests/test_primary_follower_checkpoint.py covers the database
checkpoint). Without the database the collector keeps only its local file.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from collectors import steam_upcoming as legacy
from radar_backend.application.follower_checkpoint import persist_follower_checkpoint
from radar_backend.domain.follower_checkpoint import CheckpointConflict, merge_follower_records
from radar_backend.state.follower_checkpoint import load_checkpoint_file, save_checkpoint_file

NOW = datetime(2026, 10, 9, 2, 0, 0, 98765, tzinfo=timezone.utc)
STAMP = "2026-10-09T02:00:00Z"
OLD = "2026-10-09T00:00:00Z"
NEW = "2026-10-09T03:00:00Z"


def record(followers, checked_at=OLD, **extra):
    return {"followers": followers, "checked_at": checked_at, **extra}


def envelope(games, **extra):
    return {"version": 1, "updated_at": STAMP, "games": games, **extra}


@pytest.fixture
def collector(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DATABASE_PRIMARY", "0")
    monkeypatch.setenv("GITHUB_REPOSITORY", "fixture/offline-only")
    def no_remote(*args, **kwargs):
        pytest.fail("The follower checkpoint has no remote outside the database")
    monkeypatch.setattr(legacy.requests, "get", no_remote)
    monkeypatch.setattr(legacy.requests, "put", no_remote)
    result = legacy.SteamUpcomingCollector(
        follower_cache_path=tmp_path / "cache.json",
        checkpoint_path=tmp_path / "checkpoint.json",
        follower_request_interval=0, search_request_interval=0,
    )
    result.follower_cache = {"1": record(10)}
    result._checkpoint_dirty_count = 5
    monkeypatch.setattr(legacy, "_utc_now", lambda: NOW)
    return result


def test_the_collector_has_no_branch_transport_or_token():
    for name in ("_checkpoint_api_url", "_checkpoint_headers", "checkpoint_token"):
        assert not hasattr(legacy.SteamUpcomingCollector, name)


@pytest.mark.parametrize("force", [False, True])
def test_outside_the_database_the_checkpoint_stays_local_and_pending(collector, force):
    assert collector.database_primary is False
    assert collector._load_remote_checkpoint() == {}
    collector._persist_checkpoint_remote(reason="segment-end", force=force)
    assert load_checkpoint_file(collector.checkpoint_path) == {"1": record(10)}
    assert collector._checkpoint_dirty_count == 5


@pytest.mark.parametrize("kind", ["source", "temporary", "ancestor"])
def test_symlinks_never_receive_local_observations(collector, tmp_path, kind):
    outside = tmp_path / "outside.json"
    outside.write_text("outside must remain unchanged")
    if kind == "source":
        collector.checkpoint_path.symlink_to(outside)
    elif kind == "temporary":
        collector.checkpoint_path.with_suffix(".tmp").symlink_to(outside)
    else:
        directory = tmp_path / "outside-directory"
        directory.mkdir()
        link = tmp_path / "linked-directory"
        link.symlink_to(directory, target_is_directory=True)
        collector.checkpoint_path = link / "checkpoint.json"
    with pytest.raises(ValueError, match="symlink"):
        collector._persist_checkpoint_remote(reason="periodic")
    assert outside.read_text() == "outside must remain unchanged"
    assert collector._checkpoint_dirty_count == 5
    assert not hasattr(collector, "_checkpoint_frozen_payload")
    if kind == "ancestor":
        assert not (directory / "checkpoint.json").exists()


def test_atomic_local_save_keeps_previous_file_when_serialization_fails(tmp_path):
    path = tmp_path / "checkpoint.json"
    path.write_text("old bytes")
    with pytest.raises(ValueError):
        save_checkpoint_file(path, envelope({"1": record(float("nan"))}))
    assert path.read_text() == "old bytes"
    assert not path.with_suffix(".tmp").exists()


def test_payload_and_local_save_are_resolved_at_call_time(collector, monkeypatch):
    calls = []
    frozen = envelope({"42": record(420)})
    monkeypatch.setattr(collector, "_checkpoint_payload", lambda: calls.append("payload") or frozen)
    original_save = collector._save_checkpoint_local
    monkeypatch.setattr(collector, "_save_checkpoint_local", lambda: calls.append("save") or original_save())
    collector._persist_checkpoint_remote(reason="periodic")
    assert calls == ["payload", "save"]
    assert load_checkpoint_file(collector.checkpoint_path) == {"42": record(420)}
    timestamps = []
    monkeypatch.setattr(legacy, "_parse_iso_datetime", lambda value: timestamps.append(value) or None)
    assert legacy.merge_follower_records({"1": record(10)}, {"1": record(20, NEW)}) == {"1": record(10)}
    assert timestamps == [NEW, OLD]


def test_application_freezes_input_before_any_conflict_retry():
    source = envelope({"1": record(10)})
    attempts = []
    def read():
        source["games"]["1"]["followers"] = 999
        return SimpleNamespace(games={"2": record(20)}, metadata={})
    def write(previous, payload):
        attempts.append(deepcopy(payload))
        if len(attempts) == 1:
            raise CheckpointConflict()
        return "acknowledged"
    result = persist_follower_checkpoint(source, read_latest=read, write_merged=write)
    assert source["games"]["1"]["followers"] == 999
    assert attempts[0] == attempts[1] == result.payload == envelope({"1": record(10), "2": record(20)})
    assert (result.attempts, result.acknowledgement) == (2, "acknowledged")


@pytest.mark.parametrize("changes", [{"version": True}, {"version": 2}, {"updated_at": "2026-10-09T02:00:00"}, {"updated_at": "invalid"}])
def test_invalid_frozen_envelope_makes_no_read_or_write(changes):
    source = envelope({"1": record(10)})
    source.update(changes)
    with pytest.raises(ValueError):
        persist_follower_checkpoint(source, read_latest=lambda: pytest.fail("No read for an invalid frozen batch"),
                                    write_merged=lambda *a: pytest.fail("No write"))


def test_new_domain_merge_keeps_equal_and_unknown_timestamp_first_source():
    remote = {"1": record(10), "2": record(20, "invalid"), "3": record(30, "invalid")}
    observed = {"1": record(100), "2": record(200, "invalid"), "3": record(300, NEW)}
    assert merge_follower_records(remote, observed) == {"1": record(10), "2": record(20, "invalid"), "3": record(300, NEW)}
