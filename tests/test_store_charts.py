"""Taiwan's daily Steam charts: what a page must look like, what is kept, and the job."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
import yaml

from radar_backend.adapters import store_search
from radar_backend.domain import store_charts
from radar_backend.jobs import store_charts as job
from tests.frontend_database import FrontendDatabase, HookedWorkspace, race_once

NOW = datetime(2026, 12, 24, 16, 4, tzinfo=timezone.utc)  # 00:04 on the 25th in Taipei
OTHER = "data/games/7.json"


def item(appid, name=None):
    return {"name": name or f"Game {appid}", "logo": f"https://x/steam/apps/{appid}/capsule_sm_120.jpg?t=1"}


def page(first, count=100):
    return {"desc": "", "items": [item(appid) for appid in range(first, first + count)]}


def rows(*appids):
    return [(appid and str(appid), f"Game {appid}") for appid in appids]


class Response:
    def __init__(self, payload, status=200, headers=None):
        self.payload, self.status_code, self.headers = payload, status, headers or {}

    def json(self):
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload


class Store:
    """Answers per chart; the last one repeats."""

    def __init__(self, topsellers, popularnew):
        self.answers = {"topsellers": topsellers, "popularnew": popularnew}
        self.calls, self.headers = [], {}

    def get(self, url, params, timeout):
        assert url == "https://store.steampowered.com/search/results/" and timeout
        self.calls.append(dict(params))
        answers = self.answers[params["filter"]]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def run(store, now=NOW, sleeps=None):
    waits = [] if sleeps is None else sleeps
    return job.main([], session_factory=lambda: store, clock=lambda: now, sleep=waits.append)


@pytest.fixture
def database(monkeypatch):
    return FrontendDatabase({OTHER: {"appid": 7}}).install(monkeypatch)


def test_a_bundle_keeps_its_place_so_the_rank_is_the_one_the_store_shows():
    payload = page(1, 60)
    payload["items"].insert(1, {"name": "Bundle", "logo": "https://x/steam/bundles/9/x.jpg"})
    assert store_charts.chart_rows(payload)[:3] == [("1", "Game 1"), (None, "Bundle"), ("2", "Game 2")]


@pytest.mark.parametrize("payload", [
    None, "<html>", {"items": {}}, {"items": [*page(1)["items"], "x"]}, {"items": [*page(1)["items"], {"logo": "x"}]},
    page(1, store_charts.MIN_GAMES - 1),
    {"items": [{"name": "x", "logo": "https://x/changed/1.jpg"}] * 100},
])
def test_a_page_in_another_format_is_not_a_chart(payload):
    with pytest.raises(ValueError):
        store_charts.chart_rows(payload)
    assert len(store_charts.chart_rows(page(1, store_charts.MIN_GAMES))) == store_charts.MIN_GAMES


def test_the_reader_waits_as_long_as_the_store_asks():
    store, waits = Store([Response(None, 429, {"Retry-After": "90"}), Response(None, 500),
                          Response(None, 429, {"Retry-After": "9999"}), Response(page(1))], []), []
    assert store_search.fetch_page(store, {"filter": "topsellers"}, interval=3, sleep=waits.append) == page(1)
    assert waits == [90, 24, 600]


def test_old_days_leave_with_the_names_only_they_used():
    both = {"top_sellers": rows(1, 2), "new_and_trending": rows(3)}
    document = store_charts.add_reading(None, both, NOW)
    last = NOW + timedelta(days=store_charts.KEEP_DAYS - 1)
    kept = store_charts.add_reading(document, {"top_sellers": rows(2, None)}, last)
    assert list(kept["days"]) == ["2026-12-25", (last + timedelta(hours=8)).date().isoformat()]
    gone = store_charts.add_reading(kept, {"top_sellers": rows(4)}, last + timedelta(days=1))
    assert "2026-12-25" not in gone["days"] and len(gone["days"]) == 2
    assert gone["names"] == {"2": "Game 2", "4": "Game 4"}
    assert document["names"] == {"1": "Game 1", "2": "Game 2", "3": "Game 3"}


def test_an_unknown_saved_format_is_never_replaced():
    for document in ({"schema_version": 2, "days": {}, "names": {}}, {"schema_version": 1, "days": []}, []):
        with pytest.raises(ValueError):
            store_charts.add_reading(document, {"top_sellers": rows(1)}, NOW)


def test_the_job_saves_both_charts_once_a_taiwan_day(database, capsys):
    store, sleeps = Store([Response(page(1))], [Response(page(51))]), []
    assert run(store, sleeps=sleeps) == 0
    assert [(call["filter"], call.get("sort_by"), call["cc"], call["json"], call["count"]) for call in store.calls] == [
        ("topsellers", None, "TW", 1, 100), ("popularnew", "Released_DESC", "TW", 1, 100)]
    assert sleeps == [3.0, 3.0]
    saved = database.json(store_charts.CHARTS_PATH)
    assert list(saved["days"]) == ["2026-12-25"] and saved["completed_at"] == NOW.isoformat()
    day = saved["days"]["2026-12-25"]
    assert day["top_sellers"] == {"read_at": NOW.isoformat(), "apps": list(range(1, 101))}
    assert day["new_and_trending"]["apps"] == list(range(51, 151))
    assert saved["names"]["150"] == "Game 150" and len(saved["names"]) == 150
    assert database.json(OTHER) == {"appid": 7}
    assert "STORE_CHARTS_SAVED" in capsys.readouterr().out

    generation = database.head()["generation"]
    assert run(store, NOW + timedelta(hours=6)) == 0
    assert len(store.calls) == 2 and database.head()["generation"] == generation
    assert "STORE_CHARTS_ALREADY_TODAY" in capsys.readouterr().out

    # The same chart a day later is a new reading, not a repeat of the first.
    assert run(store, NOW + timedelta(days=1)) == 0
    assert list(database.json(store_charts.CHARTS_PATH)["days"]) == ["2026-12-25", "2026-12-26"]


@pytest.mark.parametrize("broken", [
    Response(None), Response(page(1, 3)), Response(None, 500), Response(None, 429), requests.ConnectionError("down")])
def test_a_later_check_reads_only_the_chart_that_failed(database, capsys, broken):
    store = Store([Response(page(1))], [broken])
    assert run(store) == 0
    assert "::warning::Taiwan's Steam chart new_and_trending was not read" in capsys.readouterr().out
    first = database.json(store_charts.CHARTS_PATH)
    assert list(first["days"]["2026-12-25"]) == ["top_sellers"] and first["completed_at"] is None

    later = NOW + timedelta(hours=6)
    store = Store([Response(page(500))], [Response(page(51))])
    assert run(store, later) == 0
    assert [call["filter"] for call in store.calls] == ["popularnew"]
    saved = database.json(store_charts.CHARTS_PATH)
    assert saved["days"]["2026-12-25"]["top_sellers"] == first["days"]["2026-12-25"]["top_sellers"]
    assert saved["days"]["2026-12-25"]["new_and_trending"]["read_at"] == later.isoformat()
    assert saved["completed_at"] == later.isoformat()


def test_nothing_is_saved_when_the_store_does_not_answer(database):
    store, generation = Store([Response(None, 429)], [Response(None, 429)]), database.head()["generation"]
    assert run(store) == 0
    assert database.head()["generation"] == generation
    assert len(store.calls) == 2 * store_search.ATTEMPTS


def test_another_jobs_commit_in_between_is_kept(database, monkeypatch):
    monkeypatch.setattr(job, "frontend_workspace", lambda root: HookedWorkspace(root, race_once(
        database, {"data/games/8.json": {"appid": 8}})))
    assert run(Store([Response(page(1))], [Response(page(51))])) == 0
    assert database.json("data/games/8.json") == {"appid": 8}
    assert list(database.json(store_charts.CHARTS_PATH)["days"]) == ["2026-12-25"]


def test_the_daily_workflow_reads_the_charts_after_the_wishlist_rank_even_if_that_failed():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] /
                               ".github/workflows/steam-two-phase.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["wishlist-rank"]["steps"]
    rank, charts = steps[-4:-2]
    assert "radar_backend.jobs.wishlist_rank" in rank["run"]
    assert "radar_backend.jobs.store_charts" in charts["run"]
    assert charts["if"] == "${{ !cancelled() }}"
    assert set(charts["env"]) == {"TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"}
