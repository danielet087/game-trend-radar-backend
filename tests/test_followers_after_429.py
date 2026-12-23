"""After a 429 (the owner, 2026-12-23): stop until 03:00 the next day, ask for one
game first, then go on one level lower, and change nothing else without a person."""
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml

from radar_backend.adapters.official_followers import OfficialFollowerClient
from radar_backend.domain import official_queue as domain
from radar_backend.domain.scheduler_status import follower_limit, utc
from radar_backend.jobs import official_followers as job
from radar_backend.state import official_followers as state
from radar_backend.state.growth_checkpoint import merge_growth_checkpoint
from tests.test_official_hourly_workflow import ROOT
from tests.test_official_identity_fallback import EN, ZH, Session, run_batch

DAY = datetime(2026, 12, 24, tzinfo=domain.TAIPEI)
OK_ZH = {"active": "zh-TW", "primary": "zh-TW", "fallback": "en-US", "switched_at": "2026-11-19T22:02:00+08:00",
         "standby_retry_at": "2026-11-20T19:03:04+08:00", "standby_rate_limit_count": 9,
         "last_probe_at": None, "last_probe_status": None}


def at(day, hour, minute=2):
    return DAY + timedelta(days=day, hours=hour, minutes=minute)


def hourly(tmp_path, checkpoint, now, *statuses, **options):
    """One hourly run at 8 games and 168 requests a day; returns its state, report and requests."""
    session = Session(*statuses)
    checkpoint, report = run_batch(tmp_path, checkpoint, session, rows=12, max_requests=8, daily_limit=168,
                                   now=now, **options)
    # Every run gets twelve games that were not asked yet, as the long real queue does.
    checkpoint["official_results"] = {}
    return checkpoint, report, session.sent


def refused(tmp_path, now=at(0, 10), checkpoint=None):
    checkpoint, report, sent = hourly(
        tmp_path, checkpoint or {state.IDENTITY_FIELD: deepcopy(OK_ZH)}, now, 200, 200, 429)
    assert (len(sent), report["stop_reason"]) == (3, "first_http_429")
    return checkpoint


def published(checkpoint):
    return follower_limit(checkpoint, checkpoint["scheduler_batch"], aware_time=domain.aware_time,
                          utc=lambda value: utc(value, aware_time=domain.aware_time), tz=domain.TAIPEI)


def test_a_429_stops_the_day_and_one_answer_opens_the_next_level(tmp_path):
    checkpoint = refused(tmp_path)
    batch = checkpoint["scheduler_batch"]
    assert checkpoint["next_request_after_taipei"] == "2026-12-25T03:00:00+08:00"
    # The site estimates every game's turn from these two numbers.
    assert (batch["request_limit"], batch["daily_request_limit"], batch["workflow_request_limit"]) == (7, 147, 8)
    assert published(checkpoint) == {
        "per_run": 7, "workflow_per_run": 8, "quiet_since": None,
        "block": {"since": "2026-12-24T02:02:00Z", "job": "queue", "per_run": 8, "failed_days": 0}}

    for hour in (11, 23):
        checkpoint, report, sent = hourly(tmp_path, checkpoint, at(0, hour))
        assert sent == [] and report["stop_reason"] == "official_429_cooldown_no_request"
        assert report["job_result"]["status"] == "cooling_down"

    checkpoint, report, sent = hourly(tmp_path, checkpoint, at(1, 3))
    assert len(sent) == report["request_limit"] == 1
    assert checkpoint["scheduler_batch"]["request_limit"] == 7
    assert published(checkpoint) == {"per_run": 7, "workflow_per_run": 8,
                                     "quiet_since": "2026-12-24T19:02:00Z", "block": None}

    checkpoint, report, sent = hourly(tmp_path, checkpoint, at(1, 4))
    assert [language for _, language in sent] == [ZH] * 7
    assert report["daily_requests_used"] == 8 and report["daily_request_limit"] == 147


