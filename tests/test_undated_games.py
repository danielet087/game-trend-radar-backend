"""Popular games without an exact day: what the night notices, and the one count that follows."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest
import requests
import yaml

from radar_backend.adapters import queue_inputs, steam_metadata
from radar_backend.domain import undated_games, wishlist_rank
from radar_backend.domain.official_queue import GROUP_BASE, LAUNCHED_SOURCE
from radar_backend.jobs import official_followers, resolve_official_groups
from radar_backend.jobs import undated_games as job
from radar_backend.publication import database_intents
from radar_backend.publication.steam import write_json
from radar_backend.state import official_checkpoint
from tests.backend_database import BackendDatabase
from tests.test_wishlist_rank import NOW as RANK_NOW
from tests.test_wishlist_rank import TWITCH, build, candidate, snapshot

NIGHT = datetime(2026, 12, 29, 16, 4, tzinfo=timezone.utc)  # 00:04 on the 30th in Taipei
MORNING = NIGHT + timedelta(hours=3)
HIDE_ZONE = 3720040
LAUNCHED = {"name": "Hide Zone", "release_date": "2026-10-16", "released_at": "2026-10-16T14:01:10Z",
            "found_at": NIGHT.isoformat()}
# Steam's own answers of 2026-12-28.
OUT = {"steam_release_date": 1792159270, "is_early_access": True}
OUT_OF_EARLY_ACCESS = {"steam_release_date": 1774529953, "original_steam_release_date": 1616664812,
                       "release_from_early_access_date": 1774508400}
BACK_ON_SALE = {"steam_release_date": 1774529953, "original_steam_release_date": 1616664812}
ANNOUNCED = {"is_coming_soon": True, "custom_release_date_message": "To be announced",
             "coming_soon_display": "text_tba"}
YEAR = {"steam_release_date": 1830240000, "is_coming_soon": True, "coming_soon_display": "date_year"}
DAY = {"steam_release_date": 1802780160, "is_coming_soon": True, "coming_soon_display": "date_full"}


def game(appid, release, **fields):
    return {"appid": appid, "name": "Hide Zone" if appid == HIDE_ZONE else f"Game {appid}", "type": 0,
            "release": dict(release), **fields}


def saved_watch(*undated, launched=None, at=NIGHT - timedelta(days=1)):
    return {"schema_version": 1, "fetched_at": at.isoformat(), "undated": sorted(undated),
            "launched": deepcopy(launched or {})}


@pytest.mark.parametrize("release,state", [
    (OUT, "launched"), (OUT_OF_EARLY_ACCESS, "relaunched"), (BACK_ON_SALE, "relaunched"),
    ({"steam_release_date": 1774529953, "release_from_early_access_date": 1774508400}, "relaunched"), (DAY, "dated"),
    (ANNOUNCED, "undated"), (YEAR, "undated"), ({"is_coming_soon": True}, "undated"),
    ({"steam_release_date": 1893456000}, None),  # no flag at all, but a time still to come
])
def test_what_the_store_says_about_a_game(release, state):
    assert undated_games.store_state(game(7, release), NIGHT.date()) == state


@pytest.mark.parametrize("item", [None, {"appid": 760160, "success": 15, "visible": False}])
def test_a_page_steam_does_not_show_says_nothing(item):
    assert undated_games.store_state(item, NIGHT.date()) is None


def test_the_first_night_finds_hide_zone_and_starts_the_list():
    dormant = min(undated_games.FIRST_NIGHT - {HIDE_ZONE})
    ranks = {"1": 1, "2": 2, "3": 3, "4": wishlist_rank.PRIORITY_RANK_LIMIT, "5": wishlist_rank.PRIORITY_RANK_LIMIT + 1}
    asked = undated_games.to_ask(None, ranks)
    assert set(asked) == undated_games.FIRST_NIGHT | {1, 2, 3, 4}
    items = {HIDE_ZONE: game(HIDE_ZONE, OUT), dormant: game(dormant, ANNOUNCED), 1: game(1, YEAR),
             2: game(2, DAY), 3: game(3, OUT), 4: {**game(4, ANNOUNCED), "type": 4}}
    # Game 3 was out before anyone looked: only a game that had no day the night before is new.
    assert undated_games.launches(None, items, NIGHT) == [HIDE_ZONE]
    watch = undated_games.next_watch(None, items, {HIDE_ZONE: "screened"}, NIGHT)
    assert watch == {"schema_version": 1, "fetched_at": NIGHT.isoformat(), "launched": {str(HIDE_ZONE): LAUNCHED},
                     "undated": sorted(undated_games.FIRST_NIGHT - {HIDE_ZONE} | {1})}


@pytest.mark.parametrize("item,content,stays,queued", [
    (game(7, ANNOUNCED), None, True, False),
    (None, None, True, False),                                # Steam left it out: nothing is known
    ({"appid": 7, "success": 15}, None, True, False),
    ({"appid": 7, "release": ANNOUNCED}, None, True, False),
    (game(7, DAY), None, False, False),                       # the daily discovery finds it now
    (game(7, OUT_OF_EARLY_ACCESS), None, False, False),
    (game(7, OUT), "screened", False, True),
    (game(7, OUT), "excluded", False, False),
    (game(7, OUT), "review", True, False),                    # asked again tomorrow
])
def test_when_a_game_leaves_the_list(item, content, stays, queued):
    items = {7: item} if item else {}
    launched = undated_games.launches(saved_watch(7), items, NIGHT)
    assert launched == ([7] if content else [])
    watch = undated_games.next_watch(saved_watch(7), items, {7: content} if content else {}, NIGHT)
    assert watch["undated"] == ([7] if stays else [])
    assert list(watch["launched"]) == (["7"] if queued else [])
    # Undecided tonight, it is a launch again tomorrow.
    assert undated_games.launches(watch, items, NIGHT) == ([7] if content == "review" else [])


def test_a_launch_minutes_after_midnight_in_taiwan_is_found_the_same_night():
    # 00:01 on the 30th in Taipei; it is still the 29th in UTC.
    items = {7: game(7, {"steam_release_date": int((NIGHT - timedelta(minutes=3)).timestamp())})}
    assert undated_games.launches(saved_watch(7), items, NIGHT) == [7]
    watch = undated_games.next_watch(saved_watch(7), items, {7: "screened"}, NIGHT)
    assert watch["undated"] == [] and watch["launched"]["7"]["release_date"] == "2026-12-30"


def test_a_game_that_loses_its_day_again_is_watched_from_then_on():
    assert undated_games.next_watch(saved_watch(), {7: game(7, YEAR)}, {}, NIGHT)["undated"] == [7]


def test_a_launch_nobody_could_count_is_given_up_after_a_month():
    watch = saved_watch(launched={"7": LAUNCHED})
    kept = NIGHT + timedelta(days=undated_games.KEEP_DAYS)
    assert list(undated_games.next_watch(watch, {}, {}, kept)["launched"]) == ["7"]
    assert undated_games.next_watch(watch, {}, {}, kept + timedelta(seconds=1))["launched"] == {}


def test_an_unknown_saved_format_is_never_replaced():
    for watch in ({"schema_version": 2, "undated": []}, ["x"]):
        with pytest.raises(ValueError):
            undated_games.to_ask(watch, {})


# The hourly queue

def queue(*others, launched=(7,), results=None, pending=()):
    """The hourly queue with the launched games beside ``others``, best rank first."""
    checkpoint = {"pending_candidates": {str(row["appid"]): deepcopy(row) for row in pending},
                  "official_results": results or {}}
    undated_games.queue_launched(checkpoint, saved_watch(launched={str(aid): LAUNCHED for aid in launched}))
    rows = [*others, *checkpoint["pending_candidates"].values()]
    order, status = build(rows, snapshot([row["appid"] for row in others]))
    return order, status, checkpoint["pending_candidates"]


def counted(at, followers=900):
    return {"7": {"appid": 7, "official_followers": followers, "official_checked_at_taipei": at,
                  "group_id64": str(GROUP_BASE + 7)}}


BEFORE, AFTER = counted("2026-09-20T09:35:06+08:00"), counted("2026-10-16T22:01:11+08:00")


@pytest.mark.parametrize("results", [None, BEFORE])
def test_a_launched_game_goes_first_beside_the_twitch_finds_and_is_never_cold(results):
    twitch = candidate(6, release=(RANK_NOW - timedelta(days=1)).date().isoformat(), source=TWITCH)
    order, status, _ = queue(candidate(1, release="2026-12-18"), twitch, results=results)
    assert order == [6, 7, 1]
    assert status["wishlist_cold_appids"] == [] and status["twitch_priority_pending"] == 1


def test_a_count_from_before_the_launch_does_not_answer_for_it():
    never = {"appid": 7, "name": "Hide Zone", "release_date": "2026-10-16", "group_id64": None,
             "steam_url": "https://store.steampowered.com/app/7/", "queue_source": LAUNCHED_SOURCE}
    assert queue()[2]["7"] == never
    assert queue(results=BEFORE)[2]["7"] == {
        **never, "follower_recheck": True, "follower_recheck_after": LAUNCHED["released_at"]}


def test_one_count_after_the_launch_is_the_last():
    waiting = queue(results=BEFORE)[2]["7"]
    order, _, rows = queue(candidate(1), results=AFTER, pending=[waiting])
    assert order == [1] and rows == {}


def test_a_launch_that_is_no_longer_waited_for_leaves_the_queue():
    for watch in (None, saved_watch()):
        checkpoint = {"pending_candidates": {"7": candidate(7, source=LAUNCHED_SOURCE), "8": candidate(8)},
                      "official_results": {}}
        undated_games.queue_launched(checkpoint, watch)
        assert list(checkpoint["pending_candidates"]) == ["8"]


def test_the_row_keeps_what_an_earlier_one_found_and_a_twitch_find_keeps_its_place():
    found = {"status": "resolved", "checked_at": NIGHT.isoformat()}
    daily = {**candidate(7), "group_resolution": found}
    _, _, rows = queue(pending=[daily])
    assert rows["7"]["queue_source"] == LAUNCHED_SOURCE
    assert (rows["7"]["group_id64"], rows["7"]["group_resolution"]) == (daily["group_id64"], found)
    _, _, rows = queue(pending=[candidate(7, source=TWITCH)])
    assert rows["7"]["queue_source"] == TWITCH
    assert rows["7"]["normal_candidate"]["queue_source"] == LAUNCHED_SOURCE


# The nightly job and the hourly one after it

class Steam:
    """The outside world: the Store, the group lookup, the Community count and the content backend."""

    def __init__(self, games, *, followers=None, details=None):
        self.games = {item["appid"]: item for item in games}
        self.followers, self.details = followers or {}, details or {}
        self.asked, self.counted, self.events, self.headers = [], [], [], {}

    def get(self, url, *, params=None, headers=None, timeout=None, allow_redirects=True):
        if url == steam_metadata.STORE_BROWSE_URL:
            ids = [row["appid"] for row in json.loads(params["input_json"])["ids"]]
            self.asked.append(ids)
            return self.answer({"response": {"store_items": [deepcopy(self.games[aid]) for aid in ids
                                                             if aid in self.games]}})
        if url == "https://store.steampowered.com/api/appdetails":
            appid = params["appids"]
            self.asked.append(appid)
            return self.answer({str(appid): {"success": True, "data": self.details[appid]}})
        if url.startswith("https://api.steampowered.com/ISteamUser/ResolveVanityURL"):
            return self.answer({"response": {"success": 1, "steamid": str(GROUP_BASE + int(params["vanityurl"]))}})
        assert url.startswith("https://steamcommunity.com/gid/")
        group = url.split("/")[4]
        appid = int(group) - GROUP_BASE
        self.counted.append(appid)
        body = (f"<memberList><groupID64>{group}</groupID64>"
                f"<memberCount>{self.followers[appid]}</memberCount></memberList>")
        return self.answer(None, text=body)

    @staticmethod
    def answer(payload, *, status=200, text=""):
        def raise_for_status():
            if status >= 400:
                raise requests.HTTPError(response=SimpleNamespace(status_code=status))
        return SimpleNamespace(status_code=status, headers={"Content-Type": "text/xml"}, text=text,
                               content=text.encode(), json=lambda: payload, raise_for_status=raise_for_status)


@pytest.fixture
def radar(monkeypatch, tmp_path):
    """A checkout loaded from the database, as every job starts from; ranks 1 to 1500 are games 1 to 1500."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.chdir(tmp_path)
    write_json(tmp_path / wishlist_rank.RANK_PATH,
               wishlist_rank.build_snapshot(range(1, 1501), fetched_at=NIGHT - timedelta(minutes=1)))

    def night(steam, now=NIGHT):
        return job.main([], session_factory=lambda: steam, clock=lambda: now,
                        publish_watch=lambda root, watch: write_json(root / undated_games.WATCH_PATH, watch))
    return SimpleNamespace(root=tmp_path, night=night, watch=lambda: json.loads(
        (tmp_path / undated_games.WATCH_PATH).read_text(encoding="utf-8")))


