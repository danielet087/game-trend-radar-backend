"""Growth delivery preserves concurrent work and requires actual acknowledgements.

The checkpoint commits to the backend source and the public growth files to the
frontend source, both in one database: SQLite here (tests/backend_database.py)."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex

import pytest
import yaml

from scripts.external_schedule import growth_collection_complete
from scripts.persist_growth_checkpoint import merge_growth_checkpoint, stamp_report
from radar_backend.domain.growth import validated_group_resolution
from radar_backend.publication.growth import growth_checkpoint_payload, growth_publication_payload, stamp_growth_publication
from radar_backend.publication.checkpoint_delivery import publish_growth_checkpoint
from radar_backend.publication.steam import publish_growth
from radar_backend.state.official_followers import GROWTH_GROUPS, OfficialFollowerCache
from radar_core.publication import PublicationError
from radar_core.storage import primary_store
from radar_core.storage.sql import StorageError
from radar_backend.jobs.publish_steam import main as publish_steam
from tests.backend_database import BackendDatabase, hooked_workspace, refuse_commits
from tests.frontend_database import FrontendDatabase, HookedWorkspace, race_once

ROOT = Path(__file__).resolve().parents[1]
CHECKPOINT = "experiments/steam_official_daily_catchup/checkpoint.json"
GID = "103582791429521531"
NOW = datetime(2026, 10, 2, 2, tzinfo=timezone.utc)


def observation(aid=1, at="2026-10-02T01:00:00Z", followers=5001):
    return {
        "appid": aid, "group_id64": GID, "official_followers": followers,
        "official_checked_at_taipei": at,
        "official_source": "Steam Community XML memberCount",
    }


def report(status="ok", at="2026-10-02T01:00:00Z"):
    return {
        "reason": "completed", "errors": [], "eligible": 1,
        "measurements": [{"appid": 1, "followers": 5001, "at": at}],
        "events": [{"status": status, "observed_at": at}],
    }


def limited(at, retry):
    return {
        "rate_limit_count": 1, "temporary_error_count": 0,
        "next_request_after_taipei": retry,
        "community_cooldown": {"updated_at": at, "observed_at": at, "retry_at": retry},
    }


def successful(at):
    return {
        "rate_limit_count": 0, "temporary_error_count": 0,
        "next_request_after_taipei": None, "community_cooldown": None,
        "community_last_success_at": at,
    }


def resolution(status="not_found", at="2026-10-02T01:00:00Z"):
    receipt = {"status": status, "checked_at": at,
               "source": "Steam ISteamUser/ResolveVanityURL", "attempted": True}
    if status in {"not_found", "resolved"}:
        receipt.update(http=200, api_result=42 if status == "not_found" else 1)
    if status != "resolved":
        receipt["retry_at"] = "2026-10-03T01:00:00Z"
    return receipt


def resolution_row(aid=1, status="not_found", at="2026-10-02T01:00:00Z"):
    row = {"appid": aid, "group_resolution": resolution(status, at)}
    if status == "resolved":
        row["group_id64"] = GID
    return row


def availability_report():
    return {"coverage_schema_version": 2, "generated_at": NOW.isoformat(),
            "collection_date_taipei": "2026-10-02", "eligible_appids": [1],
            "eligible": 1, "measurements": [], "pending": [], "errors": [],
            "events": [], "reason": "completed", "collection_complete": True,
            "measurement_complete": False, "unavailable": [
                {"appid": 1, "reason": "official_group_not_found", "group_resolution": resolution()}]}


def test_identity_receipts_persist_separately_without_erasing_official_history():
    official = observation(at="2026-10-01T01:00:00Z", followers=9500)
    baseline = {"official_growth_observations": {"2": {**official, "appid": 2}}}
    cache = OfficialFollowerCache(deepcopy(baseline))
    cache.remember_group_resolution(1, resolution_row(status="network_error"))
    assert cache.group_resolution(1)["status"] == "network_error"
    cache.remember_group_resolution(1, resolution_row(at="2026-10-02T01:30:00Z"))
    merged = merge_growth_checkpoint(baseline, baseline, cache.checkpoint, availability_report())
    assert merged[GROWTH_GROUPS]["1"]["group_resolution"]["status"] == "not_found"
    assert merged["official_growth_observations"] == baseline["official_growth_observations"]
    assert "followers" not in merged[GROWTH_GROUPS]["1"]
    assert "official_followers" not in merged[GROWTH_GROUPS]["1"]
    assert OfficialFollowerCache(merged).group_id(1) is None


@pytest.mark.parametrize("field", ["pending_candidates", "unresolved_candidates", "official_growth_observations"])
def test_stale_missing_group_cannot_overwrite_a_remotely_resolved_group(field):
    observed = {GROWTH_GROUPS: {"1": resolution_row()}}
    live = resolution_row(status="resolved", at="2026-10-02T01:30:00Z")
    if field == "official_growth_observations":
        live = observation(at="2026-10-02T01:30:00Z", followers=9600)
    latest = {field: {"1": live}, "queue": [{"appid": 99}]}
    merged = merge_growth_checkpoint(latest, {}, observed, availability_report())
    assert merged == latest
    assert OfficialFollowerCache(merged).group_id(1) == GID


def test_canonical_resolution_merge_keeps_newest_remote_evidence_and_unknown_metadata():
    latest = {GROWTH_GROUPS: {"1": {**resolution_row(at="2026-10-02T01:30:00Z"), "future_field": "keep"}}}
    observed = {GROWTH_GROUPS: {"1": resolution_row(status="resolved")}}
    assert merge_growth_checkpoint(latest, {}, observed, report()) == latest
    observed[GROWTH_GROUPS]["1"] = resolution_row(status="resolved", at="2026-10-02T01:45:00Z")
    merged = merge_growth_checkpoint(latest, {}, observed, report())
    assert merged[GROWTH_GROUPS]["1"]["group_id64"] == GID
    assert merged[GROWTH_GROUPS]["1"]["future_field"] == "keep"


def test_known_official_group_is_not_replaced_by_newer_missing_mapping():
    baseline = {"official_results": {"1": observation(at="2026-10-01T01:00:00Z")}}
    cache = OfficialFollowerCache(deepcopy(baseline))
    cache.remember_group_resolution(1, resolution_row())
    assert cache.checkpoint == baseline


def test_missing_group_receipt_with_a_conflicting_group_id_is_rejected():
    with pytest.raises(ValueError, match="Unverified growth group resolution"):
        OfficialFollowerCache({}).remember_group_resolution(1, {**resolution_row(), "group_id64": GID})


@pytest.mark.parametrize("bad", [
    {"status": "not_found", "checked_at": "2026-10-02T01:00:00Z", "source": "Steam ISteamUser/ResolveVanityURL"},
    {**resolution(), "api_result": 1}, {**resolution(), "attempted": False},
    {**resolution(), "http": 429}, {**resolution(), "source": "SteamDB"},
])
def test_unverified_identity_failure_cannot_be_persisted_as_unavailable(bad):
    assert validated_group_resolution(bad) is None
    with pytest.raises(ValueError):
        OfficialFollowerCache({}).remember_group_resolution(1, bad)
    with pytest.raises(ValueError):
        merge_growth_checkpoint({}, {}, {GROWTH_GROUPS: {"1": {"appid": 1, "group_resolution": bad}}}, report())


def api_cooldown(status, at, retry=None):
    return {"status": status, "observed_at": at, "retry_at": retry,
            "source": "Steam ISteamUser/ResolveVanityURL", "attempts": 0 if status == "available" else 1}


def test_new_group_api_success_persists_and_stale_failures_cannot_restore_cooldown():
    latest = {"group_resolution_api_cooldown": api_cooldown("available", "2026-10-02T01:30:00Z")}
    stale = {"group_resolution_api_cooldown": api_cooldown("api_rate_limited", "2026-10-02T01:00:00Z", "2026-10-02T02:00:00Z")}
    assert merge_growth_checkpoint(latest, {}, stale, report()) == latest
    assert merge_growth_checkpoint(stale, stale, latest, report())["group_resolution_api_cooldown"] == latest["group_resolution_api_cooldown"]
    assert merge_growth_checkpoint(stale, {}, {"group_resolution_api_cooldown": api_cooldown("available", "2026-10-02T00:30:00Z")}, report()) == stale


@pytest.mark.parametrize("bad", [
    api_cooldown("available", "2026-10-02T01:00:00Z", "2026-10-02T02:00:00Z"),
    api_cooldown("api_rate_limited", "2026-10-02T01:00:00Z", "2026-10-02T00:00:00Z"),
    {**api_cooldown("available", "2026-10-02T01:00:00Z"), "attempts": True},
])
def test_invalid_group_api_cooldown_does_not_corrupt_checkpoint(bad):
    with pytest.raises(ValueError):
        merge_growth_checkpoint({}, {}, {"group_resolution_api_cooldown": bad}, report())


def test_only_new_observations_are_merged_and_latest_queue_and_unknown_fields_survive():
    baseline = {"queue": [{"appid": 1}], "official_results": {"2": {"old": True}},
                "official_growth_observations": {"1": observation(at="2026-10-01T01:00:00Z")}}
    observed = deepcopy(baseline)
    observed["queue"] = []  # Even an accidental local queue edit is not growth-owned.
    observed["official_growth_observations"]["1"] = observation()
    observed["official_growth_observations"]["3"] = observation(3)
    latest = {**deepcopy(baseline), "queue": [{"appid": 9}], "private_future_field": {"keep": True},
              "official_results": {"2": {"new": True}}}
    latest["official_growth_observations"]["1"] = observation(at="2026-10-02T01:30:00Z", followers=6000)
    original = deepcopy(latest)
    merged = merge_growth_checkpoint(latest, baseline, observed, report())
    assert latest == original
    assert merged["queue"] == [{"appid": 9}]
    assert merged["private_future_field"] == {"keep": True}
    assert merged["official_results"] == {"2": {"new": True}}
    assert merged["official_growth_observations"]["1"]["official_followers"] == 6000
    assert merged["official_growth_observations"]["3"]["official_followers"] == 5001


def test_same_timestamp_keeps_remote_observation_and_removed_remote_rows_are_not_resurrected():
    baseline = {"official_growth_observations": {"2": observation(2)}}
    observed = {"official_growth_observations": {"1": observation(), "2": observation(2)}}
    latest = {"official_growth_observations": {"1": observation(followers=6000)}}
    merged = merge_growth_checkpoint(latest, baseline, observed, report())
    assert set(merged["official_growth_observations"]) == {"1"}
    assert merged["official_growth_observations"]["1"]["official_followers"] == 6000


def test_new_observation_preserves_unknown_remote_metadata():
    old = {**observation(at="2026-10-01T01:00:00Z"), "future_metadata": {"keep": True}}
    latest = {"official_growth_observations": {"1": old}}
    observed = {"official_growth_observations": {"1": observation()}}
    merged = merge_growth_checkpoint(latest, {}, observed, report())
    assert merged["official_growth_observations"]["1"]["official_followers"] == 5001
    assert merged["official_growth_observations"]["1"]["official_checked_at_taipei"] == "2026-10-02T01:00:00Z"
    assert merged["official_growth_observations"]["1"]["future_metadata"] == {"keep": True}


def test_success_clears_the_cooldown_the_collector_actually_read():
    baseline = limited("2026-10-01T23:00:00Z", "2026-10-02T00:00:00Z")
    merged = merge_growth_checkpoint(baseline, baseline, successful("2026-10-02T01:00:00Z"), report())
    assert merged["community_cooldown"] is None
    assert merged["next_request_after_taipei"] is None
    assert merged["rate_limit_count"] == 0


def test_stale_success_cannot_clear_a_newer_remote_429():
    baseline = successful("2026-10-01T23:00:00Z")
    latest = {**baseline, **limited("2026-10-02T01:30:00Z", "2026-10-02T02:00:00Z")}
    merged = merge_growth_checkpoint(latest, baseline, successful("2026-10-02T01:00:00Z"), report())
    assert merged == latest


def test_results_of_an_identity_that_is_no_longer_active_are_not_merged():
    """The follower batch moved en-US's backoff aside and made zh-TW active
    while this collector, which read the en-US state, was still running."""
    baseline = limited("2026-10-02T00:30:00Z", "2026-10-02T03:00:00Z")
    latest = {**successful("2026-10-01T22:00:00Z"), "community_identity": {
        "active": "zh-TW", "primary": "zh-TW", "fallback": "en-US", "switched_at": "2026-10-02T00:45:00Z",
        "standby_retry_at": "2026-10-02T03:00:00Z", "standby_rate_limit_count": 1,
        "last_probe_at": None, "last_probe_status": None}}
    observed = {**limited("2026-10-02T01:00:00Z", "2026-10-02T04:00:00Z"), "rate_limit_count": 2}
    assert merge_growth_checkpoint(latest, baseline, observed, report("rate_limited")) == latest


def test_stale_429_cannot_restore_cooldown_after_newer_remote_success():
    baseline = {}
    latest = successful("2026-10-02T01:30:00Z")
    observed = limited("2026-10-02T01:00:00Z", "2026-10-02T02:00:00Z")
    assert merge_growth_checkpoint(latest, baseline, observed, report("rate_limited")) == latest


def test_new_timeout_retains_the_longest_existing_remote_retry_deadline():
    baseline = {}
    latest = limited("2026-10-02T00:00:00Z", "2026-10-02T03:00:00Z")
    latest["community_cooldown"]["future_field"] = "keep"
    observed = {"temporary_error_count": 1, "next_request_after_taipei": "2026-10-02T01:15:00Z"}
    merged = merge_growth_checkpoint(latest, baseline, observed, report("transport_or_xml_error"))
    assert datetime.fromisoformat(merged["next_request_after_taipei"]) == datetime(2026, 10, 2, 3, tzinfo=timezone.utc)
    assert merged["temporary_error_count"] == 1
    assert merged["community_cooldown"]["future_field"] == "keep"


def test_success_preserves_an_active_remote_failure_without_a_timestamp():
    latest = {"next_request_after_taipei": "2026-10-02T02:00:00Z", "temporary_error_count": 1}
    assert merge_growth_checkpoint(latest, {}, successful("2026-10-02T01:00:00Z"), report()) == latest


def test_stale_success_cannot_clear_a_new_timeout_using_an_older_429_receipt():
    baseline = limited("2026-10-01T23:00:00Z", "2026-10-02T00:00:00Z")
    latest = {**deepcopy(baseline), "next_request_after_taipei": "2026-10-02T02:00:00Z",
              "temporary_error_count": 1}
    assert merge_growth_checkpoint(latest, baseline, successful("2026-10-02T01:00:00Z"), report()) == latest


def test_interrupted_timeout_output_does_not_undo_newer_remote_success():
    latest = successful("2026-10-02T01:30:00Z")
    observed = {"temporary_error_count": 1, "next_request_after_taipei": "2026-10-02T02:00:00Z"}
    assert merge_growth_checkpoint(latest, {}, observed, {"measurements": []}) == latest


@pytest.mark.parametrize("malformed", [
    [], {"official_growth_observations": []}, {"community_cooldown": "broken"},
    {"rate_limit_count": True}, {"next_request_after_taipei": "2026-10-02"},
    {"official_growth_observations": {"1": {**observation(), "group_id64": "1"}}},
    {"official_growth_observations": {"1": {**observation(), "official_followers": False}}},
    {"official_growth_observations": {"1": {**observation(), "official_source": "SteamDB"}}},
])
def test_corrupt_state_never_becomes_an_empty_checkpoint(malformed):
    with pytest.raises(ValueError):
        merge_growth_checkpoint(malformed, {}, {}, report())


def test_missing_or_failed_delivery_never_reuses_a_previous_complete_receipt(tmp_path):
    path = tmp_path / "report.json"
    missing = stamp_report(path, state_persisted=False, published=False, now=NOW)
    assert missing["job_result"]["status"] == "failed"
    assert not growth_collection_complete(missing, NOW)
    path.write_text(json.dumps(report()), encoding="utf-8")
    complete = stamp_report(path, state_persisted=True, published=True, now=NOW)
    assert growth_collection_complete(complete, NOW)
    failed = stamp_report(path, state_persisted=True, published=False, now=NOW)
    assert failed["job_result"]["status"] == "failed"
    assert not growth_collection_complete(failed, NOW)


def workflow_steps():
    workflow = yaml.safe_load((ROOT / ".github/workflows/steam-public-growth.yml").read_text())
    return workflow, workflow["jobs"]["observe"]["steps"]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def checkpoint_delivery(tmp_path, monkeypatch):
    """The backend source in the database, and the job checkout after collection."""
    baseline = {"queue": [{"appid": 1}], "official_results": {"2": {"retained": True}}}
    database = BackendDatabase({CHECKPOINT: baseline}).install(monkeypatch)
    repo = database.load(tmp_path / "runner")
    write_json(repo / "output/growth-checkpoint-baseline.json", baseline)
    write_json(repo / "output/public-growth.json", report())
    write_json(repo / CHECKPOINT, {**baseline, "official_growth_observations": {"1": observation()}})
    return database, repo, baseline


def run_step(repo, monkeypatch, step_id):
    """A workflow publication command, run in this process against the SQLite database."""
    _, steps = workflow_steps()
    step = next(step for step in steps if step.get("id") == step_id)
    assert "FRONTEND_REPO_TOKEN" not in step["env"]
    # Expressions are expanded by Actions in production; locally the input
    # revision is a literal.
    script = step["run"].replace("${{ steps.catalog.outputs.revision }}", "local-catalog-input")
    command = shlex.split(script.replace("\\\n", " "))
    assert command[:3] == ["python", "-m", "radar_backend.jobs.publish_steam"]
    output = repo / f"{step_id}-output.txt"
    output.unlink(missing_ok=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    try:
        result = publish_steam(command[3:])
    except Exception as error:  # The step fails.
        result = error
    return result, output.read_text() if output.exists() else ""


def test_real_merge_persists_observations_without_overwriting_new_remote_queue(tmp_path, monkeypatch):
    database, repo, baseline = checkpoint_delivery(tmp_path, monkeypatch)
    loaded = database.digest()
    database.commit({CHECKPOINT: {**baseline, "queue": [{"appid": 9}], "future_field": "preserved"}})
    result, acknowledgement = run_step(repo, monkeypatch, "checkpoint")
    assert result == 0
    assert acknowledgement == "state_persisted=true\n"
    persisted = database.json(CHECKPOINT)
    assert persisted["queue"] == [{"appid": 9}]
    assert persisted["future_field"] == "preserved"
    assert persisted["official_growth_observations"]["1"] == observation()
    receipt = json.loads((repo / "output/steam-growth-checkpoint-publication.json").read_text())
    assert receipt["input_revision"] == loaded
    assert receipt["published_revision"] == database.digest()


def test_refused_commit_produces_no_durable_acknowledgement(tmp_path, monkeypatch):
    database, repo, _ = checkpoint_delivery(tmp_path, monkeypatch)
    refuse_commits(monkeypatch)
    result, acknowledgement = run_step(repo, monkeypatch, "checkpoint")
    assert isinstance(result, StorageError)
    assert acknowledgement == ""
    assert "official_growth_observations" not in database.json(CHECKPOINT)


# A local publisher fixture: the measurement source controls the published
# payload, so real database commits need no external API.
MEASUREMENTS_BUILDER = (
    "import argparse, json\nfrom pathlib import Path\n"
    "p=argparse.ArgumentParser();p.add_argument('--data-dir');p.add_argument('--measurements');p.add_argument('--observed-at');a=p.parse_args()\n"
    "m=json.loads(Path(a.measurements).read_text())\n"
    "for n in ('insights-state.json','activity.json','growth.json'):\n"
    "    Path(a.data_dir,n).write_text(json.dumps(m['measurements']))\n")
# Captures the exact frozen observation clock and payload the builder receives.
CLOCK_BUILDER = (
    "import argparse,json\nfrom pathlib import Path\n"
    "p=argparse.ArgumentParser();p.add_argument('--data-dir');p.add_argument('--measurements');p.add_argument('--observed-at');a=p.parse_args()\n"
    "m=json.loads(Path(a.measurements).read_text());m['builder_observed_at']=a.observed_at\n"
    "for n in ('insights-state.json','activity.json','growth.json'):\n"
    "    Path(a.data_dir,n).write_text(json.dumps(m))\n")


def frontend_source(backend, monkeypatch, builder=MEASUREMENTS_BUILDER, client=None):
    """The frontend source in SQLite, and the frontend's code checkout where the workflow puts it."""
    database = FrontendDatabase(client=client, files={
        **{f"data/{name}": [] for name in ("insights-state.json", "activity.json", "growth.json")},
        "data/catalog.json": {"count": 1, "games": [{"appid": 1, "followers": 6000, "release_start": "2026-10-02"}]},
    }).install(monkeypatch)
    code = backend / "frontend-code"
    (code / "scripts").mkdir(parents=True)
    (code / "scripts/build_radar_insights.py").write_text(builder, encoding="utf-8")
    return database, backend / "frontend", code


