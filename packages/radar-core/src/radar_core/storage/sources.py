"""Every database source: which documents belong to it, and the JSON they may hold."""
from __future__ import annotations

import json
import math

from .sql import StorageError


SOURCES = (
    {"repository": "danielet087/game-trend-radar", "branch": "main", "prefixes": ("data/",)},
    {"repository": "danielet087/game-trend-radar-backend", "branch": "main", "prefixes": ("data/", "experiments/", "reports/")},
    {"repository": "danielet087/game-trend-radar-backend", "branch": "steam-state", "prefixes": ("data/",)},
    {"repository": "danielet087/game-trend-radar-content-backend", "branch": "main", "prefixes": ("data/",),
     "files": ("content_backend/descriptions_zh_tw.json",)},
    {"repository": "danielet087/game-trend-radar-igdb-backend", "branch": "main", "prefixes": ("data/",)},
    {"repository": "danielet087/game-trend-radar-twitch-backend", "branch": "main", "prefixes": ("data/",)},
    {"repository": "danielet087/game-trend-radar-youtube-backend", "branch": "main", "prefixes": ("data/",)},
    # The high-churn Twitch views: the site deploy adds them to the pages.
    {"repository": "danielet087/game-trend-radar", "branch": "twitch-views",
     "prefixes": ("data/twitch_history/", "data/twitch_history_compact/", "data/twitch_history_close/",
                  "data/twitch_series/")},
    # The IGDB candidate ledger (a 7 MB document replaced by every daily run)
    # is private collection state, never on the site.
    {"repository": "danielet087/game-trend-radar-igdb-backend", "branch": "nintendo-state",
     "prefixes": (), "files": ("data/nintendo_master.json",)},
)


def source_id(spec):
    return spec["repository"] + "@" + spec["branch"]


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _bad_number(_):
    raise ValueError("nonfinite number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite number")
    return number


def validate_data(raw, path):
    try:
        if path.endswith(".json"):
            json.loads(raw, object_pairs_hook=_pairs, parse_constant=_bad_number, parse_float=_finite_float)
        else:
            for line in raw.splitlines():
                if line.strip():
                    json.loads(line, object_pairs_hook=_pairs, parse_constant=_bad_number, parse_float=_finite_float)
    except (ValueError, UnicodeError, RecursionError):
        raise StorageError("INVALID_SOURCE_JSON", "A source document is invalid; no partial source snapshot is published.") from None
