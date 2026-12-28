"""The hourly job publishes the private list whenever the site is behind on a release."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from radar_backend.adapters.public_shards import releases_behind
from radar_backend.jobs.publish_steam import main
from radar_backend.publication.steam import write_json
from radar_backend.state import adult_exclusions
from tests.frontend_database import FrontendDatabase

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 28, 2, tzinfo=timezone.utc)
OLD, NEW = "2026-11-10T09:37:38Z", "2026-12-28T01:42:00Z"


@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    monkeypatch.setattr(adult_exclusions, "EXCLUSION_PATH", ROOT / "tests/fixtures/steam_adult_exclusion.json")


def row(appid=2975260, day="2027-01-28", time="2027-01-27T18:00:00Z", checked=OLD, **changes):
    return {"appid": appid, "name": f"Game {appid}", "followers": 12770, "follower_checked_at": OLD,
            "release_raw": day, "release_start": day, "release_end": day, "release_precision": "day",
            "release_display_precision": "date_full", "release_date_timezone": "Asia/Taipei",
            "release_time_utc": time, "release_timestamp_taipei_date": day, "release_date_conflict": False,
            "release_date_verified_at": checked, "sexual_content_screened": True, **changes}


MOVED = row(day="2027-02-11", time="2027-02-11T10:00:00Z", checked=NEW)
VAGUE = row(day="2027-12-31", time="2027-12-31T08:00:00Z", checked=NEW, release_display_precision=None)
# What a publication makes of VAGUE: Steam's new time beside the old day.
DELAYED = row(time="2027-12-31T08:00:00Z")


@pytest.mark.parametrize("private,site,behind", [
    (row(), row(), False),
    (MOVED, row(), True),
    (MOVED, MOVED, False),
    (VAGUE, row(), True),
    (VAGUE, DELAYED, False),
    # Exact again at the same time: only the day is still the old one.
    (row(day="2027-12-31", time="2027-12-31T08:00:00Z", checked=NEW), DELAYED, True),
    # The content reconcile was first (07:30, 19:30): never back to the older date.
    (row(), MOVED, False),
    # Only the counts and the time of the check moved; the daily publication brings those.
    (row(checked=NEW, followers=20000), row(), False),
    # A publication would leave these as they are.
    ({**MOVED, "followers": 1}, row(), False),
    ({**MOVED, "content_descriptorids": [3]}, row(), False),
    ({**MOVED, "short_description": "An erotic game"}, row(short_description="A quiet adventure"), False),
    ({**MOVED, "release_start": None}, row(), False),
    ({**MOVED, "release_time_utc": None, "release_start": "2027-01-28", "release_raw": "2027-01-28",
      "release_end": "2027-01-28", "release_timestamp_taipei_date": "2027-01-28"}, row(), False),
], ids=["same", "moved", "published", "vaguer", "vaguer, published", "exact again", "site ahead", "count only",
        "below the line", "excluded", "refused text", "no day", "no time"])
def test_a_listed_game_is_behind_only_when_a_publication_would_move_it(private, site, behind):
    lists = deepcopy({"games": [private, row(5)]}), deepcopy({"games": [site, row(5)]})
    assert releases_behind(*lists, now=NOW) == ([2975260] if behind else [])
    assert lists == ({"games": [private, row(5)]}, {"games": [site, row(5)]})


def test_a_game_the_site_does_not_list_is_left_to_its_own_path():
    assert releases_behind({"games": [MOVED]}, {"games": []}, now=NOW) == []


@pytest.mark.parametrize("private,day", [(MOVED, "2027-02-11"), (VAGUE, "2027-01-28")])
def test_the_command_publishes_a_missed_move_once_and_then_leaves_the_site_alone(
        tmp_path, monkeypatch, capsys, private, day):
    """Saved by a run that stopped before publishing; every later run finds the private list up to date."""
    site = row()
    database = FrontendDatabase({
        "data/games/2975260.json": site, "data/index.json": {"version": 2, "release_date_audited": True},
        "data/excluded_date_appids.json": {"appids": [2975260]}, "data/catalog.json": {"games": [site]},
    }).install(monkeypatch)
    write_json(tmp_path / "master.json", {"version": 2, "generated_at": NEW, "games": [private]})
    receipt = tmp_path / "receipt.json"
    command = ["catalog", "--if-behind", "--input", str(tmp_path / "master.json"), "--repo", str(tmp_path / "frontend"),
               "--input-revision", "backend-source", "--receipt", str(receipt)]
    assert main(command) == 0
    assert "STEAM_RELEASES_BEHIND 2975260" in capsys.readouterr().out and receipt.is_file()
    published = database.json("data/games/2975260.json")
    assert (published["release_start"], published["release_time_utc"]) == (day, private["release_time_utc"])
    head = database.head()
    assert main(command) == 0
    assert "STEAM_RELEASES_UNCHANGED" in capsys.readouterr().out
    assert database.head() == head and not receipt.exists()


def test_the_hourly_job_compares_every_hour_with_the_saved_list():
    workflow = yaml.safe_load((ROOT / ".github/workflows/steam-official-daily-catchup-250.yml").read_text())
    step = next(step for step in workflow["jobs"]["follower-catchup"]["steps"] if "--if-behind" in step.get("run", ""))
    assert step["if"] == "always() && steps.query_window.outputs.proceed == 'true'"
    load, publish = [line for line in step["run"].replace("\\\n", " ").splitlines() if line.startswith("python")]
    assert "hydrate" in load and "publish_steam catalog --if-behind" in publish