def test_frontend_publication_commits_to_the_database_and_acknowledges_a_verified_no_diff_retry(tmp_path, monkeypatch):
    _, backend, _ = checkpoint_delivery(tmp_path, monkeypatch)
    database, frontend, _ = frontend_source(backend, monkeypatch)
    result, acknowledgement = run_step(backend, monkeypatch, "publish")
    assert result == 0
    assert acknowledgement == "published=true\n"
    assert database.json("data/growth.json") == report()["measurements"]
    prior = database.head()
    result, acknowledgement = run_step(backend, monkeypatch, "publish")
    assert result == 0
    assert acknowledgement == "published=true\n"
    assert database.head() == prior
    assert not (frontend / ".git").exists()


def test_frontend_refused_commit_does_not_emit_publication_acknowledgement(tmp_path, monkeypatch):
    _, backend, _ = checkpoint_delivery(tmp_path, monkeypatch)
    database, _, _ = frontend_source(backend, monkeypatch)
    def refuse(*args, **kwargs):
        raise StorageError("DATABASE_UNAVAILABLE", "The database refused the commit.")
    monkeypatch.setattr(primary_store, "publish_patch", refuse)
    result, acknowledgement = run_step(backend, monkeypatch, "publish")
    assert isinstance(result, StorageError)
    assert acknowledgement == ""
    assert database.json("data/growth.json") == []