def test_a_refused_test_asks_once_a_day_and_never_changes_level_or_identity(tmp_path):
    checkpoint = refused(tmp_path)
    for day in (1, 2, 3):
        checkpoint, report, sent = hourly(tmp_path, checkpoint, at(day, 3), 429)
        assert [language for _, language in sent] == [ZH]
        assert checkpoint["next_request_after_taipei"] == at(day + 1, 3, 0).isoformat()
        assert published(checkpoint)["block"]["failed_days"] == day
        assert hourly(tmp_path, checkpoint, at(day, 4))[2] == []
    assert published(checkpoint)["per_run"] == 7
    # No 03:00 run on the fourth day: the next one asks for the one game.
    checkpoint, _, sent = hourly(tmp_path, checkpoint, at(4, 5))
    assert len(sent) == 1 and published(checkpoint)["block"] is None


def test_every_new_block_goes_one_level_lower_but_never_below_six(tmp_path):
    checkpoint = None
    for day, (asked, next_level, daily) in enumerate([(8, 7, 147), (7, 6, 120), (6, 6, 120)]):
        checkpoint = refused(tmp_path, at(day, 10), checkpoint)
        limit = published(checkpoint)
        assert (limit["block"]["per_run"], limit["per_run"]) == (asked, next_level)
        assert checkpoint["scheduler_batch"]["daily_request_limit"] == daily
        checkpoint, _, _ = hourly(tmp_path, checkpoint, at(day + 1, 3))
    assert [(block["per_run"], block["ended_at"][:10]) for block in checkpoint[state.LIMIT_FIELD]["blocks"]] == [
        (8, "2026-12-25"), (7, "2026-12-26"), (6, "2026-12-27")]


@pytest.mark.parametrize("status,stop", [(404, "item_errors_pending_retry"), (503, "http_access_or_server_error")])
def test_only_a_count_from_steam_ends_a_block(tmp_path, status, stop):
    checkpoint = refused(tmp_path)
    checkpoint, report, sent = hourly(tmp_path, checkpoint, at(1, 3), status)
    assert len(sent) == 1 and report["stop_reason"] == stop
    assert published(checkpoint)["block"] is not None
    # A count the growth collector stored today is no answer to the queue.
    stored = {"appid": 101, "group_id64": domain.group_to_gid(101), "official_followers": 9,
              "official_checked_at_taipei": at(1, 1).isoformat(), "official_source": "Steam Community XML memberCount"}
    checkpoint["official_growth_observations"] = {"101": stored}
    checkpoint, _, sent = hourly(tmp_path, checkpoint, at(1, 4))
    assert [gid for gid, _ in sent] == [domain.group_to_gid(102)]
    assert published(checkpoint)["block"] is None


def growth(checkpoint, now, status):
    """One request of the growth collector, saved the way its writer saves it."""
    observed = deepcopy(checkpoint)
    client = OfficialFollowerClient(session=Session(status), clock=lambda: now, cooldown=state.CooldownStore(observed, {}))
    outcome = client.fetch(domain.group_to_gid(7))
    event = {"appid": 7, "status": outcome.status, "observed_at": outcome.observed_at.isoformat()}
    return merge_growth_checkpoint(checkpoint, checkpoint, observed, {"events": [event]})


def test_a_429_of_the_growth_collector_stops_both_but_keeps_the_queue_level(tmp_path):
    checkpoint, _, _ = hourly(tmp_path, {state.IDENTITY_FIELD: deepcopy(OK_ZH)}, at(0, 7))
    checkpoint = growth(checkpoint, at(0, 7, 20), 429)
    assert checkpoint["next_request_after_taipei"] == "2026-12-25T03:00:00+08:00"
    checkpoint, _, sent = hourly(tmp_path, checkpoint, at(0, 8))
    assert sent == [] and published(checkpoint) == {
        "per_run": 8, "workflow_per_run": 8, "quiet_since": None,
        "block": {"since": "2026-12-23T23:20:00Z", "job": "growth", "per_run": None, "failed_days": 0}}
    checkpoint, _, sent = hourly(tmp_path, checkpoint, at(1, 3))
    assert len(sent) == 1
    assert len(hourly(tmp_path, checkpoint, at(1, 4))[2]) == 8


