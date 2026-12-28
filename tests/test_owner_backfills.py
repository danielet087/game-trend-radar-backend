"""Games added after launch with the count the radar took before it (the owner, 2026-12-28)."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import steam_metadata, steam_store
from radar_backend.application.official_followers import run_official_batch
from radar_backend.domain.owner_backfills import OWNER_BACKFILLS, add_owner_backfills
from radar_backend.domain.store_release import parse_store_release_detail
from radar_backend.jobs import official_followers as job
from radar_backend.publication import database_intents

NOW = datetime(2026, 12, 29, 9, 2, tzinfo=timezone(timedelta(hours=8)))
TODAY = NOW.date()
# Steam's own answers of 2026-12-28: a released game carries no coming-soon field at all.
ANSWERS = {
    2239670: {"appid": 2239670, "name": "Glory To The Heroes™", "type": 0, "is_early_access": True,
              "content_descriptorids": [2, 5],
              "release": {"steam_release_date": 1791562945, "is_early_access": True}},
    3447280: {"appid": 3447280, "name": "Fantasy World Manager", "type": 0, "is_early_access": True,
              "release": {"steam_release_date": 1793199636, "is_early_access": True}},
    3459340: {"appid": 3459340, "name": "Lacey's Flash Games", "type": 0, "content_descriptorids": [2, 5],
              "release": {"steam_release_date": 1793481905}},
}


def response(payload, status=200):
    return SimpleNamespace(status_code=status, headers={}, raise_for_status=lambda: None, json=lambda: payload)


def run_hour(monkeypatch, tmp_path, saved, *, answers=ANSWERS):
    """One hourly batch with the production services; only the outside world is replaced."""
    asked, events = [], []

    def get(url, *, params, timeout):
        assert url == steam_metadata.STORE_BROWSE_URL, "Only the Store may be asked, never the Followers list"
        ids = [row["appid"] for row in json.loads(params["input_json"])["ids"]]
        asked.append(ids)
        return response({"response": {"store_items": [deepcopy(answers[aid]) for aid in ids if aid in answers]}})

    def post(url, **options):
        events.append(options["json"]["client_payload"])
        return response({}, 204)

    monkeypatch.setattr(job.requests, "Session", lambda: SimpleNamespace(headers={}, get=get))
    monkeypatch.setattr(job.requests, "post", post)
    monkeypatch.setattr(steam_store, "excluded_appids", lambda: set())
    monkeypatch.setattr(steam_metadata.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(database_intents, "persist_dispatch_state", lambda *args: None)
    monkeypatch.setattr(job, "clock", lambda: NOW)
    for name, value in (("CONTENT_BACKEND_REPOSITORY", "example/content"), ("CONTENT_BACKEND_TOKEN", "offline"),
                        ("GITHUB_REPOSITORY", "example/steam")):
        monkeypatch.setenv(name, value)
    paths = replace(job.default_paths(), checkpoint=tmp_path / "checkpoint.json", master=tmp_path / "master.json")
    services = replace(
        job.default_services(paths),
        read=lambda path: deepcopy(saved.get(path, {"official_results": {}})),
        save=lambda path, value: saved.__setitem__(path, deepcopy(value)), exists=lambda path: path in saved,
        make_queue=lambda *args: ([], {"status": "current_day_prefilter_complete"}),
        begin_persistence=None, git_push=lambda: True, store_facts=None)
    run_official_batch(SimpleNamespace(max_requests=8, interval=30.0, max_seconds=2100, save_every=10),
                       paths=paths, services=services)
    return saved[paths.checkpoint], saved[paths.master]["games"], asked, events


def test_the_next_hourly_run_adds_the_owners_games_without_counting_them_again(monkeypatch, tmp_path):
    saved = {}
    checkpoint, games, asked, events = run_hour(monkeypatch, tmp_path, saved)
    assert asked == [[2239670, 3447280, 3459340]]
    # Taiwan's day of the launch, with the Store page's day beside it when that is another one.
    assert [(row["appid"], row["release_start"], row.get("release_store_date"), row["followers"]) for row in games] == [
        (2239670, "2026-10-10", "2026-10-09", 36606),
        (3447280, "2026-10-28", None, 7873),
        (3459340, "2026-11-01", "2026-10-31", 8769),
    ]
    for row, game in zip(games, OWNER_BACKFILLS):
        assert row["name"] == ANSWERS[row["appid"]]["name"] == game["name"]
        assert row["release_display_precision"] == "date_full" and row["release_date_conflict"] is False
        # The count is honest about its day: before the launch, not today.
        assert row["follower_checked_at"] == game["official_checked_at_taipei"] < row["release_start"]
    assert [(event["appid"], event["release_date"], event["official_followers"]) for event in events] == [
        (2239670, "2026-10-10", 36606), (3447280, "2026-10-28", 7873), (3459340, "2026-11-01", 8769)]
    assert {row["status"] for row in checkpoint["content_dispatches"].values()} == {"dispatched"}
    # Once in, nothing is asked or sent again.
    assert run_hour(monkeypatch, tmp_path, saved)[1:] == (games, [], [])


def test_a_game_steam_does_not_answer_for_waits_for_the_next_day(monkeypatch, tmp_path):
    saved = {}
    answers = {aid: item for aid, item in ANSWERS.items() if aid != 3447280}
    checkpoint, games, _, events = run_hour(monkeypatch, tmp_path, saved, answers=answers)
    assert [row["appid"] for row in games] == [event["appid"] for event in events] == [2239670, 3459340]
    assert checkpoint["official_results"]["3447280"]["store_date_status"] == "unavailable"


def test_a_stored_result_is_never_replaced():
    kept = {"appid": 2239670, "official_followers": 40000, "queue_source": "twitch_steam_discovery"}
    checkpoint = {"official_results": {"2239670": dict(kept)}}
    assert add_owner_backfills(checkpoint) == [3447280, 3459340]
    assert checkpoint["official_results"]["2239670"] == kept
    assert add_owner_backfills(checkpoint) == []


def released(**changes):
    item = deepcopy(ANSWERS[2239670])
    item["release"].update(changes.pop("release", {}))
    return {**item, **changes}


@pytest.mark.parametrize("item,exact", [
    (released(), True),
    (released(release={"is_coming_soon": False}), True),
    (released(release={"is_coming_soon": True}), False),
    (released(is_coming_soon=True), False),
    (released(release={"coming_soon_display": "date_year"}), False),
    (released(release={"coming_soon_display": "text_comingsoon"}), False),
    (released(release={"steam_release_date": 1798761600}), False),  # 2027-01-01 08:00 in Taiwan
    (released(release={"steam_release_date": None}), False),
])
def test_a_past_release_without_any_coming_soon_field_is_a_release(monkeypatch, item, exact):
    monkeypatch.setattr(steam_metadata, "fetch_metadata", lambda *args, **options: {2239670: item})
    detail = steam_store.fetch_store_release_details(object(), [2239670], today=TODAY)[2239670]
    assert detail["exact"] is exact
    assert (detail.get("release_start") == "2026-10-10") is exact


def test_the_twitch_intake_still_wants_a_second_source_for_a_release():
    """Its rule since the first intake: never infer a launch from an absent flag alone."""
    assert parse_store_release_detail(released(), today=date(2026, 12, 29))["exact"] is False