def test_latest_catalog_cohort_is_verified_even_when_count_did_not_change():
    original = availability_report()
    actual = {"count": 1, "games": [{"appid": 2, "followers": 6000, "release_start": "2026-10-02"}]}
    adjusted = growth_publication_payload(original, actual, NOW)
    assert original["collection_complete"] is True
    assert adjusted["published_eligible_appids"] == [2]
    assert adjusted["eligible_appids"] == [1]
    assert adjusted["reason"] == "accepted_catalog_changed"
    assert adjusted["measurements"] == []
    assert not growth_collection_complete(adjusted, NOW)


@pytest.mark.parametrize("new_evidence", [
    {"group_id64": GID},
    {"followers": 9500, "follower_checked_at": "2026-10-02T01:45:00Z"},
])
def test_latest_public_resolution_invalidates_a_frozen_unavailability_outcome(new_evidence):
    actual = {"count": 1, "games": [
        {"appid": 1, "followers": 6000, "release_start": "2026-10-02", **new_evidence}]}
    adjusted = growth_publication_payload(availability_report(), actual, NOW)
    assert adjusted["published_resolvable_appids"] == [1]
    assert adjusted["reason"] == "official_group_now_resolved"
    assert not adjusted["publication_coverage_complete"]
    assert adjusted["measurements"] == []