def ranked(*, without=()):
    return [game(appid, ANNOUNCED) for appid in range(1, 1501) if appid not in without]


def test_the_store_is_never_asked_faster_than_the_radar_allows():
    with pytest.raises(ValueError, match="1.5 seconds"):
        job.main(["--interval", "1"], session_factory=None)


def test_the_job_asks_the_store_once_a_taiwan_day(radar, capsys):
    steam = Steam([*ranked(), game(HIDE_ZONE, OUT)])
    assert radar.night(steam) == 0
    *scan, launch = steam.asked
    assert [len(ids) for ids in scan] == [150] * 10 + [74] and launch == [HIDE_ZONE]
    assert steam.headers == {"User-Agent": "UndatedGames/1.0"} and steam.counted == []
    assert radar.watch()["launched"] == {str(HIDE_ZONE): LAUNCHED}
    assert "UNDATED_GAMES_SAVED" in capsys.readouterr().out
    assert radar.night(steam, NIGHT + timedelta(hours=6)) == 0
    assert len(steam.asked) == 12 and "UNDATED_GAMES_ALREADY_TODAY" in capsys.readouterr().out
    # The next night asks for the same games again and finds no second launch.
    assert radar.night(steam, NIGHT + timedelta(days=1)) == 0
    assert radar.watch()["launched"] == {str(HIDE_ZONE): LAUNCHED} and len(steam.asked) == 23


