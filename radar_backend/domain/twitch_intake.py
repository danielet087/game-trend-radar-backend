"""Pure rules for authoritative Twitch-to-Steam intake evidence.

Observation times and rule collaborators are supplied by the caller. These
functions retain the existing admission, Taiwan date, and pending queue gates.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re

from radar_core.domain.mature_content import decide_content

# Twitch only pauses a game between its two launch windows (these reasons);
# any other expiry, or an exclusion, means Twitch will not admit it again.
AWAITING_TWITCH_REASONS = frozenset({"awaiting_full_release", "awaiting_launch", "steam_not_released"})
TWITCH_ENDED = "twitch_tracking_ended"
TWITCH_ENDED_NOTE = "Twitch 追蹤已結束，不能再由 Twitch 收進"
# Steam answers for the same AppID in another region but not in Taiwan
# (2026-12-07 owner): look once a day until a month after release, then stop.
TAIWAN_UNAVAILABLE = "taiwan_store_unavailable"
TAIWAN_UNAVAILABLE_NOTE = "Steam 台灣買不到，一天查一次台灣有沒有開放"
TAIWAN_ENDED = "taiwan_unavailable_month_after_release"
TAIWAN_ENDED_NOTE = "已上市超過一個月、未在台灣上市"
TAIWAN_RECHECK_HOURS = 24
TAIWAN_UNAVAILABLE_DAYS = 30
OTHER_REGION = "US"
# The owner's backfills (2026-12-07): a game Twitch admitted that an older
# version's leftover state kept out of the Steam list. Its row is looked at
# again with the proof stored when Twitch admitted it, whatever Twitch tracks
# now and however long ago it released; every other check stays. Accepting it
# writes the note, and an accepted row is not looked at again.
OWNER_REQUESTED = {
    2776270: "擁有者 12/07 要求補收（Beetleball：Steam 9/3 已上市，當初卡在舊版程式留下的狀態被漏掉）",
}


def stamp(now: datetime, *, timezone_type=timezone) -> str:
    return now.astimezone(timezone_type.utc).isoformat().replace("+00:00", "Z")


def validate_snapshot(
    discovery: dict, tracking: dict, catalog: dict, commit: str | dict, now: datetime, *,
    decimal_id, aware_time, valid_enrollment, normalize_twitch_admission,
    validate_twitch_snapshot, method, regex_module=re,
) -> list[tuple[int, dict]]:
    """Cross-check links against one immutable Git or database snapshot."""
    if isinstance(commit, dict):
        fields = {"source_database_revision", "source_database_generation", "source_database_namespace"}
        if (set(commit) != fields or not isinstance(commit["source_database_revision"], str)
                or regex_module.fullmatch(r"[0-9a-f]{64}", commit["source_database_revision"]) is None
                or type(commit["source_database_generation"]) is not int or commit["source_database_generation"] < 1
                or commit["source_database_namespace"] != "danielet087/game-trend-radar@main"):
            raise ValueError("An immutable database snapshot is required")
        provenance = dict(commit)
    elif isinstance(commit, str) and regex_module.fullmatch(r"[0-9a-f]{40}", commit):
        provenance = {"source_frontend_commit": commit}
    else:
        raise ValueError("An immutable frontend commit is required")
    if discovery.get("schema_version") != 1 or not isinstance(discovery.get("games"), dict):
        raise ValueError("Malformed Twitch discovery state")
    if tracking.get("schema_version") != 1 or not isinstance(tracking.get("games"), dict):
        raise ValueError("Malformed Twitch tracking registry")
    if not isinstance(catalog.get("games"), list) or catalog.get("count") != len(catalog["games"]):
        raise ValueError("Malformed Steam public catalog")
    source_id = decimal_id(discovery.get("steam_source_id"))
    accepted = {}
    for gid, row in discovery["games"].items():
        if not isinstance(row, dict) or row.get("status") != "matched" or row.get("active") is not True:
            continue
        if decimal_id(gid) != decimal_id(row.get("twitch_game_id")) or row.get("method") != method:
            continue
        entry = tracking["games"].get(str(gid))
        if not isinstance(entry, dict) or decimal_id(entry.get("game_id")) != decimal_id(gid):
            continue
        source = (entry.get("tracking_sources") or {}).get("twitch_new")
        if not isinstance(source, dict) or source.get("source") != "twitch_new" or source.get("status") != "active":
            continue
        expiry = aware_time(source.get("expires_at"))
        if expiry is not None and expiry <= now:
            continue
        enrollment = source.get("enrollment")
        if not valid_enrollment(enrollment) or row.get("twitch_enrollment") != enrollment:
            continue
        igdb = decimal_id(row.get("igdb_id"))
        recorded_igdb = decimal_id(entry.get("igdb_id") or (entry.get("last_observation") or {}).get("igdb_id"))
        if igdb is None or igdb != recorded_igdb:
            continue
        checked_at = aware_time(row.get("checked_at"))
        if checked_at is None or checked_at > now:
            continue
        ids = row.get("steam_appids")
        links = row.get("links")
        if source_id is None or not isinstance(ids, list) or not isinstance(links, list):
            continue
        declared = {decimal_id(aid) for aid in ids}
        if None in declared or not declared:
            continue
        linked = set()
        valid = True
        for link in links:
            if not isinstance(link, dict):
                valid = False
                break
            aid = decimal_id(link.get("steam_appid"))
            if (aid not in declared or decimal_id(link.get("uid")) != aid
                    or decimal_id(link.get("external_game_id")) is None
                    or decimal_id(link.get("external_game_source")) != source_id
                    or decimal_id(link.get("game")) != igdb):
                valid = False
                break
            linked.add(aid)
        if not valid or linked != declared:
            continue
        for aid in sorted(linked, key=int):
            proof = normalize_twitch_admission({
                "schema_version": 1, "method": method, "appid": int(aid),
                "twitch_game_id": str(gid), "igdb_id": igdb,
                "checked_at": row["checked_at"], **provenance,
                "source_enrollment": enrollment,
            }, aid)
            if proof is not None and validate_twitch_snapshot(proof, tracking, discovery, now):
                # Multiple Twitch categories cannot manufacture duplicate Steam rows.
                existing = accepted.get(int(aid))
                if existing is None or aware_time(proof["checked_at"]) > aware_time(existing["checked_at"]):
                    accepted[int(aid)] = proof
    return sorted(accepted.items())


def build_candidate(
    appid: int, proof: dict, item: dict, details: dict,
    followers: int | None, checked_at: str | None, now: datetime, blocked: set[int], *,
    decimal_id, is_disallowed, is_explicit_sex_game, parse_store_release_detail,
    parse_release_window, resolve_store_release_day, aware_time,
    is_twitch_qualified, stamp, taipei, tw_store_date_authority,
    tw_store_date_provider, datetime_type=datetime, timedelta_type=timedelta,
    timezone_type=timezone, regex_module=re, deepcopy=deepcopy,
) -> tuple[dict | None, str]:
    """Use official Steam identity, exact Taiwan dates, and the full adult rule."""
    if (decimal_id(item.get("appid")) != str(appid) or item.get("success") not in (1, True)
            or item.get("visible") is False):
        return None, "steam_store_unavailable"
    if not isinstance(details, dict) or not details:
        return None, "steam_type_unavailable"
    if details.get("steam_appid") != appid:
        return None, "steam_identity_mismatch"
    if details.get("type") != "game":
        return None, "not_a_steam_game"
    descriptor_data = details.get("content_descriptors")
    if not isinstance(descriptor_data, dict) or not isinstance(descriptor_data.get("ids"), list):
        return None, "steam_content_descriptors_unavailable"
    descriptors = descriptor_data["ids"]
    audited = {**item, "appid": appid, "content_descriptorids": descriptors, "content_details": details}
    screening = {**item, "content_details": details}
    if not screening.get("tags") and isinstance(item.get("tagids"), list):
        screening["tags"] = [{"tagid": tagid} for tagid in item["tagids"]]
    if decide_content(audited).status == "review":
        return None, "content_review_pending"
    if is_disallowed(audited, blocked) or is_explicit_sex_game(screening):
        return None, "adult_content"
    store_item = item
    release = item.get("release")
    visible_release = details.get("release_date")
    # Store Browse omits protobuf's default false after a game has released.
    # Never infer it from absence alone: corroborate with the same AppID's
    # official TW appdetails and its exact visible Taiwan date below.
    # Future titles still require Store Browse's date_full.
    if (isinstance(release, dict) and "is_coming_soon" not in release
            and item.get("is_coming_soon") is not True
            and isinstance(visible_release, dict) and visible_release.get("coming_soon") is False):
        store_item = deepcopy(item)
        store_item["release"]["is_coming_soon"] = False
    detail = parse_store_release_detail(store_item, today=now.astimezone(taipei).date())
    if not isinstance(details.get("release_date"), dict):
        return None, "uncertain_taiwan_store_date"
    visible_raw = str(details["release_date"].get("date") or "").strip()
    chinese_date = regex_module.fullmatch(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", visible_raw)
    if chinese_date:
        visible_raw = "-".join((chinese_date[1], chinese_date[2].zfill(2), chinese_date[3].zfill(2)))
    visible = parse_release_window(visible_raw)
    if visible.precision != "day" or visible.start is None or visible.end != visible.start:
        return None, "uncertain_taiwan_store_date"
    if detail.get("exact") is not True:
        # A released TW listing with an exact day can disagree with Browse's
        # future instant. Keep the genuine instant; never invent date_full in
        # the Browse response or replace the timestamp with the display day.
        raw_stamp = release.get("steam_release_date") if isinstance(release, dict) else None
        if (not isinstance(visible_release, dict) or visible_release.get("coming_soon") is not False
                or visible.start > now.astimezone(taipei).date()
                or isinstance(raw_stamp, bool) or not isinstance(raw_stamp, (int, float, str))):
            return None, "uncertain_steam_date"
        try:
            instant = datetime_type.fromtimestamp(int(raw_stamp), timezone_type.utc)
        except (ValueError, TypeError, OverflowError, OSError):
            return None, "uncertain_steam_date"
        detail = {"release_time_utc": stamp(instant),
                  "release_display_provider": "Steam IStoreBrowseService/GetItems",
                  "release_date_basis": "steam_store_browse_release_timestamp"}
    normalized = resolve_store_release_day(visible.start.isoformat(), detail.get("release_time_utc"),
                                          allow_taiwan_store_authority=True)
    if normalized is None:
        return None, "steam_date_conflict"
    day = normalized["release_start"]
    timestamp_day = aware_time(detail["release_time_utc"]).astimezone(taipei).date().isoformat()
    store_authority = normalized["release_date_normalization"] == tw_store_date_authority
    today = now.astimezone(taipei).date()
    taipei_day = datetime_type.fromisoformat(day).date()
    if (appid not in OWNER_REQUESTED
            and not today - timedelta_type(days=30) <= taipei_day <= today + timedelta_type(days=365)):
        return None, "outside_new_game_window"
    if followers is not None and (
        type(followers) is not int or followers < 0 or aware_time(checked_at) is None
    ):
        return None, "official_followers_unavailable"
    if followers is None and checked_at is not None:
        return None, "official_followers_unavailable"
    candidate = {
        "appid": appid, "name": item.get("name") or details.get("name") or f"Steam App {appid}",
        "name_en": item.get("name") or details.get("name") or f"Steam App {appid}",
        "release_raw": day, "release_start": day, "release_end": day,
        "release_precision": "day", "release_display_precision": "date_full",
        "release_display_provider": tw_store_date_provider if store_authority else detail["release_display_provider"],
        "release_date_basis": detail["release_date_basis"],
        "release_date_timezone": "Asia/Taipei", "release_time_utc": detail["release_time_utc"],
        "release_time_source": detail["release_display_provider"],
        "release_timestamp_taipei_date": timestamp_day, "release_date_conflict": day != timestamp_day,
        "release_store_date": normalized["release_store_date"],
        "release_date_normalization": normalized["release_date_normalization"],
        "release_date_verified_at": stamp(now), "post_followers_store_verified": True,
        "post_followers_store_verified_at": stamp(now),
        "followers": followers, "follower_checked_at": checked_at,
        "follower_source": "Steam Community XML memberCount" if followers is not None else None,
        "official_ge5000": followers is not None and followers >= 5000,
        "sexual_content_screened": True, "steam_type": "game",
        **({"content_details": details} if 4 in (set(descriptors) | set(item.get("content_descriptorids") or [])) else {}),
        "content_descriptorids": sorted(set(descriptors) | set(item.get("content_descriptorids") or [])),
        "store_url": f"https://store.steampowered.com/app/{appid}/",
        "community_url": f"https://steamcommunity.com/app/{appid}/",
        "twitch_admission": proof,
    }
    return (candidate, "accepted") if is_twitch_qualified(candidate) else (None, "invalid_admission")


def cached_follower(
    appid: int, documents: list[dict], now: datetime, *, aware_time,
) -> tuple[int, str] | None:
    choices = []
    for doc in documents:
        rows = doc.get("games") or doc.get("official_results") or doc.get("verified") or {}
        if not isinstance(rows, dict):
            continue
        row = rows.get(str(appid))
        if not isinstance(row, dict):
            continue
        count = row.get("followers", row.get("official_followers"))
        checked = row.get("checked_at") or row.get("official_checked_at_taipei")
        clock = aware_time(checked)
        if type(count) is int and count >= 0 and clock is not None and clock <= now:
            choices.append((clock, count, checked))
    if not choices:
        return None
    _, count, checked = max(choices, key=lambda x: x[0])
    return count, checked


def signature(row: dict, *, json_module=json, hashlib_module=hashlib) -> str:
    value = [row["appid"], row["followers"], row["release_start"], row["twitch_admission"]]
    return hashlib_module.sha256(json_module.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity_signature(proof: dict, *, json_module=json, hashlib_module=hashlib) -> str:
    identity = {key: value for key, value in proof.items()
                if key not in {"source_frontend_commit", "source_database_revision", "source_database_generation", "source_database_namespace"}}
    return hashlib_module.sha256(json_module.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def follower_candidate(probe: dict, *, deepcopy=deepcopy) -> dict:
    """Store the metadata evidence without turning the probe's zero into a count."""
    metadata = deepcopy(probe)
    for key in ("followers", "follower_checked_at", "follower_source", "official_ge5000"):
        metadata.pop(key, None)
    return {
        "appid": metadata["appid"], "name": metadata["name"],
        "release_date": metadata["release_start"], "steam_url": metadata["store_url"],
        "group_id64": None, "queue_source": "twitch_steam_discovery",
        "twitch_admission": deepcopy(metadata["twitch_admission"]),
        "steam_candidate": metadata,
    }


