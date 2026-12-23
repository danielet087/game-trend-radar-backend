"""A night asks Steam only for the groups it does not know yet (the owner, 2026-12-23)."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from types import SimpleNamespace

from radar_backend.application import candidates
from radar_backend.application.follower_prefilter import scan_batch
from radar_backend.domain import follower_prefilter as rules
from radar_backend.publication import daily_state

DAY = date(2026, 12, 23)  # the day that asks again for AppIDs 70, 370, 670...


def rows(*appids):
    return [{"appid": appid} for appid in appids]


class Steam:
    """Group = AppID + 1; AppID 60 has none."""
    def __init__(self):
        self.asked, self.waits = [], []

    def scan(self, catalog, state, **options):
        return scan_batch(catalog, state, **{
            "steam_api_key": "key", "initial_index": 0, **options},
            session=SimpleNamespace(headers={}), session_factory=None, clock_stamp=lambda: "now",
            sleep=self.waits.append, group_id=self.group, bulk_counts=lambda _client, ids: dict.fromkeys(ids, 5000))

    def group(self, _client, _key, appid):
        self.asked.append(appid)
        return None if appid == 60 else appid + 1


def night(previous, *appids, day=DAY, windows=99, limit=200):
    """The screen after one night's reset and passes, and what it asked Steam."""
    state, steam = rules.reset_prefilter(previous, day), Steam()
    while windows and not state["complete"]:
        steam.scan(rows(*appids), state, limit=limit)
        windows -= 1
    return state, steam


def test_a_night_asks_only_for_new_games_and_the_days_rechecks(capsys):
    first, steam = night({}, 10, 20, 370)
    assert steam.asked == [10, 20, 370] and steam.waits == [0.5, 0.5]
    second, steam = night(first, 10, 20, 370, 40, 50)
    assert steam.asked == [370, 40, 50] and steam.waits == [0.5, 0.5]
    assert "STEAM_GROUP_IDS asked=3 kept=2" in capsys.readouterr().out
    # The screen is the one a night that asks for everything gives.
    assert second["games"] == night({}, 10, 20, 370, 40, 50)[0]["games"]


def test_every_game_is_asked_again_once_in_thirty_days():
    listed = range(1000, 1600, 10)
    state, asked = night({}, *listed)[0], Counter()
    for offset in range(1, 31):
        state, steam = night(state, *listed, day=DAY + timedelta(days=offset))
        assert len(steam.asked) == 2  # evenly spread
        asked.update(steam.asked)
    assert asked == dict.fromkeys(listed, 1)


def test_a_game_without_a_group_is_asked_every_night():
    state, _ = night({}, 10, 60)
    assert state["games"]["60"]["group_short_id"] is None
    assert night(state, 10, 60)[1].asked == [60]


def test_an_unfinished_day_keeps_the_groups_it_did_not_reach():
    finished, _ = night({}, 10, 20, 30)
    for windows in (0, 1):  # stopped before or after its first pass
        cut, _ = night(finished, 40, 20, 30, windows=windows, limit=1)
        assert not cut["complete"]
        assert night(cut, 10, 20, 30)[1].asked == []


def test_a_finished_day_forgets_the_games_that_left_the_list():
    state, _ = night(night({}, 10, 20)[0], 10)
    assert rules.reset_prefilter(state, DAY)["saved_groups"] == {"10": 11}


def test_a_damaged_record_only_costs_new_questions():
    assert rules.saved_group_ids({"games": [], "saved_groups": []}, DAY) == {}
    assert rules.saved_group_ids({"games": {"10": None, "20": {"group_short_id": True}, "30": {"group_short_id": 31}},
                                  "saved_groups": {"40": "41", "50": 51}}, DAY) == {"30": 31, "50": 51}


def test_the_window_for_already_checked_games_knows_the_groups_too():
    steam, saved = Steam(), {}
    runtime = SimpleNamespace(
        sources=SimpleNamespace(api_key=lambda: "key", excluded_appids=set, is_disallowed=lambda _row, _blocked: False,
                                scan_batch=steam.scan),
        state=SimpleNamespace(load=lambda _path, _default: rules.reset_prefilter(night({}, 10, 20)[0], DAY),
                              save=lambda _path, value: saved.update(value)),
        utcnow=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc))
    candidates.run_prefilter_phase(
        SimpleNamespace(prefilter_state="pre.json", prefilter_batch_size=200, prefilter_request_interval=0.5),
        {"next_follower_index": 2}, {"games": rows(10, 20)}, runtime)
    assert steam.asked == [] and saved["head_next_index"] == 2
    assert saved["games"]["10"]["group_short_id"] == 11 and saved["saved_groups"] == {"10": 11, "20": 21}


def test_the_daily_reset_hands_the_groups_to_the_new_day(tmp_path, monkeypatch):
    screened, _ = night({}, 10, 20, 370)
    daily_state.write_json(tmp_path / daily_state.PREFILTER, screened)
    monkeypatch.setattr(daily_state, "publish_with_retry", lambda _repository, apply, **_options: apply(tmp_path))
    monkeypatch.setattr(daily_state, "_dashboard", lambda _root, _clock: None)
    daily_state.publish_daily_reset(tmp_path, input_revision="x", repository="fake",
                                    now=datetime(2026, 12, 22, 16, 1, tzinfo=timezone.utc))  # 00:01 on DAY in Taipei
    assert daily_state.read_json(tmp_path / daily_state.PREFILTER) == {
        "version": 1, "next_index": 0, "head_next_index": 0, "complete": False, "games": {},
        "saved_counts": screened["saved_counts"], "saved_groups": {"10": 11, "20": 21}}


def test_the_nightly_loop_has_room_for_twice_the_longest_list_so_far():
    workflow = (Path(__file__).parents[1] / ".github/workflows/steam-two-phase.yml").read_text(encoding="utf-8")
    passes, = re.findall(r"for n in \{1\.\.(\d+)\}", workflow)
    windows = int(passes) - 2  # discovery and the date check take one pass each
    assert windows * rules.DEFAULT_BATCH_SIZE >= 2 * 4625
