"""Existing official cache and cooldown checkpoint fields.

These stores update the caller's state object; they do not own queues or claim
that an in-memory observation has been committed to Git.
"""
from __future__ import annotations

from datetime import timedelta, timezone
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

from radar_backend.domain.official_queue import (
    FOLLOWER_LEVELS, TAIPEI, OfficialObservation, aware_time, checked_numeric,
    group_to_gid, next_day_first_run, steam_429_cooldown, valid_group_id64,
)
from radar_backend.domain.growth import validated_group_resolution

GROWTH_GROUPS = "official_growth_group_resolutions"
# Steam limits Community XML per request identity (User-Agent, Accept-Language),
# not per runner IP (2026-11-17 probe). en-US has been refused since 2026-11-17
# 09:04. The owner chose on 2026-11-19: zh-TW is the main identity and en-US
# its backup, and on 2026-12-23: a 429 never changes the identity by itself.
# Only a manual run with --switch-identity does: a rate-limited identity hands
# over once the other one's own backoff has passed, and while on en-US that run
# asks zh-TW once, which takes over when it answers. A third identity is never
# tried. The top-level backoff fields always describe the active identity, so
# every existing reader keeps its meaning; community_last_success_at is the
# last answer with either identity.
IDENTITY_FIELD = "community_identity"
PRIMARY_IDENTITY, FALLBACK_IDENTITY = "zh-TW", "en-US"
# Every request before the switch used en-US, so a checkpoint without the
# identity block describes en-US.
LEGACY_IDENTITY = "en-US"
DAILY_REQUESTS_FIELD = "community_daily_requests"
# What a 429 changed: {"per_run": the lowered level or None, "quiet_since":
# running without a 429 since, "blocks": the last 20, newest last}. A block
# stays open, "ended_at" None, until the queue's one-game test gets a count.
LIMIT_FIELD = "community_limit"
FOLLOWER_SOURCE_FIELDS = (
    "official_results", "official_growth_observations", GROWTH_GROUPS,
    "games", "verified", "pending_candidates", "unresolved_candidates",
)

def read_state(path: Path, *, optional=False):
    """An absent optional source is allowed; a corrupt source never becomes {}."""
    if optional and not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected state object: {path.name}")
    return value


