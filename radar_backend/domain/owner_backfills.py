"""Games the owner asked to add after their launch (2026-12-28).

Until the day they launched Steam gave these games a year only, so the date
audit of 2026-09-28 took them off the list and nothing asked about them again.
The radar had already counted each one before its launch, and a released game is
not counted again: the count below is that one. The game joins the stored counts
once, then takes the ordinary way (Store date, qualified master, content event).
"""
from __future__ import annotations

BACKFILL_SOURCE = "owner_requested_backfill"
# The day is the one on the Store page. Taiwan's day is a day later for the
# first and the third, and the Store check of the date records both.
OWNER_BACKFILLS = (
    {"appid": 2239670, "name": "Glory To The Heroes™", "release_date": "2026-10-09",
     "official_followers": 36606, "official_checked_at_taipei": "2026-09-20T03:45:07+08:00"},
    {"appid": 3447280, "name": "Fantasy World Manager", "release_date": "2026-10-28",
     "official_followers": 7873, "official_checked_at_taipei": "2026-09-20T09:35:06+08:00"},
    {"appid": 3459340, "name": "Lacey's Flash Games", "release_date": "2026-10-31",
     "official_followers": 8769, "official_checked_at_taipei": "2026-09-20T09:35:36+08:00"},
)


def add_owner_backfills(checkpoint: dict, backfills=OWNER_BACKFILLS) -> list[int]:
    """Store each count that is not stored yet; a stored result always stays."""
    results = checkpoint.setdefault("official_results", {})
    added = []
    for game in backfills:
        aid = str(game["appid"])
        if aid in results:
            continue
        results[aid] = {
            **game, "queue_source": BACKFILL_SOURCE, "official_ge5000": True,
            "official_source": "Steam Community XML memberCount",
            "steam_url": f"https://store.steampowered.com/app/{aid}/",
        }
        added.append(game["appid"])
    return added
