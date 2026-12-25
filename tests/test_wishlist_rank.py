"""Steam popular-wishlist rank: fetch, snapshot rules and queue ordering."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from radar_backend.adapters import store_search
from radar_backend.domain import wishlist_rank
from radar_backend.domain.official_queue import GROUP_BASE, make_queue
from radar_backend.jobs import wishlist_rank as job

NOW = datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc)
DAILY = "fresh_daily_prefilter_unresolved"
TWITCH = "twitch_steam_discovery"


def snapshot(ranked, *, age=timedelta(hours=1), filler=1500):
    # ranked first, then filler AppIDs so the snapshot passes MIN_TOTAL.
    ids = [*ranked, *range(9_000_000, 9_000_000 + filler)]
    return wishlist_rank.build_snapshot(ids, fetched_at=NOW - age)


def candidate(appid, *, release="2027-03-01", source=DAILY, recheck=False):
    row = {"appid": appid, "name": f"Game {appid}", "release_date": release,
           "group_id64": str(GROUP_BASE + appid), "queue_source": source}
    if recheck:
        row["follower_recheck"] = True
    return row


def build(rows, wishlist, eligible=None, prefilter=None, events=()):
    frozen = [{"appid": a, "release_date": "2026-10-01"} for a in range(10000, 11317)]
    groups = [{"appid": a, "group_short_id": a} for a in range(10000, 11358)]
    legacy = {"cohort": "steam_fresh_20260922_post_adult_1317_near_release",
              "official_results": {str(r["appid"]): {} for r in frozen}}
    cp = {"pending_candidates": {str(r["appid"]): deepcopy(r) for r in rows},
          "official_results": {}, "attempt_events": list(events)}
    queue, status = make_queue(
        cp, frozen, legacy, groups, eligible or {"games": []}, prefilter or {},
        {"games": {}}, {"verified": {}},
        now=NOW, is_twitch_queue_candidate=lambda *a, **k: True,
        cached_follower=lambda *a: None, wishlist=wishlist)
    return [r["appid"] for r in queue], status


def test_logo_urls_give_app_ids_and_skip_bundles():
    page = {"desc": "", "items": [
        {"name": "A", "logo": "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/4045720/capsule_sm_120.jpg?t=1"},
        {"name": "Bundle", "logo": "https://shared.fastly.steamstatic.com/store_item_assets/steam/bundles/123/x.jpg"},
        {"name": "B", "logo": "https://cdn.akamai.steamstatic.com/steam/apps/2411680/capsule_sm_120.jpg"},
    ]}
    assert wishlist_rank.page_appids(page) == ["4045720", "2411680"]
    assert wishlist_rank.page_appids({"items": [{"name": "x"}]}) is None
    assert wishlist_rank.page_appids("<html>") is None


def test_snapshot_rejects_a_short_or_naive_crawl():
    with pytest.raises(ValueError):
        wishlist_rank.build_snapshot(range(1, 50), fetched_at=NOW)
    with pytest.raises(ValueError):
        wishlist_rank.build_snapshot(range(1, 5000), fetched_at=NOW.replace(tzinfo=None))
    snap = wishlist_rank.build_snapshot([5, 6, 5, *range(100, 1200)], fetched_at=NOW)
    assert snap["ranks"]["5"] == 1 and snap["ranks"]["6"] == 2 and snap["total"] == len(snap["ranks"])


def test_priority_goes_before_cold_and_each_side_by_release_day():
    rows = [candidate(1, release="2027-01-10"),            # unranked, near release
            candidate(2, release="2027-07-01"),            # rank 1 (Squadron 42-like)
            candidate(3, release="2027-05-28"),            # rank 2
            candidate(4, release="2027-02-01", recheck=True),  # unranked 90-day recheck
            candidate(5, release="2027-02-02", recheck=True),  # ranked recheck
            candidate(6, release="2027-01-20", source=TWITCH)]
    ranked = [2, 3, 5]
    order, status = build(rows, snapshot(ranked))
    assert order == [6, 5, 3, 2, 1, 4]
    assert status["wishlist_rank_status"] == "ok"
    assert status["wishlist_top_pending"] == 2
    assert status["wishlist_cold_pending"] == 2
    assert status["wishlist_cold_appids"] == [1, 4]


def test_one_release_day_goes_by_rank_and_a_past_day_goes_last_on_its_side():
    rows = [candidate(1, release="2026-12-16"), candidate(2, release="2027-01-20"),
            candidate(3, release="2027-01-20"), candidate(4, release="2026-12-17"),  # 4 releases today
            candidate(5, release="2026-12-16"), candidate(7), candidate(6)]
    order, status = build(rows, snapshot([3, 2, 1, 4]))
    assert order == [4, 3, 2, 1, 6, 7, 5]
    assert status["wishlist_cold_appids"] == [5, 6, 7]


@pytest.mark.parametrize("hours,ranked,expected", [
    (13, [1, 2], [2, 1, 3, 4]),   # failed yesterday (Taipei): the end of the priority side, not behind the cold one
    (1, [1, 2], [2, 3, 4, 1]),    # failed today: no second turn before the others
    (13, None, [3, 4, 2, 1]),     # without a rank there are no sides: last, as before
])
def test_a_failed_priority_game_is_not_stuck_behind_the_cold_side(hours, ranked, expected):
    rows = [candidate(1, release="2026-12-20"), candidate(2, release="2027-07-01"),
            candidate(3, release="2026-12-19"), candidate(4)]
    failure = {"appid": 1, "http": 503, "status": "access_or_server_error", "queue_source": DAILY,
               "when_taipei": (NOW - timedelta(hours=hours)).isoformat()}
    order, _ = build(rows, ranked and snapshot(ranked), events=[failure])
    assert order == expected


# NOW is noon in Taipei: 13 and 14 hours ago are yesterday, 37 the day before, 61 one more.
@pytest.mark.parametrize("answers,expected", [
    ([(13, 403)], [2, 1, 3, 4]),                          # once: its next-day retry, like any failure
    ([(14, 403), (13, 403)], [2, 1, 3, 4]),               # twice on one day is still one day
    ([(37, 403), (13, 403)], [2, 3, 4, 1]),               # two days: last of all, it would stop the queue daily
    ([(37, 401), (13, 403)], [2, 3, 4, 1]),
    ([(37, 403), (13, 503)], [2, 1, 3, 4]),               # other errors do not stop the queue for a day
    ([(61, 403), (37, None), (13, 403)], [2, 1, 3, 4]),   # an answer in between starts the count over
])
def test_a_game_refused_on_two_days_stays_behind_everything(answers, expected):
    rows = [candidate(1, release="2026-12-20"), candidate(2, release="2027-07-01"),
            candidate(3, release="2026-12-19"), candidate(4)]
    events = [{"appid": 1, "http": http or 200, "queue_source": DAILY,
               "status": "access_or_server_error" if http else "ok",
               "when_taipei": (NOW - timedelta(hours=hours)).isoformat()} for hours, http in answers]
    order, status = build(rows, snapshot([1, 2]), events=events)
    assert order == expected
    assert status["refused_days"] == ({"1": ["2026-12-15", "2026-12-16"]} if expected[-1] == 1 else {})


def test_rank_beyond_limit_keeps_the_previous_first_check_order():
    filler = list(range(8_000_000, 8_000_000 + wishlist_rank.PRIORITY_RANK_LIMIT))
    rows = [candidate(7, release="2027-04-01"), candidate(8, release="2027-02-01")]
    order, status = build(rows, snapshot([*filler, 7, 8]))
    assert order == [8, 7]
    assert status["wishlist_top_pending"] == 0 and status["wishlist_cold_pending"] == 0


@pytest.mark.parametrize("wishlist,expected", [
    (None, "missing"),
    ("unreadable", "malformed"),
    ({"schema_version": 1, "ranks": {}, "total": 0, "fetched_at": NOW.isoformat()}, "malformed"),
])
def test_missing_or_broken_rank_never_pushes_games_back(wishlist, expected):
    rows = [candidate(1, release="2027-01-10"), candidate(2, release="2027-07-01")]
    order, status = build(rows, wishlist)
    assert order == [1, 2]
    assert status["wishlist_rank_status"] == expected
    assert status["wishlist_cold_pending"] == 0


def test_stale_rank_falls_back_to_the_previous_order():
    rows = [candidate(1, release="2027-01-10"), candidate(2, release="2027-07-01")]
    order, status = build(rows, snapshot([2], age=timedelta(hours=49)))
    assert order == [1, 2]
    assert status["wishlist_rank_status"] == "stale"


LT4000 = "fresh_daily_wishlist_top_lt4000"


def today(third_party):
    """Current-day eligible + prefilter: {appid: third-party count or None}."""
    eligible = {"screened_at": NOW.isoformat(), "games": [
        {"appid": aid, "name": f"Game {aid}", "release_start": "2027-03-01",
         "release_precision": "day", "release_display_precision": "date_full",
         "sexual_content_screened": True} for aid in third_party]}
    prefilter = {"updated_at": NOW.isoformat(), "complete": True, "games": {
        str(aid): {"third_party_followers": count, "group_short_id": aid}
        for aid, count in third_party.items()}}
    return eligible, prefilter


def build_today(third_party, wishlist, rows=()):
    eligible, prefilter = today(third_party)
    frozen = [{"appid": a, "release_date": "2026-10-01"} for a in range(10000, 11317)]
    groups = [{"appid": a, "group_short_id": a} for a in range(10000, 11358)]
    legacy = {"cohort": "steam_fresh_20260922_post_adult_1317_near_release",
              "official_results": {str(r["appid"]): {} for r in frozen}}
    cp = {"pending_candidates": {str(r["appid"]): deepcopy(r) for r in rows},
          "official_results": {}, "attempt_events": []}
    queue, status = make_queue(
        cp, frozen, legacy, groups, eligible, prefilter, {"games": {}}, {"verified": {}},
        now=NOW, is_twitch_queue_candidate=lambda *a, **k: True,
        cached_follower=lambda *a: None, wishlist=wishlist)
    return queue, status


def test_top_2000_game_below_third_party_gate_gets_a_first_check():
    filler = list(range(8_000_000, 8_000_000 + wishlist_rank.PRIORITY_RANK_LIMIT))
    # 21 rank 1 with 3,500 (likely), 22 rank 2 with 800, 23 rank 3 unresolved,
    # 24 ranked past 2,000 with 800, 25 unranked with 800, 26 third-party 4,500.
    third = {21: 3500, 22: 800, 23: None, 24: 800, 25: 800, 26: 4500}
    snap = snapshot([21, 22, 23, *filler[3:], 24])
    queue, status = build_today(third, snap)
    by_id = {r["appid"]: r for r in queue}
    assert set(by_id) == {21, 22, 23, 26}
    assert by_id[21]["queue_source"] == LT4000 and by_id[22]["queue_source"] == LT4000
    assert by_id[23]["queue_source"] == DAILY
    assert by_id[26]["queue_source"] == "fresh_daily_prefilter_ge4000_pending_official"
    # All release the same day: by rank, then the unranked one.
    assert [r["appid"] for r in queue] == [21, 22, 23, 26]
    assert status["wishlist_top_lt4000_pending"] == 2
    assert status["wishlist_top_pending"] == 2
    assert status["wishlist_top_lt4000_held"] == 0


@pytest.mark.parametrize("wishlist", [None, snapshot([22], age=timedelta(hours=49))])
def test_without_a_fresh_rank_no_third_party_below_4000_game_is_admitted(wishlist):
    third = {22: 800, 26: 4500}
    held = candidate(27, source=LT4000)  # admitted on an earlier day by its rank
    queue, status = build_today(third, wishlist, rows=[held])
    assert [r["appid"] for r in queue] == [26]
    assert status["wishlist_top_lt4000_held"] == 1
    assert status["wishlist_top_lt4000_pending"] == 0


def test_admitted_game_that_left_the_top_2000_waits():
    filler = list(range(8_000_000, 8_000_000 + wishlist_rank.PRIORITY_RANK_LIMIT))
    rows = [candidate(27, source=LT4000), candidate(28, source=LT4000)]
    order, status = build(rows, snapshot([28, *filler, 27]))
    assert order == [28]
    assert status["wishlist_top_lt4000_held"] == 1


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, pages):
        self.pages, self.calls, self.headers = pages, [], {}

    def get(self, url, params, timeout):
        self.calls.append(dict(params))
        assert "steamcommunity" not in url and params["filter"] == "popularwishlist"
        return self.pages.pop(0)


def logo(appid):
    return {"name": str(appid), "logo": f"https://x/steam/apps/{appid}/capsule_sm_120.jpg"}


def pages_for(count, size=100):
    pages = [FakeResponse(200, {"desc": "", "items": [logo(a) for a in range(s + 1, min(count, s + size) + 1)]})
             for s in range(0, count, size)]
    return [*pages, FakeResponse(200, {"desc": "", "items": []})]


def test_job_walks_pages_and_publishes_one_snapshot(tmp_path):
    session = FakeSession(pages_for(1250))
    sleeps, saved = [], []
    assert job.main(["--repo", str(tmp_path)], session_factory=lambda: session, clock=lambda: NOW,
                    sleep=sleeps.append, publish_snapshot=lambda root, snap: saved.append(snap)) == 0
    assert [c["start"] for c in session.calls] == [*range(0, 1300, 100), 1250]
    assert all(c["cc"] == "TW" for c in session.calls)
    assert min(sleeps) >= 3 and saved[0]["total"] == 1250 and saved[0]["ranks"]["1"] == 1


def test_rate_limit_waits_and_resumes(tmp_path):
    pages = pages_for(1100)
    pages.insert(3, FakeResponse(429, None))
    session = FakeSession(pages)
    sleeps, saved = [], []
    job.main(["--repo", str(tmp_path)], session_factory=lambda: session, clock=lambda: NOW,
             sleep=sleeps.append, publish_snapshot=lambda root, snap: saved.append(snap))
    assert store_search.RATE_LIMIT_WAIT in sleeps and saved[0]["total"] == 1100


def test_job_failure_keeps_the_previous_snapshot(tmp_path, capsys):
    session = FakeSession([FakeResponse(429, None)] * store_search.ATTEMPTS)
    saved = []
    assert job.main(["--repo", str(tmp_path)], session_factory=lambda: session, clock=lambda: NOW,
                    sleep=lambda s: None, publish_snapshot=lambda root, snap: saved.append(snap)) == 0
    assert saved == [] and len(session.calls) == store_search.ATTEMPTS
    assert "WISHLIST_RANK_FETCH_FAILED" in capsys.readouterr().out


def test_job_runs_once_a_taiwan_day(tmp_path):
    from radar_backend.publication.steam import write_json
    write_json(tmp_path / wishlist_rank.RANK_PATH, snapshot([1], age=timedelta(hours=2)))
    session = FakeSession([])
    assert job.main(["--repo", str(tmp_path)], session_factory=lambda: session, clock=lambda: NOW,
                    sleep=lambda s: None, publish_snapshot=lambda *a: pytest.fail("published")) == 0
    assert session.calls == []


def test_rank_is_committed_to_the_backend_source_beside_a_concurrent_writer(tmp_path, monkeypatch):
    from tests.backend_database import BackendDatabase
    database = BackendDatabase({"data/other.json": {"kept": 1}}).install(monkeypatch)
    root = database.load(tmp_path / "backend")
    loaded = database.digest()
    database.commit({"data/other.json": {"kept": 2}})
    rank = snapshot([1, 2])
    receipt = job.publish(root, rank)
    assert (receipt.input_revision, receipt.published_revision) == (loaded, database.digest())
    assert database.json(wishlist_rank.RANK_PATH) == rank
    assert database.json("data/other.json") == {"kept": 2}
