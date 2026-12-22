"""Stop dispatch intents from waiting for a Git push that will never happen.

Until 2026-12-22 every ``steam-content-*`` write asked for a Git projection,
although this source stopped projecting to Git on 2026-12-09. Those receipts
stay pending forever, and garbage collection keeps one full checkpoint
snapshot for each. This marks them ``database_only``, the target such writes
now use. Receipts, current documents and evidence pins are not deleted; the
next storage sync copies the change to D1 and reclaims the old snapshots on
both databases. Daily SQL backups keep the snapshots they already hold.

The default only reports. ``--apply`` needs the pending count of that report,
and nothing is changed if the count differs or if Git projection is on.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from radar_core.storage import data_home, documents, primary_store
from radar_core.storage.sql import SqliteClient, StorageError, TursoClient

SOURCE = "danielet087/game-trend-radar-backend@main"
PREFIX = "steam-content-"
WHERE = ("source_id=? AND substr(operation_id,1,?)=? AND delivery_target='git' "
         "AND projection_git_revision IS NULL")
ARGS = (SOURCE, len(PREFIX), PREFIX)


def pending(client):
    return [dict(row) for row in client.execute(
        "SELECT operation_id,generation,manifest_digest,captured_at FROM radar_operations "
        f"WHERE {WHERE} ORDER BY generation", ARGS)]


def reclaimable_bytes(client, rows):
    """Encoded chunk bytes that only these receipts keep alive."""
    names = {row["operation_id"] for row in rows}
    roots = {head["manifest_digest"] for head in documents._heads(client)}
    for query in ("SELECT manifest_digest FROM radar_evidence",
                  "SELECT manifest_digest FROM radar_outbox WHERE acked_at IS NULL"):
        roots.update(row["manifest_digest"] for row in client.execute(query))
    roots.update(row["manifest_digest"] for row in client.execute(
        "SELECT source_id,operation_id,manifest_digest FROM radar_operations "
        "WHERE delivery_target='git' AND projection_git_revision IS NULL")
        if (row["source_id"], row["operation_id"]) not in {(SOURCE, name) for name in names})
    every = roots | {row["manifest_digest"] for row in rows}
    manifests, _, _ = documents._read_manifests(client, every)
    kept = documents._manifest_objects(manifests, roots)
    freed = documents._manifest_objects(manifests, every) - kept
    objects = documents._get_objects(client, kept | freed)
    chunks = (documents._chunk_ids({digest: objects[digest] for digest in freed})
              - documents._chunk_ids({digest: objects[digest] for digest in kept}))
    sizes = {row["digest"]: row["bytes"] for row in client.execute(
        "SELECT digest,LENGTH(payload) AS bytes FROM radar_chunks")}
    return sum(sizes[digest] for digest in chunks), sum(sizes.values())


def run(client, *, apply=False, expected=None):
    if apply and (type(expected) is not int or expected < 1):
        raise ValueError("--apply requires the pending count of a report as --expected")
    # One lease: no writer can add a receipt between the count and the change.
    with primary_store.maintenance(client, "write"):
        if data_home.mode(client, SOURCE)["git_projection"]:
            raise StorageError("GIT_PROJECTION_ON", "A push can still acknowledge these receipts.")
        rows = pending(client)
        freed, total = reclaimable_bytes(client, rows)
        report = {"mode": "apply" if apply else "dry_run", "pending": len(rows),
                  "oldest": rows[0]["captured_at"] if rows else None,
                  "newest": rows[-1]["captured_at"] if rows else None,
                  "reclaimable_chunk_bytes": freed, "total_chunk_bytes": total, "changed": 0}
        if apply:
            if len(rows) != expected:
                return {**report, "status": "refused", "error": "COUNT_CHANGED", "expected": expected}
            owner, fence, nonce = primary_store.proof(client)
            changed = client.execute(
                "UPDATE radar_operations SET delivery_target='database_only',"
                f"writer_owner=?,writer_fence=?,writer_nonce=? WHERE {WHERE} RETURNING operation_id",
                (owner, fence, nonce, *ARGS))
            report["changed"] = len(changed)
            report["pending_after"] = len(pending(client))
        return {**report, "status": "passed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Change the receipts; the default only reports.")
    parser.add_argument("--expected", type=int, help="The pending count that the report showed.")
    parser.add_argument("--sqlite", type=Path, help="Use a local SQLite database instead of Turso.")
    args = parser.parse_args(argv)
    client = None
    try:
        client = SqliteClient(args.sqlite) if args.sqlite else TursoClient.from_env(budget_seconds=600)
        report = run(client, apply=args.apply, expected=args.expected)
    except (StorageError, ValueError) as error:
        report = {"status": "failed", "error": getattr(error, "code", "INVALID_ARGUMENT")}
    finally:
        if isinstance(client, SqliteClient):
            client.close()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("## Release waiting Git projections\n\n```json\n" + text + "\n```\n")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
