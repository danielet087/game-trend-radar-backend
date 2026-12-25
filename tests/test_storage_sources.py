"""Which documents each source holds, and the JSON they may hold."""
from __future__ import annotations

import pytest

from radar_backend.storage import sources
from radar_backend.storage.sql import StorageError
from radar_core.storage import primary


@pytest.mark.parametrize("path,raw", [
    ("data/bad.json", b'{"secret":"provider-private",'),
    ("data/bad.json", b'{"key":1,"key":2}'),
    ("data/bad.json", b'{"value":NaN}'),
    ("data/bad.json", b'{"value":Infinity}'),
    ("data/bad.json", b'{"value":-Infinity}'),
    ("data/bad.json", b'{"value":1e999}'),
    ("data/bad.json", b'{"value":-1e999}'),
    ("data/bad.json", b'{"value":"\xff"}'),
    ("data/bad.jsonl", b'{"ok":true}\n{"key":1,"key":2}\n'),
    ("data/bad.ndjson", b'{"ok":true}\n{"value":1e999}\n'),
])
def test_invalid_documents_are_refused_without_exposing_contents(path, raw):
    with pytest.raises(StorageError) as failure:
        sources.validate_data(raw, path)
    assert failure.value.code == "INVALID_SOURCE_JSON"
    assert "provider-private" not in str(failure.value)


def test_exact_bytes_of_valid_documents_are_accepted():
    for path, raw in {"data/state.json": '{\r\n  "名稱": "遊戲雷達"\r\n}\n'.encode(),
                      "data/events.jsonl": b' {"a":1}\r\n\r\n{"b":2}\n',
                      "data/observations.ndjson": b'{"x":null}\n{"x":true}'}.items():
        sources.validate_data(raw, path)


def test_every_production_source_and_its_documents_are_listed():
    held = {
        "danielet087/game-trend-radar@main": "data/catalog.json",
        "danielet087/game-trend-radar-backend@main": "experiments/steam_official_daily_catchup/checkpoint.json",
        "danielet087/game-trend-radar-backend@steam-state": "data/steam_followers_checkpoint.json",
        "danielet087/game-trend-radar-content-backend@main": "content_backend/descriptions_zh_tw.json",
        "danielet087/game-trend-radar-igdb-backend@main": "data/platforms.json",
        "danielet087/game-trend-radar-twitch-backend@main": "data/twitch_tracking.json",
        "danielet087/game-trend-radar-youtube-backend@main": "data/youtube_live.json",
        "danielet087/game-trend-radar@twitch-views": "data/twitch_series/index.json",
        "danielet087/game-trend-radar-igdb-backend@nintendo-state": "data/nintendo_master.json",
    }
    assert [sources.source_id(spec) for spec in sources.SOURCES] == list(held)
    for source, path in held.items():
        assert primary._managed(source, path)
        # Code, fixtures and outputs next to the documents never belong to a source.
        for outside in ("tests/fixture.json", "output/transient.json", "package.json", "data/readme.txt"):
            assert not primary._managed(source, outside)
