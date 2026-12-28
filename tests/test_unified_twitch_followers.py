"""Behavior checks for Twitch priority in the existing official-count worker."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import official_catalog, queue_inputs as worker, steam_store
from radar_backend.adapters.twitch_intake import is_twitch_queue_candidate
from radar_backend.domain.official_queue import GROUP_BASE, group_to_gid
from radar_backend.jobs import official_followers as job
from tests.test_twitch_steam_admission import NOW, row


def twitch_candidate(appid=123, release_day=None):
    metadata = row()
    metadata["appid"] = appid
    metadata["twitch_admission"]["appid"] = appid
    metadata["store_url"] = f"https://store.steampowered.com/app/{appid}/"
    if release_day is not None:
        for field in ("release_raw", "release_start", "release_end",
                      "release_timestamp_taipei_date", "release_store_date"):
            metadata[field] = release_day
        metadata["release_time_utc"] = f"{release_day}T07:00:00Z"
        metadata["release_date_normalization"] = "steam_store_date_matches_taipei"
    for key in ("followers", "follower_checked_at", "follower_source", "official_ge5000"):
        metadata.pop(key, None)
    candidate = {
        "appid": appid, "name": metadata["name"],
        "release_date": metadata["release_start"], "group_id64": None,
        "steam_url": metadata["store_url"], "queue_source": "twitch_steam_discovery",
        "twitch_admission": deepcopy(metadata["twitch_admission"]),
        "steam_candidate": metadata,
    }
    assert is_twitch_queue_candidate(candidate, now=NOW)
    return candidate


def ordinary_candidate(appid=124):
    return {"appid": appid, "name": "Ordinary game", "release_date": "2026-10-03",
            "group_id64": None, "steam_url": f"https://store.steampowered.com/app/{appid}/",
            "queue_source": "fresh_daily_prefilter_ge4000_pending_official"}


def checkpoint(pending=()):
    return {"version": 1, "cohort": job.default_paths().cohort,
            "pending_candidates": {str(item["appid"]): deepcopy(item) for item in pending},
            "official_results": {}, "attempt_events": [],
            "next_request_after_taipei": None, "rate_limit_count": 0}


def queue_inputs():
    # The historical cohort is already completed; newly discovered work must
    # still enter the same queue without resetting that progress.
    frozen = [{"appid": aid, "release_date": "2026-10-03", "name": "Old candidate"}
              for aid in range(10000, 11317)]
    groups = [{"appid": aid, "group_short_id": aid} for aid in range(10000, 11358)]
    legacy = {"cohort": "steam_fresh_20260922_post_adult_1317_near_release",
              "official_results": {str(item["appid"]): {} for item in frozen}}
    return frozen, legacy, groups


def current_daily(*appids):
    return ({"screened_at": NOW.isoformat(), "games": [
        {"appid": aid, "name": "Daily candidate", "release_start": "2026-10-03",
         "release_precision": "day", "release_display_precision": "date_full",
         "sexual_content_screened": True} for aid in appids]},
        {"updated_at": NOW.isoformat(), "complete": True, "games": {
            str(aid): {"third_party_followers": 4500, "group_short_id": aid}
            for aid in appids}})


def test_completed_cohort_accepts_new_twitch_priority_without_duplicate_or_losing_evidence(monkeypatch):
    monkeypatch.setattr(worker, "clock", lambda: NOW.astimezone(worker.TZ))
    twitch = twitch_candidate()
    cp = checkpoint([twitch])
    frozen, legacy, groups = queue_inputs()
    eligible, prefilter = current_daily(123, 124)

    queue, source = worker.make_queue(cp, frozen, legacy, groups, eligible, prefilter,
                                     {"games": {}}, {"verified": {}})

    assert [item["appid"] for item in queue] == [123, 124]
    assert queue[0]["twitch_admission"] == twitch["twitch_admission"]
    assert queue[0]["release_date"] == twitch["release_date"]
    assert queue[0]["normal_candidate"]["queue_source"] != "twitch_steam_discovery"
    assert source["twitch_priority_pending"] == 1
    assert len(legacy["official_results"]) == 1317


@pytest.mark.parametrize("untried_release", ["2026-09-09", "2026-09-04"])
def test_failure_rotation_crosses_twitch_and_ordinary_source_boundaries(
        monkeypatch, untried_release):
    monkeypatch.setattr(worker, "clock", lambda: NOW.astimezone(worker.TZ))
    failed = twitch_candidate(123, "2026-09-09")
    untried = twitch_candidate(124, untried_release)
    older_attempt = twitch_candidate(126, "2026-09-09")
    later_normal = ordinary_candidate(127)
    later_normal["release_date"] = "2026-10-04"
    cp = checkpoint([failed, untried, older_attempt, later_normal, ordinary_candidate(125)])
    cp["attempt_events"] = [
        {"appid": 126, "queue_source": "twitch_steam_discovery",
         "when_taipei": "2026-10-01T18:00:00+08:00", "http": 503, "status": "access_or_server_error"},
        {"appid": 123, "queue_source": "twitch_steam_discovery",
         "when_taipei": NOW.astimezone(worker.TZ).isoformat(), "http": 503, "status": "access_or_server_error"},
        # Failure follows the AppID even if its queue source later changes.
        {"appid": 124, "queue_source": "fresh_daily_prefilter_ge4000_pending_official",
         "when_taipei": NOW.astimezone(worker.TZ).isoformat(), "http": 503, "status": "access_or_server_error"},
    ]
    frozen, legacy, groups = queue_inputs()

    queue, source = worker.make_queue(cp, frozen, legacy, groups, {"games": []}, {},
                                     {"games": {}}, {"verified": {}})

    assert [item["appid"] for item in queue] == [125, 127, 126, 123, 124]
    assert source["twitch_priority_pending"] == 3
    assert cp["official_results"] == {}
    assert queue[3]["twitch_admission"] == failed["twitch_admission"]


@pytest.mark.parametrize("count,checked,expected", [
    (0, NOW.isoformat(), []),
    (88, NOW.isoformat(), []),
    (True, NOW.isoformat(), [123]),
    (88, "2026-10-03T09:00:00Z", [123]),
])
def test_twitch_reuses_only_real_usable_official_counts(monkeypatch, count, checked, expected):
    monkeypatch.setattr(worker, "clock", lambda: NOW.astimezone(worker.TZ))
    cp = checkpoint([twitch_candidate()])
    cp["official_results"]["123"] = {"official_followers": count,
                                     "official_checked_at_taipei": checked}
    frozen, legacy, groups = queue_inputs()

    queue, _ = worker.make_queue(cp, frozen, legacy, groups, {"games": []}, {},
                                 {"games": {}}, {"verified": {}})

    assert [item["appid"] for item in queue] == expected


def xml_response(count, gid="103582791429521531"):
    body = f"<memberList><groupID64>{gid}</groupID64><memberCount>{count}</memberCount></memberList>"
    return SimpleNamespace(status_code=200, headers={"Content-Type": "text/xml"},
                           content=body.encode(), text=body)


def known_group(candidate):
    candidate = deepcopy(candidate)
    candidate["group_id64"] = group_to_gid(candidate["appid"])
    return candidate


def zh_tw_active():
    """The identity block every checkpoint has after its first run: the stored
    cooldown is zh-TW's own, and en-US is not backing off."""
    return {"community_identity": {
        "active": "zh-TW", "primary": "zh-TW", "fallback": "en-US", "switched_at": "2026-10-01T09:00:00+08:00",
        "standby_retry_at": None, "standby_rate_limit_count": 0, "last_probe_at": None, "last_probe_status": None}}