@pytest.mark.parametrize("failure", ["refused", "nearly nothing answered"])
def test_a_night_without_the_store_changes_nothing_and_a_later_check_makes_it_up(radar, capsys, failure):
    write_json(radar.root / undated_games.WATCH_PATH, saved_watch(7, 2_000_000))
    before = radar.watch()
    broken = Steam(ranked()[:700])
    if failure == "refused":
        broken.get = lambda *args, **options: Steam.answer(None, status=503)
    assert radar.night(broken) == 0
    assert radar.watch() == before and "::warning::" in capsys.readouterr().out
    # Two million launched in between; without a rank only the saved games are asked.
    (radar.root / wishlist_rank.RANK_PATH).unlink()
    steam = Steam([game(7, ANNOUNCED), game(2_000_000, OUT)])
    assert radar.night(steam, NIGHT + timedelta(hours=6)) == 0
    assert steam.asked == [[7, 2_000_000], [2_000_000]]
    assert radar.watch()["undated"] == [7] and list(radar.watch()["launched"]) == ["2000000"]


def test_only_a_launch_is_screened_and_an_adult_game_never_reaches_the_queue(radar):
    ledger = json.loads((Path(__file__).parent / "fixtures/steam_adult_exclusion.json").read_text(encoding="utf-8"))
    listed = next(row["appid"] for row in ledger["games"] if 3 in row["excluded_descriptor_ids"])
    write_json(radar.root / undated_games.WATCH_PATH, saved_watch(8, 9, 10, 11, listed))
    detail = lambda appid, text: {"steam_appid": appid, "type": "game", "about_the_game": text}
    steam = Steam([
        *ranked(without={8, 9, 10, 11}),
        game(8, OUT, content_descriptorids=[4]), game(9, OUT, content_descriptorids=[4]),
        game(10, OUT, content_descriptorids=[3]), game(11, OUT), game(listed, OUT)],
        details={8: detail(8, "A detective story for grown-ups."), 9: detail(9, "A hentai game.")})
    steam.games[1]["content_descriptorids"] = [4]  # Not out yet: nobody needs its details.
    assert radar.night(steam) == 0
    assert steam.asked[-3:] == [[8, 9, 10, 11, listed], 8, 9]
    assert sorted(radar.watch()["launched"], key=int) == ["8", "11"]
    assert not {8, 9, 10, 11, listed} & set(radar.watch()["undated"])


