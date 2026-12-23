"""Save Taiwan's Steam best sellers and "new and trending" once a day.

One Store search page each, after the wishlist rank in the same daily job. A
chart that cannot be read is left for the day's later checks and exits 0.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time

import requests

from radar_backend.adapters.store_search import StoreSearchError, fetch_page
from radar_backend.domain import store_charts
from radar_backend.publication.steam import FRONTEND, frontend_workspace, read_json


def saved_charts():
    from radar_core.storage import primary
    _, files = primary.read_files(FRONTEND, paths=(store_charts.CHARTS_PATH,))
    raw = files.get(store_charts.CHARTS_PATH)
    return None if raw is None else json.loads(raw)


def publish(charts, now):
    """One commit to the frontend source, repeated on its newest copy when another job was faster."""
    from radar_core.publication import publish_with_retry, snapshot_revision

    def apply(root):
        path = root / store_charts.CHARTS_PATH
        document = store_charts.add_reading(read_json(path, optional=True) or None, charts, now)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")

    revision = snapshot_revision({"read_at": now.isoformat(), "charts": {
        chart: [list(row) for row in rows] for chart, rows in charts.items()}})
    with tempfile.TemporaryDirectory(prefix="radar-store-charts-") as scratch:
        return publish_with_retry(frontend_workspace(Path(scratch)), apply,
                                  paths=(store_charts.CHARTS_PATH,),
                                  message="data: save Taiwan's Steam charts",
                                  input_revision=revision, payload_revision=revision, max_attempts=5)


def main(argv=None, *, session_factory=requests.Session, clock=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=3.0)
    args = parser.parse_args(argv)
    if args.interval < 1.5:
        raise ValueError("Store search pages stay at least 1.5 seconds apart")
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    unread = store_charts.unread_today(saved_charts(), now)
    if not unread:
        print("STORE_CHARTS_ALREADY_TODAY", flush=True)
        return 0
    session = session_factory()
    session.headers.update({"User-Agent": "StoreCharts/1.0"})
    charts = {}
    for chart in unread:
        sleep(args.interval)
        try:
            charts[chart] = store_charts.chart_rows(fetch_page(
                session, store_charts.CHARTS[chart], interval=args.interval, sleep=sleep))
        except (StoreSearchError, ValueError) as exc:
            print(f"::warning::Taiwan's Steam chart {chart} was not read ({exc}); a later check tries again.",
                  flush=True)
    if charts:
        receipt = publish(charts, now)
        print("STORE_CHARTS_SAVED", json.dumps({
            "read_at": now.isoformat(), "charts": {chart: len(rows) for chart, rows in charts.items()},
            "changed": receipt.changed}, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