def run_worker(monkeypatch, tmp_path, queue, responses, *, cooldown=None, max_requests=90,
               extra_args=(), initial_checkpoint=None, legacy_cooldown=None, advancing_clock=False):
    cp = checkpoint(queue)
    cp.update(deepcopy(initial_checkpoint or {}))
    cp["next_request_after_taipei"] = cooldown
    cp_path = tmp_path / "checkpoint.json"
    master_path = tmp_path / "master.json"
    cp_path.touch()
    master_path.touch()
    paths = replace(job.default_paths(), checkpoint=cp_path, master=master_path)
    master = {"games": []}
    documents = {
        worker.FROZEN / "source_queue.json": [],
        worker.FROZEN / "source_unresolved.json": [],
        worker.FROZEN / "checkpoint.json": {"official_results": {},
                                           "next_request_after_taipei": legacy_cooldown},
        worker.ELIGIBLE: {"games": []}, worker.PREFILTER: {},
        worker.OFFICIAL_CACHE: {"games": {}}, worker.ORIGINAL_OFFICIAL: {},
        cp_path: cp, master_path: master,
    }
    saved = {}
    monkeypatch.setattr(worker, "read", lambda path: deepcopy(saved[path] if path in saved else documents[path]))
    monkeypatch.setattr(worker, "save", lambda path, data: saved.__setitem__(path, deepcopy(data)))
    slept = [0.0]
    clock = lambda: (NOW + timedelta(seconds=slept[0])).astimezone(worker.TZ)
    # Optionally let sleeping move the wall clock, as a real wait would.
    sleep = Mock(side_effect=(lambda seconds: slept.__setitem__(0, slept[0] + seconds)) if advancing_clock else None)
    verify = Mock(return_value=True)
    upsert = Mock()
    dispatch = Mock(return_value="dispatched")
    client = SimpleNamespace(headers={}, get=Mock(side_effect=responses))
    # The production services, with every outside port replaced.
    services = replace(
        job.default_services(paths), read=worker.read, save=worker.save, clock=clock,
        monotonic=lambda: 100.0, sleep=sleep, session_factory=lambda: client,
        make_queue=lambda *args: (deepcopy(queue), {
            "status": "current_day_prefilter_complete", "added_from_daily": 0,
            "twitch_priority_pending": sum(item["queue_source"] == "twitch_steam_discovery"
                                           for item in queue),
        }),
        git_push=Mock(return_value=True), begin_persistence=Mock(), owner_backfills=None,
        reverify_pending_store_dates=Mock(return_value=0),
        retry_pending_content_dispatches=Mock(return_value=0),
        verify_store_date_for_result=verify, upsert_qualified_master=upsert,
        dispatch_content_event=dispatch,
    )
    job.run_job(paths=paths, services=services,
                argv=["--max-requests", str(max_requests), *extra_args])

    return saved[cp_path], saved[paths.output / "report.json"], client, verify, upsert, dispatch, sleep


