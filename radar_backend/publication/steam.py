"""Publish frozen Steam inputs against the frontend source's newest database snapshot.

Collectors never run in a publication retry. Existing catalog/date gates remain
in the builders; this adapter owns only the delivery and its acknowledgement.
Since 2026-12-04 a publication is a ``DatabaseWorkspace`` on the frontend
source: nothing is cloned or pushed and no Git credential is needed.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from radar_core.publication import publish_with_retry, snapshot_revision
from radar_backend.domain.growth import timestamp
from radar_backend.domain.steam_versions import PUBLIC_PATH as STEAM_VERSION_PATH
from radar_backend.adapters.public_shards import build
from radar_backend.publication.activity_origins import (
    ACTIVITY_ORIGINS_PATH, catalog_activity_origins, freeze_activity_context,
)
from radar_backend.publication.growth import growth_publication_payload

FRONTEND = "danielet087/game-trend-radar"
BACKEND = "danielet087/game-trend-radar-backend"
CATALOG_PATHS = (
    "data/index.json", "data/calendar", "data/games", "data/lists",
    "data/steam_upcoming.json", "data/catalog.json", ACTIVITY_ORIGINS_PATH,
)
# followers.json: each game's latest official count, small enough for every list page.
# steam_version_followers.json: the counts of games no list has (domain/steam_versions.py), for their own pages.
GROWTH_PATHS = ("data/insights-state.json", "data/activity.json", "data/growth.json", "data/followers.json",
                STEAM_VERSION_PATH)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path: Path, *, optional: bool = False):
    if optional and not path.exists():
        return {}
    def bad_constant(value):
        raise ValueError(f"Non-finite JSON number: {value}")
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_pairs,
                       parse_constant=bad_constant)
    snapshot_revision(value)  # Reject values unsupported by the shared contract.
    return value


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                         encoding="utf-8")
    temporary.replace(path)


def validate_json_paths(root: Path, paths):
    """Existing corrupt files must not be silently replaced by builder defaults."""
    for name in paths:
        path = root / name
        if path.is_dir():
            for item in path.rglob("*.json"):
                read_json(item)
        elif path.exists():
            read_json(path)


def frontend_workspace(root: Path):
    """The frontend source's newest database snapshot, written into ``root`` (created if missing)."""
    from radar_core.storage.workspace import DatabaseWorkspace
    Path(root).mkdir(parents=True, exist_ok=True)
    return DatabaseWorkspace(root, FRONTEND, disposable_workspace=True)


def backend_workspace(root: Path):
    """The job's own checkout, whose data files were loaded from the backend source.

    It is the workspace itself because replayed batches run the backend's code
    there (``python -m radar_backend...``) and later steps read its data files.
    """
    from radar_core.storage.workspace import DatabaseWorkspace
    return DatabaseWorkspace(root, BACKEND, disposable_workspace=True)


def loaded_snapshot(root: Path) -> dict:
    """The backend snapshot this checkout last loaded or published; reads no database."""
    from radar_core.storage.workspace import hydrated_head
    head = hydrated_head(root, BACKEND)
    if head is None:
        raise ValueError("Load the backend state from the database before using this checkout")
    return head


def state_revision(root: Path) -> str:
    """The manifest digest that names ``loaded_snapshot`` as a publication's input."""
    return loaded_snapshot(root)["manifest_digest"]


def require_current_followers(root: Path, source: dict):
    """An older source must not roll back a newer published official count."""
    for incoming in source["games"]:
        if not isinstance(incoming, dict) or type(incoming.get("appid")) is not int:
            raise ValueError("Invalid authoritative Steam AppID")
        path = root / "data/games" / f"{incoming['appid']}.json"
        if not path.exists():
            continue
        previous = read_json(path)
        old_time = timestamp(previous.get("follower_checked_at"))
        new_time = timestamp(incoming.get("follower_checked_at"))
        if old_time and (new_time is None or new_time < old_time):
            raise ValueError(f"Stale official Followers input for AppID {incoming['appid']}")


