"""Stage a complete follower-screen window before mutating caller-owned state."""
from __future__ import annotations

from typing import Any, Callable

from radar_backend.domain.follower_prefilter import (
    DEFAULT_BATCH_SIZE, PRIORITY_THRESHOLD, SAVED_COUNTS, SAVED_GROUPS, THIRD_PARTY_FALLBACK,
    THIRD_PARTY_OK, saved_group_counts,
)


def _window_counts(client, short_ids, prefilter, saved, bulk_counts):
    """One window's counts, and the provider's own among them (None: only saved ones).

    A provider nobody maintains can break halfway: a group it forgot, or one
    that lost more than half its members at once, keeps its saved count. The
    saved counts stand in for all when the provider fails, or answers but has
    none of the groups it knew before. Once a day has fallen back, its later
    windows skip the provider and its long retries. With nothing saved the
    failure stays a failure: an empty screen would make every game unresolved.
    """
    known = {gid: saved[str(gid)][0] for gid in short_ids if str(gid) in saved}
    if saved and prefilter.get("third_party_status") == THIRD_PARTY_FALLBACK:
        return known, None
    try:
        counts = bulk_counts(client, short_ids)
    except RuntimeError as error:
        if not saved:
            raise
        print(f"::warning::Third-party counts unavailable ({error}); using the saved counts", flush=True)
        return known, None
    accepted = {gid: members for gid, members in counts.items() if members * 2 >= known.get(gid, 0)}
    if known and not any(gid in accepted for gid in known):
        print("::warning::Third-party counts empty for every known group; using the saved counts", flush=True)
        return known, None
    return {**known, **accepted}, accepted


def scan_batch(
    catalog: list[dict[str, Any]],
    prefilter: dict[str, Any],
    *,
    steam_api_key: str,
    initial_index: int,
    limit: int = DEFAULT_BATCH_SIZE,
    request_interval: float = 0.5,
    session: Any = None,
    session_factory: Callable,
    group_id: Callable,
    bulk_counts: Callable,
    clock_stamp: Callable,
    sleep: Callable,
    priority_threshold: int = PRIORITY_THRESHOLD,
) -> dict[str, int | bool]:
    """Record one entire new window only after mapping and bulk succeed."""
    if not steam_api_key:
        raise RuntimeError("STEAM_WEB_API_KEY required for third-party priority screen")
    if limit < 1:
        raise ValueError("batch size must be positive")
    if prefilter.get("version", 1) != 1:
        raise RuntimeError("Unknown prefilter version")
    start = int(prefilter.get("next_index", initial_index))
    if not initial_index <= start <= len(catalog):
        raise RuntimeError("Priority prefilter cursor out of range")
    stop = min(start + limit, len(catalog))
    window = catalog[start:stop]
    if not window:
        prefilter["next_index"] = start
        prefilter["complete"] = True
        return {"start_index": start, "next_index": start,
                "screened": 0, "priority": 0, "missing": 0, "complete": True}

    client = session or session_factory()
    client.headers.setdefault("User-Agent", "GameTrendRadarThirdPartyPriority/1.0")
    repaired = {}
    if int(prefilter.get("bulk_parser_version", 1)) < 2:
        old = prefilter.get("games") or {}
        unknown = {
            str(appid): record for appid, record in old.items()
            if record.get("third_party_followers") is None
            and isinstance(record.get("group_short_id"), int)
        }
        if unknown:
            lookup = list(dict.fromkeys(
                record["group_short_id"] for record in unknown.values()
            ))
            if len(lookup) > 2000:
                raise RuntimeError("Unexpected old prescreen size; manual repair required")
            for offset in range(0, len(lookup), 200):
                chunk = bulk_counts(client, lookup[offset:offset + 200])
                for appid, record in unknown.items():
                    member_count = chunk.get(record["group_short_id"])
                    if member_count is not None:
                        repaired[appid] = {
                            **record,
                            "third_party_followers": member_count,
                            "priority": member_count >= priority_threshold,
                            "scheduling_band": "measured",
                            "checked_at": clock_stamp(),
                        }
    known_groups = prefilter.get(SAVED_GROUPS) or {}
    groups: dict[int, int | None] = {}
    asked = 0
    for row in window:
        appid = int(row["appid"])
        if (known := known_groups.get(str(appid))) is not None:
            groups[appid] = known
            continue
        if asked:
            sleep(request_interval)
        groups[appid] = group_id(client, steam_api_key, appid)
        asked += 1
    print(f"STEAM_GROUP_IDS asked={asked} kept={len(window) - asked}", flush=True)
    short_ids = list(dict.fromkeys(g for g in groups.values() if g is not None))
    saved_counts = saved_group_counts(prefilter)
    counts, accepted = _window_counts(client, short_ids, prefilter, saved_counts, bulk_counts)
    stamp, fallback = clock_stamp(), accepted is None
    if not fallback:
        saved_counts.update({str(gid): [members, stamp] for gid, members in accepted.items()})
    staged = {}
    priority_count = 0
    missing_count = 0
    for appid, group in groups.items():
        members = counts.get(group) if group is not None else None
        unknown = members is None
        priority = members is not None and members >= priority_threshold
        priority_count += priority
        missing_count += unknown
        staged[str(appid)] = {
            "third_party_followers": members,
            "group_short_id": group,
            "priority": priority,
            "scheduling_band": "unresolved" if unknown else "measured",
            "checked_at": stamp,
        }
    # Requests and repair complete before the first saved-window mutation.
    saved = prefilter.setdefault("games", {})
    for previous in saved.values():
        if previous.get("third_party_followers") is None:
            previous["priority"] = False
            previous["scheduling_band"] = "unresolved"
    saved.update(repaired)
    saved.update(staged)
    if saved_counts:
        prefilter[SAVED_COUNTS] = saved_counts
    prefilter["third_party_status"] = THIRD_PARTY_FALLBACK if fallback else THIRD_PARTY_OK
    if fallback:
        report = prefilter.get("third_party_fallback") or {"windows": 0, "cached": 0, "unresolved": 0}
        report = {"windows": report["windows"] + 1,
                  "cached": report["cached"] + len(window) - missing_count,
                  "unresolved": report["unresolved"] + missing_count}
        prefilter["third_party_fallback"] = report
        print("THIRD_PARTY_FALLBACK", *(f"{name}={value}" for name, value in report.items()), flush=True)
    prefilter["bulk_parser_version"] = 2
    prefilter["version"] = 1
    prefilter["threshold"] = priority_threshold
    prefilter["next_index"] = stop
    prefilter["complete"] = stop >= len(catalog)
    prefilter["updated_at"] = stamp
    return {
        "start_index": start, "next_index": stop,
        "screened": len(window), "priority": priority_count,
        "missing": missing_count, "complete": stop >= len(catalog),
    }
