"""Pure third-party follower parsing and official-screen queue selection."""
from __future__ import annotations

from datetime import date
from typing import Any


GROUP_BASE = 103582791429521408
PRIORITY_THRESHOLD = 4000
STEAM_PUBLIC_THRESHOLD = 5000
DEFAULT_BATCH_SIZE = 200
RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}
RETRY_DELAYS = (4, 12, 30, 60)
RATE_LIMIT_DELAYS = (15, 30, 60, 120)
# Steam's weekly maintenance (Tuesday afternoon US Pacific, about Wednesday
# 06:00-09:00 Taipei) answers 5xx for roughly 10-60 minutes. After a retry
# burst fails, pause and try again: about 30 minutes in all before giving up.
STEAM_OUTAGE_PAUSES = (60, 120, 300, 300, 300)


def parse_group_id(payload: Any, *, group_base: int = GROUP_BASE) -> int | None:
    """Resolve the short group ID without classifying an absent group as measured."""
    try:
        item = payload["response"]
        if item.get("success") != 1:
            return None
        gid = int(item["steamid"])
        return gid - group_base if gid > group_base else None
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("Unexpected Steam vanity response; priority cursor unchanged") from None


def parse_bulk_counts(payload: Any, group_ids: list[int]) -> dict[int, int]:
    """Accept provider integer/string IDs and measured nonnegative integer counts."""
    try:
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("unexpected group data")
        counts: dict[int, int] = {}
        for item in payload["data"]:
            if not isinstance(item, dict):
                continue
            gid, members = item.get("id"), item.get("members")
            if isinstance(gid, bool) or not isinstance(gid, (int, str)):
                continue
            try:
                parsed_gid = int(gid)
            except ValueError:
                continue
            if (
                isinstance(members, int) and not isinstance(members, bool)
                and members >= 0 and parsed_gid in group_ids
            ):
                counts[parsed_gid] = members
        if payload["data"] and not counts:
            raise ValueError("bulk data returned, but none of the IDs/member counts parsed")
        return counts
    except (ValueError, TypeError):
        raise RuntimeError(
            "Third-party bulk response malformed; priority cursor unchanged"
        ) from None


# steam-groups.com stopped adding groups on 2026-12-08 and may go away. The
# last count it gave each group is kept across the daily reset, so a day it
# does not answer is screened with those counts (the owner, 2026-12-21).
SAVED_COUNTS = "saved_counts"
# {AppID: short group ID} of earlier days. A game keeps its group: none of
# 18,544 games changed theirs between 2026-09-19 and 12-08. So a night asks
# Steam only for new games and, as a safeguard, for one in thirty of the rest.
SAVED_GROUPS = "saved_groups"
GROUP_RECHECK_DAYS = 30
# What a window hands to the next one besides its games.
THIRD_PARTY_FIELDS = (SAVED_COUNTS, SAVED_GROUPS, "third_party_status", "third_party_fallback")
THIRD_PARTY_OK = "ok"
THIRD_PARTY_FALLBACK = "fallback_saved_counts"


def saved_group_counts(prefilter: dict[str, Any]) -> dict[str, list]:
    """Kept counts, {short group ID: [members, last seen]}, plus any the current games measured."""
    kept = prefilter.get(SAVED_COUNTS)
    saved = {
        gid: list(item) for gid, item in (kept.items() if isinstance(kept, dict) else ())
        if isinstance(item, list) and len(item) == 2 and type(item[0]) is int and item[0] >= 0
    }
    games = prefilter.get("games")
    for record in (games.values() if isinstance(games, dict) else ()):
        if not isinstance(record, dict):
            continue
        gid, members = record.get("group_short_id"), record.get("third_party_followers")
        if type(gid) is int and type(members) is int and members >= 0:
            saved.setdefault(str(gid), [members, record.get("checked_at")])
    return saved


def saved_group_ids(previous: dict[str, Any], day: date) -> dict[str, int]:
    """The groups ``day`` need not ask for: those of the last list, minus the day's rechecks."""
    games, kept = previous.get("games"), previous.get(SAVED_GROUPS)
    groups = {appid: record.get("group_short_id")
              for appid, record in (games.items() if isinstance(games, dict) else ()) if isinstance(record, dict)}
    if not previous.get("complete") and isinstance(kept, dict):
        groups = {**kept, **groups}  # an unfinished day reached only part of its list
    # AppIDs are multiples of ten; without the division most days would recheck nothing.
    return {appid: gid for appid, gid in groups.items()
            if type(gid) is int and (int(appid) // 10 + day.toordinal()) % GROUP_RECHECK_DAYS}


def reset_prefilter(previous: dict[str, Any], day: date) -> dict[str, Any]:
    """An empty screen for ``day`` that still knows every count and group seen before."""
    value = {"version": 1, "next_index": 0, "head_next_index": 0, "complete": False, "games": {}}
    if saved := saved_group_counts(previous):
        value[SAVED_COUNTS] = saved
    if groups := saved_group_ids(previous, day):
        value[SAVED_GROUPS] = groups
    return value


def pending_priorities(
    catalog: list[dict[str, Any]],
    prefilter: dict[str, Any],
    official_cache: dict[str, Any],
    *,
    min_start_index: int,
    max_candidates: int = 50,
) -> list[dict[str, Any]]:
    """Priority candidates not already confirmed by official Steam XML."""
    saved = prefilter.get("games") or {}
    pending = []
    for row in catalog[min_start_index:]:
        appid = str(row["appid"])
        entry = saved.get(appid)
        if not entry or not entry.get("priority") or appid in official_cache:
            continue
        pending.append(row)
        if len(pending) >= max_candidates:
            break
    return pending