def test_the_watch_is_committed_beside_a_concurrent_writer(tmp_path, monkeypatch):
    database = BackendDatabase({"data/other.json": {"kept": 1}}).install(monkeypatch)
    root = database.load(tmp_path / "backend")
    database.commit({"data/other.json": {"kept": 2}})
    job.publish(root, saved_watch(7))
    assert database.json(undated_games.WATCH_PATH) == saved_watch(7)
    assert database.json("data/other.json") == {"kept": 2}


@pytest.fixture
def hour(monkeypatch, radar):
    """One hourly run after the night: the group lookup, then the counts, with the production composition."""
    september = Path("experiments/steam_official_nearfirst_20260922")
    frozen = [{"appid": appid, "release_date": "2026-10-01"} for appid in range(10000, 11317)]
    for path, value in {
        september / "source_queue.json": frozen,
        september / "source_unresolved.json": [{"appid": appid} for appid in range(10000, 11358)],
        september / "checkpoint.json": {"cohort": "steam_fresh_20260922_post_adult_1317_near_release",
                                        "official_results": {str(row["appid"]): {} for row in frozen}},
        "data/steam_followers_cache.json": {"games": {}},
        "experiments/steam_official_followers_20260922/checkpoint.json": {},
        queue_inputs.ELIGIBLE: {"games": []}, queue_inputs.PREFILTER: {},
        queue_inputs.CHECKPOINT: {
            "version": 1, "cohort": official_followers.default_paths().cohort, "pending_candidates": {},
            "official_results": {}, "attempt_events": [], "next_request_after_taipei": None, "rate_limit_count": 0},
    }.items():
        write_json(radar.root / path, value)
    monkeypatch.setattr(official_followers, "add_owner_backfills", lambda checkpoint: [])
    monkeypatch.setattr(official_checkpoint, "git_push", lambda **ports: True)
    monkeypatch.setattr(database_intents, "persist_dispatch_state", lambda *args: None)
    for name, value in (("STEAM_WEB_API_KEY", "offline"), ("CONTENT_BACKEND_REPOSITORY", "example/content"),
                        ("CONTENT_BACKEND_TOKEN", "offline"), ("GITHUB_REPOSITORY", "example/steam")):
        monkeypatch.setenv(name, value)

    def run(steam, now, *, groups=True):
        def post(url, **options):
            steam.events.append(options["json"]["client_payload"])
            return Steam.answer({}, status=204)

        clock = lambda: now.astimezone(queue_inputs.TZ)
        monkeypatch.setattr(requests, "Session", lambda: steam)
        monkeypatch.setattr(requests, "post", post)
        monkeypatch.setattr(official_followers, "clock", clock)
        monkeypatch.setattr(queue_inputs, "clock", clock)
        for phase in ("collect", "apply") if groups else ():
            monkeypatch.setattr(sys, "argv", ["groups", "--phase", phase, "--batch", "output/groups.json"])
            resolve_official_groups.main()
        official_followers.main(["--max-requests", "8", "--daily-limit", "168"])
        read = lambda path: json.loads((radar.root / path).read_text(encoding="utf-8"))
        return read(queue_inputs.CHECKPOINT), read(queue_inputs.MASTER)["games"]
    return run