def retained_follower_candidate(
    appid: int, proof: dict, prior: dict, now: datetime, blocked: set[int], *,
    decimal_id, normalize_twitch_admission, identity_signature, is_disallowed,
    aware_time, stamp, is_twitch_qualified, follower_candidate, taipei,
    datetime_type=datetime, timedelta_type=timedelta, deepcopy=deepcopy,
) -> dict | None:
    """Keep a verified pending row through temporary metadata failures only."""
    candidate = prior.get("follower_candidate")
    if (prior.get("status") == "excluded" or prior.get("reason") in {
            "adult_content", "not_a_steam_game", "outside_new_game_window",
            "uncertain_steam_date", "uncertain_taiwan_store_date", "steam_date_conflict",
            "steam_identity_mismatch", "invalid_admission",
        } or not isinstance(candidate, dict)
            or candidate.get("queue_source") != "twitch_steam_discovery"
            or decimal_id(candidate.get("appid")) != str(appid)
            or not isinstance(candidate.get("steam_candidate"), dict)):
        return None
    metadata = deepcopy(candidate["steam_candidate"])
    stored_proof = normalize_twitch_admission(candidate.get("twitch_admission"), appid)
    metadata_proof = normalize_twitch_admission(metadata.get("twitch_admission"), appid)
    if (stored_proof is None or metadata_proof is None
            or identity_signature(stored_proof) != identity_signature(proof)
            or identity_signature(metadata_proof) != identity_signature(proof)
            or decimal_id(metadata.get("appid")) != str(appid)
            or candidate.get("release_date") != metadata.get("release_start")
            or candidate.get("steam_url") != f"https://store.steampowered.com/app/{appid}/"
            or metadata.get("store_url") != candidate["steam_url"]
            or is_disallowed(metadata, blocked)):
        return None
    verified_at = aware_time(metadata.get("release_date_verified_at"))
    release_at = aware_time(metadata.get("release_time_utc"))
    if verified_at is None or verified_at > now or release_at is None:
        return None
    try:
        day = datetime_type.fromisoformat(metadata["release_start"]).date()
    except (KeyError, TypeError, ValueError):
        return None
    today = now.astimezone(taipei).date()
    if appid not in OWNER_REQUESTED and not today - timedelta_type(days=30) <= day <= today + timedelta_type(days=365):
        return None
    # Reuse the exact metadata gate, supplying a placeholder only in memory.
    metadata.update(twitch_admission=proof, followers=0, follower_checked_at=stamp(verified_at))
    if not is_twitch_qualified(metadata):
        return None
    return follower_candidate(metadata)