@pytest.mark.parametrize("change", ["accepted", "resolved"])
def test_real_growth_publication_retry_binds_coverage_to_the_acknowledged_catalog(tmp_path, monkeypatch, change):
    _, backend, _ = checkpoint_delivery(tmp_path, monkeypatch)
    database, frontend, code = frontend_source(backend, monkeypatch)
    catalog = database.json("data/catalog.json")
    if change == "accepted":
        catalog["games"].append({"appid": 2, "followers": 7000, "release_start": "2026-10-02"})
        catalog["count"] = 2
    else:
        catalog["games"][0]["group_id64"] = GID
    # The catalog changes while the measurements are being published.
    workspace = HookedWorkspace(frontend, race_once(database, {"data/catalog.json": catalog}))
    frozen = availability_report()
    delivered = {}
    receipt = publish_growth(frontend, frozen, input_revision="original-catalog", code=code,
                             repository=workspace, now=NOW, published_report=delivered)
    assert receipt.attempts == 2
    assert receipt.published_revision == database.head()["manifest_digest"]
    assert delivered["published_eligible_appids"] == ([1, 2] if change == "accepted" else [1])
    assert delivered["reason"] == ("accepted_catalog_changed" if change == "accepted" else "official_group_now_resolved")
    assert frozen == availability_report()
    assert delivered["measurements"] == []
    assert database.json("data/growth.json") == []
    assert not growth_collection_complete(delivered, NOW)