def publish_catalog(frontend: Path, source: dict, *, input_revision: str,
                    max_attempts=8, repository=None, now=None, activity_source: str | None = None):
    frozen = deepcopy(source)
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError("Timezone-aware publication clock required")
    if not isinstance(frozen, dict) or not isinstance(frozen.get("games"), list) or not frozen["games"]:
        raise ValueError("Invalid or empty authoritative Steam catalog")
    activity_context = freeze_activity_context(now=clock, activity_source=activity_source)
    revision = snapshot_revision({"steam_master": frozen, "activity_context": activity_context})
    # The source file lives outside the refreshed target checkout and remains
    # identical across races. Neither fetch/reset nor a retry can recollect it.
    with tempfile.TemporaryDirectory(prefix="radar-steam-catalog-") as scratch:
        source_path = Path(scratch) / "master.json"
        write_json(source_path, frozen)
        def apply(root):
            validate_json_paths(root, CATALOG_PATHS)
            require_current_followers(root, frozen)
            previous_catalog = read_json(root / "data/catalog.json", optional=True)
            previous_origins = read_json(root / ACTIVITY_ORIGINS_PATH, optional=True)
            build(source_path, root, authoritative_future=True, now=clock)
            origins = catalog_activity_origins(
                previous_origins, previous_catalog, read_json(root / "data/catalog.json"),
                **activity_context, payload_revision=revision,
            )
            if origins != previous_origins and (previous_origins or origins["events"]):
                write_json(root / ACTIVITY_ORIGINS_PATH, origins)
        return publish_with_retry(
            repository or frontend_workspace(frontend), apply,
            paths=CATALOG_PATHS, message="data: publish consistent Steam catalog",
            input_revision=input_revision, payload_revision=revision, max_attempts=max_attempts,
        )


def publish_growth(frontend: Path, report: dict, *, input_revision: str, code: Path,
                   max_attempts=5, repository=None, now=None, published_report: dict | None = None,
                   steam_version_counts: dict | None = None):
    """``code`` is a checkout of the frontend's code: its scripts/build_radar_insights.py renders the files.

    ``steam_version_counts`` goes out as it is; None leaves the published file alone.
    """
    version_counts = deepcopy(steam_version_counts)
    frozen = deepcopy(report)
    builder = Path(code).resolve() / "scripts/build_radar_insights.py"
    if not builder.is_file():
        raise ValueError("The frontend insights builder is missing from the code checkout")
    if not isinstance(frozen, dict) or not isinstance(frozen.get("measurements"), list):
        raise ValueError("Malformed frozen growth collection result")
    clock = timestamp(frozen["generated_at"]) if frozen.get("generated_at") else now
    if ((frozen.get("generated_at") and clock is None)
            or (clock is not None and (clock.tzinfo is None or clock.utcoffset() is None))
            or (now is not None and (now.tzinfo is None or now.utcoffset() is None))):
        raise ValueError("Timezone-aware growth observation clock required")
    # Delivery metadata does not constitute a new measurement revision.
    payload = {key: value for key, value in frozen.items()
               if key not in {"job_result", "publication_receipt", "checkpoint_receipt"}}
    revision = snapshot_revision(payload if version_counts is None else {**payload, STEAM_VERSION_PATH: version_counts})
    applied = {}
    with tempfile.TemporaryDirectory(prefix="radar-steam-growth-") as scratch:
        measurements = Path(scratch) / "measurements.json"
        write_json(measurements, payload)
        def apply(root):
            nonlocal clock
            # Availability expires independently of frozen observations. A
            # retry must evaluate the newest target with its own real clock.
            delivery_clock = now or datetime.now(timezone.utc)
            if clock is None:
                clock = delivery_clock
            validate_json_paths(root, (*GROWTH_PATHS, "data/catalog.json",
                                      "data/nintendo_upcoming.json", "data/nintendo_refresh_status.json"))
            current = growth_publication_payload(payload, read_json(root / "data/catalog.json"), delivery_clock)
            # Replay the same measurements against the newest accepted cohort;
            # a push race can invalidate completeness without losing history.
            write_json(measurements, current)
            subprocess.run([sys.executable, "-B", str(builder),
                            "--data-dir", str(root / "data"), "--measurements", str(measurements),
                            "--observed-at", clock.isoformat()],
                           check=True, capture_output=True, text=True,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            if version_counts is not None:
                write_json(root / STEAM_VERSION_PATH, version_counts)
            applied.clear()
            applied.update(current)
        receipt = publish_with_retry(
            repository or frontend_workspace(frontend), apply,
            paths=GROWTH_PATHS,
            message="data: record official growth observations through the release day",
            input_revision=input_revision, payload_revision=revision, max_attempts=max_attempts,
        )
        if published_report is not None:
            # Do not expose a candidate render as acknowledged public coverage.
            published_report.clear()
            published_report.update({**deepcopy(frozen), **deepcopy(applied)})
        return receipt