def _ended_fields(now: datetime, version: int, *, stamp) -> dict:
    return {"status": "ended", "updated_at": stamp(now), "validation_version": version,
            "retry_at": None, "retry_attempts": 0, "rate_limit_attempts": 0,
            "rate_limit_stage": None, "retry_source": None, "retry_after": None,
            "follower_candidate": None}


def twitch_tracking_ended(proof: dict, tracking: dict) -> str | None:
    """Twitch's reason when it will not admit this game again, else None."""
    entry = (tracking.get("games") or {}).get(str(proof["twitch_game_id"]))
    source = ((entry.get("tracking_sources") or {}).get("twitch_new")
              if isinstance(entry, dict) else None)
    if not isinstance(source, dict):
        return None
    status = source.get("status")
    if status == "excluded" or (status == "expired"
                                and source.get("status_reason") not in AWAITING_TWITCH_REASONS):
        return str(source.get("status_reason") or status)
    return None


def still_linked(appid: int, proof: dict, discovery: dict, *, decimal_id) -> bool:
    """The Twitch category still maps to this Steam page through the same IGDB game."""
    row = (discovery.get("games") or {}).get(str(proof["twitch_game_id"]))
    return (isinstance(row, dict) and row.get("status") == "matched"
            and decimal_id(row.get("igdb_id")) == decimal_id(proof["igdb_id"])
            and str(appid) in {decimal_id(aid) for aid in row.get("steam_appids") or []})