def test_unacknowledged_growth_commit_does_not_acknowledge_rendered_coverage(tmp_path, monkeypatch):
    _, backend, _ = checkpoint_delivery(tmp_path, monkeypatch)
    database, frontend, code = frontend_source(backend, monkeypatch)
    def always_lose(workspace, attempt):
        database.commit({"data/unrelated.json": {"attempt": attempt}})
    delivered = {"existing": "untouched"}
    with pytest.raises(PublicationError):
        publish_growth(frontend, report(), input_revision="original-catalog", code=code, now=NOW,
                       max_attempts=1, published_report=delivered,
                       repository=HookedWorkspace(frontend, always_lose))
    assert delivered == {"existing": "untouched"}
    assert database.json("data/growth.json") == []


def test_new_remote_checkpoint_resolution_prevents_stale_unavailable_daily_success(tmp_path, monkeypatch):
    state, backend, baseline = checkpoint_delivery(tmp_path, monkeypatch)
    _, frontend, code = frontend_source(backend, monkeypatch, client=state.client)
    observed = {**baseline, GROWTH_GROUPS: {"1": resolution_row()}}
    write_json(backend / CHECKPOINT, observed)
    resolved = {**baseline, GROWTH_GROUPS: {"1": resolution_row(status="resolved", at="2026-10-02T01:30:00Z")}}
    persisted = {}
    state_receipt = publish_growth_checkpoint(
        backend, baseline, observed, availability_report(), input_revision="original-backend",
        repository=hooked_workspace(backend, race_once(state, {CHECKPOINT: resolved})),
        persisted_report=persisted, now=NOW)
    assert state_receipt.attempts == 2
    committed = state.json(CHECKPOINT)
    assert committed[GROWTH_GROUPS]["1"]["group_id64"] == GID
    assert persisted["checkpoint_resolvable_appids"] == [1]
    assert persisted["checkpoint_group_resolutions"]["1"]["status"] == "resolved"
    assert persisted["reason"] == "official_group_now_resolved"
    delivered = {}
    publication = publish_growth(frontend, persisted, input_revision="old-public-catalog", code=code,
                                 now=NOW, published_report=delivered)
    assert publication.published_revision
    assert delivered["published_resolvable_appids"] == []  # Catalog has not caught up yet.
    stamped = stamp_growth_publication(delivered, NOW, state_persisted=True, published=True)
    assert stamped["job_result"]["state_persisted"] and stamped["job_result"]["published"]
    assert stamped["job_result"]["status"] == "partial"
    assert not growth_collection_complete(stamped, NOW)
    assert stamped["measurements"] == []