@pytest.mark.parametrize("before", [None, 4000])
def test_hide_zone_is_counted_once_and_listed(radar, hour, before):
    steam = Steam([*ranked(), game(HIDE_ZONE, OUT)], followers={HIDE_ZONE: 13224})
    if before is not None:
        checkpoint = json.loads(queue_inputs.CHECKPOINT.read_text(encoding="utf-8"))
        checkpoint["official_results"][str(HIDE_ZONE)] = {
            "appid": HIDE_ZONE, "name": "Hide Zone", "official_followers": before, "release_date": "2026-12-31",
            "official_checked_at_taipei": "2026-09-20T09:35:06+08:00"}
        write_json(queue_inputs.CHECKPOINT, checkpoint)
    radar.night(steam)
    checkpoint, games = hour(steam, MORNING)
    assert steam.counted == [HIDE_ZONE]
    result = checkpoint["official_results"][str(HIDE_ZONE)]
    assert (result["official_followers"], result["queue_source"]) == (13224, LAUNCHED_SOURCE)
    assert [(row["appid"], row["name"], row["release_start"], row["followers"], row["release_date_conflict"])
            for row in games] == [(HIDE_ZONE, "Hide Zone", "2026-10-16", 13224, False)]
    assert [(event["appid"], event["release_date"], event["official_followers"]) for event in steam.events] == [
        (HIDE_ZONE, "2026-10-16", 13224)]
    # Its row stays until the next group step clears it, and is not asked again meanwhile.
    checkpoint, _ = hour(steam, MORNING + timedelta(days=1), groups=False)
    assert str(HIDE_ZONE) in checkpoint["pending_candidates"] and steam.counted == [HIDE_ZONE]
    # Neither the next hour nor the next day asks for it again.
    for later in (timedelta(days=1, hours=1), timedelta(days=2)):
        radar.night(steam, NIGHT + later)
        checkpoint, _ = hour(steam, MORNING + later)
        assert str(HIDE_ZONE) not in checkpoint["pending_candidates"]
    assert steam.counted == [HIDE_ZONE] and len(steam.events) == 1