def stored_rechecks(
    previous: dict, active: set[int], tracking: dict, discovery: dict, now: datetime, *,
    recheck: set[int], version: int, decimal_id, normalize_twitch_admission, aware_time, stamp,
) -> tuple[list[tuple[int, dict]], dict]:
    """Pending rows Twitch is not tracking now, with the proof stored when Twitch admitted them.

    A Taiwan-unavailable row is looked at once a day, an explicitly requested
    row and a row left by an older validation version once; a row whose Twitch
    tracking has ended is closed with its reason instead of waiting forever.
    The owner's backfills (OWNER_REQUESTED) are looked at, ended or not, until
    accepted, each time their retry time has come.
    A game listed for its demo (demo_listing) is listed already, so like a
    listed game with a day it no longer depends on Twitch: it is looked at once
    a day for its day, also after Twitch stops tracking it or its Twitch link
    changes, so its listing never goes stale.
    """
    work, endings = [], {}
    for aid, prior in previous.items():
        appid = decimal_id(aid)
        backfill = appid is not None and int(appid) in OWNER_REQUESTED
        listed = (isinstance(prior, dict) and prior.get("status") == "accepted"
                  and isinstance(prior.get("demo_listing"), dict))
        if (appid is None or int(appid) in active or not isinstance(prior, dict)
                or (prior.get("status") not in ({"pending", "ended"} if backfill else {"pending"}) and not listed)):
            continue
        proof = normalize_twitch_admission(prior.get("twitch_admission"), appid)
        if proof is None:
            continue
        appid = int(appid)
        if listed:
            # Listed for its demo: looked at daily for its day, linked to Twitch or not.
            due = aware_time(prior.get("retry_at"))
            if due is None or due <= now:
                work.append((appid, proof))
            continue
        linked = still_linked(appid, proof, discovery, decimal_id=decimal_id)
        if backfill:
            due = aware_time(prior.get("retry_at"))
            if linked and (due is None or due <= now):
                work.append((appid, proof))
            continue
        if prior.get("reason") == TAIWAN_UNAVAILABLE:
            due = aware_time(prior.get("retry_at"))
            if linked and (due is None or due <= now):
                work.append((appid, proof))
            continue
        if appid in recheck:
            if linked:
                work.append((appid, proof))
            continue
        ended = twitch_tracking_ended(proof, tracking)
        if ended is not None:
            # Keep what it was waiting for, so a later rule can still find it.
            endings[str(appid)] = {**_ended_fields(now, version, stamp=stamp),
                                   "reason": TWITCH_ENDED, "twitch_status_reason": ended,
                                   "waiting_reason": prior.get("reason"), "note": TWITCH_ENDED_NOTE}
        elif prior.get("validation_version") != version and linked:
            work.append((appid, proof))
    return sorted(work, key=lambda pair: pair[0]), endings


