"""Twitch games with a released free Steam demo but no exact Taiwan day (2026-12-07, the owner's approach A)."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import twitch_intake as intake
from radar_backend.domain import demo_listing as demo

NOW = datetime(2026, 10, 9, 9, tzinfo=timezone.utc)
SHA = "a" * 40
ENROLLMENT = {"source": "igdb_first_release_date", "observed_at": "2026-10-08T08:00:00Z",
              "viewer_count": 8000, "min_viewers": 7000}
PROOF = {"schema_version": 1, "method": "twitch_igdb_external_steam_v1", "appid": 123,
         "twitch_game_id": "22", "igdb_id": "33", "checked_at": "2026-10-08T09:00:00Z",
         "source_frontend_commit": "b" * 40, "source_enrollment": ENROLLMENT}
Q1_2027 = 1806476400  # 2027-03-31 00:00 US Pacific, as Steam dates 「2027 第 1 季」
YEAR_2027 = 1830240000  # 2027-12-31 00:00 US Pacific


def stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def snapshot(frontend, *, status="active", reason="within_release_window"):
    twitch = {"source": "twitch_new", "status": status, "status_reason": reason,
              "expires_at": "2026-10-28T00:00:00Z" if status == "active" else "2026-10-01T00:00:00Z",
              "enrollment": ENROLLMENT}
    tracking = {"schema_version": 1, "games": {"22": {"game_id": "22", "igdb_id": "33",
                                                      "tracking_sources": {"twitch_new": twitch}}}}
    discovery = {"schema_version": 1, "steam_source_id": "777", "games": {"22": {
        "twitch_game_id": "22", "igdb_id": "33", "active": status == "active",
        "status": "matched", "method": "twitch_igdb_external_steam_v1", "checked_at": "2026-10-08T09:00:00Z",
        "twitch_enrollment": ENROLLMENT, "steam_appids": ["123"], "links": [{
            "external_game_id": "444", "external_game_source": "777", "uid": "123",
            "steam_appid": "123", "game": "33"}]}}}
    for name, value in (("twitch_tracking.json", tracking), ("twitch_steam_discovery.json", discovery),
                        ("steam_upcoming.json", {"count": 0, "games": []})):
        path = frontend / "data" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")


def metadata(text="2027 第 1 季", display="date_quarter", steam_date=Q1_2027, demos=(4968480,)):
    release = {"is_coming_soon": True, "coming_soon_display": display}
    if steam_date is not None:
        release["steam_release_date"] = steam_date
    else:
        release["custom_release_date_message"] = "即將推出"
    item = {"appid": 123, "success": 1, "name": "BREAKOUT BABY", "content_descriptorids": [],
            "release": release, "related_items": {"demo_appid": list(demos)} if demos else {}}
    details = {"steam_appid": 123, "type": "game", "name": "BREAKOUT BABY",
               "release_date": {"date": text, "coming_soon": True}, "content_descriptors": {"ids": []}}
    return item, details


def dated_metadata():
    instant = datetime(2026, 11, 20, 7, tzinfo=timezone.utc)
    item = {"appid": 123, "success": 1, "name": "BREAKOUT BABY", "content_descriptorids": [],
            "release": {"coming_soon_display": "date_full", "is_coming_soon": True,
                        "steam_release_date": int(instant.timestamp())},
            "related_items": {"demo_appid": [4968480]}}
    details = {"steam_appid": 123, "type": "game", "name": "BREAKOUT BABY",
               "release_date": {"date": "2026 年 11 月 20 日", "coming_soon": True},
               "content_descriptors": {"ids": []}}
    return item, details


def session_for(*responses):
    queue = iter(responses)
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((url, deepcopy(params)))
        body = next(queue)
        if isinstance(body, Exception):
            raise body
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body, raise_for_status=lambda: None)
    return SimpleNamespace(headers={}, get=get, calls=calls)


def steam(item, details):
    return {"response": {"store_items": [item]}}, {"123": {"success": True, "data": details}}


def run(frontend, previous, session, master=None, **kwargs):
    return intake.collect(frontend, SHA, master or {"games": []}, previous, session=session, now=NOW,
                          caches=[], monotonic=lambda: 100, sleep=Mock(), blocked=set(), **kwargs)


def listed(**changes):
    value = {"method": demo.METHOD, "appid": 123, "name": "BREAKOUT BABY", "release_raw": "2027 第 1 季",
             "release_precision": "quarter", "release_start": "2027-01-01", "release_end": "2027-03-31",
             "release_display_precision": "date_quarter", "demo_appid": 4968480,
             "verified_at": "2026-10-08T09:00:00Z"}
    return {**value, **changes}


def accepted_listing(retry_at):
    return {"status": "accepted", "reason": demo.REASON, "validation_version": 4, "twitch_admission": PROOF,
            "demo_listing": listed(), "retry_at": stamp(retry_at), "retry_source": "steam_demo_daily_recheck",
            "updated_at": "2026-10-08T09:00:00Z", "follower_candidate": None}


# Steam's Taiwan page text.

@pytest.mark.parametrize("text,expected", [
    ("2027 第 1 季", ("quarter", date(2027, 1, 1), date(2027, 3, 31))),
    ("2027 年第一季", ("quarter", date(2027, 1, 1), date(2027, 3, 31))),
    ("2027年 第4季", ("quarter", date(2027, 10, 1), date(2027, 12, 31))),
    ("2027", ("year", date(2027, 1, 1), date(2027, 12, 31))),
    ("2027 年", ("year", date(2027, 1, 1), date(2027, 12, 31))),
    ("2027 年 2 月", ("month", date(2027, 2, 1), date(2027, 2, 28))),
    ("即將推出", ("unknown", None, None)),
    (" 即將推出 ", ("unknown", None, None)),
])
def test_taiwan_page_estimates(text, expected):
    assert demo.taiwan_estimate(text) == expected


@pytest.mark.parametrize("text", ["2027 年 3 月 15 日", "2027 第 5 季", "2027 年 13 月", "Q1 2027", "", None, "Coming soon"])
def test_other_texts_are_not_estimates(text):
    assert demo.taiwan_estimate(text) is None


def test_the_taiwan_page_and_store_browse_must_agree():
    item, details = metadata()
    assert demo.steam_estimate(item, details) == {
        "release_raw": "2027 第 1 季", "release_precision": "quarter", "release_start": "2027-01-01",
        "release_end": "2027-03-31", "release_display_precision": "date_quarter"}
    # Another kind of display, a moment outside the quarter, no moment, or a game out already.
    for changed in ({"coming_soon_display": "date_year"}, {"steam_release_date": YEAR_2027},
                    {"steam_release_date": None}, {"is_coming_soon": False}):
        other = deepcopy(item)
        other["release"].update(changed)
        assert demo.steam_estimate(other, details) is None, changed
    out = deepcopy(details)
    out["release_date"]["coming_soon"] = False
    assert demo.steam_estimate(item, out) is None


def test_a_listing_needs_a_released_demo_and_an_estimate_within_a_year():
    item, details = metadata()
    value, reason = demo.listing(123, item, details, NOW, stamp=stamp, held={})
    assert reason == demo.REASON and value == listed(verified_at=stamp(NOW))
    assert demo.valid_listing(value, 123) and not demo.valid_listing(value, 124)
    year, reason = demo.listing(123, *metadata("2027", "date_year", YEAR_2027, demos=(5361140,)), NOW, stamp=stamp, held={})
    assert reason == demo.REASON and year["release_precision"] == "year" and year["demo_appid"] == 5361140
    soon, reason = demo.listing(123, *metadata("即將推出", "text_comingsoon", None), NOW, stamp=stamp, held={})
    assert reason == demo.REASON and soon["release_start"] is soon["release_end"] is None
    assert soon["release_raw"] == "即將推出" and demo.valid_listing(soon, 123)
    assert demo.listing(123, *metadata(demos=()), NOW, stamp=stamp, held={}) == (None, "no_released_demo")
    assert demo.listing(123, *metadata("2027", "date_quarter"), NOW, stamp=stamp, held={}) == (None, "no_steam_estimate")
    # Only a window wholly more than a year ahead is left out (today 2026-10-09: up to 2027-10-09).
    edge = metadata("2027 第 4 季", "date_quarter", int(datetime(2027, 12, 31, 8, tzinfo=timezone.utc).timestamp()))
    assert demo.listing(123, *edge, NOW, stamp=stamp, held={})[1] == demo.REASON
    late = metadata("2028 第 1 季", "date_quarter", int(datetime(2028, 3, 31, 7, tzinfo=timezone.utc).timestamp()))
    assert demo.listing(123, *late, NOW, stamp=stamp, held={}) == (None, "outside_new_game_window")
    later = metadata("2028", "date_year", int(datetime(2028, 12, 31, 8, tzinfo=timezone.utc).timestamp()))
    assert demo.listing(123, *later, NOW, stamp=stamp, held={}) == (None, "outside_new_game_window")
    assert demo.listing(123, item, details, NOW, stamp=stamp, held={123: "wait"}) == (None, "owner_held")


def test_rest_stop_is_held_for_the_owner():
    assert 4547180 in demo.HELD and "Rest Stop" in demo.HELD[4547180]


# The queue.

def test_a_game_with_a_demo_and_a_quarter_is_listed_without_a_master_row(tmp_path):
    snapshot(tmp_path)
    session = session_for(*steam(*metadata()))
    batch = run(tmp_path, {}, session)
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["reason"] == "steam_demo_listed"
    assert state["demo_listing"] == listed(verified_at=stamp(NOW))
    assert state["retry_at"] == stamp(NOW + timedelta(hours=24)) and state["retry_source"] == "steam_demo_daily_recheck"
    assert state["twitch_admission"]["appid"] == 123 and state["follower_candidate"] is None
    assert batch["records"] == [] and batch["follower_candidates"] == []
    master, merged = intake.apply_batch({"games": []}, {}, batch)
    assert master["games"] == [] and merged["games"]["123"]["demo_listing"]["release_raw"] == "2027 第 1 季"


def test_coming_soon_with_a_demo_is_listed_too(tmp_path):
    snapshot(tmp_path)
    batch = run(tmp_path, {}, session_for(*steam(*metadata("即將推出", "text_comingsoon", None))))
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["demo_listing"]["release_precision"] == "unknown"


def test_without_a_demo_the_game_keeps_waiting_for_a_day(tmp_path):
    snapshot(tmp_path)
    batch = run(tmp_path, {}, session_for(*steam(*metadata(demos=()))))
    state = batch["state_updates"]["123"]
    assert state["status"] == "pending" and state["reason"] == "uncertain_taiwan_store_date"
    assert "demo_listing" not in state and batch["records"] == []


def test_an_estimate_more_than_a_year_ahead_is_left_out(tmp_path):
    snapshot(tmp_path)
    late = metadata("2028", "date_year", int(datetime(2028, 12, 31, 8, tzinfo=timezone.utc).timestamp()))
    batch = run(tmp_path, {}, session_for(*steam(*late)))
    state = batch["state_updates"]["123"]
    assert state["status"] == "excluded" and state["reason"] == "outside_new_game_window"


def test_a_held_game_keeps_waiting_with_the_owners_note(tmp_path, monkeypatch):
    snapshot(tmp_path)
    monkeypatch.setitem(demo.HELD, 123, "擁有者之後再討論")
    batch = run(tmp_path, {}, session_for(*steam(*metadata("即將推出", "text_comingsoon", None))))
    state = batch["state_updates"]["123"]
    assert state["status"] == "pending" and state["reason"] == "uncertain_taiwan_store_date"
    assert state["note"] == "擁有者之後再討論" and "demo_listing" not in state


def test_a_listed_game_waits_for_its_daily_turn(tmp_path):
    snapshot(tmp_path)
    session = session_for()
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW + timedelta(hours=5))}}, session)
    assert session.calls == [] and batch["state_updates"] == {}


def test_an_exact_day_takes_the_normal_path_and_clears_the_listing(tmp_path):
    snapshot(tmp_path)
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW - timedelta(minutes=1))}},
                session_for(*steam(*dated_metadata())))
    state = batch["state_updates"]["123"]
    assert [row["appid"] for row in batch["records"]] == [123]
    assert batch["records"][0]["release_start"] == "2026-11-20"
    assert state["status"] == "accepted" and state["reason"] == "twitch_verified"
    assert state["demo_listing"] is None and state["retry_at"] is None
    master, merged = intake.apply_batch({"games": []}, {"games": {"123": accepted_listing(NOW)}}, batch)
    assert [row["appid"] for row in master["games"]] == [123]
    assert merged["games"]["123"]["demo_listing"] is None


def test_a_new_estimate_replaces_the_listing(tmp_path):
    snapshot(tmp_path)
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW - timedelta(minutes=1))}},
                session_for(*steam(*metadata("2027", "date_year", YEAR_2027))))
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["demo_listing"]["release_raw"] == "2027"


def test_a_failed_request_keeps_the_listing(tmp_path):
    snapshot(tmp_path)
    prior = accepted_listing(NOW - timedelta(minutes=1))
    batch = run(tmp_path, {"games": {"123": prior}}, session_for(ValueError("bad json")))
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["demo_listing"] == prior["demo_listing"]
    assert state["reason"] == "ValueError" and state["retry_at"] is not None
    gone = {"appid": 123, "success": 2, "visible": False}
    batch = run(tmp_path, {"games": {"123": prior}},
                session_for({"response": {"store_items": [gone]}}, {"123": {"success": False}},
                            {"response": {"store_items": [gone]}}))
    state = batch["state_updates"]["123"]
    assert state["status"] == "accepted" and state["demo_listing"] == prior["demo_listing"]


def test_steam_dropping_the_demo_ends_the_listing(tmp_path):
    snapshot(tmp_path)
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW - timedelta(minutes=1))}},
                session_for(*steam(*metadata(demos=()))))
    state = batch["state_updates"]["123"]
    assert state["status"] == "pending" and state["reason"] == "uncertain_taiwan_store_date"
    assert state["demo_listing"] is None


def test_a_listed_game_is_still_looked_at_daily_after_twitch_stops(tmp_path):
    snapshot(tmp_path, status="expired", reason="release_window_elapsed")
    waiting = session_for()
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW + timedelta(hours=5))}}, waiting)
    assert waiting.calls == [] and batch["state_updates"] == {} and batch["active_twitch_appids"] == []
    session = session_for(*steam(*metadata()))
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW - timedelta(minutes=1))}}, session)
    state = batch["state_updates"]["123"]
    assert len(session.calls) == 2 and state["status"] == "accepted"
    assert state["demo_listing"] == listed(verified_at=stamp(NOW)) and state["twitch_admission"] == PROOF


def test_a_listed_game_is_still_looked_at_daily_after_its_twitch_link_is_gone(tmp_path):
    # Like a listed game with a day, a listed demo game no longer depends on Twitch's link.
    snapshot(tmp_path, status="expired", reason="release_window_elapsed")
    path = tmp_path / "data" / "twitch_steam_discovery.json"
    discovery = json.loads(path.read_text(encoding="utf-8"))
    del discovery["games"]["22"]
    path.write_text(json.dumps(discovery), encoding="utf-8")
    waiting = session_for()
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW + timedelta(hours=5))}}, waiting)
    assert waiting.calls == [] and batch["state_updates"] == {}
    session = session_for(*steam(*dated_metadata()))
    batch = run(tmp_path, {"games": {"123": accepted_listing(NOW - timedelta(minutes=1))}}, session)
    state = batch["state_updates"]["123"]
    assert len(session.calls) == 2 and [row["appid"] for row in batch["records"]] == [123]
    assert state["status"] == "accepted" and state["demo_listing"] is None


def test_an_unlinked_waiting_row_is_still_not_looked_at(tmp_path):
    snapshot(tmp_path, status="expired", reason="release_window_elapsed")
    path = tmp_path / "data" / "twitch_steam_discovery.json"
    discovery = json.loads(path.read_text(encoding="utf-8"))
    del discovery["games"]["22"]
    path.write_text(json.dumps(discovery), encoding="utf-8")
    prior = {"status": "pending", "reason": "taiwan_store_unavailable", "validation_version": 4,
             "retry_at": stamp(NOW - timedelta(minutes=1)), "twitch_admission": PROOF}
    session = session_for()
    batch = run(tmp_path, {"games": {"123": prior}}, session)
    assert session.calls == [] and "123" not in batch["state_updates"]


def test_the_owners_recheck_lists_a_waiting_game_now(tmp_path):
    snapshot(tmp_path, status="expired", reason="release_window_elapsed")
    prior = {"status": "pending", "reason": "uncertain_taiwan_store_date", "validation_version": 4,
             "retry_at": stamp(NOW + timedelta(hours=20)), "twitch_admission": PROOF}
    batch = run(tmp_path, {"games": {"123": prior}}, session_for(*steam(*metadata())), recheck={123})
    assert batch["state_updates"]["123"]["status"] == "accepted"
    assert batch["state_updates"]["123"]["demo_listing"]["demo_appid"] == 4968480


def test_a_listing_is_never_sent_to_the_content_backend():
    state = {"games": {"123": accepted_listing(NOW)}}
    batch = intake.dispatch({"games": []}, state, token="t", target="owner/content", session=Mock(),
                            now=NOW, monotonic=lambda: 0)
    assert batch["state_updates"] == {} and batch["records"] == []