def test_the_growth_collector_cannot_end_the_block_of_the_queue(tmp_path):
    checkpoint = growth(refused(tmp_path), at(1, 7, 20), 200)  # no hourly run came before it that day
    assert checkpoint["next_request_after_taipei"] is None
    assert len(hourly(tmp_path, checkpoint, at(1, 8))[2]) == 1


def test_the_level_goes_up_again_one_step_at_a_time_and_only_by_hand(tmp_path):
    checkpoint = None
    for day in (0, 1):
        checkpoint = refused(tmp_path, at(day, 10), checkpoint)
        with pytest.raises(ValueError):  # Steam still refuses
            hourly(tmp_path, checkpoint, at(day, 11), raise_level=True)
        checkpoint, _, _ = hourly(tmp_path, checkpoint, at(day + 1, 3))
    assert len(hourly(tmp_path, checkpoint, at(30, 4))[2]) == 6
    for day, games in ((9, 7), (17, 8)):
        checkpoint, _, sent = hourly(tmp_path, checkpoint, at(day, 12), raise_level=True)
        assert len(sent) == games == published(checkpoint)["per_run"]
        assert published(checkpoint)["quiet_since"] == at(day, 4).isoformat().replace("+08:00", "Z")
    assert checkpoint[state.LIMIT_FIELD]["per_run"] is None  # the workflow's own amount again
    with pytest.raises(ValueError):
        hourly(tmp_path, checkpoint, at(18, 12), raise_level=True)


def test_a_manual_switch_tests_the_other_identity_with_one_game(tmp_path):
    checkpoint, _, sent = hourly(tmp_path, refused(tmp_path), at(0, 12), switch_identity=True)
    assert [language for _, language in sent] == [EN]
    assert checkpoint[state.IDENTITY_FIELD]["active"] == "en-US" and published(checkpoint)["block"] is None
    assert [language for _, language in hourly(tmp_path, checkpoint, at(0, 13))[2]] == [EN] * 7


@pytest.mark.parametrize("limit", [
    [], {"per_run": 5, "blocks": []}, {"per_run": 7, "blocks": None}, {"per_run": 7, "blocks": [{"at": "yesterday"}]}])
def test_a_malformed_limit_state_is_rejected(limit):
    if limit == []:
        assert state.CooldownStore({state.LIMIT_FIELD: limit}).open_block() is None  # nothing stored
    else:
        with pytest.raises(ValueError):
            state.CooldownStore({state.LIMIT_FIELD: limit}).open_block()


@pytest.mark.parametrize("option", ["--switch-identity", "--raise-level"])
def test_the_manual_options_need_a_manual_run(monkeypatch, option):
    seen = []
    monkeypatch.setattr(job, "run_official_batch", lambda args, **_: seen.append(args) or SimpleNamespace(status=None))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("SCHEDULE_TRIGGER_SOURCE", "cloudflare")
    with pytest.raises(ValueError, match="explicit manual"):
        job.run_job(paths=None, services=None, argv=[option])
    assert seen == []
    monkeypatch.setenv("SCHEDULE_TRIGGER_SOURCE", "manual")
    job.run_job(paths=None, services=None, argv=[option])
    assert (seen[0].switch_identity, seen[0].raise_level) == (option == "--switch-identity", option == "--raise-level")
    with pytest.raises(SystemExit):
        job.run_job(paths=None, services=None, argv=[option, "--skip-cooldown"])


def test_the_workflow_offers_the_manual_options_only_to_manual_runs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/steam-official-daily-catchup-250.yml").read_text())
    choice = workflow[True]["workflow_dispatch"]["inputs"]["after_block"]
    assert (choice["default"], choice["options"]) == ("none", ["none", "switch-identity", "raise-level"])
    collect = next(step for step in workflow["jobs"]["follower-catchup"]["steps"]
                   if "radar_backend.jobs.official_followers" in step.get("run", ""))
    assert "inputs.trigger_source == 'manual' && inputs.after_block" in collect["env"]["AFTER_BLOCK"]
    assert 'if [ "$AFTER_BLOCK" != "none" ]; then args+=("--$AFTER_BLOCK"); fi' in collect["run"]