def region_available(item: object, appid: int, *, decimal_id) -> bool:
    return (isinstance(item, dict) and decimal_id(item.get("appid")) == str(appid)
            and item.get("success") in (1, True) and item.get("visible") is not False)


def release_outside_taiwan(
    other: dict, proof: dict, tracking: dict, now: datetime, *,
    parse_store_release_detail, aware_time, taipei, prior: dict | None = None,
):
    """The release day from the other region's Store, else IGDB's exact day.

    When neither answers now (Twitch stopped tracking the game, so its IGDB day
    is gone), the day seen and stored on an earlier look is kept.
    """
    detail = parse_store_release_detail(other, today=now.astimezone(taipei).date())
    if detail.get("exact") is True and detail.get("release_start"):
        return datetime.fromisoformat(detail["release_start"]).date(), f"steam_store_{OTHER_REGION.lower()}"
    entry = (tracking.get("games") or {}).get(str(proof["twitch_game_id"]))
    source = ((entry.get("tracking_sources") or {}).get("twitch_new")
              if isinstance(entry, dict) else None) or {}
    released = aware_time(source.get("release_at"))
    if (released is not None and source.get("release_source") == "igdb_first_release_date"
            and source.get("release_precision") == "day"):
        return released.astimezone(timezone.utc).date(), "igdb_first_release_date"
    stored = (prior or {}).get("release_outside_taiwan")
    if isinstance(stored, str):
        try:
            return date.fromisoformat(stored), (prior or {}).get("release_outside_taiwan_basis")
        except ValueError:
            pass
    return None, None


