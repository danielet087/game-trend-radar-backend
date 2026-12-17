"""Rows Twitch no longer tracks: Taiwan-unavailable rechecks, early rechecks and closing ended rows."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import argparse
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import twitch_intake as intake
from radar_backend.domain import twitch_intake as rules
from radar_backend.jobs import reconcile_twitch_official_queue as job

NOW = datetime(2026, 10, 9, 9, tzinfo=timezone.utc)
SHA = "a" * 40
ENROLLMENT = {"source": "igdb_first_release_date", "observed_at": "2026-10-08T08:00:00Z",
              "viewer_count": 8000, "min_viewers": 7000}
PROOF = {"schema_version": 1, "method": "twitch_igdb_external_steam_v1", "appid": 123,
         "twitch_game_id": "22", "igdb_id": "33", "checked_at": "2026-10-08T09:00:00Z",
         "source_frontend_commit": "b" * 40, "source_enrollment": ENROLLMENT}


def stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def source(status="active", reason="within_release_window", **extra):
    return {"source": "twitch_new", "status": status, "status_reason": reason,
            "expires_at": "2026-10-28T00:00:00Z" if status == "active" else "2026-10-01T00:00:00Z",
            "enrollment": ENROLLMENT, **extra}


def snapshot(frontend, twitch=None, *, linked=True):
    tracking = {"schema_version": 1, "games": {"22": {"game_id": "22", "igdb_id": "33",
        "tracking_sources": {"twitch_new": twitch or source()}}}}
    discovery = {"schema_version": 1, "steam_source_id": "777", "games": {"22": {
        "twitch_game_id": "22", "igdb_id": "33", "active": (twitch or source())["status"] == "active",
        "status": "matched", "method": "twitch_igdb_external_steam_v1", "checked_at": "2026-10-08T09:00:00Z",
        "twitch_enrollment": ENROLLMENT, "steam_appids": ["123" if linked else "124"], "links": [{
            "external_game_id": "444", "external_game_source": "777", "uid": "123" if linked else "124",
            "steam_appid": "123" if linked else "124", "game": "33"}]}}}
    for name, value in (("twitch_tracking.json", tracking), ("twitch_steam_discovery.json", discovery),
                        ("steam_upcoming.json", {"count": 0, "games": []})):
        path = frontend / "data" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
    return tracking, discovery


def taiwan_item():
    return {"appid": 123, "success": 15, "visible": False, "unvailable_for_country_restriction": True,
            "name": "Restricted game"}


def other_item(released_days=None):
    release = ({"is_coming_soon": True, "custom_release_date_message": "Coming soon",
                "coming_soon_display": "text_comingsoon"} if released_days is None else
               {"is_coming_soon": False,
                "steam_release_date": int((NOW - timedelta(days=released_days)).timestamp())})
    return {"appid": 123, "success": 1, "visible": True, "name": "Restricted game", "release": release}


def open_metadata():
    instant = datetime(2026, 10, 20, 7, tzinfo=timezone.utc)
    item = {"appid": 123, "success": 1, "name": "Verified game", "content_descriptorids": [],
            "release": {"coming_soon_display": "date_full", "is_coming_soon": True,
                        "steam_release_date": int(instant.timestamp())}}
    details = {"steam_appid": 123, "type": "game", "name": "Verified game",
               "release_date": {"date": "2026 年 10 月 20 日", "coming_soon": True},
               "content_descriptors": {"ids": []}}
    return item, details


def session_for(*responses):
    queue = iter(responses)
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((url, deepcopy(params)))
        body = next(queue)
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body, raise_for_status=lambda: None)
    return SimpleNamespace(headers={}, get=get, calls=calls)


def browse(item):
    return {"response": {"store_items": [item]}}


def run(frontend, previous, session, **kwargs):
    return intake.collect(frontend, SHA, {"games": []}, previous, session=session, now=NOW,
                          caches=[], monotonic=lambda: 100, sleep=Mock(), blocked=set(), **kwargs)


def countries(session):
    return [json.loads(params["input_json"])["context"]["country_code"]
            for url, params in session.calls if url == intake.STORE_BROWSE]


# Taiwan cannot buy it, another region can.

def test_taiwan_unavailable_is_rechecked_daily_instead_of_hourly(tmp_path):
    snapshot(tmp_path)
    session = session_for(browse(taiwan_item()), {"123": {"success": False}}, browse(other_item()))
    prior = {"status": "pending", "reason": "steam_store_unavailable", "retry_attempts": 363,
             "retry_at": stamp(NOW - timedelta(minutes=1)), "validation_version": 4,
             "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert countries(session) == ["TW", "US"]
    state = batch["state_updates"]["123"]
    assert state["status"] == "pending" and state["reason"] == rules.TAIWAN_UNAVAILABLE
    assert state["retry_at"] == stamp(NOW + timedelta(hours=24))
    assert state["retry_attempts"] == 0 and state["retry_source"] == "taiwan_daily_recheck"
    assert state["taiwan_country_restricted"] is True and state["available_region"] == "US"
    assert state["taiwan_unavailable_since"] == stamp(NOW)
    assert state["release_outside_taiwan"] is None and state["note"] == rules.TAIWAN_UNAVAILABLE_NOTE
    assert batch["records"] == [] and batch["follower_candidates"] == []


def test_a_taiwan_row_waits_for_its_daily_turn_while_twitch_tracks_it(tmp_path):
    snapshot(tmp_path)
    session = session_for()
    prior = {"status": "pending", "reason": rules.TAIWAN_UNAVAILABLE, "validation_version": 4,
             "retry_at": stamp(NOW + timedelta(hours=5)), "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert session.calls == [] and batch["state_updates"] == {}


def test_no_region_answering_stays_a_temporary_store_error(tmp_path):
    snapshot(tmp_path)
    gone = {"appid": 123, "success": 2, "visible": False}
    session = session_for(browse(taiwan_item()), {"123": {"success": False}}, browse(gone))
    batch = run(tmp_path, {}, session)
    state = batch["state_updates"]["123"]
    assert state["reason"] == "steam_store_unavailable" and state["retry_attempts"] == 1
    assert "note" not in state


def test_taiwan_row_is_still_checked_after_twitch_stops_tracking(tmp_path):
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    session = session_for(browse(taiwan_item()), {"123": {"success": False}}, browse(other_item()))
    since = stamp(NOW - timedelta(days=3))
    prior = {"status": "pending", "reason": rules.TAIWAN_UNAVAILABLE, "validation_version": 4,
             "retry_at": stamp(NOW - timedelta(minutes=1)), "twitch_admission": PROOF,
             "taiwan_unavailable_since": since}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert batch["active_twitch_appids"] == []
    state = batch["state_updates"]["123"]
    assert state["reason"] == rules.TAIWAN_UNAVAILABLE and state["taiwan_unavailable_since"] == since
    assert state["twitch_admission"] == PROOF


def test_released_a_month_without_taiwan_stops_and_is_marked(tmp_path):
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    session = session_for(browse(taiwan_item()), {"123": {"success": False}}, browse(other_item(31)))
    prior = {"status": "pending", "reason": rules.TAIWAN_UNAVAILABLE, "validation_version": 4,
             "retry_at": stamp(NOW - timedelta(minutes=1)), "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    state = batch["state_updates"]["123"]
    assert state["status"] == "ended" and state["reason"] == rules.TAIWAN_ENDED
    assert state["note"] == "已上市超過一個月、未在台灣上市"
    assert state["release_outside_taiwan"] == (NOW - timedelta(days=31)).astimezone(intake.TAIPEI).date().isoformat()
    assert state["release_outside_taiwan_basis"] == "steam_store_us"
    assert state["retry_at"] is None and state["follower_candidate"] is None
    # An ended row is not looked at again.
    again = session_for()
    later = run(tmp_path, {"games": {"123": {**prior, **state}}}, again)
    assert again.calls == [] and later["state_updates"] == {}


@pytest.mark.parametrize("days,ended", [(29, False), (30, True)])
def test_month_counts_from_the_other_regions_release_day(days, ended):
    tracking = {"games": {}}
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(days), {}, tracking, NOW, NOW)
    assert (outcome["status"] == "ended") is ended


def test_without_a_store_day_igdbs_exact_day_decides_the_month():
    tracking = {"games": {"22": {"tracking_sources": {"twitch_new": source(
        "expired", "release_window_elapsed", release_at="2026-08-20T00:00:00Z",
        release_source="igdb_first_release_date", release_precision="day")}}}}
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(), {}, tracking, NOW, NOW)
    assert outcome["status"] == "ended" and outcome["release_outside_taiwan"] == "2026-08-20"
    assert outcome["release_outside_taiwan_basis"] == "igdb_first_release_date"
    year_only = deepcopy(tracking)
    year_only["games"]["22"]["tracking_sources"]["twitch_new"]["release_precision"] = "year"
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(), {}, year_only, NOW, NOW)
    assert outcome["status"] == "pending" and outcome["release_outside_taiwan"] is None


def test_taiwan_opening_again_takes_the_normal_path_with_the_stored_proof(tmp_path):
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    item, details = open_metadata()
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    prior = {"status": "pending", "reason": rules.TAIWAN_UNAVAILABLE, "validation_version": 4,
             "retry_at": stamp(NOW - timedelta(minutes=1)), "twitch_admission": PROOF,
             "note": rules.TAIWAN_UNAVAILABLE_NOTE, "taiwan_unavailable_since": stamp(NOW)}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert countries(session) == ["TW"]
    assert [row["appid"] for row in batch["records"]] == [123]
    assert batch["records"][0]["twitch_admission"] == PROOF
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["reason"] == "twitch_verified"
    assert state["note"] is None and state["taiwan_unavailable_since"] is None


# An owner's early recheck while Twitch waits for the launch.

def test_paused_row_waits_for_twitch_without_an_early_recheck(tmp_path):
    snapshot(tmp_path, source("expired", "awaiting_launch"))
    session = session_for()
    prior = {"status": "pending", "reason": "uncertain_taiwan_store_date", "validation_version": 4,
             "retry_at": stamp(NOW - timedelta(days=10)), "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert session.calls == [] and batch["state_updates"] == {}


def test_early_recheck_admits_a_paused_row_with_its_stored_proof(tmp_path):
    snapshot(tmp_path, source("expired", "awaiting_launch"))
    item, details = open_metadata()
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    prior = {"status": "pending", "reason": "uncertain_taiwan_store_date", "validation_version": 4,
             "retry_at": stamp(NOW + timedelta(hours=20)), "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session, recheck={123})
    assert batch["active_twitch_appids"] == []
    assert batch["records"][0]["twitch_admission"] == PROOF
    assert batch["records"][0]["release_start"] == "2026-10-20"
    assert batch["state_updates"]["123"]["status"] == "accepted"


def test_early_recheck_needs_twitch_to_still_map_the_steam_page(tmp_path):
    snapshot(tmp_path, source("expired", "awaiting_launch"), linked=False)
    session = session_for()
    prior = {"status": "pending", "reason": "uncertain_taiwan_store_date", "validation_version": 4,
             "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session, recheck={123})
    assert session.calls == [] and batch["state_updates"] == {}


def test_early_recheck_skips_the_retry_wait_of_a_game_twitch_tracks(tmp_path):
    snapshot(tmp_path)
    item, details = open_metadata()
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    prior = {"status": "pending", "reason": "uncertain_taiwan_store_date", "validation_version": 4,
             "retry_at": stamp(NOW + timedelta(hours=20)), "twitch_admission": PROOF}
    assert run(tmp_path, {"games": {"123": prior}}, session_for())["state_updates"] == {}
    batch = run(tmp_path, {"games": {"123": prior}}, session, recheck={123})
    assert batch["state_updates"]["123"]["status"] == "accepted"


# Rows an older version left, and rows whose Twitch tracking ended.

def test_ended_twitch_row_from_an_older_version_is_closed_without_requests(tmp_path):
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    session = session_for()
    prior = {"status": "pending", "reason": "queued_official_followers", "validation_version": 3,
             "updated_at": "2026-10-02T22:44:47Z", "twitch_admission": PROOF, "retry_at": None}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert session.calls == []
    state = batch["state_updates"]["123"]
    assert state["status"] == "ended" and state["reason"] == rules.TWITCH_ENDED
    assert state["twitch_status_reason"] == "release_window_elapsed"
    assert state["waiting_reason"] == "queued_official_followers"
    assert state["validation_version"] == intake.STATE_VALIDATION_VERSION
    assert state["note"] == rules.TWITCH_ENDED_NOTE and state["follower_candidate"] is None
    merged = intake.apply_batch({"games": []}, {"games": {"123": prior}}, batch)[1]["games"]["123"]
    assert merged["status"] == "ended" and merged["validation_version"] == 4


def test_paused_row_from_an_older_version_is_judged_again_once(tmp_path):
    snapshot(tmp_path, source("expired", "awaiting_launch"))
    item, details = open_metadata()
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    prior = {"status": "pending", "reason": "queued_official_followers", "validation_version": 3,
             "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert batch["state_updates"]["123"]["status"] == "accepted"
    assert batch["state_updates"]["123"]["validation_version"] == 4


@pytest.mark.parametrize("reason", ["queued_official_followers", "metadata_cooldown", "ConnectionError",
                                    "steam_store_unavailable"])
def test_every_waiting_reason_from_an_older_version_is_judged_again(tmp_path, reason):
    snapshot(tmp_path)
    item, details = open_metadata()
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    prior = {"status": "pending", "reason": reason, "validation_version": 3,
             "retry_at": stamp(NOW + timedelta(hours=20)), "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert batch["state_updates"]["123"]["status"] == "accepted"


def test_plan_ignores_active_settled_and_unproven_rows():
    tracking = {"games": {"22": {"tracking_sources": {"twitch_new": source("expired", "release_window_elapsed")}}}}
    discovery = {"games": {"22": {"status": "matched", "igdb_id": "33", "steam_appids": ["123"]}}}
    previous = {
        "123": {"status": "pending", "reason": "uncertain_taiwan_store_date", "twitch_admission": PROOF},
        "124": {"status": "accepted", "twitch_admission": {**PROOF, "appid": 124}},
        "125": {"status": "pending", "twitch_admission": {"broken": True}},
    }
    work, endings = intake.stored_rechecks(previous, {123}, tracking, discovery, NOW,
                                           recheck=set(), version=4)
    assert work == [] and endings == {}


def test_excluded_twitch_game_is_ended_but_awaiting_reasons_are_not():
    discovery = {"games": {"22": {"status": "matched", "igdb_id": "33", "steam_appids": ["123"]}}}
    previous = {"123": {"status": "pending", "reason": "uncertain_steam_date", "validation_version": 4,
                        "twitch_admission": PROOF}}
    for status, reason, ended in (("excluded", "non_game_category", True),
                                  ("expired", "awaiting_full_release", False),
                                  ("expired", "steam_not_released", False),
                                  ("active", "twitch_viewers", False)):
        tracking = {"games": {"22": {"tracking_sources": {"twitch_new": source(status, reason)}}}}
        _, endings = intake.stored_rechecks(previous, set(), tracking, discovery, NOW,
                                            recheck=set(), version=4)
        assert bool(endings) is ended


# The job's early-recheck option.

# The owner's backfills (OWNER_REQUESTED, 2026-12-07: Beetleball).

def released_metadata(days):
    instant = NOW - timedelta(days=days)
    day = instant.astimezone(intake.TAIPEI).date()
    item = {"appid": 123, "success": 1, "name": "Backfilled game", "content_descriptorids": [],
            "release": {"coming_soon_display": "date_full", "is_coming_soon": False,
                        "steam_release_date": int(instant.timestamp())}}
    details = {"steam_appid": 123, "type": "game", "name": "Backfilled game",
               "release_date": {"date": f"{day.year} 年 {day.month} 月 {day.day} 日", "coming_soon": False},
               "content_descriptors": {"ids": []}}
    return item, details


def ended_row(**extra):
    return {"status": "ended", "reason": rules.TWITCH_ENDED, "twitch_status_reason": "release_window_elapsed",
            "note": rules.TWITCH_ENDED_NOTE, "retry_at": None, "validation_version": 4,
            "twitch_admission": PROOF, **extra}


def test_an_owners_backfill_is_accepted_with_its_stored_proof_after_twitch_ended(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "OWNER_REQUESTED", {123: "擁有者 12/07 要求補收"})
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    item, details = released_metadata(97)
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    batch = run(tmp_path, {"games": {"123": ended_row()}}, session)
    assert countries(session) == ["TW"] and batch["active_twitch_appids"] == []
    [record] = batch["records"]
    assert record["appid"] == 123 and record["twitch_admission"] == PROOF
    assert record["followers"] is None and record["follower_checked_at"] is None
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["reason"] == "twitch_verified"
    assert state["note"] == "擁有者 12/07 要求補收"
    assert state["twitch_status_reason"] is None and state["retry_at"] is None
    # Once accepted it is not looked at again.
    again = session_for()
    later = run(tmp_path, {"games": {"123": {**ended_row(), **state}}}, again)
    assert again.calls == [] and later["state_updates"] == {}


def test_without_the_owners_request_an_ended_row_stays_closed(tmp_path):
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    session = session_for()
    batch = run(tmp_path, {"games": {"123": ended_row()}}, session)
    assert session.calls == [] and batch["state_updates"] == {} and batch["records"] == []


def test_an_owners_backfill_waits_for_its_retry_time_and_needs_the_steam_link(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "OWNER_REQUESTED", {123: "擁有者 12/07 要求補收"})
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    waiting = ended_row(status="pending", reason="uncertain_steam_date", retry_at=stamp(NOW + timedelta(hours=3)))
    session = session_for()
    assert run(tmp_path, {"games": {"123": waiting}}, session)["state_updates"] == {} and session.calls == []
    snapshot(tmp_path, source("expired", "release_window_elapsed"), linked=False)
    session = session_for()
    assert run(tmp_path, {"games": {"123": ended_row()}}, session)["state_updates"] == {} and session.calls == []


def test_an_owners_backfill_still_takes_every_other_check(tmp_path, monkeypatch):
    monkeypatch.setattr(rules, "OWNER_REQUESTED", {123: "擁有者 12/07 要求補收"})
    snapshot(tmp_path, source("expired", "release_window_elapsed"))
    item, details = released_metadata(97)
    details["type"] = "dlc"
    session = session_for(browse(item), {"123": {"success": True, "data": details}})
    batch = run(tmp_path, {"games": {"123": ended_row()}}, session)
    state = batch["state_updates"]["123"]
    assert batch["records"] == [] and state["status"] == "excluded" and state["reason"] == "not_a_steam_game"
    assert "note" in state and state["note"] is None


def test_recheck_option_parses_appids():
    assert job.appids("3948460, 4997850") == frozenset({3948460, 4997850})
    assert job.appids("") == frozenset()
    for bad in ("12a", "-5", "0", "１２"):
        with pytest.raises(argparse.ArgumentTypeError):
            job.appids(bad)


def test_a_stored_release_day_is_kept_after_twitch_drops_the_igdb_day():
    # Twitch stopped tracking: no IGDB day any more and the other Store has no exact day.
    tracking = {"games": {}}
    prior = {"release_outside_taiwan": "2026-08-20", "release_outside_taiwan_basis": "igdb_first_release_date"}
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(), prior, tracking, NOW, NOW)
    assert outcome["status"] == "ended" and outcome["reason"] == rules.TAIWAN_ENDED
    assert outcome["release_outside_taiwan"] == "2026-08-20"
    assert outcome["release_outside_taiwan_basis"] == "igdb_first_release_date"
    # Not a month yet: still checked daily, and the stored day stays on the row.
    recent = {**prior, "release_outside_taiwan": "2026-09-20"}
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(), recent, tracking, NOW, NOW)
    assert outcome["status"] == "pending" and outcome["release_outside_taiwan"] == "2026-09-20"


def test_a_fresh_store_day_wins_over_the_stored_one():
    prior = {"release_outside_taiwan": "2026-01-01", "release_outside_taiwan_basis": "igdb_first_release_date"}
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(10), prior, {"games": {}}, NOW, NOW)
    assert outcome["status"] == "pending" and outcome["release_outside_taiwan_basis"] == "steam_store_us"
    assert outcome["release_outside_taiwan"] == (NOW - timedelta(days=10)).astimezone(intake.TAIPEI).date().isoformat()


def test_an_unreadable_stored_day_is_ignored():
    prior = {"release_outside_taiwan": "soon", "release_outside_taiwan_basis": "igdb_first_release_date"}
    outcome = intake.taiwan_unavailable(123, PROOF, taiwan_item(), other_item(), prior, {"games": {}}, NOW, NOW)
    assert outcome["status"] == "pending" and outcome["release_outside_taiwan"] is None
