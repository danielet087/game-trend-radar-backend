"""Once a day, list the Steam versions the site shows without a Followers count,
and the launched games whose small count dates from before the launch.

Only the site's own published files are read, no Steam request. Any failure
keeps the saved list and exits 0; a later check of the same day tries again.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from radar_backend.domain import steam_versions
from radar_backend.publication.steam import FRONTEND, read_json

SITE_FILES = ("data/steam_references.json", "data/catalog.json", "data/followers.json")


def read_site(path):
    from radar_core.storage import primary
    return primary.read_json(FRONTEND, path)


def publish(root: Path, listing):
    from radar_core.publication import publish_with_retry, snapshot_revision
    from radar_backend.publication.steam import backend_workspace, state_revision, write_json

    def apply(latest_root):
        write_json(latest_root / steam_versions.LIST_PATH, listing)

    return publish_with_retry(backend_workspace(root), apply, paths=(steam_versions.LIST_PATH,),
                              message="data: list the Steam versions without a Followers count",
                              input_revision=state_revision(root),
                              payload_revision=snapshot_revision(listing), max_attempts=5)


def main(argv=None, *, clock=None, read=read_site, publish_list=publish):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    saved = read_json(args.repo / steam_versions.LIST_PATH, optional=True)
    if steam_versions.listed_same_taipei_day(saved, now):
        print("STEAM_VERSIONS_ALREADY_TODAY", saved["fetched_at"], flush=True)
        return 0
    try:
        listing = steam_versions.build_list(*(read(path) for path in SITE_FILES), now, saved)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"::warning::The site's Steam versions were not read ({type(exc).__name__}); "
              "last night's list stays.", flush=True)
        return 0
    publish_list(args.repo.resolve(), listing)
    print("STEAM_VERSIONS_SAVED", len(listing["games"]), "undated",
          sum(game["release_date"] is None for game in listing["games"].values()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