def test_durable_unavailable_receipt_completes_delivery_without_fabricating_measurements(tmp_path, monkeypatch):
    state, backend, baseline = checkpoint_delivery(tmp_path, monkeypatch)
    database, frontend, code = frontend_source(backend, monkeypatch, client=state.client)
    observed = {**baseline, GROWTH_GROUPS: {"1": resolution_row()}}
    write_json(backend / CHECKPOINT, observed)
    persisted = {}
    publish_growth_checkpoint(backend, baseline, observed, availability_report(),
                              input_revision="official-result", persisted_report=persisted, now=NOW)
    assert persisted["checkpoint_group_resolutions"]["1"] == resolution()
    delivered = {}
    publish_growth(frontend, persisted, input_revision="public-catalog", code=code, now=NOW,
                   published_report=delivered)
    stamped = stamp_growth_publication(delivered, NOW, state_persisted=True, published=True)
    assert stamped["job_result"]["status"] == "complete"
    assert growth_collection_complete(stamped, NOW)
    assert stamped["measurement_complete"] is False
    assert stamped["measurements"] == []
    assert database.json("data/growth.json") == []
    committed = state.json(CHECKPOINT)
    assert "official_growth_observations" not in committed
    assert "official_followers" not in committed[GROWTH_GROUPS]["1"]


def test_new_checkpoint_retryable_receipt_does_not_reuse_an_old_unavailability_outcome():
    merged = {GROWTH_GROUPS: {"1": resolution_row(status="network_error", at="2026-10-02T01:30:00Z")}}
    current = growth_checkpoint_payload(availability_report(), merged, now=NOW)
    assert current["checkpoint_resolvable_appids"] == []
    assert current["checkpoint_group_resolutions"]["1"]["status"] == "network_error"
    assert current["reason"] == "official_group_resolution_changed"
    assert not growth_collection_complete(current, NOW)
    assert current["coverage"] == {"eligible": 1, "measured": 0, "unavailable": 0, "pending": 1}
    assert current["unavailable"] == []
    assert current["superseded_unavailable"][0]["group_resolution"] == resolution()


