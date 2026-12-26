"""Published consumers use the shared catalog owner and keep full rows."""
from datetime import datetime, timezone
import hashlib
import json

import pytest

from radar_backend.adapters import public_catalog as catalog
from radar_backend.adapters import public_shards as builder


def test_shard_builder_uses_shared_rules_and_preserves_newer_evidence(tmp_path, monkeypatch):
    frontend, source = tmp_path / "frontend", tmp_path / "input.json"
    categories = [{"id": 1, "description": "Multi-player"}]
    original = {"appid": 7, "name": "Original", "followers": 5000,
                "release_start": "2027-02-28", "release_precision": "day",
                "release_display_precision": "date_full",
                "release_date_verified_at": "2026-10-05T00:00:00Z",
                "categories": categories,
                "categories_source": "Steam Store appdetails cc=TW categories",
                "categories_checked_at": "2026-10-05T00:00:00Z"}
    source.write_text(json.dumps({"games": [original]}))
    observed = datetime(2026, 10, 9, tzinfo=timezone.utc)
    builder.build(source, frontend, authoritative_future=True, now=observed)
    incoming = {key: value for key, value in original.items() if not key.startswith("categories")}
    incoming.update(followers=6000, release_start="2027-02-27",
                    release_date_verified_at="2026-10-04T00:00:00Z")
    source.write_text(json.dumps({"games": [incoming]}))
    builder.build(source, frontend, authoritative_future=True, now=observed)
    for name in ("games/7.json", "catalog.json", "calendar/2027-02.json", "steam_upcoming.json"):
        doc = json.loads((frontend / "data" / name).read_text())
        row = doc if name.startswith("games/") else doc["games"][0]
        assert row["followers"] == 6000 and row["release_start"] == "2027-02-28"
        assert row["categories"] == categories
        assert row["categories_checked_at"] == original["categories_checked_at"]


def test_catalog_revision_keeps_full_rows_and_matching_revision_does_not_rewrite(tmp_path, monkeypatch):
    row = {"appid": 7, "name": "針影裁夢", "unknown": {"sequence": 1}}
    first = catalog.write_catalog_projection(tmp_path, [row], "first")
    path = tmp_path / "catalog.json"
    original_bytes = path.read_bytes()
    assert catalog.write_catalog_projection(tmp_path, [row], "second") == first
    assert path.read_bytes() == original_bytes
    changed = {**row, "unknown": {"sequence": 2}}
    second = catalog.write_catalog_projection(tmp_path, [changed], "second")
    assert second["catalog_revision"] != first["catalog_revision"]
    assert json.loads(path.read_text())["games"] == [{"appid": 7, "name": "針影裁夢"}]
    canonical = json.dumps([changed], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert second["catalog_revision"] == hashlib.sha256(canonical.encode()).hexdigest()[:20]
    assert path.read_bytes().endswith(b"\n")


@pytest.mark.parametrize("text, language, source_name", [
    ("探索廣闊世界，展開全新冒險。", "zh-TW", "steam_tchinese"),
    ("Explore a vast world.", "en", "steam_english"),
])
def test_follower_refresh_retains_published_description(tmp_path, text, language, source_name):
    frontend, source = tmp_path / "frontend", tmp_path / "input.json"
    evidence = {
        "short_description": text,
        "short_description_en": "Explore a vast world.",
        "short_description_language": language,
        "short_description_source": source_name,
        "description_source_url": "https://store.steampowered.com/app/7/",
    }
    original = {
        "appid": 7, "name": "Original", "followers": 5000,
        "release_start": "2027-02-28", "release_precision": "day",
        "release_display_precision": "date_full",
        "language_support": {"tchinese": False, "english": True},
        **evidence,
    }
    observed = datetime(2026, 10, 15, tzinfo=timezone.utc)
    source.write_text(json.dumps({"games": [original]}))
    builder.build(source, frontend, authoritative_future=True, now=observed)
    # The official Followers publisher supplies only its own core evidence.
    source.write_text(json.dumps({"games": [{
        "appid": 7, "name": "Original", "followers": 6000,
        "release_start": "2027-02-28", "release_precision": "day",
        "release_display_precision": "date_full",
    }]}))
    builder.build(source, frontend, authoritative_future=True, now=observed)
    for name in ("games/7.json", "catalog.json", "calendar/2027-02.json", "steam_upcoming.json"):
        document = json.loads((frontend / "data" / name).read_text())
        row = document if name.startswith("games/") else document["games"][0]
        assert row["followers"] == 6000
        assert row["language_support"] == original["language_support"]
        if name == "catalog.json":
            # List pages never show it; the game page reads games/7.json.
            assert not set(evidence) & set(row)
        else:
            assert {key: row[key] for key in evidence} == evidence
