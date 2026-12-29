"""Followers of the Steam versions the site shows without any (the owner, 2026-12-29).

The site has pages for console games that also have a Steam version, and for
Twitch finds. Neither is on a daily list, so nothing counted them. The hourly
queue now does, with the ordinary cadence: once if the game is out, otherwise
until its launch. The counts are only shown on the game's page. They are kept
apart from ``official_results``, because a high count there lists the game.

No network, disk or wall clock is used here.
"""
from __future__ import annotations

from datetime import datetime

from radar_backend.domain.official_queue import (
    DAILY_SOURCES, FIRST_LIST_SOURCE, STEAM_VERSION_SOURCE, TAIPEI, aware_time, steam_version_due, steam_version_points,
    valid_date, valid_group_id64,
)

LIST_PATH = "data/steam_version_list.json"
PUBLIC_PATH = "data/steam_version_followers.json"
SCHEMA_VERSION = 1


def build_list(references, catalog, followers, now):
    """Tonight's list: every reference, and every catalog game without a count anywhere on the site."""
    counted = followers["games"]
    rows = [*references["games"],
            *(row for row in catalog["games"] if row.get("followers") is None and str(row["appid"]) not in counted)]
    games = {}
    for row in rows:
        day = row.get("release_start")
        exact = row.get("release_precision") == "day" and valid_date(day)
        games[str(int(row["appid"]))] = {"name": row.get("name"), "release_date": day if exact else None}
    if not references["games"]:
        raise ValueError("The site's list of Steam versions is empty")
    return {"schema_version": SCHEMA_VERSION, "fetched_at": now.isoformat(), "games": games}


def usable(listing):
    return (isinstance(listing, dict) and listing.get("schema_version") == SCHEMA_VERSION
            and isinstance(listing.get("games"), dict))


def queue_steam_versions(checkpoint, listing, eligible, now):
    """One queue row for each listed game that is due today; an ordinary row of the same game goes first."""
    if not usable(listing):
        return  # Without a list the rows stay as they are.
    pending = checkpoint["pending_candidates"]
    daily = {str(row["appid"]) for row in eligible.get("games", [])}
    waiting = {}
    for aid, game in listing["games"].items():
        previous = pending.get(aid) or {}
        source = previous.get("queue_source")
        # A daily row the daily list no longer has is never asked, so it does not count as one.
        stale = source == FIRST_LIST_SOURCE or source in DAILY_SOURCES and aid not in daily
        if previous and source != STEAM_VERSION_SOURCE and not stale:
            continue
        row = {"appid": int(aid), "name": game["name"], "release_date": game["release_date"],
               "group_id64": valid_group_id64(previous.get("group_id64")),
               "steam_url": f"https://store.steampowered.com/app/{aid}/", "queue_source": STEAM_VERSION_SOURCE}
        if isinstance(previous.get("group_resolution"), dict):
            row["group_resolution"] = previous["group_resolution"]
        if steam_version_due(checkpoint, row, now):
            waiting[aid] = row
    for field in ("pending_candidates", "unresolved_candidates"):
        rows = checkpoint.get(field, {})
        for aid in [aid for aid, row in rows.items()
                    if row.get("queue_source") == STEAM_VERSION_SOURCE and aid not in waiting]:
            del rows[aid]
    pending.update(waiting)


def public_counts(checkpoint, listing, now):
    """The public file: every count of each listed game, oldest first; None without a list."""
    if not usable(listing):
        return None
    games = {aid: points for aid in sorted(listing["games"], key=int)
             if (points := steam_version_points(checkpoint, aid, now))}
    return {"schema_version": SCHEMA_VERSION, "as_of": max((points[-1][1] for points in games.values()), default=None),
            "games": games}


def listed_same_taipei_day(listing, now: datetime):
    fetched = aware_time(listing.get("fetched_at")) if usable(listing) else None
    return fetched is not None and fetched.astimezone(TAIPEI).date() == now.astimezone(TAIPEI).date()