@pytest.mark.parametrize("followers", [0, 120, 5000])
def test_twitch_official_success_keeps_evidence_for_shared_importer_at_any_count(
        monkeypatch, tmp_path, followers):
    candidate = known_group(twitch_candidate())
    cp, report, client, verify, upsert, dispatch, _ = run_worker(
        monkeypatch, tmp_path, [candidate], [xml_response(followers)])

    result = cp["official_results"]["123"]
    assert result["official_followers"] == followers
    assert result["official_checked_at_taipei"] == NOW.astimezone(worker.TZ).isoformat()
    assert result["twitch_admission"] == candidate["twitch_admission"]
    assert result["steam_candidate"] == candidate["steam_candidate"]
    assert "followers" not in result["steam_candidate"]
    assert report["twitch_official_success_this_run"] == 1
    assert client.get.call_count == 1
    verify.assert_not_called()
    upsert.assert_not_called()
    dispatch.assert_not_called()


def test_ordinary_qualified_game_keeps_existing_store_gate_and_dispatch(monkeypatch, tmp_path):
    cp, report, client, verify, upsert, dispatch, _ = run_worker(
        monkeypatch, tmp_path, [known_group(ordinary_candidate())],
        [xml_response(6000, group_to_gid(124))])

    assert cp["official_results"]["124"]["official_followers"] == 6000
    assert report["official_new_this_run"] == 1
    assert client.get.call_count == 1
    verify.assert_called_once()
    upsert.assert_called_once()
    dispatch.assert_called_once()