def test_a_small_game_is_counted_once_and_not_listed(radar, hour):
    steam = Steam([*ranked(), game(HIDE_ZONE, OUT)], followers={HIDE_ZONE: 800})
    radar.night(steam)
    for later in range(3):
        checkpoint, games = hour(steam, MORNING + timedelta(hours=later))
        assert checkpoint["official_results"][str(HIDE_ZONE)]["official_followers"] == 800
        assert games == [] and steam.events == []
    assert steam.counted == [HIDE_ZONE]


@pytest.mark.parametrize("broken", ["{", "[]"])
def test_a_broken_watch_only_leaves_its_launches_out(radar, hour, broken):
    (radar.root / undated_games.WATCH_PATH).write_text(broken, encoding="utf-8")
    steam = Steam([])
    checkpoint, games = hour(steam, MORNING)
    assert steam.counted == [] and games == [] and checkpoint["scheduler_batch"]["stop_reason"]


def test_the_daily_workflow_looks_for_launches_even_when_the_steps_before_it_failed():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] /
                               ".github/workflows/steam-two-phase.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["wishlist-rank"]["steps"]
    assert "radar_backend.jobs.undated_games" in steps[-2]["run"]
    assert steps[-2]["if"] == "${{ !cancelled() }}"
    assert set(steps[-2]["env"]) == {"TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"}
