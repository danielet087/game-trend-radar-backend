"""Steam Store "popular wishlist" rank: a free hint for which first checks go first.

The rank comes from the Store search (``filter=popularwishlist``), not from the
Community group XML, so reading it never spends the official Followers budget.
It only orders the queue: admission still needs an official count >= 5,000 and
the site never shows the rank. No network, disk or wall clock is used here.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")

RANK_PATH = "data/steam_wishlist_rank.json"
# Games ranked this high get a first check whatever their third-party count.
PRIORITY_RANK_LIMIT = 2000
# An older or missing snapshot never pushes anything back; the queue keeps
# its previous order until a fresh rank arrives.
MAX_AGE = timedelta(hours=48)
# A complete crawl lists about 5,000 games; far fewer means a broken format.
MIN_TOTAL = 1000
SCHEMA_VERSION = 1
UNRESOLVED_SOURCE = "fresh_daily_prefilter_unresolved"

_APP_LOGO = re.compile(r"/apps/(\d+)/")


def appid_from_logo(url):
    """Store search rows carry only a name and a capsule URL with the AppID."""
    if not isinstance(url, str):
        return None
    match = _APP_LOGO.search(url)
    if match is None:
        return None
    appid = int(match.group(1))
    return str(appid) if appid > 0 else None


def page_appids(payload):
    """AppIDs of one ``json=1`` page in order; None when the format changed."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return None
    result = []
    for item in payload["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("logo"), str):
            return None
        appid = appid_from_logo(item["logo"])
        # Bundles and packages have no app capsule; they are not candidates.
        if appid is not None:
            result.append(appid)
    return result


def build_snapshot(appids, *, fetched_at):
    """Number AppIDs 1..N in crawl order; a repeat keeps its first (better) rank."""
    if not isinstance(fetched_at, datetime) or fetched_at.tzinfo is None:
        raise ValueError("Wishlist rank needs an aware fetch time")
    ranks = {}
    for appid in appids:
        ranks.setdefault(str(appid), len(ranks) + 1)
    if len(ranks) < MIN_TOTAL:
        raise ValueError(f"Wishlist rank too short: {len(ranks)} games")
    return {"schema_version": SCHEMA_VERSION, "source": "store_search_popularwishlist_tw",
            "fetched_at": fetched_at.isoformat(), "total": len(ranks), "ranks": ranks}


def usable_ranks(snapshot, now):
    """Return (ranks, status). ranks is None whenever the order must stay as before."""
    if snapshot is None:
        return None, "missing"
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != SCHEMA_VERSION:
        return None, "malformed"
    ranks = snapshot.get("ranks")
    total = snapshot.get("total")
    if (not isinstance(ranks, dict) or type(total) is not int or total != len(ranks)
            or total < MIN_TOTAL
            or not all(isinstance(k, str) and k.isdigit() and type(v) is int and v > 0
                       for k, v in ranks.items())):
        return None, "malformed"
    try:
        fetched = datetime.fromisoformat(str(snapshot.get("fetched_at")).replace("Z", "+00:00"))
    except ValueError:
        return None, "malformed"
    if fetched.tzinfo is None or fetched > now + timedelta(minutes=5):
        return None, "malformed"
    if now - fetched > MAX_AGE:
        return None, "stale"
    return ranks, "ok"


def fetched_same_taipei_day(snapshot, now):
    """One crawl a Taiwan day is enough; later daily slots only retry a failure."""
    try:
        fetched = datetime.fromisoformat(str(snapshot.get("fetched_at")).replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return False
    return (fetched.tzinfo is not None
            and fetched.astimezone(TAIPEI).date() == now.astimezone(TAIPEI).date())