def taiwan_unavailable(
    appid: int, proof: dict, taiwan: dict, other: dict, prior: dict, tracking: dict,
    now: datetime, observed: datetime, *, version: int, decimal_id,
    parse_store_release_detail, aware_time, stamp, taipei,
    timedelta_type=timedelta,
) -> dict | None:
    """State for a Steam page Taiwan cannot buy, or None when no region answers either.

    It is looked at once a day; a month after its release it stops, marked as
    released for over a month without a Taiwan release.
    """
    if not region_available(other, appid, decimal_id=decimal_id):
        return None
    day, basis = release_outside_taiwan(other, proof, tracking, now,
                                        parse_store_release_detail=parse_store_release_detail,
                                        aware_time=aware_time, taipei=taipei, prior=prior)
    evidence = {
        "taiwan_unavailable_since": prior.get("taiwan_unavailable_since") or stamp(now),
        # Steam spells the flag "unvailable"; accept the corrected spelling too.
        "taiwan_country_restricted": (isinstance(taiwan, dict) and True in (
            taiwan.get("unvailable_for_country_restriction"),
            taiwan.get("unavailable_for_country_restriction"))),
        "available_region": OTHER_REGION,
        "release_outside_taiwan": day.isoformat() if day else None,
        "release_outside_taiwan_basis": basis,
    }
    today = now.astimezone(taipei).date()
    if day is not None and today >= day + timedelta_type(days=TAIWAN_UNAVAILABLE_DAYS):
        return {**_ended_fields(now, version, stamp=stamp), **evidence,
                "reason": TAIWAN_ENDED, "note": TAIWAN_ENDED_NOTE}
    return {**evidence, "status": "pending", "reason": TAIWAN_UNAVAILABLE, "note": TAIWAN_UNAVAILABLE_NOTE,
            "retry_at": stamp(observed + timedelta_type(hours=TAIWAN_RECHECK_HOURS)),
            "retry_attempts": 0, "retry_source": "taiwan_daily_recheck",
            "rate_limit_stage": None, "rate_limit_attempts": 0, "retry_after": None,
            "follower_candidate": None}