@pytest.mark.parametrize("current_receipt", [
    None,
    resolution(at="2026-10-02T00:30:00Z"),
    resolution(at="2026-10-02T03:00:00Z"),
    {**resolution(at="2026-10-02T01:30:00Z"), "retry_at": "2026-10-02T01:45:00Z"},
])
def test_checkpoint_acknowledgement_does_not_claim_complete_with_missing_or_stale_proof(current_receipt):
    merged = {} if current_receipt is None else {GROWTH_GROUPS: {
        "1": {"appid": 1, "group_resolution": current_receipt}}}
    current = growth_checkpoint_payload(availability_report(), merged, now=NOW)
    assert current["collection_complete"] is False
    assert current["reason"] == "official_group_resolution_changed"
    assert current["pending"] == [{"appid": 1, "reason": "official_group_resolution_changed"}]
    assert current["measurements"] == []
    assert current["unavailable"] == []
    assert current["superseded_unavailable"][0]["appid"] == 1


def test_newer_valid_checkpoint_unavailability_can_still_complete_daily_coverage():
    merged = {GROWTH_GROUPS: {"1": resolution_row(at="2026-10-02T01:30:00Z")}}
    current = growth_checkpoint_payload(availability_report(), merged, now=NOW)
    assert current["reason"] == "completed"
    assert growth_collection_complete(current, NOW)
    assert current["measurement_complete"] is False
    assert current["coverage"] == {"eligible": 1, "measured": 0, "unavailable": 1, "pending": 0}


def test_public_coverage_clock_accepts_newer_durable_receipt_without_redating_collection():
    delivery = datetime(2026, 10, 2, 1, 40, tzinfo=timezone.utc)
    original = availability_report()
    original["generated_at"] = "2026-10-02T01:20:00+00:00"
    original.update(eligible=2, eligible_appids=[1, 2], measurements=[{
        "appid": 2, "followers": 7600, "at": "2026-10-02T01:10:00Z", "source": "steam_community"}])
    checkpoint = {GROWTH_GROUPS: {"1": resolution_row(at="2026-10-02T01:30:00Z")},
                  "official_growth_observations": {"2": observation(2, at="2026-10-02T01:10:00Z", followers=7600)}}
    state_report = growth_checkpoint_payload(original, checkpoint, now=delivery)
    catalog = {"count": 2, "games": [
        {"appid": aid, "followers": 6000, "release_start": "2026-10-02"} for aid in (1, 2)]}
    published = growth_publication_payload(state_report, catalog, delivery)
    assert published["coverage_checked_at"] == delivery.isoformat()
    assert published["generated_at"] == original["generated_at"]
    assert published["measurements"] == original["measurements"]
    assert published["unavailable"] == original["unavailable"]
    assert published["checkpoint_group_resolutions"]["1"]["checked_at"] == "2026-10-02T01:30:00Z"
    assert published["coverage"] == {"eligible": 2, "measured": 1, "unavailable": 1, "pending": 0}
    assert published["collection_complete"] and not published["measurement_complete"]
    stamped = stamp_growth_publication(published, delivery, state_persisted=True, published=True)
    assert growth_collection_complete(stamped, delivery)


@pytest.mark.parametrize("bad_clock", [
    None, "broken", "2026-10-02T01:40:00", "2026-10-02T01:00:00Z",
    "2026-10-02T01:41:00Z", "2026-10-01T15:59:00Z",
])
def test_invalid_or_future_public_coverage_clock_cannot_complete_daily_tracking(bad_clock):
    delivery = datetime(2026, 10, 2, 1, 40, tzinfo=timezone.utc)
    original = availability_report()
    original["generated_at"] = "2026-10-02T01:20:00+00:00"
    original["coverage_checked_at"] = bad_clock
    assert not growth_collection_complete(original, delivery)


def test_real_publisher_passes_coverage_clock_while_freezing_measurement_and_event_clock(tmp_path, monkeypatch):
    _, backend, _ = checkpoint_delivery(tmp_path, monkeypatch)
    # The subprocess fixture captures the exact frozen observation clock and
    # payload received by the same frontend CLI used in production.
    database, frontend, code = frontend_source(backend, monkeypatch, CLOCK_BUILDER)
    generated = "2026-10-02T01:20:00+00:00"
    delivery = datetime(2026, 10, 2, 1, 40, tzinfo=timezone.utc)
    original = availability_report()
    original["generated_at"] = generated
    checkpoint = {GROWTH_GROUPS: {"1": resolution_row(at="2026-10-02T01:30:00Z")}}
    state_report = growth_checkpoint_payload(original, checkpoint, now=delivery)
    delivered = {}
    publish_growth(frontend, state_report, input_revision="frozen-collector-catalog", code=code,
                   now=delivery, published_report=delivered)
    published = database.json("data/growth.json")
    assert published["builder_observed_at"] == generated
    assert published["generated_at"] == generated
    assert published["coverage_checked_at"] == delivery.isoformat()
    assert delivered["coverage_checked_at"] == delivery.isoformat()
    assert published["checkpoint_group_resolutions"]["1"]["checked_at"] == "2026-10-02T01:30:00Z"
    assert published["measurement_complete"] is False
    assert published["measurements"] == []
    stamped = stamp_growth_publication(delivered, delivery, state_persisted=True, published=True)
    assert growth_collection_complete(stamped, delivery)


