"""CLI composition for Steam snapshot publication and durable receipts."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from radar_backend.domain import steam_versions
from radar_backend.publication.checkpoint_delivery import CHECKPOINT, publish_growth_checkpoint, publish_queue_batch
from radar_backend.publication.steam import (
    FRONTEND, publish_catalog, publish_growth, read_json, state_revision, write_json,
)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    render = commands.add_parser("render-queue-status", help="Render an offline queue snapshot with a frozen clock")
    render.add_argument("--observed-at", required=True)
    dispatch = commands.add_parser("apply-dispatch-batch", help="Apply only persisted content-dispatch receipts")
    dispatch.add_argument("--batch", type=Path, required=True)
    frontend = commands.add_parser("frontend-input",
                                   help="Write the frontend source's newest database snapshot into a folder")
    frontend.add_argument("--root", type=Path, default=Path("frontend"))
    for command in ("catalog", "growth", "growth-checkpoint", "queue"):
        item = commands.add_parser(command)
        item.add_argument("--repo", type=Path, default=Path("frontend") if command in {"catalog", "growth"} else Path("."))
        item.add_argument("--input-revision", default="")
        item.add_argument("--receipt", type=Path, default=Path(f"output/steam-{command}-publication.json"))
        item.add_argument("--max-attempts", type=int, default=8 if command == "catalog" else 5)
        if command == "catalog":
            item.add_argument("--input", type=Path, default=Path("data/steam_upcoming_master.json"))
            item.add_argument("--skip-missing-batch", type=Path)
            item.add_argument("--if-behind", action="store_true",
                              help="Publish only when a listed game's release on the site differs from the input's")
        if command == "growth":
            item.add_argument("--report", type=Path, default=Path("output/public-growth.json"))
            # The frontend's code (scripts/build_radar_insights.py), checked out apart from its data.
            item.add_argument("--frontend-code", type=Path, default=Path("frontend-code"))
        if command == "growth-checkpoint":
            item.add_argument("--baseline", type=Path, default=Path("output/growth-checkpoint-baseline.json"))
            item.add_argument("--observed", type=Path, default=Path(CHECKPOINT))
            item.add_argument("--report", type=Path, default=Path("output/public-growth.json"))
        if command == "queue":
            item.add_argument("--batch", type=Path, required=True)
            item.add_argument("--kind", choices=("twitch", "groups", "dispatch"), required=True)
    return result


def validate_receipt_path(args):
    receipt = args.receipt.resolve()
    current = Path.cwd().resolve()
    target = args.repo.resolve()
    protected = [getattr(args, name, None) for name in (
        "input", "report", "baseline", "observed", "batch", "skip_missing_batch")]
    if any(path is not None and receipt == path.resolve() for path in protected):
        raise ValueError("Publication receipt must not overwrite an immutable input")
    if receipt.suffix != ".json":
        raise ValueError("Publication receipt must be a JSON artifact")
    if receipt.is_relative_to(current) and not receipt.is_relative_to(current / "output"):
        raise ValueError("In-checkout publication receipts belong in output artifacts")
    if args.command in {"catalog", "growth"} and receipt.is_relative_to(target):
        raise ValueError("Publication receipt must remain outside the public target checkout")
    if args.command in {"growth-checkpoint", "queue"} and receipt.is_relative_to(target):
        if not receipt.is_relative_to(target / "output"):
            raise ValueError("Backend publication receipt must remain outside persisted source data")


def main(argv=None):
    args = parser().parse_args(argv)
    if args.command == "apply-dispatch-batch":
        from radar_backend.adapters.twitch_intake import MASTER, STATE, CHECKPOINT as QUEUE_CHECKPOINT, apply_queue_batch
        batch = read_json(args.batch)
        if (not isinstance(batch, dict) or batch.get("records") != []
                or "follower_candidates" in batch):
            raise ValueError("Dispatch receipt must not modify admissions or queue candidates")
        master, state, checkpoint = read_json(MASTER), read_json(STATE, optional=True), read_json(QUEUE_CHECKPOINT)
        next_master, next_state, next_checkpoint = apply_queue_batch(master, state, checkpoint, batch)
        if next_master != master or next_checkpoint != checkpoint:
            raise ValueError("Dispatch receipt attempted to modify non-owned queue state")
        if next_state != state or not STATE.is_file():
            write_json(STATE, next_state)
        return 0
    if args.command == "frontend-input":
        # The growth collector reads the published catalog from this folder, and
        # the growth publication later starts from the same snapshot.
        from radar_core.storage.workspace import hydrate_directory
        head = hydrate_directory(args.root, FRONTEND)
        print(f"STEAM_FRONTEND_INPUT generation={head['generation']} revision={head['manifest_digest']}")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as handle:
                handle.write(f"revision={head['manifest_digest']}\n")
        return 0
    if args.command == "render-queue-status":
        from radar_backend.adapters.scheduler_status import export_status
        from radar_backend.domain.growth import timestamp
        observed = timestamp(args.observed_at)
        if observed is None:
            raise ValueError("Timezone-aware queue publication clock required")
        export_status(now=observed)
        return 0
    validate_receipt_path(args)
    # A report from an earlier invocation is never a fresh push receipt.
    args.receipt.unlink(missing_ok=True)
    if args.command == "catalog" and args.skip_missing_batch and not args.skip_missing_batch.is_file():
        print("STEAM_PUBLICATION_SKIPPED discovery_only")
        return 0
    if args.command == "catalog" and args.if_behind:
        from radar_core.storage import primary
        from radar_backend.adapters.public_shards import releases_behind
        behind = releases_behind(read_json(args.input), primary.read_json(FRONTEND, "data/catalog.json"),
                                 now=datetime.now(timezone.utc))
        if not behind:
            print("STEAM_RELEASES_UNCHANGED")
            return 0
        print("STEAM_RELEASES_BEHIND", *behind)
    revision = args.input_revision or state_revision(Path.cwd())
    if args.command in {"catalog", "growth"}:
        # One commit to the frontend source in the database; nothing is cloned or pushed.
        common = dict(input_revision=revision, max_attempts=args.max_attempts)
        if args.command == "catalog":
            receipt = publish_catalog(args.repo.resolve(), read_json(args.input), **common)
        else:
            published_report = {}
            # The checkout holds the state the growth-checkpoint step just saved.
            counts = steam_versions.public_counts(read_json(Path(CHECKPOINT), optional=True),
                                                  read_json(Path(steam_versions.LIST_PATH), optional=True),
                                                  datetime.now(timezone.utc))
            receipt = publish_growth(args.repo.resolve(), read_json(args.report), code=args.frontend_code,
                                     published_report=published_report, steam_version_counts=counts, **common)
            # The final delivery gate reads this report. Keep its cohort bound
            # to the exact successful publication attempt, including retries.
            write_json(args.report, published_report)
        acknowledgement = "published=true"
    elif args.command == "growth-checkpoint":
        persisted_report = {}
        receipt = publish_growth_checkpoint(args.repo.resolve(), read_json(args.baseline),
                    read_json(args.observed), read_json(args.report), input_revision=revision,
                    max_attempts=args.max_attempts, persisted_report=persisted_report)
        write_json(args.report, persisted_report)
        acknowledgement = "state_persisted=true"
    else:
        receipt = publish_queue_batch(args.repo.resolve(), read_json(args.batch), kind=args.kind,
                    input_revision=revision, max_attempts=args.max_attempts)
        acknowledgement = "state_persisted=true"
    write_json(args.receipt, receipt.to_dict())
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(acknowledgement + "\n")
    print("STEAM_PUBLICATION", json.dumps(receipt.to_dict(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
