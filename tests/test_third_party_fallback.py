"""The daily screen keeps running on saved counts when steam-groups.com does not (2026-12-22)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from radar_backend.adapters import follower_prefilter as adapter
from radar_backend.application import follower_prefilter as application
from radar_backend.domain import follower_prefilter as rules
from radar_backend.domain import official_queue
from tests.test_wishlist_rank import NOW, make_queue, snapshot, today

DAY = date(2026, 12, 21)
KNOWN = {1: 9000, 2: 4100, 3: 3999, 4: 12}   # group = AppID; 5 has no count, 6 no group
CATALOG = [{"appid": appid, "name": f"Game {appid}"} for appid in range(1, 7)]
YESTERDAY = {"version": 1, "complete": True, "games": {
    str(gid): {"group_short_id": gid, "third_party_followers": members, "checked_at": "2026-12-20T17:09:00+00:00"}
    for gid, members in KNOWN.items()}}


class Reply:
    headers = {}

    def __init__(self, code=200, payload=None):
        self.status_code, self.payload = code, payload

    def json(self):
        if self.payload is None:
            raise ValueError("not json")
        return self.payload


class Client:
    """ResolveVanityURL works; the bulk API answers with ``bulk``."""

    def __init__(self, bulk):
        self.headers, self.bulk, self.posts = {}, bulk, 0

    def get(self, _url, *, params, **_kwargs):
        appid = int(params["vanityurl"])
        return Reply(payload={"response": {"success": 42} if appid == 6 else
                              {"success": 1, "steamid": str(rules.GROUP_BASE + appid)}})

    def post(self, _url, *, json, **_kwargs):
        self.posts += 1
        return self.bulk(json["ids"])


def healthy(ids):
    return Reply(payload={"data": [{"id": gid, "members": KNOWN[gid]} for gid in ids if gid in KNOWN],
                          "notFound": [gid for gid in ids if gid not in KNOWN]})


FAILURES = {
    "http 500": lambda ids: Reply(500),
    "http 404": lambda ids: Reply(404),
    "broken json": lambda ids: Reply(200),
    "all notFound": lambda ids: Reply(payload={"data": [], "notFound": ids}),
    "all reset": lambda ids: Reply(payload={"data": [{"id": gid, "members": 0} for gid in ids]}),
}


def screen(monkeypatch, bulk, state, *, limit=2):
    waits = []
    monkeypatch.setattr(adapter, "time", SimpleNamespace(sleep=waits.append))
    client = Client(bulk)
    while not state.get("complete"):
        adapter.scan_batch(CATALOG, state, steam_api_key="key", initial_index=0, limit=limit,
                           request_interval=0, session=client)
    return client, waits


def decisions(state):
    return {appid: {name: value for name, value in game.items() if name != "checked_at"}
            for appid, game in state["games"].items()}


@pytest.mark.parametrize("failure", FAILURES)
def test_a_dead_provider_leaves_the_same_screen_as_a_normal_day(monkeypatch, capsys, failure):
    normal = rules.reset_prefilter(YESTERDAY, DAY)
    screen(monkeypatch, healthy, normal)
    assert normal["third_party_status"] == "ok" and "third_party_fallback" not in normal

    state = rules.reset_prefilter(YESTERDAY, DAY)
    client, waits = screen(monkeypatch, FAILURES[failure], state)
    assert decisions(state) == decisions(normal)
    assert state["third_party_status"] == "fallback_saved_counts"
    assert state["third_party_fallback"] == {"windows": 3, "cached": 4, "unresolved": 2}
    assert "THIRD_PARTY_FALLBACK windows=3 cached=4 unresolved=2" in capsys.readouterr().out
    # One window waits for the retries; the day's later ones do not ask again.
    assert client.posts == (5 if failure == "http 500" else 1)
    assert sum(waits) == (106 if failure == "http 500" else 0)
    # Counts it could not refresh keep the day they were last seen.
    assert state["saved_counts"] == {str(gid): [members, "2026-12-20T17:09:00+00:00"] for gid, members in KNOWN.items()}


def test_a_half_broken_answer_never_replaces_what_was_known(monkeypatch):
    normal = rules.reset_prefilter(YESTERDAY, DAY)
    screen(monkeypatch, healthy, normal)
    state = rules.reset_prefilter(YESTERDAY, DAY)
    broken = {1: 9000, 3: 1500, 4: 12}  # 2 forgotten, 3 lost more than half
    screen(monkeypatch, lambda ids: Reply(payload={"data": [
        {"id": gid, "members": broken[gid]} for gid in ids if gid in broken]}), state)
    assert decisions(state) == decisions(normal)
    assert state["third_party_status"] == "ok"
    assert {gid: count for gid, (count, _) in state["saved_counts"].items()} == {str(gid): count for gid, count in KNOWN.items()}
    assert {gid for gid, (_, seen) in state["saved_counts"].items() if seen == "2026-12-20T17:09:00+00:00"} == {"2", "3"}


def test_an_answer_updates_the_saved_counts_and_the_next_day_starts_from_them(monkeypatch):
    state = rules.reset_prefilter(YESTERDAY, DAY)
    grown = {**KNOWN, 1: 4600, 4: 4500}
    screen(monkeypatch, lambda ids: Reply(payload={"data": [{"id": gid, "members": grown[gid]} for gid in ids if gid in grown]}), state)
    assert state["saved_counts"]["1"][0] == 4600  # a smaller drop is taken
    assert state["saved_counts"]["4"][0] == 4500 and state["saved_counts"]["4"][1] != "2026-12-20T17:09:00+00:00"
    tomorrow = rules.reset_prefilter(state, DAY)
    assert tomorrow == {"version": 1, "next_index": 0, "head_next_index": 0, "complete": False, "games": {},
                        "saved_counts": state["saved_counts"], "saved_groups": {str(gid): gid for gid in range(1, 6)}}
    # The fallback of one day does not outlive it.
    screen(monkeypatch, FAILURES["http 404"], tomorrow)
    assert rules.reset_prefilter(tomorrow, DAY).get("third_party_status") is None


def test_without_saved_counts_a_failure_still_stops_the_day(monkeypatch):
    state = rules.reset_prefilter({}, DAY)
    with pytest.raises(RuntimeError):
        screen(monkeypatch, FAILURES["http 404"], state)
    assert state == rules.reset_prefilter({}, DAY)


def test_damaged_saved_counts_are_dropped():
    assert rules.saved_group_counts({"saved_counts": {"1": [5, "x"], "2": [-1, "x"], "3": 7, "4": [True, "x"]},
                                     "games": {"9": None, "8": {"group_short_id": 8, "third_party_followers": None}}}) == {"1": [5, "x"]}
    assert rules.saved_group_counts({"saved_counts": [], "games": []}) == {}


def test_a_top_wishlist_rank_rechecks_a_small_official_count_every_three_days():
    now = datetime(2026, 12, 22, 4, tzinfo=timezone.utc)

    def due(days, followers, third=None, top=True):
        seen = official_queue.OfficialObservation(1, None, followers, (now - timedelta(days=days)).isoformat())
        return official_queue.official_refresh_due(seen, now, third_party_followers=third, top_ranked=top)

    assert [due(2, 800), due(3, 800)] == [False, True]
    assert [due(3, 800, top=False), due(89, 800, top=False), due(90, 800, top=False)] == [False, False, True]
    # The other cadences keep their own days.
    assert official_queue.official_refresh_days(3500, None, True) == official_queue.official_refresh_days(3500, None) == 3
    assert official_queue.official_refresh_days(800, 4000, True) == official_queue.official_refresh_days(800, 4000) == 2
    assert official_queue.official_refresh_days(6000, None, True) == official_queue.official_refresh_days(6000, None) == 1


@pytest.mark.parametrize("wishlist, expected", [
    (snapshot([1]), [1]), (snapshot([]), []), (snapshot([1], age=timedelta(hours=49)), []), (None, []),
])
def test_only_a_fresh_top_rank_brings_a_checked_small_game_back(wishlist, expected):
    eligible, prefilter = today({1: 120, 2: 120})
    checked = {str(aid): {"followers": 900, "checked_at": (NOW - timedelta(days=4)).isoformat()} for aid in (1, 2)}
    frozen = [{"appid": a, "release_date": "2026-10-01"} for a in range(10000, 11317)]
    legacy = {"cohort": "steam_fresh_20260922_post_adult_1317_near_release",
              "official_results": {str(row["appid"]): {} for row in frozen}}
    queue, status = make_queue(
        {"pending_candidates": {}, "official_results": {}, "attempt_events": []}, frozen, legacy,
        [{"appid": a, "group_short_id": a} for a in range(10000, 11358)], eligible, prefilter,
        {"games": checked}, {"verified": {}}, now=NOW, is_twitch_queue_candidate=lambda *a, **k: True,
        cached_follower=lambda *a: None, wishlist=wishlist)
    assert [row["appid"] for row in queue] == expected
    assert status["official_rechecks_pending"] == len(expected)