def save_state(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


class OfficialFollowerCache:
    def __init__(self, checkpoint: dict, *sources: dict):
        self.checkpoint = checkpoint
        self.sources = (checkpoint, *sources)
        for source in self.sources:
            if not isinstance(source, dict):
                raise ValueError("Malformed official Followers source state")
            for field in FOLLOWER_SOURCE_FIELDS:
                if field in source and not isinstance(source[field], dict):
                    raise ValueError(f"Malformed official Followers {field} state")
            for aid, row in source.get(GROWTH_GROUPS, {}).items():
                if (not isinstance(row, dict) or type(row.get("appid")) is not int
                        or row["appid"] <= 0 or str(row["appid"]) != aid
                        or "followers" in row or "official_followers" in row):
                    raise ValueError("Malformed growth group identity state")
                receipt = validated_group_resolution(row.get("group_resolution"))
                if (receipt is None
                        or (receipt["status"] == "resolved" and valid_group_id64(row.get("group_id64")) is None)
                        or (receipt["status"] != "resolved" and row.get("group_id64") is not None)):
                    raise ValueError("Unverified growth group identity state")

    def _rows(self, appid, *, observations_only=False):
        aid = str(appid)
        for source in self.sources:
            for field in FOLLOWER_SOURCE_FIELDS:
                if observations_only and field in {GROWTH_GROUPS, "pending_candidates", "unresolved_candidates"}:
                    continue
                rows = source.get(field) or {}
                if isinstance(rows, dict) and isinstance(rows.get(aid), dict):
                    row = rows[aid]
                    if row.get("appid") is None or str(row["appid"]) == aid:
                        yield row

    def group_id(self, appid):
        for row in self._rows(appid):
            if group := valid_group_id64(row.get("group_id64") or row.get("official_group_id64")):
                return group
            short = row.get("group_short_id")
            if type(short) is int and 0 < short <= 2 ** 32 - 1:
                return group_to_gid(short)
        return None

    def group_resolution(self, appid):
        """Return the newest verified identity receipt, independent of counts."""
        receipts = [validated_group_resolution(row.get("group_resolution"))
                    for row in self._rows(appid)]
        receipts = [receipt for receipt in receipts if receipt is not None]
        newest = max(receipts, key=lambda receipt: aware_time(receipt["checked_at"]), default=None)
        return deepcopy(newest)

    def remember_group_resolution(self, appid, resolution, group_id64=None):
        """Store only metadata evidence; it never creates or erases Followers."""
        if type(appid) is not int or appid <= 0:
            raise ValueError("A positive growth Group AppID is required")
        if isinstance(resolution, dict) and "group_resolution" in resolution:
            group_id64 = resolution.get("group_id64", group_id64)
            resolution = resolution["group_resolution"]
        receipt = validated_group_resolution(resolution)
        group = valid_group_id64(group_id64)
        if (receipt is None or (receipt["status"] == "resolved" and group is None)
                or (receipt["status"] != "resolved" and group_id64 is not None)):
            raise ValueError("Unverified growth group resolution")
        # An official numeric group remains useful even if an older worker
        # returns a missing mapping. Resolution retries do not own its removal.
        if receipt["status"] != "resolved" and self.group_id(appid) is not None:
            return
        prior = self.group_resolution(appid)
        if prior is not None and aware_time(prior["checked_at"]) >= aware_time(receipt["checked_at"]):
            return
        rows = self.checkpoint.setdefault(GROWTH_GROUPS, {})
        if not isinstance(rows, dict):
            raise ValueError("Malformed growth group resolution state")
        rows[str(appid)] = {"appid": appid, "group_resolution": deepcopy(receipt)}
        if receipt["status"] == "resolved":
            rows[str(appid)]["group_id64"] = group

    def latest(self, appid, now, *, today_only=False, expected_group=None):
        candidates = []
        for row in self._rows(appid, observations_only=True):
            count = row.get("official_followers", row.get("followers"))
            checked_at = row.get("official_checked_at_taipei") or row.get("checked_at") or row.get("follower_checked_at")
            checked = aware_time(checked_at)
            group = valid_group_id64(row.get("group_id64") or row.get("official_group_id64"))
            if expected_group is not None and group is not None and group != valid_group_id64(expected_group):
                continue
            if (checked_numeric(count) and checked is not None and checked <= now
                    and (not today_only or checked.astimezone(TAIPEI).date() == now.astimezone(TAIPEI).date())):
                candidates.append((checked, OfficialObservation(int(appid), group, count, checked_at)))
        return max(candidates, key=lambda item: item[0])[1] if candidates else None

    def remember(self, observation: OfficialObservation):
        rows = self.checkpoint.setdefault("official_growth_observations", {})
        if not isinstance(rows, dict):
            raise ValueError("Malformed official growth observation state")
        rows[str(observation.appid)] = {
            "appid": observation.appid, "group_id64": observation.group_id64,
            "official_followers": observation.followers,
            "official_checked_at_taipei": observation.checked_at,
            "official_source": "Steam Community XML memberCount",
        }


class CooldownStore:
    """Uses the established checkpoint keys, without owning queue persistence.

    After a 429 nothing is asked until 03:00 the next day. Then the queue asks
    for one game, every day until one answers, and goes on one level lower (the
    owner, 2026-12-23). The growth collector has a User-Agent of its own: its
    429 stops both, but it neither lowers the queue's level nor ends a block.
    """
    def __init__(self, checkpoint: dict, *legacy_sources: dict):
        self.checkpoint = checkpoint
        self.sources = (checkpoint, *legacy_sources)
        self.per_run = None  # Games a run. Only the queue sets it, with amounts().

    def deadline(self):
        deadlines = []
        for source in self.sources:
            cooldown = source.get("community_cooldown")
            if cooldown is not None and not isinstance(cooldown, dict):
                raise ValueError("Malformed Community cooldown state")
            for value in (source.get("next_request_after_taipei"), (cooldown or {}).get("retry_at")):
                if value is None:
                    continue
                parsed = aware_time(value)
                if parsed is None:
                    raise ValueError("Malformed Community retry deadline")
                deadlines.append(parsed)
        return max(deadlines) if deadlines else None

    def blocked(self, now):
        until = self.deadline()
        return until is not None and now < until

    def rate_limited(self, response, now):
        count = self.checkpoint.get("rate_limit_count", 0)
        if not checked_numeric(count):
            raise ValueError("Malformed Community rate-limit counter")
        count += 1
        calculated = max(next_day_first_run(now), steam_429_cooldown(response, 1, now))
        until = max(calculated, self.deadline() or calculated)
        header = (getattr(response, "headers", None) or {}).get("Retry-After")
        self.checkpoint["rate_limit_count"] = count
        self.checkpoint["next_request_after_taipei"] = until.astimezone(TAIPEI).isoformat()
        self.checkpoint["community_cooldown"] = {
            "retry_at": until.astimezone(timezone.utc).isoformat(),
            "observed_at": now.astimezone(timezone.utc).isoformat(),
            "updated_at": now.astimezone(timezone.utc).isoformat(),
            "retry_seconds": int((until - now).total_seconds()), "retry_after": header,
            "retry_source": ("existing_deadline_with_new_backoff" if until > calculated
                             else "steam_retry_after_with_default_minimum" if header else "next_day_first_run"),
            "attempts": count,
        }
        self._refused(now.astimezone(TAIPEI).isoformat())
        return until

    def _limit(self):
        limit = self.checkpoint.get(LIMIT_FIELD) or {"per_run": None, "quiet_since": None, "blocks": []}
        if (not isinstance(limit, dict) or limit.get("per_run") not in (None, *FOLLOWER_LEVELS)
                or not isinstance(limit.get("blocks"), list)
                or any(not isinstance(block, dict) or aware_time(block.get("at")) is None for block in limit["blocks"])):
            raise ValueError("Malformed Community limit state")
        return limit

    def open_block(self):
        """The last 429 block while no one-game test has ended it, else None."""
        blocks = self._limit()["blocks"]
        return blocks[-1] if blocks and blocks[-1].get("ended_at") is None else None

    def amounts(self, per_run, per_day):
        """Games a run and requests a day: the workflow's, or the lower level a 429 left."""
        level = self._limit()["per_run"]
        if level is not None and level < per_run:
            per_run, per_day = level, min(per_day or FOLLOWER_LEVELS[level], FOLLOWER_LEVELS[level])
        self.per_run = per_run
        return per_run, per_day

    def _refused(self, stamp):
        limit, block = self._limit(), self.open_block()
        if block is None:
            block = {"at": stamp, "job": "growth" if self.per_run is None else "queue", "per_run": None, "ended_at": None}
            limit.update(blocks=[*limit["blocks"][-19:], block], quiet_since=None)
        block["last_refused_at"] = stamp
        if self.per_run is not None and block["per_run"] is None:
            # The queue's first refusal in this block: one level down, once.
            block["per_run"] = self.per_run
            limit["per_run"] = max((level for level in FOLLOWER_LEVELS if level < self.per_run), default=limit["per_run"])
        self.checkpoint[LIMIT_FIELD] = limit

    def raise_level(self, per_run, now):
        """One level up again, when the owner agrees after a week without a 429."""
        limit = self._limit()
        if limit["per_run"] is None or self.open_block() is not None:
            raise ValueError("Nothing to raise: no lowered level, or Steam still refuses")
        higher = min((level for level in FOLLOWER_LEVELS if level > limit["per_run"]), default=per_run)
        limit.update(per_run=higher if higher < per_run else None, quiet_since=now.astimezone(TAIPEI).isoformat())

    def temporary_failure(self, now, *, access_error=False):
        """After a failed request: 24 hours for a refusal (401/403); for a
        server error or a broken connection 15 minutes, doubling with each one
        in a row, at most 24 hours. Only a success resets the count."""
        if access_error:
            until = now + timedelta(hours=24)
        else:
            prior = self.checkpoint.get("temporary_error_count", 0)
            if not checked_numeric(prior):
                raise ValueError("Malformed Community temporary-error counter")
            count = min(8, prior + 1)
            self.checkpoint["temporary_error_count"] = count
            until = now + timedelta(minutes=min(24 * 60, 15 * 2 ** (count - 1)))
        until = max(until, self.deadline() or until)
        self.checkpoint["next_request_after_taipei"] = until.astimezone(TAIPEI).isoformat()
        return until

    def success(self, now):
        stamp = now.astimezone(TAIPEI).isoformat()
        self.checkpoint.update(rate_limit_count=0, temporary_error_count=0,
                               next_request_after_taipei=None, community_cooldown=None,
                               community_last_success_at=stamp)
        if self.per_run is not None and (block := self.open_block()) is not None:
            block["ended_at"] = self.checkpoint[LIMIT_FIELD]["quiet_since"] = stamp

    def _identity_state(self):
        block = self.checkpoint.get(IDENTITY_FIELD)
        if block is None:
            return None
        if (not isinstance(block, dict) or block.get("active") not in (PRIMARY_IDENTITY, FALLBACK_IDENTITY)
                or block.get("primary") != PRIMARY_IDENTITY or block.get("fallback") != FALLBACK_IDENTITY
                or not checked_numeric(block.get("standby_rate_limit_count", 0))):
            raise ValueError("Malformed Community identity state")
        for field in ("switched_at", "standby_retry_at", "last_probe_at"):
            if block.get(field) is not None and aware_time(block[field]) is None:
                raise ValueError("Malformed Community identity time")
        return block

    def identity(self):
        """The request identity whose backoff the top-level fields describe."""
        block = self._identity_state()
        return block["active"] if block else LEGACY_IDENTITY

    def _own_deadline(self):
        """This checkpoint's deadline for the active identity (legacy sources aside)."""
        cooldown = self.checkpoint.get("community_cooldown")
        if cooldown is not None and not isinstance(cooldown, dict):
            raise ValueError("Malformed Community cooldown state")
        deadlines = [aware_time(value) for value in (self.checkpoint.get("next_request_after_taipei"),
                                                     (cooldown or {}).get("retry_at")) if value is not None]
        if any(value is None for value in deadlines):
            raise ValueError("Malformed Community retry deadline")
        return max(deadlines, default=None)

    def _active_backoff(self, now):
        """The active identity's 429 count and its future deadline, if any."""
        count = self.checkpoint.get("rate_limit_count", 0)
        if not checked_numeric(count):
            raise ValueError("Malformed Community rate-limit counter")
        until = self._own_deadline()
        return count, until if until is not None and until > now else None

    def _switch(self, block, now, *, answered=False):
        """Park the active identity's backoff and make the other one active."""
        count, until = self._active_backoff(now)
        incoming = FALLBACK_IDENTITY if block["active"] == PRIMARY_IDENTITY else PRIMARY_IDENTITY
        restored = block.get("standby_rate_limit_count", 0)
        block.update(active=incoming, switched_at=now.astimezone(TAIPEI).isoformat(),
                     standby_retry_at=until.astimezone(TAIPEI).isoformat() if until else None,
                     standby_rate_limit_count=count)
        self.checkpoint.update(rate_limit_count=0 if answered else restored, temporary_error_count=0,
                               next_request_after_taipei=None, community_cooldown=None)

    def prepare_identity(self, now, *, switch=False):
        """Choose this run's identity: returns "migrated", "switched" or None.

        A checkpoint without the identity block still describes the en-US
        backoff: it becomes the en-US standby and zh-TW starts fresh. After
        that, only when a person asks (switch), a rate-limited active identity
        hands over once the other one's own backoff has passed. Only this
        checkpoint's own deadline moves; a legacy source still blocks.
        """
        block = self._identity_state()
        if block is None:
            count, until = self._active_backoff(now)
            self.checkpoint[IDENTITY_FIELD] = {
                "active": PRIMARY_IDENTITY, "primary": PRIMARY_IDENTITY, "fallback": FALLBACK_IDENTITY,
                "switched_at": now.astimezone(TAIPEI).isoformat(),
                "standby_retry_at": until.astimezone(TAIPEI).isoformat() if until else None,
                "standby_rate_limit_count": count, "last_probe_at": None, "last_probe_status": None,
            }
            self.checkpoint.update(rate_limit_count=0, temporary_error_count=0,
                                   next_request_after_taipei=None, community_cooldown=None)
            return "migrated"
        count, until = self._active_backoff(now)
        standby = aware_time(block.get("standby_retry_at")) if block.get("standby_retry_at") else None
        if not switch or count < 1 or until is None or (standby is not None and now < standby):
            return None
        self._switch(block, now)
        return "switched"

    def primary_probe_due(self, now):
        """On en-US, with zh-TW's own backoff over: zh-TW may be asked again."""
        block = self._identity_state()
        if not block or block["active"] == PRIMARY_IDENTITY:
            return False
        retry = aware_time(block.get("standby_retry_at")) if block.get("standby_retry_at") else None
        return retry is None or now >= retry

    def primary_probe_result(self, outcome, now):
        """Record one zh-TW request made while en-US is active."""
        block = self._identity_state()
        if not block or block["active"] == PRIMARY_IDENTITY:
            raise ValueError("No primary identity probe is pending")
        stamp = now.astimezone(TAIPEI).isoformat()
        block.update(last_probe_at=stamp, last_probe_status=outcome.status)
        if outcome.status == "ok":
            self._switch(block, now, answered=True)
            self.success(now)
            return None
        if outcome.status == "rate_limited":
            count = block.get("standby_rate_limit_count", 0) + 1
            response = SimpleNamespace(headers={"Retry-After": outcome.retry_after} if outcome.retry_after else {})
            until = steam_429_cooldown(response, count, now)
            block["standby_rate_limit_count"] = count
        else:
            until = now + timedelta(hours=1)
        block["standby_retry_at"] = until.astimezone(TAIPEI).isoformat()
        return until