def test_daily_growth_official_measurement_is_reused_without_a_community_request(monkeypatch, tmp_path):
    candidate = known_group(ordinary_candidate())
    cached = {"official_growth_observations": {"124": {
        "appid": 124, "group_id64": candidate["group_id64"], "official_followers": 6200,
        "official_checked_at_taipei": NOW.isoformat(),
    }}}
    cp, report, client, verify, upsert, dispatch, _ = run_worker(
        monkeypatch, tmp_path, [candidate], [], initial_checkpoint=cached)
    client.get.assert_not_called()
    assert cp["official_results"]["124"]["official_followers"] == 6200
    assert cp["attempt_events"][0]["cache_reused"] is True
    assert report["requests_this_run"] == 0
    assert report["official_new_this_run"] == 1
    verify.assert_called_once()
    upsert.assert_called_once()
    dispatch.assert_called_once()


def test_next_run_leaves_saved_high_follower_twitch_results_to_shared_importer(monkeypatch):
    candidate = twitch_candidate()
    cp = checkpoint()
    cp["official_results"]["123"] = {
        **candidate, "official_followers": 8000, "official_ge5000": True,
        "official_checked_at_taipei": NOW.astimezone(worker.TZ).isoformat(),
        "official_source": "Steam Community XML memberCount",
    }
    original = deepcopy(cp)
    monkeypatch.setattr(worker, "clock", lambda: NOW.astimezone(worker.TZ))
    network = Mock(side_effect=AssertionError("Twitch results use the shared importer"))
    upsert = Mock()
    dispatch = Mock()
    monkeypatch.setattr(official_catalog.requests, "Session", network)
    monkeypatch.setattr(steam_store, "fetch_store_release_details", network)
    monkeypatch.setattr(official_catalog, "upsert_qualified_master", upsert)
    monkeypatch.setattr(official_catalog, "dispatch_content_event", dispatch)

    assert official_catalog.reverify_pending_store_dates(cp, {"games": []}) == 0
    assert official_catalog.retry_pending_content_dispatches(cp) == 0
    assert cp == original
    network.assert_not_called()
    upsert.assert_not_called()
    dispatch.assert_not_called()


def test_shared_loop_stops_after_first_429_and_preserves_all_pending_work(monkeypatch, tmp_path):
    response = SimpleNamespace(status_code=429, headers={"Retry-After": "7200"})
    first, later = known_group(twitch_candidate()), known_group(ordinary_candidate())
    cp, report, client, verify, upsert, dispatch, _ = run_worker(
        monkeypatch, tmp_path, [first, later], [response])

    assert client.get.call_count == 1
    assert f"gid/{group_to_gid(123)}/" in client.get.call_args.args[0]
    assert cp["official_results"] == {}
    assert set(cp["pending_candidates"]) == {"123", "124"}
    assert cp["next_request_after_taipei"] == "2026-10-03T03:00:00+08:00"
    assert report["stop_reason"] == "first_http_429"
    assert report["requests_this_run"] == 1
    assert report["remaining_queue"] == 2
    verify.assert_not_called()
    upsert.assert_not_called()
    dispatch.assert_not_called()


def test_shared_cooldown_blocks_twitch_and_normal_xml_queries(monkeypatch, tmp_path):
    cp, report, client, _, _, _, _ = run_worker(
        monkeypatch, tmp_path, [twitch_candidate(), ordinary_candidate()], [],
        cooldown="2026-10-02T18:00:00+08:00", initial_checkpoint=zh_tw_active())

    client.get.assert_not_called()
    assert cp["official_results"] == {}
    assert set(cp["pending_candidates"]) == {"123", "124"}
    assert report["stop_reason"] == "official_429_cooldown_no_request"
    assert report["requests_this_run"] == 0


