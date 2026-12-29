"""Pure official queue rules and observation values.

Queue admission receives the existing Twitch rule/cache readers as explicit
ports while those shared helpers await their own migration. No network, disk,
Git, environment or wall clock is consulted here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from radar_core.domain.twitch_admission import aware_time as admission_aware_time
from radar_backend.domain import follower_cadence, wishlist_rank

TAIPEI = ZoneInfo("Asia/Taipei")
GROUP_BASE = 103582791429521408
# Amounts that ran whole days without a 429: games an hourly run -> requests a
# Taipei day. A 429 moves the queue down one level by itself, never below the
# lowest; going up again is the owner's decision (2026-12-23).
FOLLOWER_LEVELS = {6: 120, 7: 147, 8: 168}

def aware_time(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo else None
    except (ValueError, TypeError):
        return None


def checked_numeric(value):
    return type(value) is int and value >= 0


def valid_group_id64(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value)
    if not text.isascii() or not text.isdigit():
        return None
    number = int(text)
    return str(number) if GROUP_BASE < number <= GROUP_BASE + (2 ** 32 - 1) else None


def group_to_gid(short):
    if short is None:
        return None
    if type(short) is not int or not 0 < short <= 2 ** 32 - 1:
        raise ValueError("Bad Steam short Group ID; no fabricated IDs")
    return str(GROUP_BASE + short)


def next_day_first_run(now):
    """03:00 Taipei on the next date, the first hourly run. After a 429 nothing is asked before it."""
    tomorrow = now.astimezone(TAIPEI).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(3), tzinfo=TAIPEI)


def steam_429_cooldown(response, failure_count, now):
    """Existing 15m exponential backoff, at most 24h; honor longer Retry-After."""
    minutes = min(24 * 60, 15 * 2 ** min(max(failure_count - 1, 0), 7))
    until = now + timedelta(minutes=minutes)
    header = (getattr(response, "headers", None) or {}).get("Retry-After")
    if header:
        try:
            value = header.strip()
            server_until = (now + timedelta(seconds=int(value)) if value.isdigit()
                            else parsedate_to_datetime(value))
            if server_until.tzinfo is None:
                server_until = server_until.replace(tzinfo=timezone.utc)
            until = max(until, server_until)
        except (AttributeError, TypeError, ValueError, OverflowError):
            pass
    return until


@dataclass(frozen=True)
class OfficialObservation:
    appid: int
    group_id64: str | None
    followers: int
    checked_at: str


@dataclass(frozen=True)
class FollowerOutcome:
    status: str
    observed_at: datetime
    followers: int | None = None
    http: int | None = None
    error_type: str | None = None
    retry_after: str | None = None
    content_type: str | None = None
    response_bytes: int | None = None
    response_prefix: str | None = None
    response_message: str | None = None


def queue_checked_numeric(data):
    return isinstance(data, int) and not isinstance(data, bool) and data >= 0


def valid_date(value):
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).date().isoformat() == value and len(value) == 10
    except ValueError:
        return False


def utc_date_as_taipei(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(TAIPEI).date().isoformat()
    except (TypeError, ValueError):
        return None


def latest_official_observations(checkpoint, *, now):
    """Index the newest dated count per game across the hourly and growth jobs."""
    latest = {}
    for field in ("official_results", "official_growth_observations"):
        for aid, row in checkpoint.get(field, {}).items():
            key = str(aid)
            if (not key.isascii() or not key.isdigit() or int(key) <= 0
                    or not isinstance(row, dict)
                    or (row.get("appid") is not None and str(row["appid"]) != key)):
                continue
            count = row.get("official_followers", row.get("followers"))
            at = row.get("official_checked_at_taipei") or row.get("checked_at") or row.get("follower_checked_at")
            checked = aware_time(at)
            if not queue_checked_numeric(count) or checked is None or checked > now:
                continue
            previous = latest.get(str(aid))
            if previous is None or checked > aware_time(previous.checked_at):
                latest[str(aid)] = OfficialObservation(
                    int(aid), valid_group_id64(row.get("group_id64") or row.get("official_group_id64")), count, at,
                )
    return latest


# Official Community XML requests share one small per-identity budget, so a
# count is rechecked only as often as it can change the admission decision.
# An accepted count (>= 5,000) follows the release-relative growth cadence in
# follower_cadence (weekly, every 2 days in the last 14, final on the release
# day); ACCEPTED_REFRESH_DAYS applies only when no release day is known.
ACCEPTED_REFRESH_DAYS = 1
NEAR_THRESHOLD_DAYS = 2        # third-party >= 4,000 but official still below 5,000
APPROACHING_DAYS = 3           # official or third-party 3,000-4,999, or a top wishlist rank
LOW_BACKSTOP_DAYS = 90         # below 3,000 with no third-party or wishlist-rank signal
# Priority games go first and cold ones (not on the Store wishlist rank) take
# what is left; each side goes by release day, nearest first (the owner,
# 2026-12-22). Without a fresh rank there is no cold side, so games that can
# cross 5,000 (a count of 3,000 or more, official or third-party) go first, then
# first measurements, then the 90-day backstop of small games.
LIKELY_THRESHOLD = 3000
REFUSED_DAYS = 2               # refused (401/403) on this many days since its last answer: last of all
# A third-party count below 4,000 normally keeps a game out of first checks;
# a fresh Store wishlist rank <= PRIORITY_RANK_LIMIT lets it in anyway, since
# steam-groups.com stopped adding groups (2026-12) and runs 5-32% low.
WISHLIST_TOP_SOURCE = "fresh_daily_wishlist_top_lt4000"
FIRST_LIST_SOURCE = "frozen_20260922_original_third_party_missing"
DAILY_SOURCES = frozenset({"fresh_daily_prefilter_unresolved", "fresh_daily_prefilter_ge4000_pending_official",
                           WISHLIST_TOP_SOURCE})
# A game that launched without ever having an exact day (undated_games): out
# already, so like a Twitch find it goes first and is never cold.
LAUNCHED_SOURCE = "undated_game_launched"
FRONT_SOURCES = frozenset({"twitch_steam_discovery", LAUNCHED_SOURCE})
# A Steam version the site shows without a count (steam_versions). Its counts
# are for its page only: in official_results a high one would list the game.
STEAM_VERSION_SOURCE = "steam_version_on_site"
STEAM_VERSION_COUNTS = "steam_version_followers"  # AppID -> [[count, UTC time], ...]
STEAM_VERSION_EVERY = 3        # one of them after this many other games


def steam_version_points(checkpoint, appid, now):
    """Every count known for one of these games as [count, UTC time], oldest first, whichever job asked."""
    aid = str(appid)
    points = {(aware_time(at), count) for count, at in checkpoint.get(STEAM_VERSION_COUNTS, {}).get(aid, [])}
    for field in ("official_results", "official_growth_observations"):
        rows = checkpoint.get(field, {})
        points |= {(aware_time(row.checked_at), row.followers) for row in latest_official_observations(
            {field: {aid: rows[aid]} if aid in rows else {}}, now=now).values()}
    return [[count, utc_second(at)] for at, count in sorted(points)]


def utc_second(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def steam_version_due(checkpoint, row, now):
    """The ordinary cadence; a game out already is counted once, one without a day every week."""
    points = steam_version_points(checkpoint, row["appid"], now)
    if not points:
        return True
    today, last = (at.astimezone(TAIPEI).date() for at in (now, aware_time(points[-1][1])))
    if row["release_date"] is None:
        return (today - last).days >= follower_cadence.FAR_INTERVAL_DAYS
    return follower_cadence.due(datetime.fromisoformat(row["release_date"]).date(), last, today)


def with_steam_versions(queue, versions):
    """One Steam version after every STEAM_VERSION_EVERY other games; only games with a group can be asked and count."""
    result, waiting, others = [], iter(versions), 0
    for row in queue:
        result.append(row)
        others += valid_group_id64(row.get("group_id64")) is not None
        if others == STEAM_VERSION_EVERY:
            others = 0
            for version in waiting:
                result.append(version)
                if valid_group_id64(version.get("group_id64")) is not None:
                    break
    return [*result, *waiting]


def official_refresh_days(followers, third_party_followers=None, top_ranked=False):
    """Recheck cadence for one official count; the daily third-party count accelerates it.

    So does a fresh wishlist rank within PRIORITY_RANK_LIMIT: the third-party
    counts froze on 2026-12-08, and on 2026-12-21 all 28 official checks at
    that rank were 3,000 or more.
    """
    third = third_party_followers if queue_checked_numeric(third_party_followers) else None
    if followers >= 5000:
        return ACCEPTED_REFRESH_DAYS
    if third is not None and third >= 4000:
        return NEAR_THRESHOLD_DAYS
    if followers >= 3000 or (third is not None and third >= 3000) or top_ranked:
        return APPROACHING_DAYS
    return LOW_BACKSTOP_DAYS


def official_refresh_due(observation, now, *, third_party_followers=None, group_id64=None,
                         release_date=None, top_ranked=False):
    """Accepted counts follow the growth cadence; others keep 2/3/90-day freshness."""
    if observation is None:
        return True
    if (group_id64 is not None and observation.group_id64 is not None
            and group_id64 != observation.group_id64):
        return True
    checked = aware_time(observation.checked_at)
    if observation.followers >= 5000 and release_date is not None:
        return follower_cadence.due(release_date, checked.astimezone(TAIPEI).date(),
                                    now.astimezone(TAIPEI).date())
    days = official_refresh_days(observation.followers, third_party_followers, top_ranked)
    return now - checked >= timedelta(days=days)


def official_result_completes_candidate(candidate, result):
    """A saved old count cannot acknowledge a newly due recheck."""
    if candidate.get("queue_source") == STEAM_VERSION_SOURCE:
        return False  # Its counts are not in official_results: steam_version_due decides.
    if not isinstance(result, dict) or not queue_checked_numeric(result.get("official_followers", result.get("followers"))):
        return False
    if candidate.get("follower_recheck") is not True:
        return True
    checked_at = result.get("official_checked_at_taipei") or result.get("checked_at")
    if ("follower_recheck_previous_at" in candidate
            and checked_at == candidate["follower_recheck_previous_at"]):
        return False
    checked = aware_time(checked_at)
    previous = aware_time(candidate.get("follower_recheck_after"))
    return checked is not None and (previous is None or checked > previous)


def last_failed_request_times(events, *, now):
    """Find unresolved real failures across every queue source.

    Cached results and skipped requests never introduce a failure. A later
    success clears the previous failure, including a successful cache reuse.
    Comparing observation times also handles events merged out of order.
    A 429 is not this game's failure either: Steam limits the request
    identity, whichever game happens to be first, and the cooldown already
    stops the batch. It neither introduces nor clears a failure.
    """
    latest = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        status = event.get("status")
        if status == "rate_limited" or (type(event.get("http")) is int and event["http"] == 429):
            continue
        # Older checkpoints can omit status while retaining an explicit HTTP
        # error. Any other HTTP error still represents a real failed request.
        if status is None and type(event.get("http")) is int and event["http"] >= 400:
            status = "unexpected_http"
        if not isinstance(status, str):
            continue
        succeeded = status == "ok"
        if not succeeded and (
            event.get("cache_reused")
            or status in {"cooldown_no_request", "awaiting_group_resolution"}
            or not (type(event.get("http")) is int
                    or isinstance(event.get("error_type"), str) and event["error_type"])
        ):
            continue
        attempted_at = admission_aware_time(event.get("when_taipei"))
        if attempted_at is None or attempted_at > now:
            continue
        aid = str(event.get("appid"))
        # A success wins a timestamp tie so replaying merged observations
        # cannot restore a failure already followed by an accepted count.
        observation = (attempted_at.timestamp(), succeeded)
        if observation > latest.get(aid, (float("-inf"), False)):
            latest[aid] = observation
    return {aid: attempted_at for aid, (attempted_at, succeeded) in latest.items()
            if not succeeded}


def refused_days(events, *, now):
    """Taipei days on which each game was refused (401/403) since it last answered."""
    timed = [(at, event) for event in events if isinstance(event, dict)
             and (at := admission_aware_time(event.get("when_taipei"))) is not None and at <= now]
    days = {}
    for at, event in sorted(timed, key=lambda item: item[0]):
        aid = str(event.get("appid"))
        if event.get("status") == "ok":
            days.pop(aid, None)
        elif event.get("http") in (401, 403):
            days.setdefault(aid, set()).add(at.astimezone(TAIPEI).date())
    return days


def make_queue(cp, eligible, prefilter, *, now, is_twitch_queue_candidate, cached_follower, refresh_by=None, wishlist=None):
    observed = now.astimezone(TAIPEI)
    # The Store wishlist rank only reorders; without a fresh one nothing moves.
    ranks, rank_status = wishlist_rank.usable_ranks(wishlist, now)
    # A read-only daily plan can include later expiries without admitting
    # future measurements or changing the live collector's due time.
    refresh_deadline = refresh_by.astimezone(TAIPEI) if refresh_by is not None else observed
    if refresh_deadline < observed or refresh_deadline.date() != observed.date():
        raise ValueError("Follower refresh planning must stay within the current Taiwan day")
    # A game counts as measured whichever job asked: this one, or the growth
    # job that follows the accepted games.
    existing_official = set(cp["official_results"]) | {
        str(k) for k, v in cp.get("official_growth_observations", {}).items()
        if isinstance(v, dict) and queue_checked_numeric(v.get("official_followers"))
    }
    observations = latest_official_observations(cp, now=observed)
    rechecks = set()
    # Rows only the first list of 2026-09-22 ever held. Every game that still
    # matters is in the daily list, which replaced its row.
    for aid in [aid for aid, row in cp["pending_candidates"].items() if row.get("queue_source") == FIRST_LIST_SOURCE]:
        del cp["pending_candidates"][aid]
    # Accepted receipts remain valid after tracking expires; explicitly pass
    # no rolling date window through the production admission port.
    admitted = {
        str(aid) for aid, row in cp.get("twitch_admitted_candidates", {}).items()
        if is_twitch_queue_candidate(row, now=None) and str(row["appid"]) == str(aid)
    }
    for aid in admitted:
        if (cp["pending_candidates"].get(aid) or {}).get("queue_source") == STEAM_VERSION_SOURCE:
            continue  # Admitted without a count, which its page still lacks.
        cp["pending_candidates"].pop(aid, None)
        cp.get("unresolved_candidates", {}).pop(aid, None)

    # Today's counts per AppID: (third-party, newest official), for the order below.
    signals = {}
    listed_today = None
    daily = {
        "status": "no_current_day_prefilter",
        "daily_prefilter_updated_at": prefilter.get("updated_at"),
        "eligible_screened_at": eligible.get("screened_at"),
        "added_from_daily": 0,
        "eligible_count": len(eligible.get("games", [])),
        "official_rechecks_pending": 0,
        "parked_group_xml_appids": [],
    }
    today = observed.date().isoformat()
    if (utc_date_as_taipei(prefilter.get("updated_at")) == today
            and utc_date_as_taipei(eligible.get("screened_at")) == today):
        rows = eligible.get("games")
        pre = prefilter.get("games")
        if not isinstance(rows, list) or not isinstance(pre, dict):
            raise ValueError("Fresh daily follower source has malformed rows")
        daily["status"] = "current_day_partial_or_complete"
        if not prefilter.get("complete"):
            daily["status"] = "current_day_prefilter_incomplete"
        listed_today = {str(int(source["appid"])) for source in rows}
        for source in rows:
            aid = str(int(source["appid"]))
            record = pre.get(aid)
            if not isinstance(record, dict):
                continue
            followers = record.get("third_party_followers")
            observed_count = observations.get(aid)
            signals[aid] = (followers if queue_checked_numeric(followers) else None,
                            observed_count.followers if observed_count else None)
            # First verification keeps the existing prescreen gate. Previously
            # verified games can outgrow a low count and need periodic checks
            # even while their third-party count remains below that gate.
            top_ranked = (ranks is not None
                          and ranks.get(aid, wishlist_rank.PRIORITY_RANK_LIMIT + 1) <= wishlist_rank.PRIORITY_RANK_LIMIT)
            below_gate = followers is not None and not (queue_checked_numeric(followers) and followers >= 4000)
            if aid not in existing_official and below_gate and not top_ranked:
                continue
            release = source.get("release_start")
            if not valid_date(release) or source.get("release_precision") != "day":
                continue
            # Only Store date_full, official adult screen eligible candidates.
            if source.get("release_display_precision") != "date_full" or (
                source.get("sexual_content_screened") is not True
            ):
                continue
            if aid in admitted:
                continue
            observation = observations.get(aid)
            new = {
                "appid": int(aid),
                "name": source.get("name"),
                "release_date": release,
                "group_id64": group_to_gid(record.get("group_short_id")),
                "steam_url": source.get("store_url") or f"https://store.steampowered.com/app/{aid}/",
                "queue_source": "fresh_daily_prefilter_unresolved" if followers is None
                                else WISHLIST_TOP_SOURCE if below_gate
                                else "fresh_daily_prefilter_ge4000_pending_official",
                "daily_source_updated_at": prefilter.get("updated_at"),
            }
            previous = cp["pending_candidates"].get(aid) or {}
            # Daily metadata refresh must retain a separately resolved group.
            new["group_id64"] = valid_group_id64(new["group_id64"]) or valid_group_id64(previous.get("group_id64"))
            if isinstance(previous.get("group_resolution"), dict):
                new["group_resolution"] = previous["group_resolution"]
            if aid in existing_official:
                # Only today's exact-date, content-screened candidate set can
                # revive a completed ordinary record. Stale candidates must
                # not reintroduce removed or out-of-window games.
                release_day = datetime.fromisoformat(release).date()
                if not observed.date() <= release_day <= observed.date() + timedelta(days=365):
                    continue
                if not official_refresh_due(observation, refresh_deadline,
                        third_party_followers=followers, group_id64=new["group_id64"],
                        release_date=release_day, top_ranked=top_ranked):
                    continue
                rechecks.add(aid)
                prior_result = cp["official_results"].get(aid) or {}
                new.update(follower_recheck=True,
                           follower_recheck_after=observation.checked_at if observation else None,
                           follower_recheck_previous_at=(prior_result.get("official_checked_at_taipei")
                                                        or prior_result.get("checked_at")))
                if new["group_id64"] is None and observation is not None:
                    new["group_id64"] = observation.group_id64
            if aid not in cp["pending_candidates"]:
                daily["added_from_daily"] += 1
            if previous.get("queue_source") == "twitch_steam_discovery":
                # Keep the verified Twitch admission and its higher priority;
                # the ordinary row remains available when Twitch expires.
                cp["pending_candidates"][aid] = {
                    **previous, "normal_candidate": new,
                    "group_id64": new["group_id64"] or previous.get("group_id64"),
                }
            else:
                cp["pending_candidates"][aid] = new
        daily["status"] = (
            "current_day_prefilter_complete" if prefilter.get("complete")
            else "current_day_prefilter_incomplete"
        )

    # Ordinary completed records return only when today's verified candidate
    # set makes their actual observation due. Retain old counts until success.
    # If a fallback /games/{appid}/memberslistxml endpoint has already returned
    # HTML for an AppID with no official group ID, park ONLY that AppID.
    # Do not falsely record an official follower count or stall all later games.
    bad_missing_group = {
        str(event.get("appid")) for event in cp.get("attempt_events", [])
        if event.get("http") == 200
        and event.get("error_type") == "ParseError"
        and "text/html" in event.get("content_type", "").lower()
    }
    # A launched game waits for its one count whatever was counted before the launch.
    rechecks |= {aid for aid, row in cp["pending_candidates"].items() if row.get("queue_source") == LAUNCHED_SOURCE
                 and not official_result_completes_candidate(row, cp["official_results"].get(aid))}
    pending = []
    daily["dropped_unlisted"] = 0
    daily["wishlist_top_lt4000_held"] = 0
    for aid, row in cp["pending_candidates"].items():
        twitch = row.get("queue_source") == "twitch_steam_discovery"
        if twitch:
            if not is_twitch_queue_candidate(row, now=observed):
                continue
            if cached_follower(int(aid), [cp], observed) is not None:
                continue
        elif row.get("queue_source") == STEAM_VERSION_SOURCE:
            if not steam_version_due(cp, row, observed):
                continue
        elif aid in existing_official and aid not in rechecks:
            continue
        if aid in bad_missing_group and valid_group_id64(row.get("group_id64")) is None:
            cp.setdefault("unresolved_candidates", {})[aid] = {
                **row,
                "status": "official_xml_fallback_returned_html",
                "resolution": "retry when a valid official group ID is available",
                "official_followers": None,
            }
            daily["parked_group_xml_appids"].append(aid)
            continue
        cp.setdefault("unresolved_candidates", {}).pop(aid, None)
        if (row.get("queue_source") == WISHLIST_TOP_SOURCE and row.get("follower_recheck") is not True
                and (ranks is None or ranks.get(aid, wishlist_rank.PRIORITY_RANK_LIMIT + 1)
                     > wishlist_rank.PRIORITY_RANK_LIMIT)):
            # Admitted only by the rank: without a fresh top rank today it
            # waits, exactly as the third-party gate alone would decide.
            daily["wishlist_top_lt4000_held"] += 1
            continue
        if (not twitch and listed_today is not None and row.get("queue_source") in DAILY_SOURCES
                and aid not in listed_today):
            # Today's exact-date candidate set no longer lists this daily
            # candidate (released, date changed, screened out): no request.
            # It returns if a later daily set lists it again.
            daily["dropped_unlisted"] += 1
            continue
        pending.append(row)
    # Give unfailed work a turn before retrying any failed candidate. This
    # tier must precede Twitch priority: one unavailable Twitch endpoint must
    # not monopolize every first request after the shared cooldown expires.
    # Failed ordinary candidates rotate too, oldest real failure first: last of
    # all on the day they fail, then at the end of their own side. The cold side
    # rarely empties, so behind it a priority game would never get its retry. A
    # 429 is the shared rate limit, not a failure, so it keeps its place.
    last_failure = last_failed_request_times(cp.get("attempt_events", []), now=observed)
    failed_today = {aid for aid, at in last_failure.items()
                    if datetime.fromtimestamp(at, TAIPEI).date() == observed.date()}
    # A 401/403 stops the whole queue for 24 hours. One is more likely about the
    # runner or the identity, so that game gets its retry; a game refused on
    # REFUSED_DAYS days would stop the queue daily, so it stays last of all.
    refused = {aid: days for aid, days in refused_days(cp.get("attempt_events", []), now=observed).items()
               if len(days) >= REFUSED_DAYS}

    def tier(row):
        aid = str(row["appid"])
        if row.get("queue_source") == STEAM_VERSION_SOURCE:
            return 4
        third, official = signals.get(aid, (None, None))
        if max(third or 0, official or 0) >= LIKELY_THRESHOLD:
            return 0  # a third-party >= 4,000 first check, or a near-threshold or accepted recheck
        recheck = row.get("follower_recheck") is True
        if ranks is not None and row.get("queue_source") not in FRONT_SOURCES:
            unresolved_first = not recheck and row.get("queue_source") in (wishlist_rank.UNRESOLVED_SOURCE,
                                                                             WISHLIST_TOP_SOURCE)
            if aid not in ranks:
                if unresolved_first or recheck:
                    return 4  # not on the wishlist rank: only when the day has room
            elif unresolved_first and ranks[aid] <= wishlist_rank.PRIORITY_RANK_LIMIT:
                return 1  # a top-ranked game no third party counts
        return 3 if recheck else 2

    def nearest_release(row):
        day = row["release_date"]
        if day is None:
            return 2, 0
        return (0, day) if day >= today else (1, -datetime.fromisoformat(day).date().toordinal())

    def held_back(row):
        return str(row["appid"]) in failed_today or str(row["appid"]) in refused

    versions = sorted((row for row in pending if row.get("queue_source") == STEAM_VERSION_SOURCE), key=lambda r: (
        last_failure.get(str(r["appid"]), 0), nearest_release(r), r["appid"]))
    pending = [row for row in pending if row.get("queue_source") != STEAM_VERSION_SOURCE]
    pending.sort(key=lambda r: (
        held_back(r),
        tier(r) == 4,
        last_failure.get(str(r["appid"]), 0),
        0 if r.get("queue_source") in FRONT_SOURCES else 1,
        tier(r) if ranks is None else 0,
        nearest_release(r),
        # The same release day: the better wishlist rank first.
        (ranks or {}).get(str(r["appid"]), float("inf")),
        r["appid"],
    ))
    # The Steam versions stand between the others; whatever failed today or keeps being refused stays last of all.
    waiting = [row for row in pending if not held_back(row)]
    pending = [*with_steam_versions(waiting, [row for row in versions if not held_back(row)]),
               *pending[len(waiting):], *(row for row in versions if held_back(row))]
    daily["refused_days"] = {aid: sorted(day.isoformat() for day in refused[aid])
                             for row in pending if (aid := str(row["appid"])) in refused}
    daily["combined_pending_now"] = len(pending)
    daily["official_rechecks_pending"] = sum(row.get("follower_recheck") is True for row in pending)
    daily["likely_threshold_pending"] = sum(tier(row) == 0 for row in pending)
    daily["completed_new"] = len(cp["official_results"])
    daily["twitch_priority_pending"] = sum(r.get("queue_source") == "twitch_steam_discovery" for r in pending)
    tiers = [tier(row) for row in pending]
    daily["wishlist_rank_status"] = rank_status
    daily["wishlist_rank_fetched_at"] = (wishlist or {}).get("fetched_at") if isinstance(wishlist, dict) else None
    daily["wishlist_rank_total"] = len(ranks) if ranks is not None else None
    daily["wishlist_top_pending"] = tiers.count(1)
    daily["wishlist_cold_pending"] = tiers.count(4)
    daily["wishlist_top_lt4000_pending"] = sum(row.get("queue_source") == WISHLIST_TOP_SOURCE
                                               and row.get("follower_recheck") is not True for row in pending)
    daily["wishlist_cold_appids"] = sorted(int(row["appid"]) for row, t in zip(pending, tiers) if t == 4)
    return pending, daily


def preserve_cooldown_deadline(until, *previous):
    """An unsuccessful manual probe cannot shorten an existing retry deadline."""
    for value in previous:
        if (deadline := admission_aware_time(value)) is not None:
            until = max(until, deadline)
    return until
