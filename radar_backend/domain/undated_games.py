"""Popular games Steam gives no exact day for, watched until they launch (the owner, 2026-12-28).

The daily discovery asks Steam for one Taiwan day at a time. A game whose page
says only a year, a quarter or "coming soon" is on no day, so when it launched
from there nothing noticed. Once a night the Store is asked about the games that
had no day the night before and the ones high on the wishlist rank. A game that
is out now joins the hourly queue for one official count and is then listed, or
not, like any other. Twitch finds aside, nothing else is counted after its launch.

No network, disk or wall clock is used here.
"""
from __future__ import annotations

from datetime import timedelta

from radar_backend.domain.official_queue import (
    LAUNCHED_SOURCE, TAIPEI, aware_time, official_result_completes_candidate, valid_group_id64,
)
from radar_backend.domain.store_release import parse_store_release_detail
from radar_backend.domain.wishlist_rank import PRIORITY_RANK_LIMIT

WATCH_PATH = "data/steam_undated_watch.json"
SCHEMA_VERSION = 1
# A launch that could not be counted for this long (no official group) is given up.
KEEP_DAYS = 30
# What the first night compares with: Hide Zone, out since 2026-10-16 and never
# counted, then the popular games without a day on 2026-12-28 that the first
# PRIORITY_RANK_LIMIT of the wishlist rank lacks. The rank brings in the others.
FIRST_NIGHT = frozenset({
    3720040,
    226920, 284080, 350050, 387820, 450240, 487500, 490360, 500740, 510190, 563530, 565760, 581150,
    616780, 645530, 732970, 762550, 792380, 796530, 801140, 809550, 834730, 840820, 950630, 1033540,
    1054820, 1084660, 1120220, 1170670, 1188850, 1223230, 1249520, 1327090, 1327200, 1366840, 1420800,
    1434250, 1460790, 1462020, 1466310, 1478730, 1480060, 1483830, 1502290, 1502460, 1530540, 1549210,
    1553130, 1562030, 1568550, 1607290, 1620420, 1622740, 1635460, 1737960, 1823300, 1852510, 1858700,
    1865770, 2012260, 2024400, 2084360, 2100400, 2239640, 2386090, 2584740, 2594600, 2682180, 2801940,
    2862770, 2968010, 3619270, 3936420, 4077740,
})
# Either one means the game was out before, like early access turned 1.0: not a launch.
EARLIER_RELEASE = ("release_from_early_access_date", "original_steam_release_date")


def watched(watch):
    """AppIDs that had no exact day when Steam was last asked."""
    if watch is None:
        return FIRST_NIGHT
    if not isinstance(watch, dict) or watch.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("The saved undated games are not in a known format")
    return frozenset(watch["undated"])


def to_ask(watch, ranks):
    """Those games and the top of tonight's rank; without a usable rank only those games."""
    top = {int(aid) for aid, rank in (ranks or {}).items() if rank <= PRIORITY_RANK_LIMIT}
    return sorted(top | watched(watch))


def store_state(item, today):
    """What the Store says: "undated", "dated", "launched", "relaunched", or None when it does not say."""
    release = item.get("release") if isinstance(item, dict) else None
    if not isinstance(release, dict):
        return None
    if release.get("coming_soon_display") == "date_full":
        return "dated"
    if release.get("is_coming_soon") is True:
        return "undated"
    if parse_store_release_detail(item, today=today, released_without_flag=True)["status"] != "released_exact":
        return None
    return "relaunched" if any(release.get(key) for key in EARLIER_RELEASE) else "launched"


def launches(watch, items, now):
    """The watched games that are out now."""
    today = now.astimezone(TAIPEI).date()
    return sorted(appid for appid in watched(watch) if store_state(items.get(appid), today) == "launched")


def next_watch(watch, items, contents, now):
    """Tonight's document. ``contents`` is the content verdict of each of tonight's launches."""
    today = now.astimezone(TAIPEI).date()
    # A game leaves only with a day or a launch; no answer from Steam keeps it.
    undated = {appid for appid in watched(watch) if store_state(items.get(appid), today) in (None, "undated")}
    undated |= {appid for appid, item in items.items()
                if item.get("type") == 0 and store_state(item, today) == "undated"}
    oldest = now - timedelta(days=KEEP_DAYS)
    launched = {aid: game for aid, game in (watch or {}).get("launched", {}).items()
                if aware_time(game["found_at"]) >= oldest}
    for appid, content in contents.items():
        if content == "review":
            undated.add(appid)  # Steam did not say enough to rule out an adult game: ask again tomorrow.
        elif content == "screened":
            detail = parse_store_release_detail(items[appid], today=today, released_without_flag=True)
            launched[str(appid)] = {"name": items[appid].get("name"), "release_date": detail["release_start"],
                                    "released_at": detail["release_time_utc"], "found_at": now.isoformat()}
    return {"schema_version": SCHEMA_VERSION, "fetched_at": now.isoformat(),
            "undated": sorted(undated), "launched": launched}


def queue_launched(checkpoint, watch):
    """Keep one queue row per launched game until a count taken after its launch is saved."""
    pending, results = checkpoint["pending_candidates"], checkpoint["official_results"]
    waiting = {}
    for aid, game in (watch or {}).get("launched", {}).items():
        row = {"appid": int(aid), "name": game["name"], "release_date": game["release_date"],
               "steam_url": f"https://store.steampowered.com/app/{aid}/", "queue_source": LAUNCHED_SOURCE}
        if aid in results:
            # A count from before the launch does not answer for it.
            row.update(follower_recheck=True, follower_recheck_after=game["released_at"])
        if not official_result_completes_candidate(row, results.get(aid)):
            waiting[aid] = row
    for aid in [aid for aid, row in pending.items()
                if row.get("queue_source") == LAUNCHED_SOURCE and aid not in waiting]:
        del pending[aid]
    for aid, row in waiting.items():
        previous = pending.get(aid) or {}
        row["group_id64"] = valid_group_id64(previous.get("group_id64"))
        if isinstance(previous.get("group_resolution"), dict):
            row["group_resolution"] = previous["group_resolution"]
        # A Twitch find keeps its place, as it does beside the daily candidates.
        pending[aid] = ({**previous, "normal_candidate": row}
                        if previous.get("queue_source") == "twitch_steam_discovery" else row)
