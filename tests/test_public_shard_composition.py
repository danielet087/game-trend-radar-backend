"""Direct shard composition and historical call-time dependency contracts."""
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from radar_backend.adapters import public_shards as shards
from radar_backend.publication import steam as publication


NOW = datetime(2026, 10, 9, tzinfo=timezone.utc)


def row(appid, day, followers=5000, **values):
    return {"appid": appid, "name": f"Game {appid}", "followers": followers,
            "release_start": day, "release_end": day, "release_precision": "day",
            "release_display_precision": "date_full", **values}


def save(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def test_direct_shards_preserve_history_twitch_and_newer_metadata_with_legacy_forbidden(tmp_path, monkeypatch):
    monkeypatch.setattr(shards, "excluded_appids", lambda: {90})
    frontend, source = tmp_path / "frontend", tmp_path / "source.json"
    data = frontend / "data"
    proof = {
        "schema_version": 1, "method": "twitch_igdb_external_steam_v1", "appid": 3,
        "twitch_game_id": "22", "igdb_id": "33", "checked_at": "2026-10-02T08:00:00Z",
        "source_frontend_commit": "a" * 40,
        "source_enrollment": {"source": "igdb_first_release_date", "observed_at": "2026-10-01T08:00:00Z",
                              "viewer_count": 8000, "min_viewers": 7000},
    }
    twitch = row(3, "2026-12-01", 120, twitch_admission=proof,
                 steam_type="game", sexual_content_screened=True,
                 release_time_utc="2026-12-01T07:00:00Z", release_date_timezone="Asia/Taipei",
                 follower_checked_at="2026-10-08T00:00:00Z")
    assert shards.is_twitch_qualified(twitch)
    categories = [{"id": 1, "description": "Multi-player"}]
    rich = row(4, "2027-01-20", name_zh_tw="针影裁梦", short_description="已有介紹",
               unknown={"retained": True}, release_date_verified_at="2026-10-08T00:00:00Z",
               categories=categories, categories_source="Steam Store appdetails cc=TW categories",
               categories_checked_at="2026-10-08T00:00:00Z")
    existing = [row(1, "2026-11-01"), row(2, "2026-09-20"), twitch, rich,
                row(5, "2026-10-08", 3001, recent_source="direct_release"),
                row(6, "2026-10-08", 3000, recent_source="direct_release"),
                row(90, "2026-11-01")]
    for game in existing:
        save(data / "games" / f"{game['appid']}.json", game)
    save(data / "calendar/2026-11.json", {"old": True})
    incoming = row(4, "2027-01-15", 6000, name="Updated English")
    incoming.pop("release_display_precision")
    save(source, {"generated_at": NOW.isoformat(), "games": [incoming, row(7, "2026-10-09")]})
    stats = shards.build(source, frontend, authoritative_future=True, now=NOW)
    assert publication.build is shards.build
    assert stats["games"] == 6 and stats["removed_stale_future"] == 2
    assert not (data / "games/1.json").exists() and not (data / "games/90.json").exists()
    assert not (data / "calendar/2026-11.json").exists()
    detail = json.loads((data / "games/4.json").read_text())
    assert detail["release_start"] == "2027-01-20" and detail["followers"] == 6000
    assert detail["short_description"] == rich["short_description"]
    assert detail["unknown"] == rich["unknown"] and detail["categories"] == categories
    assert detail["name_zh_tw"] == "针影裁梦" and detail["display_name"] == "針影裁夢"
    assert json.loads((data / "games/3.json").read_text())["twitch_admission"] == proof
    assert json.loads((data / "lists/upcoming.json").read_text())["appids"] == [7, 3, 4]
    assert json.loads((data / "lists/released.json").read_text())["appids"] == [2, 5]
    index = json.loads((data / "index.json").read_text())
    catalog = json.loads((data / "catalog.json").read_text())
    fallback = json.loads((data / "steam_upcoming.json").read_text())
    assert index["game_count"] == catalog["count"] == fallback["count"] == 6
    assert index["catalog_revision"] == catalog["revision"]
    assert index["release_date_audited"] is True


@pytest.mark.parametrize("payload", ["broken-json", "{}", '{"games":[]}', "[]"])
def test_direct_authoritative_validation_finishes_before_any_existing_file_change(tmp_path, monkeypatch, payload):
    frontend, source = tmp_path / "frontend", tmp_path / "source.json"
    retained = frontend / "data/games/7.json"
    save(retained, row(7, "2027-01-01"))
    before = retained.read_bytes()
    source.write_text(payload)
    with pytest.raises(ValueError):
        shards.build(source, frontend, authoritative_future=True, now=NOW)
    assert retained.read_bytes() == before
    assert not (frontend / "data/index.json").exists()


def test_direct_build_replays_frozen_taiwan_day_without_reading_a_new_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(shards, "excluded_appids", lambda: set())
    clock = Mock(side_effect=AssertionError("Frozen publication must reuse its clock"))
    monkeypatch.setattr(shards, "datetime", SimpleNamespace(now=clock))
    observed = datetime(2026, 10, 8, 17, tzinfo=timezone.utc)  # Oct 9 in Taiwan.
    frontend, source = tmp_path / "frontend", tmp_path / "source.json"
    save(source, {"games": [row(7, "2026-10-09")]})
    first = shards.build(source, frontend, authoritative_future=True, now=observed)
    before = {path.relative_to(frontend): path.read_bytes() for path in frontend.rglob("*.json")}
    second = shards.build(source, frontend, authoritative_future=True, now=observed)
    after = {path.relative_to(frontend): path.read_bytes() for path in frontend.rglob("*.json")}
    assert first["upcoming"] == second["upcoming"] == 1 and first["released"] == second["released"] == 0
    assert second["changed_games"] == second["changed_months"] == 0 and before == after
    clock.assert_not_called()
