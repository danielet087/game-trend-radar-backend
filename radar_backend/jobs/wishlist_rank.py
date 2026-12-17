"""Fetch the Steam Store "popular wishlist" rank once a day and save it.

Only the Store search is read (about 53 pages of 100, >= 3 s apart); the
Community group XML and its 120-a-day Followers budget are never touched.
Any failure leaves the previous snapshot in place and exits 0: the queue then
keeps its old order once that snapshot is older than 48 hours.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time

import requests

from radar_backend.domain import wishlist_rank

SEARCH_URL = "https://store.steampowered.com/search/results/"
PAGE_SIZE = 100
MAX_PAGES = 120
ATTEMPTS = 4
RATE_LIMIT_WAIT = 60


def retry_after(response):
    value = str((getattr(response, "headers", None) or {}).get("Retry-After", "")).strip()
    return min(int(value), 600) if value.isdigit() else 0


class RankFetchError(RuntimeError):
    pass


def fetch_appids(session, *, interval, sleep=time.sleep, max_pages=MAX_PAGES):
    """Walk the rank in Store order until a page comes back empty."""
    appids = []
    start = 0
    for page in range(max_pages):
        if page:
            sleep(interval)
        payload = None
        for attempt in range(1, ATTEMPTS + 1):
            try:
                response = session.get(SEARCH_URL, params={
                    "filter": "popularwishlist", "json": 1, "start": start,
                    "count": PAGE_SIZE, "cc": "TW",
                }, timeout=30)
            except requests.RequestException as exc:
                error = type(exc).__name__
            else:
                if response.status_code == 429:
                    # Store search limits bursts (a 1.5 s crawl hit 429 after
                    # ~30 pages on 2026-12-17): wait it out, then resume.
                    error = "http_429"
                    if attempt < ATTEMPTS:
                        sleep(max(RATE_LIMIT_WAIT * attempt, retry_after(response)))
                    continue
                if response.status_code == 200:
                    try:
                        payload = response.json()
                    except ValueError:
                        error = "not_json"
                    else:
                        break
                else:
                    error = f"http_{response.status_code}"
            if attempt < ATTEMPTS:
                sleep(interval * 4 * attempt)
        else:
            raise RankFetchError(f"{error} at start={start}")
        raw = payload.get("items") if isinstance(payload, dict) else None
        ids = wishlist_rank.page_appids(payload)
        if ids is None:
            raise RankFetchError(f"unexpected page format at start={start}")
        if not raw:
            return appids
        appids.extend(ids)
        start += len(raw)
    raise RankFetchError(f"rank longer than {max_pages} pages")


def publish(root: Path, snapshot):
    from radar_core.publication import SubprocessGitRepository, publish_with_retry, snapshot_revision
    from radar_backend.publication.steam import write_json

    def apply(latest_root):
        write_json(latest_root / wishlist_rank.RANK_PATH, snapshot)

    revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    return publish_with_retry(SubprocessGitRepository(root, disposable_checkout=True), apply,
                              paths=(wishlist_rank.RANK_PATH,),
                              message="data: save Steam popular wishlist rank",
                              input_revision=revision,
                              payload_revision=snapshot_revision(snapshot), max_attempts=5)


def main(argv=None, *, session_factory=requests.Session, clock=None, sleep=time.sleep,
         publish_snapshot=publish):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--interval", type=float, default=3.0)
    args = parser.parse_args(argv)
    if args.interval < 1.5:
        raise ValueError("Store search pages stay at least 1.5 seconds apart")
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    existing = args.repo / wishlist_rank.RANK_PATH
    if existing.is_file():
        try:
            current = json.loads(existing.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current = None
        ranks, status = wishlist_rank.usable_ranks(current, now)
        if ranks is not None and wishlist_rank.fetched_same_taipei_day(current, now):
            print("WISHLIST_RANK_ALREADY_TODAY", current["fetched_at"], current["total"], flush=True)
            return 0
    session = session_factory()
    session.headers.update({"User-Agent": "GameTrendRadarWishlistRank/1.0"})
    try:
        appids = fetch_appids(session, interval=args.interval, sleep=sleep)
        snapshot = wishlist_rank.build_snapshot(appids, fetched_at=now)
    except (RankFetchError, ValueError) as exc:
        print("WISHLIST_RANK_FETCH_FAILED keeping the previous snapshot:", exc, flush=True)
        return 0
    receipt = publish_snapshot(args.repo.resolve(), snapshot)
    print("WISHLIST_RANK_SAVED", json.dumps({
        "fetched_at": snapshot["fetched_at"], "total": snapshot["total"],
        "changed": getattr(receipt, "changed", None)}, sort_keys=True), flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"- Steam 熱門願望清單排名：**{snapshot['total']}** 款（{snapshot['fetched_at']}）\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
