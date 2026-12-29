"""Keep only the files that are read back in the older Twitch evidence pins (one time).

Until 2026-12-29 each pin held four files; the content backend reads two of them.
Each older pin gets a two-file replacement for the same snapshot, which is
compared with the original before the original is deleted. The default only
reports. Stopping halfway is safe: run it again. Pins imported from Git stay.

The hourly storage sync reclaims the bytes on Turso and D1; the SQL backups
keep the old pins. Remove this file, its test and its workflow after the run.
"""
from __future__ import annotations

import argparse
import json
import re

from radar_core.storage import documents, primary_store
from radar_core.storage.sql import StorageError, TursoClient

from radar_backend.jobs.reconcile_twitch_official_queue import FRONTEND_SOURCE, PROOF_PATHS, PROOF_PIN
from scripts.storage_evidence_retention import evidence_rows

OLD_PIN = re.compile(r"steam-twitch-[0-9a-f]{64}")
SAME = ("source_id", "origin_manifest_digest", "generation", "revision", "captured_at")


def pin_row(client, evidence_id):
    return dict(client.execute("SELECT * FROM radar_evidence WHERE evidence_id=?", (evidence_id,))[0])


def contents(client, digest):
    return documents._read_manifests(client, {digest})[0][digest]


def replace(client, evidence_id):
    old = pin_row(client, evidence_id)
    if old["source_id"] != FRONTEND_SOURCE:
        raise StorageError("INVALID_EVIDENCE", "An older pin belongs to another source.")
    new_id = PROOF_PIN + old["origin_manifest_digest"]
    primary_store.pin_evidence(client, FRONTEND_SOURCE, revision=old["origin_manifest_digest"],
                               paths=PROOF_PATHS, evidence_id=new_id)
    new = pin_row(client, new_id)
    before = contents(client, old["manifest_digest"])
    if (any(new[key] != old[key] for key in SAME)
            or contents(client, new["manifest_digest"]) != {path: before[path] for path in PROOF_PATHS}):
        raise StorageError("EVIDENCE_CONFLICT", "A replacement differs from the pin it replaces.")
    primary_store.release_evidence(client, evidence_id)


def saving(client, old):
    """Stored bytes only the unread files of these pins still need."""
    with primary_store.maintenance(client, "read"):
        digests, ids = ({row[key] for row in old} for key in ("manifest_digest", "evidence_id"))
        roots = {head["manifest_digest"] for head in documents._heads(client)}
        roots.update(row["manifest_digest"] for row in evidence_rows(client) if row["evidence_id"] not in ids)
        roots.update(row["manifest_digest"] for row in client.execute(
            "SELECT manifest_digest FROM radar_operations WHERE delivery_target='git' AND projection_git_revision IS NULL"))
        roots.update(row["manifest_digest"] for row in client.execute(
            "SELECT manifest_digest FROM radar_outbox WHERE acked_at IS NULL"))
        manifests, _, _ = documents._read_manifests(client, roots | digests)
        kept = documents._manifest_objects(manifests, roots)
        kept |= {manifests[digest][path]["digest"] for digest in digests for path in PROOF_PATHS}
        freed = documents._manifest_objects(manifests, digests) - kept
        objects = documents._get_objects(client, kept | freed)
        sizes = {row["digest"]: row["bytes"] for row in client.execute(
            "SELECT digest,LENGTH(payload) AS bytes FROM radar_chunks")}
    chunks = (documents._chunk_ids({digest: objects[digest] for digest in freed})
              - documents._chunk_ids({digest: objects[digest] for digest in kept}))
    return sum(sizes[digest] for digest in chunks), sum(sizes.values())


def run(client, *, apply=False):
    old = [row for row in evidence_rows(client) if OLD_PIN.fullmatch(row["evidence_id"])]
    freed, stored = saving(client, old) if old else (0, None)
    report = {"mode": "apply" if apply else "dry_run", "older_pins": len(old),
              "reclaimable_bytes": freed, "stored_bytes": stored, "replaced": 0}
    if apply:
        for row in old:
            replace(client, row["evidence_id"])
            report["replaced"] += 1
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Replace them; the default only reports.")
    args = parser.parse_args(argv)
    print(json.dumps(run(TursoClient.from_env(budget_seconds=1500), apply=args.apply), indent=2))


if __name__ == "__main__":
    main()
