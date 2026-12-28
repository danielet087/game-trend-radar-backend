"""Bounded hourly official Followers batch, driven by explicit ports."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Callable

from radar_core.jobs import JobResult, JobStatus
from radar_backend.domain.official_queue import (
    TAIPEI, FollowerOutcome, queue_checked_numeric as checked_numeric, valid_group_id64,
    official_result_completes_candidate,
)
from radar_backend.domain.store_fact_releases import apply_store_fact_releases
from radar_backend.state.official_followers import DAILY_REQUESTS_FIELD, PRIMARY_IDENTITY


COOLDOWN_GRACE = timedelta(minutes=3)
# Written only when Steam moved a release: the workflow then publishes the catalog.
RELEASE_CHANGES = "store-fact-releases.json"


def daily_requests_used(checkpoint, day):
    """Official requests this job already sent on one Taipei date."""
    record = checkpoint.get(DAILY_REQUESTS_FIELD)
    if record is None or not isinstance(record, dict) or record.get("date") != day:
        return 0
    if not checked_numeric(record.get("requests")):
        raise ValueError("Malformed official daily request counter")
    return record["requests"]


@dataclass(frozen=True)
class OfficialPaths:
    frozen: Path
    eligible: Path
    prefilter: Path
    official_cache: Path
    original_official: Path
    checkpoint: Path
    master: Path
    output: Path
    cohort: str


@dataclass(frozen=True)
class OfficialBatchServices:
    read: Callable
    save: Callable
    exists: Callable
    clock: Callable
    monotonic: Callable
    sleep: Callable
    session_factory: Callable
    make_queue: Callable
    git_push: Callable
    reverify_pending_store_dates: Callable
    retry_pending_content_dispatches: Callable
    verify_store_date_for_result: Callable
    upsert_qualified_master: Callable
    dispatch_content_event: Callable
    follower_client_factory: Callable
    follower_cache_factory: Callable
    cooldown_factory: Callable
    begin_persistence: Callable | None = None
    # The content backend's saved Store facts; no Steam request.
    store_facts: Callable | None = None
    # Games the owner asked for after launch, with their stored counts; no Steam request.
    owner_backfills: Callable | None = None


def official_job_result(report, *, state_persisted, target_slot=None):
    """Keep an hourly checkpoint distinct from complete current-day coverage."""
    reason = report["stop_reason"]
    source_status = report.get("source_status", {})
    current_source_complete = (
        source_status.get("status") == "current_day_prefilter_complete"
    )
    awaiting_resolution = bool(
        source_status.get("parked_group_xml_appids")
        or report.get("awaiting_group_resolution")
        or report.get("unresolved_candidates")
    )
    collection_complete = (
        type(report.get("remaining_queue")) is int
        and report["remaining_queue"] == 0
        and current_source_complete
        and not awaiting_resolution
    )
    if reason in {"git_checkpoint_failure", "final_git_checkpoint_failure"} or not state_persisted:
        status = JobStatus.FAILED
    elif collection_complete:
        status = JobStatus.COMPLETE
    elif "cooldown" in reason or reason == "first_http_429":
        status = JobStatus.COOLING_DOWN
    else:
        status = JobStatus.PARTIAL
    return JobResult(
        job="official-followers", status=status, reason=reason,
        collection_complete=collection_complete, state_persisted=state_persisted,
        # Saving the master or dispatching content is not a frontend publication.
        published=False, requires_publication=False,
        target_slot=target_slot,
    )


def run_official_batch(args, *, paths: OfficialPaths, services: OfficialBatchServices,
                       skip_cooldown=False, run_id="", target_slot=None):
    started = services.monotonic()
    started_at_taipei = services.clock().isoformat()
    original = services.read(paths.frozen / "source_queue.json")
    oldgroups = services.read(paths.frozen / "source_unresolved.json")
    oldcp = services.read(paths.frozen / "checkpoint.json")
    eligible = services.read(paths.eligible)
    prefilter = services.read(paths.prefilter)
    official_cache = services.read(paths.official_cache)
    other_official = services.read(paths.original_official)

    if services.exists(paths.checkpoint):
        cp = services.read(paths.checkpoint)
        if cp.get("cohort") != paths.cohort:
            raise ValueError("Dynamic cohort checkpoint version mismatch")
    else:
        cp = {
            "version": 1,
            "cohort": paths.cohort,
            "pending_candidates": {},
            "official_results": {},
            "attempt_events": [],
            "next_request_after_taipei": None,
            "rate_limit_count": 0,
            "created_at_taipei": services.clock().isoformat(),
        }
    master = services.read(paths.master) if services.exists(paths.master) else {"version": 1, "games": []}
    if services.begin_persistence is not None:
        services.begin_persistence(cp, master)
    cp.setdefault("content_dispatches", {})
    # A game Steam moved follows within the hour, not once a day (the owner,
    # 2026-12-22, on condition that no schedule is added).
    release_changes = []
    if services.store_facts is not None:
        corrected, release_changes = apply_store_fact_releases(
            master.get("games", []), services.store_facts(), services.clock())
        if release_changes:
            master["games"] = corrected
            services.save(paths.master, master)
            services.save(paths.output / RELEASE_CHANGES, release_changes)
            print("MASTER_STORE_FACT_RELEASE", json.dumps(release_changes, ensure_ascii=False, sort_keys=True), flush=True)
    if services.owner_backfills is not None:
        services.owner_backfills(cp)
    store_rechecks = services.reverify_pending_store_dates(cp, master)
    retried_dispatches = services.retry_pending_content_dispatches(cp)
    if store_rechecks or retried_dispatches:
        services.save(paths.checkpoint, cp)
        services.save(paths.master, master)

    q, source_status = services.make_queue(
        cp, original, oldcp, oldgroups, eligible, prefilter,
        official_cache, other_official
    )
    if "wishlist_rank_status" in source_status:
        print("WISHLIST_RANK_ORDER", json.dumps({
            key: source_status.get(key) for key in (
                "wishlist_rank_status", "wishlist_rank_fetched_at", "wishlist_rank_total",
                "likely_threshold_pending", "wishlist_top_pending", "wishlist_cold_pending",
                "wishlist_top_lt4000_pending", "wishlist_top_lt4000_held",
                "combined_pending_now")}, sort_keys=True), flush=True)
        if source_status["wishlist_rank_status"] != "ok":
            print("WISHLIST_RANK_FALLBACK keeping the previous order, no third-party <4,000 game admitted:",
                  source_status["wishlist_rank_status"], flush=True)
    # Missing group IDs stay in the same queue. Resolve them in the existing
    # workflow before using Community XML; they must not consume XML attempts.
    follower_cache = services.follower_cache_factory(cp, official_cache, oldcp, other_official, prefilter)
    cooldown_store = services.cooldown_factory(cp, oldcp)
    # Manual cooldown overrides keep their single-request behavior unchanged.
    switch_identity = getattr(args, "switch_identity", False)
    switched = (None if skip_cooldown
                else cooldown_store.prepare_identity(services.clock(), switch=switch_identity))
    if switched:
        print("OFFICIAL_IDENTITY_SWITCH", json.dumps({"change": switched, **cp["community_identity"]},
                                                     sort_keys=True), flush=True)
    today = services.clock().astimezone(TAIPEI).date().isoformat()
    workflow_amounts = args.max_requests, getattr(args, "daily_limit", None)
    if getattr(args, "raise_level", False):
        cooldown_store.raise_level(args.max_requests, services.clock())
    per_run, daily_limit = cooldown_store.amounts(*workflow_amounts)
    # Until a one-game test gets a count, a 429 block stays open.
    one_game = skip_cooldown or cooldown_store.open_block() is not None
    run_limit = 1 if one_game else per_run
    used_today = daily_requests_used(cp, today)
    request_limit = run_limit if daily_limit is None else max(0, min(run_limit, daily_limit - used_today))

    def count_request():
        nonlocal used_today
        used_today += 1
        cp[DAILY_REQUESTS_FIELD] = {"date": today, "requests": used_today}

    def stored_today(row):
        return follower_cache.latest(row["appid"], services.clock(), today_only=True,
                                     expected_group=row["group_id64"])

    known_group_queue = [{**row, "group_id64": gid} for row in q
                         if (gid := valid_group_id64(row.get("group_id64"))
                             or follower_cache.group_id(row["appid"])) is not None]
    attempts = []
    consecutive_item_errors = 0
    run_metadata = {"run_id": run_id} if run_id.isdecimal() else {}
    cp["scheduler_batch"] = {
        **run_metadata, "active": True, "status": "preparing",
        "manual_cooldown_override": skip_cooldown,
        "request_limit": per_run, "daily_request_limit": daily_limit,
        "workflow_request_limit": args.max_requests,
        "started_at": started_at_taipei, "last_updated_at": services.clock().isoformat(),
        "requests_this_run": 0, "official_new_this_run": 0, "http_429_this_run": 0,
    }
    stop = "nothing_pending" if not q else "time_budget"
    last_start = None
    client = services.session_factory()
    client.headers["User-Agent"] = "GameTrendRadarOfficialDailyCatchup/1.0"
    follower_client = services.follower_client_factory(
        session=client, clock=services.clock, cooldown=cooldown_store,
    )
    cooldown = cp.get("next_request_after_taipei")
    legacy_cooldown = oldcp.get("next_request_after_taipei")
    previous_deadlines = (cooldown, legacy_cooldown,
                          (cp.get("community_cooldown") or {}).get("retry_at"))
    # The hourly slot reaches this check about two and a half minutes past the
    # hour, while a 15-minute cooldown set late in the previous run often ends a
    # few seconds later. Wait out such a deadline instead of losing the hour.
    waited = False
    if q and not skip_cooldown and known_group_queue:
        now = services.clock()
        left = [until - now for until in (services.cooldown_factory(cp).deadline(),
                                          services.cooldown_factory(oldcp).deadline())
                if until is not None and until > now]
        if left and max(left) <= COOLDOWN_GRACE:
            services.sleep(max(left).total_seconds() + 1)
            waited = True
            print("OFFICIAL_COOLDOWN_WAITED", int(max(left).total_seconds()) + 1, flush=True)
    probe = None
    if (switch_identity and not skip_cooldown and known_group_queue and request_limit > 0
            and cooldown_store.primary_probe_due(services.clock())):
        # One zh-TW request while en-US is active, before en-US's own cooldown
        # check. A success makes zh-TW active for the rest of the run; the loop
        # then reuses the stored count instead of asking again.
        target = next((row for row in known_group_queue if stored_today(row) is None), None)
        if target is not None:
            last_start = services.monotonic()
            probe = follower_client.probe_primary(target["group_id64"])
            cooldown_store.primary_probe_result(probe, services.clock())
            count_request()
            request_limit -= 1
            event = {
                "appid": target["appid"], "when_taipei": services.clock().isoformat(),
                "release_date": target["release_date"], "queue_source": target["queue_source"],
                "http": probe.http, "status": probe.status,
                "community_identity": PRIMARY_IDENTITY, "identity_probe": True,
            }
            if run_id.isdecimal():
                event["github_run_id"] = run_id
            if probe.retry_after:
                event["retry_after_header"] = probe.retry_after[:128]
            if probe.status == "ok":
                event["official_followers"] = probe.followers
                cp["official_results"][str(target["appid"])] = {
                    **target, "group_id64": target["group_id64"],
                    "official_followers": probe.followers, "official_ge5000": probe.followers >= 5000,
                    "official_checked_at_taipei": probe.observed_at.astimezone(TAIPEI).isoformat(),
                    "official_source": "Steam Community XML memberCount",
                }
            attempts.append(event)
            cp["attempt_events"].append(event)
            print("OFFICIAL_IDENTITY_PROBE", json.dumps({
                "appid": target["appid"], "status": probe.status, "http": probe.http,
                "active_identity": cooldown_store.identity(),
                "standby_retry_at": cp["community_identity"].get("standby_retry_at"),
            }, sort_keys=True), flush=True)
            services.save(paths.checkpoint, cp)
    if not q:
        stop = "nothing_pending"
    elif not skip_cooldown and not waited and services.cooldown_factory(cp).blocked(services.clock()):
        stop = "official_429_cooldown_no_request"
    elif not skip_cooldown and not waited and services.cooldown_factory(oldcp).blocked(services.clock()):
        stop = "legacy_official_429_cooldown_no_request"
    elif not known_group_queue:
        stop = "awaiting_group_resolution_no_request"
    elif request_limit <= 0:
        stop = "daily_request_budget"
    else:
        stop = "batch_request_limit"
        # Only Steam's own answer is a test, so a count stored today is passed over.
        rows = [row for row in known_group_queue if stored_today(row) is None] if one_game else known_group_queue
        for row in rows[:request_limit]:
            if services.monotonic() - started >= args.max_seconds - 40:
                stop = "hour_time_budget"
                break
            if last_start is not None:
                delay = args.interval - (services.monotonic() - last_start)
                if delay > 0:
                    if delay >= args.max_seconds - 40 - (services.monotonic() - started):
                        stop = "hour_time_budget"
                        break
                    services.sleep(delay)
            # Pacing also consumes the collection budget. Leave enough time
            # for the bounded HTTP request and final durable checkpoint.
            if services.monotonic() - started >= args.max_seconds - 40:
                stop = "hour_time_budget"
                break
            last_start = services.monotonic()
            aid = row["appid"]
            event = {
                "appid": aid, "when_taipei": services.clock().isoformat(),
                "release_date": row["release_date"],
                "queue_source": row["queue_source"], "http": None,
                "status": "request_started",
            }
            if run_id.isdecimal():
                event["github_run_id"] = run_id
            if skip_cooldown:
                event["manual_cooldown_override"] = True
            cached = stored_today(row)
            if cached is not None:
                outcome = FollowerOutcome("ok", datetime.fromisoformat(cached.checked_at.replace("Z", "+00:00")),
                                          followers=cached.followers)
                event["cache_reused"] = True
            else:
                outcome = follower_client.fetch(row["group_id64"], manual_override=skip_cooldown)
                if outcome.status not in {"cooldown_no_request", "awaiting_group_resolution"}:
                    count_request()
            event.update(status=outcome.status, http=outcome.http)
            # These responses identify an unusable individual group, rather
            # than permission to ignore a shared service cooldown. Keep its
            # failure evidence for next-run rotation and try the next group.
            item_error = (
                outcome.status == "missing_count_or_group_mismatch"
                or (outcome.status == "unexpected_http" and outcome.http in {404, 410})
            )
            consecutive_item_errors = consecutive_item_errors + 1 if item_error else 0
            if item_error:
                event["retry_scope"] = "candidate"
            if outcome.retry_after:
                event["retry_after_header"] = outcome.retry_after[:128]
            if outcome.error_type:
                event["error_type"] = outcome.error_type
            for key in ("content_type", "response_bytes", "response_prefix", "response_message"):
                value = getattr(outcome, key)
                if value is not None:
                    event[key] = value
            if outcome.status == "ok":
                count = outcome.followers
                event["official_followers"] = count
                cp["official_results"][str(aid)] = {
                    **row, "group_id64": row["group_id64"],
                    "official_followers": count, "official_ge5000": count >= 5000,
                    "official_checked_at_taipei": outcome.observed_at.astimezone(TAIPEI).isoformat(),
                    "official_source": "Steam Community XML memberCount",
                }
                # Twitch admissions still use the shared cache-only importer.
                if count >= 5000 and row.get("queue_source") != "twitch_steam_discovery":
                    official = cp["official_results"][str(aid)]
                    exact = services.verify_store_date_for_result(official, client)
                    event["store_date_exact"] = exact
                    event["store_date_status"] = official.get("store_date_status")
                    if exact:
                        event["release_date"] = official["release_date"]
                        services.upsert_qualified_master(master, official)
                        services.save(paths.master, master)
                        event["content_dispatch"] = services.dispatch_content_event(cp, official)
                    else:
                        event["content_dispatch"] = "store_date_not_verified"
            else:
                stop = {
                    "rate_limited": "first_http_429",
                    "access_or_server_error": "http_access_or_server_error",
                    "unexpected_http": "unexpected_http",
                    "missing_count_or_group_mismatch": "invalid_official_xml",
                    "transport_or_xml_error": "transport_or_xml_error",
                    "cooldown_no_request": "official_429_cooldown_no_request",
                }.get(outcome.status, "awaiting_group_resolution_no_request")
                if cp.get("next_request_after_taipei"):
                    event["next_request_after_taipei"] = cp["next_request_after_taipei"]
            attempts.append(event)
            cp["attempt_events"].append(event)
            success_count = len({item["appid"] for item in attempts if item["status"] == "ok"})
            cp["scheduler_batch"].update(
                status="querying", last_updated_at=services.clock().isoformat(),
                last_appid=aid, last_name=row.get("name") or f"Steam App {aid}",
                requests_this_run=sum(not item.get("cache_reused") for item in attempts),
                official_new_this_run=success_count,
                http_429_this_run=sum(item.get("http") == 429 for item in attempts),
            )
            if len(cp["attempt_events"]) > 2000:
                cp["attempt_events"] = cp["attempt_events"][-1500:]
            if len(attempts) <= 4 or len(attempts) % 10 == 0 or event["status"] != "ok":
                print("DAILY_CATCHUP_ITEM", json.dumps({
                    "appid": aid,
                    "status": event["status"],
                    "followers": event.get("official_followers"),
                    "attempted": len(attempts),
                    "successes": success_count,
                    "elapsed_seconds": round(services.monotonic() - started, 2),
                }, ensure_ascii=False), flush=True)
            services.save(paths.checkpoint, cp)
            if success_count and success_count % args.save_every == 0 or event["status"] != "ok":
                if not services.git_push():
                    stop = "git_checkpoint_failure"
                    break
                # A clean rebase can merge another producer's AppIDs. Reload
                # that merged state before the next in-memory save.
                latest_checkpoint, latest_master = services.read(paths.checkpoint), services.read(paths.master)
                cp.clear()
                cp.update(latest_checkpoint)
                master.clear()
                master.update(latest_master)
            if event["status"] != "ok" and not item_error:
                break
            if consecutive_item_errors >= 3:
                # Repeated malformed groups can also indicate a service-side
                # change. Bound the diagnostic batch instead of hammering it.
                stop = "consecutive_item_errors"
                break

        else:
            if any(item.get("retry_scope") == "candidate" for item in attempts) and not skip_cooldown:
                stop = "item_errors_pending_retry"

    successful = len({item["appid"] for item in attempts if item["status"] == "ok"})
    # Concurrent producers can add results during a checkpoint reload. They
    # reduce the remaining queue but never count as this worker's observations.
    pending_left = sum(not official_result_completes_candidate(
        row, cp["official_results"].get(str(row["appid"])),
    ) for row in q)
    report = {
        "source_status": source_status,
        "start_taipei": started_at_taipei,
        "finish_taipei": services.clock().isoformat(),
        "stop_reason": stop,
        "elapsed_seconds": round(services.monotonic() - started, 2),
        "request_limit": run_limit,
        "manual_cooldown_override": skip_cooldown,
        "request_interval_seconds": args.interval,
        "requests_this_run": sum(not item.get("cache_reused") for item in attempts),
        "official_new_this_run": successful,
        "store_date_rechecks_before_followers": store_rechecks,
        "store_fact_release_changes": len(release_changes),
        "new_ge5000_this_run": sum(item.get("official_followers", -1) >= 5000
                                   for item in attempts if item["status"] == "ok"),
        "completed_legacy": len(oldcp["official_results"]),
        "completed_dynamic": len(cp["official_results"]),
        "combined_official_completed": len(oldcp["official_results"]) + len(cp["official_results"]),
        "remaining_queue": pending_left,
        "awaiting_group_resolution": len(q) - len(known_group_queue),
        "http_429_this_run": sum(e["http"] == 429 for e in attempts),
        "candidate_errors_this_run": sum(e.get("retry_scope") == "candidate" for e in attempts),
        "twitch_priority_pending": source_status.get("twitch_priority_pending", 0),
        "twitch_official_success_this_run": sum(e.get("queue_source") == "twitch_steam_discovery"
                                                and e["status"] == "ok" for e in attempts),
        "next_request_after_taipei": cp.get("next_request_after_taipei"),
        "daily_request_limit": daily_limit,
        "daily_requests_used": used_today,
        "community_identity": cooldown_store.identity(),
        "identity_probe": probe.status if probe is not None else None,
        "production_cache_modified": False,
        "github_actions_hourly_schedule": "03:00-23:00 Asia/Taipei",
    }
    # A 429 in this run lowered the level: the next runs ask less.
    per_run, daily_limit = cooldown_store.amounts(*workflow_amounts)
    cp["scheduler_batch"].update(
        request_limit=per_run, daily_request_limit=daily_limit,
        active=False, status="finished", last_updated_at=report["finish_taipei"],
        finished_at=report["finish_taipei"], stop_reason=stop,
        requests_this_run=report["requests_this_run"], official_new_this_run=successful,
        http_429_this_run=report["http_429_this_run"],
    )
    services.save(paths.checkpoint, cp)
    services.save(paths.master, master)
    services.save(paths.output / "report.json", report)
    services.save(paths.output / "attempts.json", attempts)
    state_persisted = services.git_push()
    if not state_persisted:
        report["stop_reason"] = "final_git_checkpoint_failure"
        cp["scheduler_batch"]["stop_reason"] = report["stop_reason"]
        services.save(paths.checkpoint, cp)
    job_result = official_job_result(report, state_persisted=state_persisted, target_slot=target_slot)
    report["job_result"] = job_result.to_dict()
    services.save(paths.output / "report.json", report)
    print("DAILY_CATCHUP_FINAL", json.dumps(report, ensure_ascii=False, sort_keys=True), flush=True)
    return job_result