def test_growth_push_retry_rechecks_receipt_expiry_at_actual_attempt_clock(tmp_path, monkeypatch):
    import radar_backend.publication.steam as publisher
    _, backend, _ = checkpoint_delivery(tmp_path, monkeypatch)
    database, frontend, code = frontend_source(backend, monkeypatch, CLOCK_BUILDER)
    first = datetime(2026, 10, 2, 1, 40, tzinfo=timezone.utc)
    second = datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc)
    clocks = []

    class ProgressingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = first if not clocks else second
            clocks.append(value)
            return value

    monkeypatch.setattr(publisher, "datetime", ProgressingClock)
    renders = []

    def coverage_clock_race(workspace, attempt):
        renders.append(json.loads((workspace.root / "data/growth.json").read_text()))
        if attempt == 1:
            database.commit({"data/unrelated.json": {"newer": True}})  # concurrent public metadata advance

    original = availability_report()
    original["generated_at"] = "2026-10-02T01:20:00+00:00"
    latest = {**resolution(at="2026-10-02T01:30:00Z"), "retry_at": "2026-10-02T01:45:00Z"}
    checkpoint = {GROWTH_GROUPS: {"1": {"appid": 1, "group_resolution": latest}}}
    state_report = growth_checkpoint_payload(original, checkpoint, now=first)
    delivered = {}
    receipt = publish_growth(frontend, state_report, input_revision="original-frozen-catalog", code=code,
                             repository=HookedWorkspace(frontend, coverage_clock_race),
                             published_report=delivered)
    assert receipt.attempts == 2
    assert clocks == [first, second]
    assert [render["coverage_checked_at"] for render in renders] == [first.isoformat(), second.isoformat()]
    assert [render["builder_observed_at"] for render in renders] == [original["generated_at"]] * 2
    assert renders[0]["collection_complete"] is True
    assert renders[1]["collection_complete"] is False
    assert delivered["coverage_checked_at"] == second.isoformat()
    assert delivered["generated_at"] == original["generated_at"]
    assert delivered["coverage"] == {"eligible": 1, "measured": 0, "unavailable": 0, "pending": 1}
    assert delivered["unavailable"] == [] and delivered["measurements"] == []
    stamped = stamp_growth_publication(delivered, second, state_persisted=True, published=True)
    assert not growth_collection_complete(stamped, second)


def test_availability_expiring_between_checkpoint_and_publication_clears_public_complete_flag():
    start = datetime(2026, 10, 2, 1, 40, tzinfo=timezone.utc)
    original = availability_report()
    original["generated_at"] = "2026-10-02T01:35:00Z"
    latest = {**resolution(at="2026-10-02T01:30:00Z"), "retry_at": "2026-10-02T01:45:00Z"}
    committed = {GROWTH_GROUPS: {"1": {"appid": 1, "group_resolution": latest}}}
    state_report = growth_checkpoint_payload(original, committed, now=start)
    assert growth_collection_complete(state_report, start)
    catalog = {"count": 1, "games": [{"appid": 1, "followers": 6000, "release_start": "2026-10-02"}]}
    public_report = growth_publication_payload(state_report, catalog, NOW)
    assert public_report["publication_coverage_complete"] is False
    assert public_report["collection_complete"] is False
    assert public_report["reason"] == "official_group_resolution_changed"
    assert public_report["coverage"] == {"eligible": 1, "measured": 0, "unavailable": 0, "pending": 1}
    assert public_report["unavailable"] == []
    assert public_report["superseded_unavailable"][0]["group_resolution"] == resolution()


def test_workflow_guards_use_installed_core_and_completion_follows_durable_receipts():
    workflow, steps = workflow_steps()
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    names = [step.get("name", "") for step in steps]
    assert names.index("Install collection and shared contract dependencies") < names.index("Validate external growth slot before collecting measurements")
    ids = {step.get("id"): index for index, step in enumerate(steps) if step.get("id")}
    assert ids["collect"] < ids["checkpoint"] < ids["publish"]
    assert names.index("Record durable state and publication acknowledgements") < names.index("Require complete growth coverage")
    assert "steps.checkpoint.outputs.state_persisted == 'true'" in steps[ids["publish"]]["if"]
    stamp = next(step for step in steps if step.get("name") == "Record durable state and publication acknowledgements")
    assert stamp["if"] == "always() && !cancelled()"
    assert "steps.checkpoint.outputs.state_persisted" in stamp["env"]["STATE_PERSISTED"]
    assert "steps.publish.outputs.published" in stamp["env"]["PUBLISHED"]
