"""Delete the September 2026 documents that no program reads any more (one time).

Reports the ones still stored; ``--apply`` deletes them. The hourly storage sync
carries the deletion to D1 and the daily SQL backups keep the old versions.
Remove this file, its test and its workflow step once a run has deleted them.
"""
from __future__ import annotations

import argparse
import json

from radar_core.storage import primary_store
from radar_core.storage.sql import TursoClient

RETIRED = {
    "danielet087/game-trend-radar@main": (
        "data/excluded_date_appids.json",
        "data/steam_preview.json",
    ),
    "danielet087/game-trend-radar-backend@main": (
        "data/steam_followers_cache.json",
        "experiments/steam_official_followers_20260922/checkpoint.json",
        "experiments/steam_official_nearfirst_20260922/checkpoint.json",
        "experiments/steam_official_nearfirst_20260922/source_queue.json",
        "experiments/steam_official_nearfirst_20260922/source_unresolved.json",
    ),
}


def run(client, *, apply=False):
    """The retired documents each source still holds; one commit per source deletes them."""
    stored = {}
    for source, names in RETIRED.items():
        head, _ = primary_store.read_files(client, source, paths=())
        stored[source] = [name for name in names if name in head["manifest"]]
        if apply and stored[source]:
            # Another job's commit in between makes this one fail (STALE_GENERATION): run it again.
            primary_store.publish_patch(
                client, source, base_generation=head["generation"], changed={}, deleted=stored[source],
                operation_id="retire-documents-" + head["manifest_digest"])
    return stored


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Delete them; the default only reports.")
    args = parser.parse_args(argv)
    stored = run(TursoClient.from_env(budget_seconds=600), apply=args.apply)
    print(json.dumps({"deleted" if args.apply else "still_stored": stored}, indent=2))


if __name__ == "__main__":
    main()
