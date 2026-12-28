"""Once a day, look which popular games without an exact day have launched.

Only the Store is asked, about 14 requests of 150 games; the official count is
left to the hourly queue. Any failure keeps the saved list and exits 0, so the
next check still finds everything that launched in between.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import requests

from radar_backend.adapters import steam_metadata, steam_store
from radar_backend.domain import undated_games, wishlist_rank
from radar_backend.domain.mature_content_reviews import decide_content
from radar_backend.publication.steam import read_json

BATCH_SIZE = 150


def ask_store(session, watch, ranks, *, interval):
    """The Store's answers for tonight's games."""
    asked = undated_games.to_ask(watch, ranks)
    # Hundreds of games would need their details for the adult rule; only launches do.
    items = steam_metadata.fetch_metadata(session, asked, batch_size=BATCH_SIZE, interval=interval,
                                          max_content_details=0)
    if 2 * len(items) < len(asked):
        raise RuntimeError(f"only {len(items)} of {len(asked)} games were answered")
    return items


def content_verdicts(session, appids, *, interval):
    """The daily screening's decision for each launch: screened, excluded or review."""
    if not appids:
        return {}
    items = steam_store.fetch_metadata(session, appids, interval=interval)
    blocked = steam_store.excluded_appids()
    return {appid: "excluded" if appid in blocked else decide_content(items.get(appid)).status for appid in appids}


def publish(root: Path, watch):
    from radar_core.publication import publish_with_retry, snapshot_revision
    from radar_backend.publication.steam import backend_workspace, state_revision, write_json

    def apply(latest_root):
        write_json(latest_root / undated_games.WATCH_PATH, watch)

    return publish_with_retry(backend_workspace(root), apply, paths=(undated_games.WATCH_PATH,),
                              message="data: save the popular games without an exact day",
                              input_revision=state_revision(root),
                              payload_revision=snapshot_revision(watch), max_attempts=5)


def main(argv=None, *, session_factory=requests.Session, clock=None, publish_watch=publish):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args(argv)
    if args.interval < 1.5:
        raise ValueError("Store requests stay at least 1.5 seconds apart")
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    watch = read_json(args.repo / undated_games.WATCH_PATH, optional=True) or None
    if wishlist_rank.fetched_same_taipei_day(watch, now):
        print("UNDATED_GAMES_ALREADY_TODAY", watch["fetched_at"], flush=True)
        return 0
    ranks, _ = wishlist_rank.usable_ranks(
        read_json(args.repo / wishlist_rank.RANK_PATH, optional=True) or None, now)
    session = session_factory()
    session.headers.update({"User-Agent": "UndatedGames/1.0"})
    try:
        items = ask_store(session, watch, ranks, interval=args.interval)
        contents = content_verdicts(session, undated_games.launches(watch, items, now), interval=args.interval)
    except RuntimeError as exc:
        print(f"::warning::The games without a day were not read ({exc}); a later check tries again.", flush=True)
        return 0
    latest = undated_games.next_watch(watch, items, contents, now)
    receipt = publish_watch(args.repo.resolve(), latest)
    print("UNDATED_GAMES_SAVED", json.dumps({
        "fetched_at": latest["fetched_at"], "answered": len(items), "undated": len(latest["undated"]),
        "launched_tonight": contents, "launched": sorted(latest["launched"], key=int),
        "changed": getattr(receipt, "changed", None),
    }), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
