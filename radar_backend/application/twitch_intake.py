"""Frozen Twitch-to-Steam intake coordinated through explicit external ports."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

STORE_BROWSE = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
APPDETAILS = "https://store.steampowered.com/api/appdetails"
# Fields that explain one particular state; a later state clears them.
NOTE_FIELDS = ("note", "twitch_status_reason", "waiting_reason", "taiwan_unavailable_since",
               "taiwan_country_restricted", "available_region", "release_outside_taiwan",
               "release_outside_taiwan_basis", "demo_listing")
# Reasons a Steam request failed for now, not what Steam says about the game.
TRANSIENT_REASONS = ("steam_store_unavailable", "steam_type_unavailable", "steam_content_descriptors_unavailable")


def collect(frontend: Path, commit: str, master: dict, previous: dict, *,
            session=None, now: datetime | None = None, max_seconds: int = 900,
            caches: list[dict] | None = None, monotonic, sleep,
            blocked: set[int] | None = None, clock,
            session_factory, read_json, validate_snapshot, excluded_appids,
            retained_follower_candidate, is_twitch_qualified, signature,
            cached_follower, aware_time, identity_signature, build_candidate,
            follower_candidate, stamp, request, rate_limit_policy,
            transient_retry_policy, request_exception, rate_limited_type,
            store_browse=STORE_BROWSE, appdetails=APPDETAILS,
            state_validation_version=4, datetime_type=datetime,
            timezone_type=timezone, timedelta_type=timedelta,
            json_module=json, deepcopy_fn=deepcopy,
            recheck=(), stored_rechecks=None, taiwan_unavailable=None,
            other_region="US", backfill_notes=None, demo_listing=None,
            demo_recheck_hours=24, demo_held_notes=None) -> dict:
    """One bounded intake pass over Twitch's current games and the stored rows it may recheck.

    ``recheck`` names AppIDs to look at now even while Twitch is not tracking
    them (an owner's early recheck). Without the ``stored_rechecks`` and
    ``taiwan_unavailable`` ports only Twitch's current games are processed and
    a Taiwan Store failure stays a temporary error. ``backfill_notes`` gives the
    note an owner's backfill is accepted with.

    ``demo_listing(appid, item, details, now)`` lists a game whose Taiwan page
    has no exact day but whose free demo is out (2026-12-07, the owner): the
    state is accepted with its listing and no master row, and it is looked at
    again every ``demo_recheck_hours``. A failed request keeps the listing;
    only Steam's own answer changes it. ``demo_held_notes`` names games the
    owner keeps out of that rule, with why.
    """
    now = now or clock()
    session = session or session_factory()
    session.headers.update({"User-Agent": "GameTrendRadarTwitchSteamImport/1.0"})
    discovery = read_json(frontend / "data/twitch_steam_discovery.json")
    tracking = read_json(frontend / "data/twitch_tracking.json")
    catalog = read_json(frontend / "data/steam_upcoming.json")
    candidates = validate_snapshot(discovery, tracking, catalog, commit, now)
    by_id = {int(row["appid"]): row for row in master["games"]}
    blocked = excluded_appids() if blocked is None else blocked
    provenance = commit if isinstance(commit, dict) else {"source_frontend_commit": commit}
    batch = {"schema_version": 1, "generated_at": stamp(now), **provenance,
             "records": [], "state_updates": {}, "cooldown_updates": {}, "stop_reason": "complete",
             "active_twitch_appids": [appid for appid, _ in candidates]}
    recheck = {int(aid) for aid in recheck}
    stored, endings = ([], {}) if stored_rechecks is None else stored_rechecks(
        previous.get("games") or {}, {appid for appid, _ in candidates}, tracking, discovery, now,
        recheck=recheck, version=state_validation_version)
    # Rows Twitch no longer tracks are closed without a request; stored rows
    # are looked at after Twitch's current games and never join its queue.
    batch["state_updates"].update(deepcopy_fn(endings))
    forced = recheck | {appid for appid, _ in stored}
    queued = {}
    # Seed all active rows before bounded processing. A deadline or global
    # metadata cooldown must not drop candidates that were already verified.
    for appid, proof in candidates:
        retained = retained_follower_candidate(
            appid, proof, (previous.get("games") or {}).get(str(appid), {}), now, blocked,
        )
        if retained is not None:
            queued[appid] = retained
    cooldowns = deepcopy_fn(previous.get("api_cooldowns") or {})
    deadline = monotonic() + max_seconds
    last_metadata_start = float("-inf")
    def get(url: str, *, params: dict):
        nonlocal last_metadata_start
        delay = max(0, 1.5 - (monotonic() - last_metadata_start))
        if delay:
            sleep(min(delay, max(0, deadline - monotonic())))
        last_metadata_start = monotonic()
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RuntimeError("deadline")
        stage = "steam_store_browse" if url == store_browse else "steam_appdetails"
        response = request(session, url, params=params, timeout=min(25, remaining),
                           clock=clock, prior_cooldown=cooldowns.get(stage))
        prior_cooldown = cooldowns.get(stage) or {}
        if prior_cooldown.get("attempts"):
            recovered_at = stamp(clock())
            cooldowns[stage] = {**prior_cooldown, "attempts": 0,
                                "updated_at": recovered_at, "last_success_at": recovered_at}
            batch["cooldown_updates"][stage] = deepcopy_fn(cooldowns[stage])
        return response
    for appid, proof in [*candidates, *stored]:
        if monotonic() >= deadline:
            batch["stop_reason"] = "deadline"
            break
        prior = (previous.get("games") or {}).get(str(appid), {})
        # A note or Taiwan evidence describes only the state that wrote it.
        stale = {key: None for key in NOTE_FIELDS if prior.get(key) is not None}
        record = by_id.get(appid)
        count = (cached_follower(appid, caches or [], now)
                 if isinstance(record, dict) and record.get("followers") is None else None)
        # Persistent membership outlives Twitch expiry. No Steam fetch is needed
        # on every subsequent import; the normal content reconciler owns refresh.
        if (isinstance(record, dict) and is_twitch_qualified(record)
                and not (record.get("followers") is None and count is not None)):
            queued.pop(appid, None)
            content_signature = signature(record)
            if (prior.get("status") == "accepted" and prior.get("retry_at") is None
                    and not prior.get("retry_attempts") and not prior.get("rate_limit_stage")
                    and not prior.get("rate_limit_attempts") and not prior.get("retry_source")
                    and prior.get("validation_version") == state_validation_version
                    and prior.get("content_signature") == content_signature
                    and prior.get("twitch_admission") == record["twitch_admission"]
                    and not prior.get("follower_candidate")):
                continue
            batch["state_updates"][str(appid)] = {
                "status": "accepted", "updated_at": stamp(now),
                "validation_version": state_validation_version,
                "twitch_admission": record["twitch_admission"],
                "content_signature": content_signature, "reason": "steam_verified",
                "retry_at": None, "retry_attempts": 0, "rate_limit_attempts": 0,
                "rate_limit_stage": None, "retry_source": None, "retry_after": None,
                "follower_candidate": None, **stale,
            }
            continue
        count = count or cached_follower(appid, caches or [], now)
        if count is None and isinstance(record, dict):
            count = cached_follower(appid, [{"games": {str(appid): {
                "followers": record.get("followers"), "checked_at": record.get("follower_checked_at"),
            }}}], now)
        retry_at = aware_time(prior.get("retry_at"))
        prior_proof = prior.get("twitch_admission")
        # Every waiting row an older version left is judged again once (2026-12-07).
        parser_migration = (bool(prior) and prior.get("validation_version") != state_validation_version
                            and prior.get("status", "pending") == "pending")
        if (not parser_migration and appid not in forced
                and retry_at is not None and retry_at > clock() and isinstance(prior_proof, dict)
                and identity_signature(prior_proof) == identity_signature(proof)):
            continue
        state = {"status": "pending", "updated_at": stamp(now), "twitch_admission": proof,
                 "validation_version": state_validation_version,
                 "follower_candidate": deepcopy_fn(queued.get(appid)), **stale}
        batch["state_updates"][str(appid)] = state
        # A listed demo game stays listed through a failed request (Steam did not say otherwise).
        listed_before = (deepcopy_fn(prior["demo_listing"]) if prior.get("status") == "accepted"
                         and isinstance(prior.get("demo_listing"), dict) else None)

        def keep_listing():
            if listed_before is not None:
                state.update(status="accepted", demo_listing=deepcopy_fn(listed_before), follower_candidate=None)
                queued.pop(appid, None)
        metadata_blocked = next((stage for stage in ("steam_store_browse", "steam_appdetails")
            if aware_time((cooldowns.get(stage) or {}).get("retry_at")) is not None
            and aware_time(cooldowns[stage]["retry_at"]) > clock()), None)
        if metadata_blocked is not None:
            cooldown = cooldowns[metadata_blocked]
            state.update(reason="metadata_cooldown", rate_limit_stage=metadata_blocked,
                         retry_at=cooldown["retry_at"], retry_source=cooldown.get("retry_source"),
                         retry_after=cooldown.get("retry_after"), retry_attempts=0,
                         rate_limit_attempts=cooldown.get("attempts", 0))
            keep_listing()
            batch["stop_reason"] = "steam_metadata_cooldown"
            break
        try:
            payload = {"ids": [{"appid": appid}], "context": {
                "country_code": "TW", "language": "english", "steam_realm": 1,
            }, "data_request": {"include_release": True, "include_basic_info": True,
                                "include_tag_count": 20}}
            data = get(store_browse, params={"input_json": json_module.dumps(payload)}).json()
            items = (data.get("response") or {}).get("store_items") or []
            item = next((x for x in items if isinstance(x, dict) and x.get("appid") == appid), {})
            data = get(appdetails, params={"appids": appid, "cc": "TW", "l": "tchinese"}).json()
            envelope = data.get(str(appid)) or {}
            details = envelope.get("data") if envelope.get("success") is True else {}
            # Verify all metadata gates before adding work to the shared queue.
            probe, reason = build_candidate(appid, proof, item, details, 0, stamp(now), now, blocked)
            if probe is None and reason == "steam_store_unavailable" and taiwan_unavailable is not None:
                # Readable in another region means Taiwan cannot buy it, not a temporary error.
                payload["context"]["country_code"] = other_region
                data = get(store_browse, params={"input_json": json_module.dumps(payload)}).json()
                items = (data.get("response") or {}).get("store_items") or []
                other = next((x for x in items if isinstance(x, dict) and x.get("appid") == appid), {})
                outcome = taiwan_unavailable(appid, proof, item, other, prior, tracking, now, clock())
                if outcome is not None:
                    state.update(outcome)
                    queued.pop(appid, None)
                    continue
            if probe is None and reason == "uncertain_taiwan_store_date" and demo_listing is not None:
                # No exact day: a released free demo still lists it (no master row, rechecked daily).
                listed, why = demo_listing(appid, item, details, now)
                if listed is not None:
                    queued.pop(appid, None)
                    state.update(status="accepted", reason=why, demo_listing=listed, follower_candidate=None,
                                 retry_at=stamp(clock() + timedelta_type(hours=demo_recheck_hours)),
                                 retry_attempts=0, rate_limit_attempts=0, rate_limit_stage=None,
                                 retry_source="steam_demo_daily_recheck", retry_after=None)
                    continue
                if why == "outside_new_game_window":
                    reason = why
                elif why == "owner_held" and appid in (demo_held_notes or {}):
                    state["note"] = demo_held_notes[appid]
            if probe is None:
                excluded = reason in {"adult_content", "not_a_steam_game", "outside_new_game_window"}
                retry = (transient_retry_policy(prior, clock()) if reason in {
                    "steam_store_unavailable", "steam_type_unavailable", "steam_content_descriptors_unavailable",
                } else {"retry_at": stamp(clock() + timedelta_type(hours=24))})
                state.update(reason=reason, **retry, status="excluded" if excluded else "pending",
                             rate_limit_stage=None, rate_limit_attempts=0, retry_after=None)
                if reason not in TRANSIENT_REASONS:
                    queued.pop(appid, None)
                    state["follower_candidate"] = None
                else:
                    keep_listing()
                continue
            # Twitch is an independent admission source. Missing Community
            # groups/counts cannot block a verified identity/date/content chain.
            row, reason = build_candidate(appid, proof, item, details,
                                          *(count or (None, None)), now, blocked)
            if row is None:
                state.update(reason=reason, **transient_retry_policy(prior, clock()),
                             rate_limit_stage=None, rate_limit_attempts=0, retry_after=None)
                keep_listing()
                continue
            batch["records"].append(row)
            queued.pop(appid, None)
            state.update(status="accepted", reason="twitch_verified" if count is None else "steam_verified",
                         content_signature=signature(row),
                         followers=row["followers"], follower_checked_at=row["follower_checked_at"],
                         retry_at=None, retry_attempts=0, rate_limit_attempts=0,
                         rate_limit_stage=None, retry_source=None, retry_after=None)
            state["follower_candidate"] = None
            if appid in (backfill_notes or {}):
                state["note"] = backfill_notes[appid]
        except (request_exception, ValueError, TypeError, RuntimeError) as exc:
            state.update(reason=type(exc).__name__, **transient_retry_policy(prior, clock()),
                         rate_limit_stage=None, rate_limit_attempts=0, retry_after=None)
            keep_listing()
            if isinstance(exc, rate_limited_type):
                policy = exc.policy or rate_limit_policy(exc.stage, str(exc.retry_seconds), clock())
                state.update(rate_limit_stage=exc.stage, retry_at=policy["retry_at"],
                             retry_attempts=0, rate_limit_attempts=policy["attempts"],
                             retry_source=policy["retry_source"], retry_after=policy["retry_after"],
                             updated_at=policy["observed_at"])
                cooldown = {**policy, "updated_at": policy["observed_at"]}
                cooldowns[exc.stage] = cooldown
                batch["cooldown_updates"][exc.stage] = cooldown
                batch["stop_reason"] = "steam_rate_limited"
                break
    batch["follower_candidates"] = [queued[appid] for appid in sorted(queued)]
    return batch


def dispatch(master: dict, state: dict, *, token: str, target: str,
             session=None, now: datetime | None = None, max_seconds: int = 600,
             monotonic, session_factory, clock, is_twitch_qualified, signature,
             stamp, request_exception, environ_get) -> dict:
    session = session or session_factory()
    now = now or clock()
    batch = {"schema_version": 1, "generated_at": stamp(now), "records": [],
             "state_updates": {}, "stop_reason": "complete"}
    deadline = monotonic() + max_seconds
    by_id = {str(row["appid"]): row for row in master["games"]}
    for aid, pending in (state.get("games") or {}).items():
        if monotonic() >= deadline:
            batch["stop_reason"] = "deadline"
            break
        row = by_id.get(aid)
        if pending.get("status") != "accepted" or not is_twitch_qualified(row):
            continue
        sig = signature(row)
        previous = pending.get("content_dispatch") or {}
        if previous.get("status") == "dispatched" and previous.get("signature") == sig:
            continue
        receipt = {"status": "pending", "signature": sig, "attempted_at": stamp(now),
                   "target_repository": target, "event_type": "steam_game_twitch_discovered"}
        update = {"status": "accepted", "updated_at": stamp(now),
                  "content_signature": sig, "content_dispatch": receipt}
        batch["state_updates"][aid] = update
        if not token or not target:
            receipt["reason"] = "content_dispatch_not_configured"
            continue
        payload = {"event_type": "steam_game_twitch_discovered", "client_payload": {
            "appid": int(aid), "official_followers": row["followers"],
            "release_date": row["release_start"], "official_checked_at_taipei": row["follower_checked_at"],
            "twitch_admission": row["twitch_admission"], "signature": sig,
            "source_repository": environ_get("GITHUB_REPOSITORY", "danielet087/game-trend-radar-backend"),
        }}
        try:
            response = session.post(f"https://api.github.com/repos/{target}/dispatches", json=payload,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"}, timeout=25)
            receipt["http"] = response.status_code
            receipt["status"] = "dispatched" if response.status_code == 204 else "pending"
        except request_exception as exc:
            receipt["reason"] = type(exc).__name__
    return batch


def apply_queue_batch(master: dict, state: dict, checkpoint: dict, batch: dict, *,
                      apply_batch, aware_time, sync_twitch_queue):
    """Apply the same frozen evidence before reconciling its Followers queue."""
    master, state = apply_batch(master, state, batch)
    now = aware_time(batch.get("generated_at"))
    if "follower_candidates" in batch:
        checkpoint = sync_twitch_queue(checkpoint, batch, now)
    return master, state, checkpoint
