"""Database acknowledgements, commit races and interruption recovery of the hourly checkpoint."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from radar_core.publication import PublicationReceipt
from radar_core.storage import primary
from radar_core.storage.sql import StorageError
from radar_backend.jobs.persist_official_checkpoint import main as final_cli
from radar_backend.publication.official_checkpoint import (
    CHECKPOINT, DASHBOARD, MASTER, PENDING, RECEIPT, OfficialCheckpointPersistence,
    capture_pending, merge_official_checkpoint, pending_revision, publish_pending, snapshot_baseline,
)
from radar_backend.publication.steam import BACKEND, read_json, write_json
from radar_backend.state.official_merge import MergeConflict, merge_json_three_way, merge_master
from radar_backend.application.official_followers import OfficialBatchServices, OfficialPaths, run_official_batch
from radar_backend.domain.official_queue import FollowerOutcome
from radar_backend.state.official_followers import OfficialFollowerCache, CooldownStore
from tests.backend_database import BackendDatabase, hooked_workspace, refuse_commits
from tests.frontend_database import race_once

NOW = datetime(2026, 10, 9, 1, tzinfo=timezone.utc)


def checkpoint():
    return {"version": 1, "cohort": "steam_official_daily_catchup_dynamic_v1",
            "official_results": {}, "pending_candidates": {}, "attempt_events": [],
            "content_dispatches": {}, "rate_limit_count": 0,
            "next_request_after_taipei": None}


def observation(aid=123, count=10, when=None):
    return {"appid": aid, "official_followers": count,
            "official_checked_at_taipei": (when or NOW).isoformat(),
            "group_id64": str(103582791429521408 + aid),
            "official_source": "Steam Community XML memberCount"}


def delivery(tmp_path, monkeypatch):
    """The backend source in the database, and the job checkout that loaded it."""
    database = BackendDatabase({
        CHECKPOINT: checkpoint(), MASTER: {"version": 1, "games": [], "count": 0},
        DASHBOARD: {"old": "dashboard"}}).install(monkeypatch)
    return database, database.load(tmp_path / "runner")


def no_dashboard(root, clock):
    pass


def persistence(runner, **kwargs):
    publisher = OfficialCheckpointPersistence(runner, clock=lambda: NOW,
                                              renderer=no_dashboard, **kwargs)
    publisher.begin(read_json(runner / CHECKPOINT), read_json(runner / MASTER))
    return publisher


def save_result(runner, aid=123, count=10):
    state = read_json(runner / CHECKPOINT)
    state["official_results"][str(aid)] = observation(aid, count)
    state["attempt_events"].append({"appid": aid, "status": "ok",
                                    "official_followers": count, "when_taipei": NOW.isoformat()})
    write_json(runner / CHECKPOINT, state)
    return state


def test_saved_observation_is_committed_and_acknowledged(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    expected = save_result(runner)
    receipt = publisher.persist()
    assert receipt.published_revision == database.digest()
    assert database.json(CHECKPOINT) == expected
    batch = read_json(runner / PENDING)
    assert batch["recovery_eligible"] is False
    assert batch["acknowledged_revision"] == receipt.published_revision
    assert receipt.payload_revision == pending_revision(batch)
    assert {row["delivery_target"] for row in database.client.execute(
        "SELECT delivery_target FROM radar_operations")} == {"database_only"}


def test_commit_race_preserves_growth_and_remote_queue_changes_without_recollection(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    cooldown = {"status": "api_rate_limited", "source": "Steam ISteamUser/ResolveVanityURL",
                "observed_at": "2026-10-09T09:30:00Z", "retry_at": "2026-10-09T10:30:00Z",
                "attempts": 1, "http": 429}
    latest = {**checkpoint(), "official_growth_observations": {"456": observation(456)},
              "pending_candidates": {"999": {"appid": 999, "remote": "Twitch priority"}},
              "group_resolution_api_cooldown": cooldown}
    repo = hooked_workspace(runner, race_once(database, {
        CHECKPOINT: latest, MASTER: {"games": [{"appid": 999, "remote": True}], "count": 1}}))
    publisher = persistence(runner, repository=repo)
    save_result(runner)
    receipt = publisher.persist()
    assert receipt.attempts == repo.attempt == 2
    merged = read_json(runner / CHECKPOINT)
    assert merged["official_results"]["123"]["official_followers"] == 10
    assert merged["official_growth_observations"]["456"] == observation(456)
    assert merged["pending_candidates"]["999"]["remote"] == "Twitch priority"
    assert merged["group_resolution_api_cooldown"] == cooldown
    assert len(merged["attempt_events"]) == 1
    assert publisher.baseline["checkpoint"] == merged == database.json(CHECKPOINT)
    assert read_json(runner / MASTER)["count"] == 1


def test_refused_commit_keeps_original_recovery_batch_and_removes_old_receipt(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    publisher.persist()
    expected = save_result(runner)
    before = database.commits()
    with monkeypatch.context() as outage:
        refuse_commits(outage)
        with pytest.raises(StorageError):
            publisher.persist()
    assert database.commits() == before
    assert not (runner / RECEIPT).exists()
    pending = read_json(runner / PENDING)
    assert pending["recovery_eligible"] is True
    assert pending["observed"]["checkpoint"] == expected
    assert read_json(runner / CHECKPOINT) == expected
    receipt = publish_pending(runner, pending, receipt_path=runner / RECEIPT, renderer=no_dashboard)
    assert receipt.published_revision == database.digest()
    assert read_json(runner / CHECKPOINT) == database.json(CHECKPOINT) == expected


def test_noop_still_requires_a_database_acknowledgement(tmp_path, monkeypatch):
    _, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    refuse_commits(monkeypatch)
    with pytest.raises(StorageError):
        publisher.persist()
    assert not (runner / RECEIPT).exists()
    assert read_json(runner / PENDING)["recovery_eligible"] is True


def test_dashboard_export_failure_preserves_old_snapshot_and_durable_results(tmp_path, monkeypatch, capsys):
    database, runner = delivery(tmp_path, monkeypatch)
    def reject(root, clock):
        write_json(root / DASHBOARD, {"half": "rendered"})
        raise ValueError("unavailable source")
    publisher = persistence(runner)
    publisher.renderer = reject
    expected = save_result(runner)
    receipt = publisher.persist()
    assert read_json(runner / DASHBOARD) == database.json(DASHBOARD) == {"old": "dashboard"}
    assert read_json(runner / CHECKPOINT) == expected
    assert receipt.published_revision == database.digest()
    assert "SCHEDULER_QUEUE_STATUS_EXPORT_FAILED" in capsys.readouterr().out


@pytest.mark.parametrize("source", [CHECKPOINT, MASTER])
def test_remote_deletion_of_original_source_cannot_be_recreated_as_ack(tmp_path, monkeypatch, source):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    database.commit(deleted=[source])
    with pytest.raises(ValueError, match="disappeared"):
        publisher.persist()
    assert not (runner / RECEIPT).exists()
    assert read_json(runner / PENDING)["recovery_eligible"] is True
    assert source not in database.files()


def test_constructor_and_api_reject_artifact_source_collision_before_changes(tmp_path, monkeypatch):
    _, runner = delivery(tmp_path, monkeypatch)
    initial = (runner / CHECKPOINT).read_bytes()
    with pytest.raises(ValueError):
        OfficialCheckpointPersistence(runner, receipt_path=runner / CHECKPOINT)
    baseline, _ = snapshot_baseline(runner)
    batch = capture_pending(runner, baseline, baseline, now=NOW)
    with pytest.raises(ValueError):
        publish_pending(runner, batch, receipt_path=runner / CHECKPOINT)
    with pytest.raises(ValueError):
        OfficialCheckpointPersistence(runner, pending_path=runner / RECEIPT)
    assert (runner / CHECKPOINT).read_bytes() == initial


def test_source_atomic_temporary_symlink_is_rejected_before_outside_write(tmp_path, monkeypatch):
    _, runner = delivery(tmp_path, monkeypatch)
    outside = tmp_path / "outside.json"
    outside.write_text("outside must survive\n")
    (runner / (CHECKPOINT + ".tmp")).symlink_to(outside)
    with pytest.raises(ValueError, match="symlinks"):
        OfficialCheckpointPersistence(runner)
    assert outside.read_text() == "outside must survive\n"


def test_empty_remote_checkpoint_is_not_treated_as_initial_creation(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    database.commit({CHECKPOINT: {}})
    with pytest.raises(ValueError, match="cohort"):
        publisher.persist()
    assert not (runner / RECEIPT).exists()


def test_symlink_rejection_never_restores_frozen_state_through_outside_directory(tmp_path, monkeypatch):
    _, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    save_result(runner)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "checkpoint.json").write_text("outside must survive\n")
    parent = (runner / CHECKPOINT).parent
    saved = parent.with_name("saved-checkpoint")
    parent.rename(saved)
    parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinks"):
        publisher.persist()
    assert (outside / "checkpoint.json").read_text() == "outside must survive\n"


@pytest.mark.parametrize("raw", ['{"a":1,"a":2}', '{"a":NaN}', '{"a":1e10000}'])
def test_corrupt_source_is_rejected_before_recovery_or_a_commit(tmp_path, monkeypatch, raw):
    database, runner = delivery(tmp_path, monkeypatch)
    before = database.commits()
    publisher = persistence(runner)
    (runner / CHECKPOINT).write_text(raw)
    with pytest.raises(ValueError):
        publisher.persist()
    assert not (runner / PENDING).exists()
    assert (runner / CHECKPOINT).read_text() == raw
    assert database.commits() == before


# The workflow's final step runs in a new process after the batch, including
# when the batch was interrupted: it only has the files the batch left behind.


def run_final_cli(runner, monkeypatch):
    monkeypatch.chdir(runner)
    return final_cli([])


def no_database_reads(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the loaded files already hold this snapshot")
    monkeypatch.setattr(primary, "read_files", refuse)


def test_finished_batch_is_already_acknowledged_without_reading_the_database(tmp_path, monkeypatch, capsys):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    save_result(runner, 123)
    receipt = publisher.persist()
    # Another writer moved on and the hourly cleanup may have dropped this
    # batch's snapshot: the final step must not need it.
    database.commit({"data/other.json": {"newer": True}})
    commits = database.commits()
    no_database_reads(monkeypatch)
    assert run_final_cli(runner, monkeypatch) == 0
    assert f"OFFICIAL_CHECKPOINT_ALREADY_ACKNOWLEDGED {receipt.published_revision}" in capsys.readouterr().out
    assert database.commits() == commits


def test_interrupt_after_ack_preserves_observation_eleven_via_final_cli(tmp_path, monkeypatch, capsys):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    save_result(runner, 123)
    first = publisher.persist()
    expected = save_result(runner, 456)
    assert read_json(runner / PENDING)["recovery_eligible"] is False
    assert run_final_cli(runner, monkeypatch) == 0
    second = PublicationReceipt.from_dict(read_json(runner / RECEIPT))
    assert second.published_revision == database.digest() != first.published_revision
    assert f"OFFICIAL_CHECKPOINT_RECOVERED {second.published_revision}" in capsys.readouterr().out
    assert database.json(CHECKPOINT) == expected
    batch = read_json(runner / PENDING)
    assert batch["recovery_eligible"] is False
    assert batch["input_revision"] == first.published_revision


def test_final_fallback_uses_the_loaded_snapshot_for_a_saved_uncommitted_observation(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    expected = save_result(runner)
    assert not (runner / PENDING).exists()
    # Another job's commit between the load and the final step stays.
    database.commit({"data/other.json": {"newer": True}})
    assert run_final_cli(runner, monkeypatch) == 0
    assert database.json(CHECKPOINT) == expected
    assert database.json("data/other.json") == {"newer": True}
    assert read_json(runner / PENDING)["baseline"]["checkpoint"]["official_results"] == {}


def test_final_step_after_a_batch_that_never_started_keeps_every_value(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    before = {path: json.loads(raw) for path, raw in database.files().items()}
    no_database_reads(monkeypatch)
    assert run_final_cli(runner, monkeypatch) == 0
    assert {path: json.loads(raw) for path, raw in database.files().items()} == before
    assert read_json(runner / PENDING)["recovery_eligible"] is False


def test_changed_acknowledged_batch_cannot_reuse_an_older_receipt(tmp_path, monkeypatch):
    _, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    publisher.persist()
    batch = read_json(runner / PENDING)
    batch["observed_at"] = "2026-10-09T10:00:00Z"
    write_json(runner / PENDING, batch)
    with pytest.raises(ValueError, match="differs from its frozen publication receipt"):
        run_final_cli(runner, monkeypatch)


def test_snapshot_baseline_reads_disk_only_while_it_still_holds_the_snapshot(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    loaded = database.digest()
    expected = {"checkpoint": checkpoint(), "master": {"version": 1, "games": [], "count": 0}}
    present = {"checkpoint": True, "master": True}
    reads, read_files = [], primary.read_files
    def recorded(repository, paths=None, **kwargs):
        reads.append((repository, list(paths), kwargs))
        return read_files(repository, paths, **kwargs)
    monkeypatch.setattr(primary, "read_files", recorded)
    assert snapshot_baseline(runner) == snapshot_baseline(runner, loaded) == (expected, present)
    assert reads == []
    save_result(runner)
    assert snapshot_baseline(runner) == (expected, present)
    assert reads == [(BACKEND, [CHECKPOINT], {"revision": loaded})]
    with pytest.raises(ValueError, match="snapshot digest"):
        snapshot_baseline(runner, "a" * 40)


def test_snapshot_baseline_distinguishes_an_absent_source(tmp_path, monkeypatch):
    database = BackendDatabase({CHECKPOINT: checkpoint()}).install(monkeypatch)
    runner = database.load(tmp_path / "runner")
    assert snapshot_baseline(runner) == (
        {"checkpoint": checkpoint(), "master": {}}, {"checkpoint": True, "master": False})


def test_snapshot_baseline_needs_a_loaded_checkout(tmp_path):
    with pytest.raises(ValueError, match="Load the backend state"):
        snapshot_baseline(tmp_path)


def test_latest_follower_evidence_survives_stale_local_success():
    baseline = checkpoint()
    observed = deepcopy(baseline)
    latest = deepcopy(baseline)
    observed["official_results"]["123"] = observation(123, 10)
    newer = datetime(2026, 10, 9, 2, tzinfo=timezone.utc)
    latest["official_results"]["123"] = observation(123, 6000, newer)
    merged = merge_official_checkpoint(latest, baseline, observed)
    assert merged["official_results"]["123"] == latest["official_results"]["123"]


def test_newer_failure_cooldown_is_not_cleared_by_old_success():
    baseline = checkpoint()
    observed, latest = deepcopy(baseline), deepcopy(baseline)
    observed.update(community_last_success_at=NOW.isoformat(), community_cooldown=None,
                    next_request_after_taipei=None)
    latest.update(rate_limit_count=2, next_request_after_taipei="2026-10-09T04:00:00+00:00",
        community_cooldown={"observed_at": "2026-10-09T02:00:00+00:00",
                            "retry_at": "2026-10-09T04:00:00+00:00"})
    merged = merge_official_checkpoint(latest, baseline, observed)
    assert merged["community_cooldown"] == latest["community_cooldown"]
    assert merged["next_request_after_taipei"] == latest["next_request_after_taipei"]


def test_twitch_withdrawal_and_group_resolution_survive_unchanged_worker_fields():
    baseline = checkpoint()
    baseline["pending_candidates"]["123"] = {"appid": 123, "group_id64": None, "priority": "Twitch"}
    observed, latest = deepcopy(baseline), deepcopy(baseline)
    observed["official_results"]["456"] = observation(456)
    latest["pending_candidates"]["123"] = {"appid": 123, "group_id64": "1234", "normal": True}
    merged = merge_official_checkpoint(latest, baseline, observed)
    assert merged["pending_candidates"] == latest["pending_candidates"]


def test_cohort_switch_cannot_accept_stale_worker_state():
    latest = checkpoint()
    latest["cohort"] = "different-cohort"
    with pytest.raises(ValueError, match="cohort"):
        merge_official_checkpoint(latest, checkpoint(), checkpoint())


def test_master_union_recounts_games_and_preserves_newer_whole_row():
    baseline = {"games": [], "count": 0}
    latest = {"games": [{"appid": 123, "followers": 7000,
        "follower_checked_at": "2026-10-09T02:00:00Z", "admission": "new"}], "count": 1}
    observed = {"games": [{"appid": 123, "followers": 5000,
        "follower_checked_at": NOW.isoformat(), "admission": "old"}, {"appid": 456}], "count": 2}
    result = merge_master(latest, baseline, observed)
    assert result["count"] == 2
    assert next(row for row in result["games"] if row["appid"] == 123) == latest["games"][0]


def test_conflicting_scalar_and_duplicate_master_ids_fail_closed():
    with pytest.raises(MergeConflict):
        merge_json_three_way({"a": 1}, {"a": 0}, {"a": 2})
    with pytest.raises(ValueError):
        merge_master({"games": []}, {"games": []}, {"games": [{"appid": 123}, {"appid": 123}]})


def test_application_freezes_before_mutations_and_counts_own_outcome_after_remote_reload(tmp_path, monkeypatch):
    database, runner = delivery(tmp_path, monkeypatch)
    publisher = persistence(runner)
    candidate = {"appid": 123, "group_id64": observation()["group_id64"],
                 "release_date": "2026-10-10", "queue_source": "ordinary"}
    paths = OfficialPaths(frozen=runner / "frozen", eligible=runner / "eligible.json",
        prefilter=runner / "prefilter.json", official_cache=runner / "cache.json",
        original_official=runner / "original.json", checkpoint=runner / CHECKPOINT,
        master=runner / MASTER, output=runner / "output/steam_official_daily_catchup",
        cohort=checkpoint()["cohort"])
    inputs = {paths.frozen / "source_queue.json": [], paths.frozen / "source_unresolved.json": [],
              paths.frozen / "checkpoint.json": {"official_results": {}},
              paths.eligible: {"games": []}, paths.prefilter: {},
              paths.official_cache: {"games": {}}, paths.original_official: {}}
    captured, fetches, pushed = [], [], []
    def begin(cp, master):
        captured.append(deepcopy(cp))
        publisher.begin(cp, master)
    def recheck(cp, master):
        cp["before_requests_mutation"] = True
        return 0
    class Client:
        def __init__(self, **kwargs):
            pass
        def fetch(self, *args, **kwargs):
            fetches.append(True)
            return FollowerOutcome("ok", NOW, followers=1000)
    def push():
        if not pushed:
            newer = datetime(2026, 10, 9, 2, tzinfo=timezone.utc)
            database.commit({CHECKPOINT: {**database.json(CHECKPOINT), "official_results": {
                "123": observation(123, 6000, newer), "888": observation(888, 7000, newer)}}})
        publisher.persist()
        pushed.append(True)
        return True
    services = OfficialBatchServices(
        read=lambda path: deepcopy(inputs[path]) if path in inputs else read_json(path),
        save=write_json, exists=lambda path: path.is_file(),
        clock=lambda: NOW, monotonic=lambda: 100, sleep=lambda delay: None,
        session_factory=lambda: SimpleNamespace(headers={}),
        make_queue=lambda *args: ([candidate], {"status": "current_day_prefilter_complete"}),
        git_push=push, reverify_pending_store_dates=recheck,
        retry_pending_content_dispatches=lambda cp: 0,
        verify_store_date_for_result=lambda *args: pytest.fail("No Store HTTP below 5000"),
        upsert_qualified_master=lambda *args: pytest.fail("No master promotion"),
        dispatch_content_event=lambda *args: pytest.fail("No dispatch"),
        follower_client_factory=Client, follower_cache_factory=OfficialFollowerCache,
        cooldown_factory=CooldownStore, begin_persistence=begin)
    result = run_official_batch(SimpleNamespace(max_requests=1, interval=8,
        max_seconds=3450, save_every=1), paths=paths, services=services)
    report = read_json(paths.output / "report.json")
    assert "before_requests_mutation" not in captured[0]
    assert len(fetches) == 1 and len(pushed) == 2
    assert report["official_new_this_run"] == 1
    assert report["new_ge5000_this_run"] == 0
    assert report["remaining_queue"] == 0
    assert read_json(paths.checkpoint)["official_results"]["123"]["official_followers"] == 6000
    assert result.state_persisted is True
