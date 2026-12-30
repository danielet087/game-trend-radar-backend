"""Followers of the Steam versions the site shows without any: the nightly list, the queue, the public file."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest
import yaml

from radar_backend.adapters import queue_inputs
from radar_backend.domain import steam_versions, undated_games
from radar_backend.domain.official_queue import (
    GROUP_BASE, LAUNCHED_SOURCE, STEAM_VERSION_COUNTS, STEAM_VERSION_SOURCE, make_queue, steam_version_due,
)
from radar_backend.jobs import publish_steam
from radar_backend.jobs import steam_versions as job
from radar_backend.publication import steam as steam_publication
from radar_backend.publication.official_checkpoint import merge_official_checkpoint
from radar_backend.publication.steam import publish_growth, write_json
from tests.backend_database import BackendDatabase
from tests.test_steam_publication import frontend, frontend_code
from tests.test_undated_games import MORNING, NIGHT, Steam, hour, radar  # noqa: F401 (fixtures)
from tests.test_wishlist_rank import DAILY, NOW, TWITCH, candidate, snapshot

TODAY = "2026-12-17"  # NOW in Taipei


def ago(days, now=NOW):
    return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def listing(games, at=NOW):
    return {"schema_version": 1, "fetched_at": at.isoformat(),
            "games": {str(aid): {"name": f"Game {aid}", "release_date": day} for aid, day in games.items()}}


def version(appid, day="2026-10-01", *, group=True):
    return {**candidate(appid, release=day, source=STEAM_VERSION_SOURCE),
            "group_id64": str(GROUP_BASE + appid) if group else None}


def checkpoint(rows=(), **fields):
    return {"pending_candidates": {str(row["appid"]): deepcopy(row) for row in rows},
            "official_results": {}, "attempt_events": [], **fields}


def order(cp, ranked=(), admitted=lambda *a, **k: True, eligible=None):
    rows, status = make_queue(cp, eligible or {"games": []}, {}, now=NOW, is_twitch_queue_candidate=admitted,
                              cached_follower=lambda *a: None, wishlist=snapshot(ranked))
    return [row["appid"] for row in rows], status


# The nightly list

REFERENCES = {"games": [{"appid": 1, "name": "One", "release_start": "2026-01-02", "release_precision": "day"},
                        {"appid": 2, "name": "Two", "release_start": None, "release_precision": None}]}
CATALOG = {"games": [{"appid": 3, "name": "Three", "release_start": "2026-09-04", "release_precision": "day", "followers": None},
                     {"appid": 4, "name": "Four", "release_start": "2026-09-04", "release_precision": "day", "followers": 9},
                     {"appid": 5, "name": "Five", "release_start": "2026-09-04", "release_precision": "day", "followers": None}]}
FOLLOWERS = {"games": {"5": [7000, "2026-09-04T00:00:00Z"]}}
SITE = dict(zip(job.SITE_FILES, (REFERENCES, CATALOG, FOLLOWERS)))
LIST = {"schema_version": 1, "fetched_at": NIGHT.isoformat(), "games": {
    "1": {"name": "One", "release_date": "2026-01-02"}, "2": {"name": "Two", "release_date": None},
    "3": {"name": "Three", "release_date": "2026-09-04"}}}


def test_the_list_is_every_reference_and_the_catalog_games_without_a_count(tmp_path, capsys):
    saved = []
    run = lambda now, read=SITE.__getitem__: job.main(
        ["--repo", str(tmp_path)], clock=lambda: now, read=read,
        publish_list=lambda root, value: (saved.append(value), write_json(root / steam_versions.LIST_PATH, value)))
    assert run(NIGHT) == 0 and saved == [LIST]
    assert "STEAM_VERSIONS_SAVED 3 undated 1" in capsys.readouterr().out
    assert run(NIGHT + timedelta(hours=6)) == 0 and len(saved) == 1  # once a Taiwan day
    assert "ALREADY_TODAY" in capsys.readouterr().out
    # A night on which the site cannot be read, or has no list, keeps the last one.
    for broken in ({}.__getitem__, {**SITE, job.SITE_FILES[0]: {"games": []}}.__getitem__):
        assert run(NIGHT + timedelta(days=1), broken) == 0 and len(saved) == 1
        assert "::warning::" in capsys.readouterr().out
    assert run(NIGHT + timedelta(days=1, hours=6)) == 0 and len(saved) == 2


def early(aid, followers=4, checked="2026-11-12T01:00:00Z", **fields):
    return {"appid": aid, "name": f"Game {aid}", "release_start": "2026-12-02", "release_precision": "day",
            "followers": followers, "follower_checked_at": checked, **fields}


def test_a_launched_game_with_a_small_count_from_before_its_launch_is_listed_and_asked_once():
    games = [early(10), early(11, 100), early(12, checked="2026-12-01T16:00:00Z"),  # Taipei's launch day
             early(13, release_start="2027-03-02"), early(14, release_precision="month"), early(15),
             early(16), early(17, release_start=TODAY), early(18, checked=None)]
    counts = {"10": [4, "2026-11-12T01:00:00Z"], "15": [250, "2026-11-20T01:00:00Z"], "16": [900, "2026-12-02T03:00:00Z"]}
    build = lambda counts, previous=None: steam_versions.build_list(
        REFERENCES, {"games": games}, {"games": counts}, NOW, previous)
    first = build(counts)
    assert sorted(first["games"], key=int) == ["1", "2", "10", "17"]
    assert first["games"]["10"] == {"name": "Game 10", "release_date": "2026-12-02"}

    only = {**first, "games": {"10": first["games"]["10"]}}
    cp = checkpoint(official_results={"10": {"appid": 10, "official_followers": 4,
                                             "official_checked_at_taipei": "2026-11-12T01:00:00Z"}})
    steam_versions.queue_steam_versions(cp, only, {"games": []}, NOW)
    assert cp["pending_candidates"]["10"]["queue_source"] == STEAM_VERSION_SOURCE
    cp[STEAM_VERSION_COUNTS] = {"10": [[350, ago(0)]]}
    steam_versions.queue_steam_versions(cp, only, {"games": []}, NOW)
    assert cp["pending_candidates"] == {}

    # The site shows the new count from then on; the game stays listed, so its public count stays too.
    after = build({**counts, "10": [350, ago(0)]}, first)
    assert after["games"] == first["games"]
    assert steam_versions.public_counts(cp, after, NOW)["games"]["10"][-1] == [350, ago(0)]


def test_the_list_is_committed_beside_a_concurrent_writer(tmp_path, monkeypatch):
    database = BackendDatabase({"data/other.json": {"kept": 1}}).install(monkeypatch)
    root = database.load(tmp_path / "backend")
    database.commit({"data/other.json": {"kept": 2}})
    job.publish(root, LIST)
    assert database.json(steam_versions.LIST_PATH) == LIST and database.json("data/other.json") == {"kept": 2}


def test_the_nightly_workflow_lists_them_last_even_when_a_step_before_failed():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] /
                               ".github/workflows/steam-two-phase.yml").read_text(encoding="utf-8"))
    step = workflow["jobs"]["wishlist-rank"]["steps"][-1]
    assert "radar_backend.jobs.steam_versions" in step["run"] and step["if"] == "${{ !cancelled() }}"


# What is due

@pytest.mark.parametrize("day,counted,due", [
    ("2026-10-01", None, True), ("2026-10-01", ago(1), False), ("2026-10-01", ago(300), True),  # counted before its launch only
    ("2027-06-01", ago(6), False), ("2027-06-01", ago(7), True),
    ("2026-12-25", ago(1), False), ("2026-12-25", ago(2), True),
    (TODAY, ago(1), True), (TODAY, ago(0), False),
    (None, None, True), (None, ago(6), False), (None, ago(7), True),
])
@pytest.mark.parametrize("field", [STEAM_VERSION_COUNTS, "official_results", "official_growth_observations"])
def test_the_ordinary_cadence_whichever_job_counted_last(day, counted, due, field):
    cp = checkpoint()
    if counted:
        cp[field] = {"7": [[900, counted]] if field == STEAM_VERSION_COUNTS else
                     {"appid": 7, "official_followers": 900, "official_checked_at_taipei": counted}}
    assert steam_version_due(cp, {"appid": 7, "release_date": day}, NOW) is due
    steam_versions.queue_steam_versions(cp, listing({7: day}), {"games": []}, NOW)
    assert list(cp["pending_candidates"]) == (["7"] if due else [])
    # A row left over from before the count is not asked either.
    cp["pending_candidates"] = {"7": version(7, day)}
    assert order(cp)[0] == ([7] if due else [])


def test_an_ordinary_row_stays_unless_the_daily_list_no_longer_has_the_game():
    found = {"status": "resolved", "checked_at": ago(1)}
    cp = checkpoint([{**candidate(1), "group_resolution": found}, candidate(2), candidate(3, source=LAUNCHED_SOURCE),
                     candidate(4, source=TWITCH), version(6)])
    steam_versions.queue_steam_versions(cp, listing(dict.fromkeys((1, 2, 3, 4, 5), "2026-10-01")), {"games": [{"appid": 2}]}, NOW)
    rows = cp["pending_candidates"]
    assert {aid: row["queue_source"] for aid, row in rows.items()} == {
        "1": STEAM_VERSION_SOURCE, "2": DAILY, "3": LAUNCHED_SOURCE, "4": TWITCH, "5": STEAM_VERSION_SOURCE}
    assert (rows["1"]["group_id64"], rows["1"]["group_resolution"]) == (str(GROUP_BASE + 1), found)
    assert rows["5"]["group_id64"] is None


@pytest.mark.parametrize("broken", [None, "unreadable", [], {"schema_version": 2, "games": {}}])
def test_without_a_list_nothing_changes(broken):
    cp = checkpoint([version(7)])
    before = deepcopy(cp)
    steam_versions.queue_steam_versions(cp, broken, {"games": []}, NOW)
    assert cp == before and steam_versions.public_counts(cp, broken, NOW) is None


# Their place in the queue

def test_one_after_every_three_others_nearest_launch_first_and_never_important():
    versions = [version(101, "2026-10-01"), version(102, None), version(103, "2026-12-20"), version(104, "2027-02-01"),
                version(105, "2026-12-10")]
    rows = [candidate(aid, release=f"2027-01-0{aid}") for aid in range(1, 9)]
    ids, status = order(checkpoint([*versions, *rows]), ranked=range(1, 9))
    assert ids == [1, 2, 3, 103, 4, 5, 6, 104, 7, 8, 105, 101, 102]
    assert status["wishlist_cold_appids"] == [101, 102, 103, 104, 105]
    assert status["combined_pending_now"] == 13 and status["official_rechecks_pending"] == 0
    # A lowered level of six a run has one of them, eight a run two.
    assert [sum(aid > 100 for aid in ids[:size]) for size in (6, 7, 8)] == [1, 1, 2]


def test_games_waiting_for_a_group_do_not_move_the_others_up():
    rows = [candidate(aid, release=f"2027-01-0{aid}") for aid in range(1, 8)]
    rows[0]["group_id64"] = rows[1]["group_id64"] = None
    versions = [version(101, "2026-12-20", group=False), version(102, "2026-12-21"), version(103, "2026-12-22")]
    ids, _ = order(checkpoint([*rows, *versions]), ranked=range(1, 8))
    assert ids == [1, 2, 3, 4, 5, 101, 102, 6, 7, 103]


def test_a_failure_today_puts_one_last_of_all_and_an_older_one_behind_its_own_kind():
    failed = lambda aid, days: {"appid": aid, "when_taipei": ago(days), "http": 404, "status": "unexpected_http"}
    refusals = [{**failed(104, days), "http": 403} for days in (2, 1)]
    cp = checkpoint([*(candidate(aid) for aid in range(1, 5)), *(version(aid) for aid in range(101, 105))],
                    attempt_events=[*refusals, failed(4, 0), failed(101, 0), failed(102, 1)])
    ids, status = order(cp, ranked=range(1, 5))
    assert ids == [1, 2, 3, 103, 102, 4, 104, 101]
    assert list(status["refused_days"]) == ["104"]


def test_a_twitch_find_that_was_admitted_without_a_count_is_asked():
    cp = checkpoint([version(7), candidate(8)], twitch_admitted_candidates={"7": {"appid": 7}, "8": {"appid": 8}})
    assert order(cp)[0] == [7]


# One hour, with the production composition

def site_list(radar, games):
    write_json(radar.root / steam_versions.LIST_PATH, listing(games, NIGHT))


def test_a_high_count_is_kept_for_its_page_and_lists_nothing(radar, hour):
    site_list(radar, {101: "2026-10-01", 102: None})
    steam = Steam([], followers={101: 912_345, 102: 41})
    saved, games = hour(steam, MORNING)
    assert steam.counted == [101, 102]
    stamp = MORNING.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert saved[STEAM_VERSION_COUNTS] == {"101": [[912_345, stamp]], "102": [[41, stamp]]}
    assert saved["official_results"] == {} and games == [] and steam.events == []
    report = json.loads((radar.root / "output/steam_official_daily_catchup/report.json").read_text(encoding="utf-8"))
    assert (report["new_ge5000_this_run"], report["remaining_queue"], report["official_new_this_run"]) == (0, 0, 2)
    # Neither the next hours nor the rest of the week ask again; without a day it is once a week.
    for later in (timedelta(hours=1), timedelta(days=6)):
        saved, _ = hour(steam, MORNING + later)
        assert saved["pending_candidates"] == {} and steam.counted == [101, 102]
    saved, _ = hour(steam, MORNING + timedelta(days=7))
    assert steam.counted == [101, 102, 102] and len(saved[STEAM_VERSION_COUNTS]["102"]) == 2


def test_a_zh_tw_probe_that_lands_on_one_lists_nothing_either(radar, hour, monkeypatch):
    site_list(radar, {101: "2026-10-01"})
    cp = json.loads(queue_inputs.CHECKPOINT.read_text(encoding="utf-8"))
    cp["community_identity"] = {"active": "en-US", "primary": "zh-TW", "fallback": "en-US", "switched_at": ago(1),
                                "standby_retry_at": None, "standby_rate_limit_count": 0,
                                "last_probe_at": None, "last_probe_status": None}
    write_json(queue_inputs.CHECKPOINT, cp)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("SCHEDULE_TRIGGER_SOURCE", "manual")
    from radar_backend.jobs import official_followers
    plain = official_followers.main
    monkeypatch.setattr(official_followers, "main", lambda argv: plain([*argv, "--switch-identity"]))
    steam = Steam([], followers={101: 912_345})
    saved, games = hour(steam, MORNING)
    assert saved["community_identity"]["active"] == "zh-TW"
    assert [count for count, _ in saved[STEAM_VERSION_COUNTS]["101"]] == [912_345]
    assert steam.counted == [101]  # The run itself does not ask for it a second time.
    assert saved["official_results"] == {} and games == []


def test_the_counts_survive_a_save_beside_another_writer():
    from radar_backend.publication.official_checkpoint import COHORT
    base = {"version": 1, "cohort": COHORT, "pending_candidates": {}, "official_results": {}, "attempt_events": []}
    observed = {**base, STEAM_VERSION_COUNTS: {"7": [[1, ago(0)]]}}
    latest = {**base, STEAM_VERSION_COUNTS: {"8": [[2, ago(1)]]}}
    assert merge_official_checkpoint(latest, base, observed)[STEAM_VERSION_COUNTS] == {"7": [[1, ago(0)]], "8": [[2, ago(1)]]}


# The public file

def test_the_public_file_has_every_count_of_the_listed_games_only():
    result = lambda count, at: {"appid": 7, "official_followers": count, "official_checked_at_taipei": at}
    cp = checkpoint(official_results={"7": result(800, "2026-09-20T09:35:06+08:00"), "9": result(5, ago(1))},
                    **{STEAM_VERSION_COUNTS: {"7": [[900, ago(8)], [950, ago(1)]], "10": [[4, ago(3)]], "11": [[3, ago(1)]]}})
    cp["official_results"]["9"]["appid"] = 9
    assert steam_versions.public_counts(cp, listing({7: None, 8: None, 10: None}), NOW) == {
        "schema_version": 1, "as_of": ago(1),
        "games": {"7": [[800, "2026-09-20T01:35:06Z"], [900, ago(8)], [950, ago(1)]], "10": [[4, ago(3)]]}}


def test_the_growth_publication_carries_the_file_and_its_revision(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    row = {**source["games"][0], "release_start": "2026-10-09", "release_end": "2026-10-09"}
    database.commit({"data/catalog.json": {"count": 1, "games": [row]}})
    code, at = frontend_code(tmp_path), datetime(2026, 10, 8, 16, tzinfo=timezone.utc)
    report = {"reason": "completed", "measurements": [], "generated_at": at.isoformat()}
    receipts = [publish_growth(root, report, input_revision="catalog", code=code, now=at, steam_version_counts=counts)
                for counts in ({"games": {"7": [[1, ago(1)]]}}, {"games": {"7": [[2, ago(1)]]}}, None)]
    assert len({receipt.payload_revision for receipt in receipts}) == 3
    # Without a list the published file stays.
    assert database.json(steam_versions.PUBLIC_PATH) == {"games": {"7": [[2, ago(1)]]}}


def test_the_growth_job_reads_the_counts_from_its_own_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_json(tmp_path / publish_steam.CHECKPOINT, {STEAM_VERSION_COUNTS: {"7": [[900, recent]]}})
    write_json(tmp_path / steam_versions.LIST_PATH, listing({7: None}))
    write_json(tmp_path / "output/public-growth.json", {"measurements": []})
    given = {}

    class Receipt:
        to_dict = staticmethod(dict)
    monkeypatch.setattr(publish_steam, "publish_growth", lambda *args, **options: (given.update(options), Receipt)[1])
    assert publish_steam.main(["growth", "--input-revision", "x"]) == 0
    assert given["steam_version_counts"]["games"] == {"7": [[900, recent]]}
    assert steam_versions.PUBLIC_PATH in steam_publication.GROWTH_PATHS and undated_games.WATCH_PATH not in steam_publication.GROWTH_PATHS
