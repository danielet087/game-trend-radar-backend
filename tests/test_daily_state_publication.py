"""Daily private publication against the backend source in SQLite; no Steam requests."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from radar_core.publication import PublicationScopeError, snapshot_revision
from radar_core.storage.sql import StorageError
from radar_backend.jobs.persist_daily_state import main
from radar_backend.publication.daily_state import (
    CACHE, CATALOG, DASHBOARD, ELIGIBLE, MASTER, PREFILTER, STATE,
    capture_daily_baseline, freeze_daily_state, publish_daily_reset, publish_daily_state,
)
from radar_backend.publication.steam import read_json, state_revision, write_json
from radar_backend.state.official_merge import MergeConflict
from scripts.external_schedule import daily_slot
from tests.backend_database import BackendDatabase, hooked_workspace, refuse_commits
from tests.frontend_database import race_once

CLOCK = datetime(2026, 10, 8, 15, 59, 59, tzinfo=timezone.utc)


def seed(tmp_path, monkeypatch, *, dashboard_failure=False, without=()):
    """The backend source in the database, and a job checkout that has loaded it."""
    values = {
        STATE: {"version": 1, "mode": "two_phase_steam_year", "anchor_date": "2026-10-07",
                "phase": "discovery", "days_scanned": 2},
        CATALOG: {"games": [{"appid": 10, "name": "Known"}], "count": 1},
        PREFILTER: {"version": 1, "games": {}, "next_index": 0, "complete": False},
        ELIGIBLE: {"version": 1, "games": [], "count": 0},
        MASTER: {"version": 2, "games": [{"appid": 10, "name": "Known", "followers": 5000}]},
        CACHE: {"games": {"10": {"followers": 5000, "checked_at": "2026-10-07T01:00:00Z"}}},
        DASHBOARD: {"previous": True},
    }
    database = BackendDatabase({path: value for path, value in values.items() if path not in without})
    database.install(monkeypatch)
    root = tmp_path / "backend"
    # This fixture represents the existing offline dashboard CLI port. Its real
    # queue projection is covered by the scheduler queue status tests.
    package = root / "radar_backend/jobs"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "publish_steam.py").write_text(
        "import argparse,json\nfrom pathlib import Path\n"
        "p=argparse.ArgumentParser();p.add_argument('command');p.add_argument('--observed-at');a=p.parse_args()\n"
        "path=Path('data/scheduler_queue_status.json')\n"
        + ("path.write_text('{}');raise SystemExit(1)\n" if dashboard_failure else
           "path.write_text(json.dumps({'observed_at':a.observed_at}))\n"))
    return database, database.load(root)


def baseline(root):
    return capture_daily_baseline(root, input_revision=state_revision(root), now=CLOCK)


def advance(root):
    state = read_json(root / STATE)
    state["days_scanned"] = 4
    write_json(root / STATE, state)


def reset(root, **kwargs):
    return publish_daily_reset(root, **{
        "input_revision": "initial", "now": CLOCK, "event_name": "workflow_dispatch",
        "trigger_source": "cloudflare", "refresh_today": True, "target_slot": "2026-10-08T10:00:00Z", **kwargs})


def test_capture_observation_and_actual_acknowledged_snapshot(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    assert base["input_revision"] == database.digest()
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    original = deepcopy(frozen)
    receipt = publish_daily_state(root, frozen)
    assert frozen == original
    assert database.json(STATE)["days_scanned"] == 4
    assert receipt.published_revision == database.digest() == state_revision(root)
    assert receipt.payload_revision == snapshot_revision(frozen)
    assert receipt.input_revision == base["input_revision"]
    assert database.json(DASHBOARD)["observed_at"] == CLOCK.isoformat()
    assert not list(root.rglob("__pycache__"))


def test_commit_race_replays_frozen_inputs_and_preserves_unrelated_remote_data(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    clocks = []
    race = race_once(database, {"data/other.json": {"another_owner": True}})
    def before_commit(workspace, attempt):
        clocks.append(read_json(root / DASHBOARD)["observed_at"])
        race(workspace, attempt)
    receipt = publish_daily_state(root, frozen, repository=hooked_workspace(root, before_commit))
    assert receipt.attempts == 2
    assert database.json(STATE)["days_scanned"] == 4
    assert database.json("data/other.json") == {"another_owner": True}
    assert clocks == [CLOCK.isoformat(), CLOCK.isoformat()]


def test_repeated_batch_is_acknowledged_as_the_same_commit(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    frozen = freeze_daily_state(root, baseline(root), now=CLOCK)
    first = publish_daily_state(root, frozen)
    commits = database.commits()
    second = publish_daily_state(root, frozen)
    assert first.changed is True and second.changed is False
    assert second.published_revision == first.published_revision == database.digest()
    assert database.commits() == commits


def test_daily_private_merge_keeps_remote_new_master_and_cache_appids(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    incoming = read_json(root / MASTER)
    incoming["games"].append({"appid": 20, "name": "Local", "followers": 6000})
    write_json(root / MASTER, incoming)
    cached = read_json(root / CACHE)
    cached["games"]["20"] = {"followers": 6000, "checked_at": "2026-10-08T01:00:00Z"}
    write_json(root / CACHE, cached)
    write_json(root / "output/steam_upcoming.json", {"games": incoming["games"]})
    frozen = freeze_daily_state(root, base, now=CLOCK)
    theirs, theirs_cache = database.json(MASTER), database.json(CACHE)
    theirs["games"].append({"appid": 30, "name": "Twitch", "followers": 7000, "source": "twitch"})
    theirs_cache["games"]["30"] = {"followers": 7000, "checked_at": "2026-10-08T02:00:00Z"}
    database.commit({MASTER: theirs})
    database.commit({CACHE: theirs_cache})
    receipt = publish_daily_state(root, frozen)
    assert {row["appid"] for row in database.json(MASTER)["games"]} == {10, 20, 30}
    assert set(database.json(CACHE)["games"]) == {"10", "20", "30"}
    assert receipt.published_revision == database.digest()


def test_a_batch_is_saved_after_the_old_cache_left_the_database(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch, without=(CACHE,))
    base = baseline(root)
    advance(root)
    incoming = read_json(root / MASTER)
    incoming["games"].append({"appid": 20, "name": "Local", "followers": 6000})
    write_json(root / MASTER, incoming)
    write_json(root / "output/steam_upcoming.json", {"games": incoming["games"]})
    frozen = freeze_daily_state(root, base, now=CLOCK)
    assert MASTER in frozen["observed"] and CACHE not in frozen["observed"]
    publish_daily_state(root, frozen)
    assert database.json(STATE)["days_scanned"] == 4
    assert {row["appid"] for row in database.json(MASTER)["games"]} == {10, 20}
    assert not (root / CACHE).exists()


def test_a_cache_that_disappears_during_the_run_still_stops_the_save(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    write_json(root / "output/steam_upcoming.json", {"games": []})
    (root / CACHE).unlink()
    with pytest.raises(ValueError, match="Daily input is missing"):
        freeze_daily_state(root, base, now=CLOCK)


def test_master_and_cache_are_not_owned_without_this_runner_batch_output(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    assert MASTER not in frozen["observed"] and CACHE not in frozen["observed"]
    master = database.json(MASTER)
    master["games"][0]["followers"] = 9000
    database.commit({MASTER: master})
    publish_daily_state(root, frozen)
    assert database.json(MASTER)["games"][0]["followers"] == 9000


def test_conflicting_newer_daily_progress_fails_without_remote_overwrite(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    state = database.json(STATE)
    state.update(anchor_date="2026-10-09", days_scanned=0)
    database.commit({STATE: state})
    before = database.commits()
    with pytest.raises(MergeConflict):
        publish_daily_state(root, frozen)
    assert database.commits() == before
    assert database.json(STATE) == state


@pytest.mark.parametrize("required", [STATE, CATALOG])
def test_missing_latest_required_input_cannot_acknowledge_empty_replacement(tmp_path, monkeypatch, required):
    database, root = seed(tmp_path, monkeypatch)
    frozen = freeze_daily_state(root, baseline(root), now=CLOCK)
    database.commit(deleted=[required])
    before = database.commits()
    with pytest.raises(ValueError, match="missing"):
        publish_daily_state(root, frozen)
    assert database.commits() == before


def test_conflicting_optional_candidate_added_remotely_is_not_hidden(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch, without=(PREFILTER,))
    base = baseline(root)
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    database.commit({PREFILTER: {"complete": True, "games": {"99": {"priority": True}}}})
    with pytest.raises(MergeConflict):
        publish_daily_state(root, frozen)


def test_unchanged_optional_remote_deletion_stays_deleted(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    frozen = freeze_daily_state(root, baseline(root), now=CLOCK)
    database.commit(deleted=[ELIGIBLE])
    publish_daily_state(root, frozen)
    assert ELIGIBLE not in database.files()
    assert not (root / ELIGIBLE).exists()


def test_reset_clock_is_read_once_even_when_a_commit_race_crosses_taiwan_midnight(tmp_path, monkeypatch):
    import radar_backend.publication.daily_state as module
    database, root = seed(tmp_path, monkeypatch)
    calls = []
    class CrossingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            calls.append(True)
            return CLOCK if len(calls) == 1 else CLOCK + timedelta(seconds=2)
    monkeypatch.setattr(module, "datetime", CrossingClock)
    receipt = reset(root, now=None, repository=hooked_workspace(
        root, race_once(database, {"data/other.json": {"midnight": True}})))
    assert receipt.attempts == 2
    assert calls == [True]
    state = database.json(STATE)
    assert state["anchor_date"] == state["last_reset_date_taipei"] == "2026-10-08"
    assert state["daily_refresh_slot"] == daily_slot(CLOCK.astimezone(module.TAIPEI).date())
    assert database.json(DASHBOARD)["observed_at"] == CLOCK.isoformat()


def test_cloudflare_current_day_complete_progress_is_resumed_without_reset(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    state = database.json(STATE)
    state.update(anchor_date="2026-10-08", phase="followers", days_scanned=365,
                 daily_refresh_slot="2026-10-07T16:00:00Z", last_reset_date_taipei="2026-10-08")
    database.commit({STATE: state})
    before_catalog = database.json(CATALOG)
    reset(root)
    assert database.json(STATE) == state
    assert database.json(CATALOG) == before_catalog


def test_manual_force_retry_resumes_another_writers_same_day_progress(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    initial = {**database.json(STATE), "anchor_date": "2026-10-08", "days_scanned": 200}
    database.commit({STATE: initial})
    database.load(root)
    receipt = reset(root, input_revision="manual", trigger_source="manual", target_slot="",
                    repository=hooked_workspace(
                        root, race_once(database, {STATE: {**initial, "days_scanned": 300}})))
    assert receipt.attempts == 2
    assert database.json(STATE)["days_scanned"] == 300
    assert database.json(CATALOG)["count"] == 1


def test_reset_refuses_newer_anchor_and_stale_cloudflare_slot(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    database.commit({STATE: {**database.json(STATE), "anchor_date": "2026-10-09"}})
    before = database.commits()
    with pytest.raises(MergeConflict, match="newer"):
        reset(root, input_revision="old", trigger_source="manual", target_slot="")
    with pytest.raises(ValueError, match="skipped"):
        reset(root, input_revision="old", target_slot="2026-10-07T10:00:00Z")
    assert database.commits() == before


def test_dashboard_failure_retains_previous_latest_snapshot_and_warns(tmp_path, monkeypatch, capsys):
    database, root = seed(tmp_path, monkeypatch, dashboard_failure=True)
    base = baseline(root)
    advance(root)
    receipt = publish_daily_state(root, freeze_daily_state(root, base, now=CLOCK))
    assert receipt.published_revision == database.digest()
    assert database.json(DASHBOARD) == {"previous": True}
    assert "warning" in capsys.readouterr().out


def test_refused_cli_retains_frozen_progress_then_replays_without_recollection(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    assert main(["capture"]) == 0
    advance(root)
    original = read_json(root / STATE)
    output = root / "output/github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    receipt = root / "output/daily-state-publication.json"
    write_json(receipt, {"old_ack": True})
    before = database.commits()
    with monkeypatch.context() as outage:
        refuse_commits(outage)
        with pytest.raises(StorageError):
            main(["publish", "--max-attempts", "2"])
    assert database.commits() == before
    assert not receipt.exists()
    assert not output.exists()
    pending = read_json(root / "output/daily-state-pending.json")
    assert pending["observed"][STATE]["value"] == original
    assert read_json(root / STATE)["days_scanned"] == 4  # The refused candidate remains local.
    # The next invocation uses the saved frozen artifact despite a reload.
    database.load(root)
    assert read_json(root / STATE)["days_scanned"] == 2
    assert main(["publish"]) == 0
    assert database.json(STATE) == original
    assert read_json(receipt)["published_revision"] == database.digest()
    assert output.read_text() == "state_persisted=true\n"


def test_commands_need_a_checkout_loaded_from_the_database(tmp_path, monkeypatch):
    _, root = seed(tmp_path, monkeypatch)
    (root / ".radar-workspace.json").unlink()
    monkeypatch.chdir(root)
    with pytest.raises(ValueError, match="Load the backend state"):
        main(["capture"])
    assert not (root / "output/daily-state-baseline.json").exists()


@pytest.mark.parametrize("path", [STATE, CATALOG, MASTER])
def test_source_symlink_is_rejected_before_freezing_or_refresh(tmp_path, monkeypatch, path):
    _, root = seed(tmp_path, monkeypatch)
    outside = tmp_path / "outside.json"
    write_json(outside, {"private": True})
    (root / path).unlink()
    (root / path).symlink_to(outside)
    with pytest.raises(ValueError, match="escapes|symlink"):
        baseline(root)


def test_corrupt_latest_input_fails_closed_without_remote_commit(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    frozen = freeze_daily_state(root, baseline(root), now=CLOCK)
    database.commit({CATALOG: b'{"games":[],"games":[]}'})
    before = database.commits()
    with pytest.raises((ValueError, StorageError)):
        publish_daily_state(root, frozen)
    assert database.commits() == before


def test_same_appid_newer_official_evidence_is_never_rolled_back(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    original = read_json(root / MASTER)
    original["games"][0].update(followers=6000, follower_checked_at="2026-10-08T01:00:00Z")
    write_json(root / MASTER, original)
    write_json(root / "output/steam_upcoming.json", {"games": original["games"]})
    frozen = freeze_daily_state(root, base, now=CLOCK)
    latest = database.json(MASTER)
    latest["games"][0].update(followers=7000, follower_checked_at="2026-10-08T02:00:00Z")
    database.commit({MASTER: latest})
    receipt = publish_daily_state(root, frozen)
    assert database.json(MASTER) == latest
    assert receipt.published_revision == database.digest()


def test_same_appid_divergent_official_cache_evidence_fails_closed(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    cache = read_json(root / CACHE)
    cache["games"]["10"].update(followers=6000, checked_at="2026-10-08T01:00:00Z")
    write_json(root / CACHE, cache)
    write_json(root / "output/steam_upcoming.json", {"games": []})
    frozen = freeze_daily_state(root, base, now=CLOCK)
    latest = database.json(CACHE)
    latest["games"]["10"].update(followers=7000, checked_at="2026-10-08T02:00:00Z")
    database.commit({CACHE: latest})
    before = database.commits()
    with pytest.raises(MergeConflict):
        publish_daily_state(root, frozen)
    assert database.json(CACHE) == latest
    assert database.commits() == before


def test_candidate_progress_race_fails_closed_instead_of_claiming_persisted(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    raced = {**database.json(STATE), "phase": "date_precision", "days_scanned": 365}
    with pytest.raises(MergeConflict):
        publish_daily_state(root, frozen, repository=hooked_workspace(root, race_once(database, {STATE: raced})))
    assert database.json(STATE)["phase"] == "date_precision"
    assert database.json(STATE)["days_scanned"] == 365


def test_pending_reuse_cannot_switch_baselines(tmp_path, monkeypatch):
    _, root = seed(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    main(["capture"])
    basepath = root / "output/daily-state-baseline.json"
    original = read_json(basepath)
    write_json(root / "output/daily-state-pending.json", freeze_daily_state(root, original, now=CLOCK))
    altered = deepcopy(original)
    altered["input_revision"] = "different-baseline"
    write_json(basepath, altered)
    with pytest.raises(ValueError, match="another baseline"):
        main(["publish"])


@pytest.mark.parametrize("value", [True, "1", 2])
def test_baseline_version_is_strict_and_validation_precedes_refresh(tmp_path, monkeypatch, value):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    base["schema_version"] = value
    advance(root)
    before = database.commits()
    with pytest.raises(ValueError, match="schema"):
        freeze_daily_state(root, base, now=CLOCK)
    assert read_json(root / STATE)["days_scanned"] == 4
    assert database.commits() == before


def test_unowned_dirty_source_is_not_committed_or_discarded(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    frozen = freeze_daily_state(root, baseline(root), now=CLOCK)
    before = database.commits()
    # The master belongs to this delivery only after a Followers batch output.
    write_json(root / MASTER, {"version": 2, "games": [], "edited": "elsewhere"})
    with pytest.raises(PublicationScopeError):
        publish_daily_state(root, frozen)
    assert database.commits() == before
    assert read_json(root / MASTER)["edited"] == "elsewhere"


def test_receipt_pending_and_baseline_paths_cannot_collide(tmp_path, monkeypatch):
    _, root = seed(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    main(["capture"])
    base = read_json(root / "output/daily-state-baseline.json")
    with pytest.raises(ValueError, match="overwrite"):
        main(["publish", "--receipt", "output/daily-state-baseline.json"])
    with pytest.raises(ValueError, match="overwrite"):
        main(["publish", "--pending", "output/daily-state-baseline.json"])
    assert read_json(root / "output/daily-state-baseline.json") == base


def test_source_temporary_symlink_is_rejected_before_any_external_write(tmp_path, monkeypatch):
    database, root = seed(tmp_path, monkeypatch)
    base = baseline(root)
    advance(root)
    frozen = freeze_daily_state(root, base, now=CLOCK)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep external content")
    path = root / STATE
    path.with_suffix(path.suffix + ".tmp").symlink_to(outside)
    before = database.commits()
    with pytest.raises(ValueError, match="symlink|escapes"):
        publish_daily_state(root, frozen)
    assert outside.read_text() == "keep external content"
    assert database.commits() == before


@pytest.mark.parametrize("command,argument,path", [
    ("capture", "--output", "output/daily-state-baseline.json"),
    ("publish", "--receipt", "output/daily-state-publication.json"),
    ("publish", "--pending", "output/daily-state-pending.json"),
])
def test_artifact_temporary_symlink_is_rejected_before_external_write(tmp_path, monkeypatch,
                                                                    command, argument, path):
    database, root = seed(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    main(["capture"])
    outside = tmp_path / "outside.txt"
    outside.write_text("keep external artifact")
    destination = root / path
    destination.with_suffix(destination.suffix + ".tmp").symlink_to(outside)
    before = database.commits()
    with pytest.raises(ValueError, match="symlink|escapes"):
        main([command, argument, path])
    assert outside.read_text() == "keep external artifact"
    assert database.commits() == before


def test_artifact_literal_symlink_and_symlink_parent_are_rejected(tmp_path, monkeypatch):
    _, root = seed(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    output = root / "output"
    output.mkdir()
    sentinel = output / "sentinel.json"
    write_json(sentinel, {"keep": True})
    link = output / "baseline.json"
    link.symlink_to(sentinel)
    with pytest.raises(ValueError, match="symlink"):
        main(["capture", "--output", str(link)])
    assert read_json(sentinel) == {"keep": True}
    link.unlink()
    directory = output / "redirect"
    directory.symlink_to(output, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        main(["capture", "--output", str(directory / "baseline.json")])