def test_a_cooldown_ending_within_three_minutes_is_waited_out(monkeypatch, tmp_path):
    soon = (NOW.astimezone(worker.TZ) + timedelta(seconds=40)).isoformat()
    cp, report, client, _, _, _, sleep = run_worker(
        monkeypatch, tmp_path, [known_group(twitch_candidate())], [xml_response(30)], cooldown=soon,
        advancing_clock=True, initial_checkpoint=zh_tw_active())

    sleep.assert_any_call(41.0)
    assert client.get.call_count == 1
    assert report["requests_this_run"] == 1
    assert set(cp["official_results"]) == {"123"}
    later = (NOW.astimezone(worker.TZ) + timedelta(minutes=4)).isoformat()
    _, report, client, _, _, _, sleep = run_worker(
        monkeypatch, tmp_path, [known_group(twitch_candidate())], [], cooldown=later,
        initial_checkpoint=zh_tw_active())
    client.get.assert_not_called()
    sleep.assert_not_called()
    assert report["stop_reason"] == "official_429_cooldown_no_request"


def test_priority_and_normal_share_request_budget_and_pacing(monkeypatch, tmp_path):
    cp, report, client, _, _, _, sleep = run_worker(
        monkeypatch, tmp_path, [known_group(twitch_candidate()), known_group(ordinary_candidate()), known_group(ordinary_candidate(125))],
        [xml_response(30), xml_response(100, group_to_gid(124))], max_requests=2)

    assert [call.args[0].split("/gid/")[1].split("/")[0]
            for call in client.get.call_args_list] == [group_to_gid(123), group_to_gid(124)]
    assert set(cp["official_results"]) == {"123", "124"}
    assert report["requests_this_run"] == 2
    assert report["remaining_queue"] == 1
    sleep.assert_called_once_with(30.0)


def test_unknown_priority_id_waits_for_resolution_without_blocking_known_normal(monkeypatch, tmp_path):
    unknown, ready = twitch_candidate(), known_group(ordinary_candidate())
    cp, report, client, *_ = run_worker(
        monkeypatch, tmp_path, [unknown, ready], [xml_response(20, group_to_gid(124))])
    assert client.get.call_count == 1
    assert f"/gid/{ready['group_id64']}/" in client.get.call_args.args[0]
    assert cp["pending_candidates"]["123"]["group_id64"] is None
    assert report["awaiting_group_resolution"] == 1
    assert report["remaining_queue"] == 1
    assert [event["appid"] for event in cp["attempt_events"]] == [124]


@pytest.mark.parametrize("gid", [None, True, "76561198000000001", GROUP_BASE])
def test_unknown_or_invalid_group_never_uses_community_fallback(monkeypatch, tmp_path, gid):
    candidate = twitch_candidate()
    candidate["group_id64"] = gid
    cp, report, client, *_ = run_worker(monkeypatch, tmp_path, [candidate], [])
    client.get.assert_not_called()
    assert report["stop_reason"] == "awaiting_group_resolution_no_request"
    assert report["remaining_queue"] == 1
    assert cp["attempt_events"] == []
    assert cp["rate_limit_count"] == 0


def test_daily_refresh_preserves_resolved_group_and_lookup_evidence(monkeypatch):
    monkeypatch.setattr(worker, "clock", lambda: NOW.astimezone(worker.TZ))
    candidate = known_group(ordinary_candidate())
    candidate["group_resolution"] = {"status": "resolved", "checked_at": NOW.isoformat()}
    cp = checkpoint([candidate])
    frozen, legacy, groups = queue_inputs()
    eligible, prefilter = current_daily(124)
    prefilter["games"]["124"]["group_short_id"] = None
    queue, _ = worker.make_queue(cp, frozen, legacy, groups, eligible, prefilter,
                                 {"games": {}}, {"verified": {}})
    assert queue[0]["group_id64"] == candidate["group_id64"]
    assert queue[0]["group_resolution"] == candidate["group_resolution"]
