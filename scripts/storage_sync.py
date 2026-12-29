"""Replicate the primary database to D1, clean up old snapshots and export backups.

All mutations must run under the storage workflow's exclusive concurrency key.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from zoneinfo import ZoneInfo

from radar_backend.adapters.standby_status import full_check_due, record_pass
from radar_backend.storage.sql import D1Client, SqliteClient, StorageError, TursoClient
from radar_backend.storage.sources import SOURCES, source_id
from radar_backend.storage.documents import (
    audit_replica, export_sqlite, garbage_collect, initialize, read_snapshot, sync_replica,
)
from radar_core.storage import usage
from radar_core.storage.primary_store import index_waiting_projections, primary_status, publish_patch, read_files

# Twitch allows a channel's data to be kept for 24 hours. The Twitch collector drops older follower totals
# from the database, but a backup stays for months: it goes without them, and a restored database looks them
# up again.
NOT_IN_BACKUPS = {"danielet087/game-trend-radar-twitch-backend@main": ("data/twitch_followers_cache.json",)}


def _failure(report, stage, error):
    entry = {"stage": stage, "code": error.code if isinstance(error, StorageError) else "UNEXPECTED_ERROR"}
    if getattr(error, "detail", None):
        entry["detail"] = error.detail
    report["errors"].append(entry)


def _heads(client):
    return {row["source_id"]: row for row in client.execute("SELECT * FROM radar_sources ORDER BY source_id")}


def source_heads(primary):
    """Every configured source's newest snapshot; each must be an active primary."""
    results, errors = [], []
    existing = _heads(primary)
    for spec in SOURCES:
        identity = source_id(spec)
        if identity in existing and primary_status(primary, identity).get("active"):
            results.append(existing[identity])
        else:
            errors.append({"stage": identity, "code": "PRIMARY_NOT_ACTIVE"})
    return results, errors


def verify_heads(primary, replica, *, require_complete=False, target_heads=None):
    """Verify captured replication targets, or an exact static pair of stores.

    A replica beyond a captured target is accepted only when its complete head
    matches authoritative primary history. Equal generations may never differ.
    """
    left = _heads(primary) if target_heads is None else {row["source_id"]: row for row in target_heads}
    right = _heads(replica)
    if require_complete and set(left) != {source_id(spec) for spec in SOURCES}:
        raise StorageError("INCOMPLETE_SOURCES", "All configured sources must be present before full-system verification.")
    if set(left) != set(right):
        raise StorageError("REPLICA_MISMATCH", "Primary and standby source coverage differs.")
    fields = ("revision", "manifest_digest", "generation", "captured_at")
    for name, head in left.items():
        if target_heads is not None and right[name]["generation"] > head["generation"]:
            # Read D1 before taking this short primary lease; D1 network waits
            # must never retain the primary's publication lock.
            from radar_core.storage.primary_store import maintenance
            with maintenance(primary, "read"):
                authoritative = primary.execute("SELECT revision,manifest_digest,generation,captured_at FROM radar_outbox "
                                                "WHERE source_id=? AND generation=?", (name, right[name]["generation"]))
                if not authoritative:
                    authoritative = primary.execute("SELECT revision,manifest_digest,generation,captured_at FROM radar_sources "
                                                    "WHERE source_id=? AND generation=?", (name, right[name]["generation"]))
                if not authoritative:
                    # GC can remove an acknowledged outbox row after the
                    # primary advances again. Committed operation receipts
                    # retain that generation's authoritative head independently.
                    authoritative = primary.execute("SELECT revision,manifest_digest,generation,captured_at FROM radar_operations "
                                                    "WHERE source_id=? AND generation=? LIMIT 1", (name, right[name]["generation"]))
            if not authoritative or any(authoritative[0][field] != right[name][field] for field in fields):
                raise StorageError("REPLICA_MISMATCH", "Standby progress differs from authoritative primary history.")
            continue
        if any(head[field] != right[name][field] for field in fields):
            raise StorageError("REPLICA_MISMATCH", "Primary and standby snapshots differ.")
    return {"status": "passed", "source_count": len(left),
            "scope": "captured_replication_targets" if target_heads is not None else "current_heads"}


def verify_snapshots(primary, replica, *, require_complete=False):
    """Compare bytes together with the immutable generation actually read.

    Independent databases cannot guarantee a simultaneous capture while writers
    are active. Distinguish that inconclusive case from same-generation damage.
    """
    names, replica_names = set(_heads(primary)), set(_heads(replica))
    if require_complete and names != {source_id(spec) for spec in SOURCES}:
        raise StorageError("INCOMPLETE_SOURCES", "All configured sources must be present before full-system verification.")
    if names != replica_names:
        raise StorageError("REPLICA_MISMATCH", "Primary and standby source coverage differs.")
    files = 0
    for identity in sorted(names):
        left_head, left = read_snapshot(primary, identity)
        right_head, right = read_snapshot(replica, identity)
        if left_head["generation"] != right_head["generation"]:
            raise StorageError("REPLICA_GENERATION_CHANGED", "Independent snapshot captures differ in generation; verify again after replication catches up.")
        if left_head != right_head or left != right:
            raise StorageError("REPLICA_MISMATCH", "Same-generation primary and standby snapshot bytes differ.")
        files += len(left)
    return {"status": "passed", "source_count": len(names), "scope": "matching_immutable_snapshots"}, files


def leave_out(path):
    """Delete the NOT_IN_BACKUPS documents and their stored bytes from an exported copy."""
    copy, left_out = SqliteClient(path), []
    try:
        for identity in sorted(NOT_IN_BACKUPS.keys() & _heads(copy).keys()):
            head, files = read_files(copy, identity, NOT_IN_BACKUPS[identity])
            if files:
                publish_patch(copy, identity, base_generation=head["generation"], changed={}, deleted=tuple(files),
                              operation_id=f"left-out-of-backup:{head['generation']}")
                left_out += [head["manifest"][name]["digest"] for name in files]
        if left_out:
            # Only the current heads count here: the copy's older events are nobody's queue.
            garbage_collect(copy, exclusive=True, replica_mode=True)
            kept = {row["digest"] for row in copy.execute("SELECT digest FROM radar_objects")}
            if kept & set(left_out):
                raise StorageError("BACKUP_KEEPS_SHORT_LIVED_DATA", "An older snapshot in the backup still holds a document that must not be in it.")
    finally:
        copy.close()
    return len(left_out)


def _make_backup(primary, output):
    """Produce standard SQL and verify restoration before publishing any file."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    sqlite_path = output / "radar.sqlite"
    export_report = export_sqlite(primary, sqlite_path)
    export_report["left_out"] = leave_out(sqlite_path)
    sql_path = output / "radar.sql.gz"
    with sqlite3.connect(sqlite_path) as database, gzip.open(sql_path, "wt", encoding="utf-8", newline="\n", compresslevel=6) as compressed:
        for line in database.iterdump():
            compressed.write(line + "\n")
    # Restore the generated artifact itself, not merely the original database.
    restored_path = output / "restore-check.sqlite"
    with sqlite3.connect(restored_path) as restored, gzip.open(sql_path, "rt", encoding="utf-8") as compressed:
        restored.executescript(compressed.read())
        if restored.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise StorageError("RESTORE_FAILED", "SQL backup integrity verification failed.")
    original, restored = SqliteClient(sqlite_path), SqliteClient(restored_path)
    try:
        expected = _heads(original)
        verify_heads(original, restored)
        files, raw_bytes = 0, 0
        for identity in expected:
            _, source_files = read_snapshot(restored, identity)
            files += len(source_files)
            raw_bytes += sum(map(len, source_files.values()))
        from radar_core.storage.documents import SCHEMA_VERSION
        manifest = {"schema_version": SCHEMA_VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
                    "format": "SQLite SQL dump, gzip compressed", "restore_verified": True,
                    "sources": list(expected.values()), "file_count": files, "raw_bytes": raw_bytes,
                    "export": export_report}
    finally:
        original.close()
        restored.close()
    manifest_path = output / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    checksums = output / "SHA256SUMS"
    checksums.write_text("".join(hashlib.sha256(path.read_bytes()).hexdigest() + "  " + path.name + "\n"
                                 for path in (sql_path, manifest_path)), encoding="ascii")
    restored_path.unlink()
    sqlite_path.unlink()
    return manifest, [sql_path, manifest_path, checksums]


def make_backup(primary, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".restore-check-", dir=output) as scratch:
        manifest, paths = _make_backup(primary, scratch)
        final_paths = []
        # The checksum file is installed last. A partial install cannot be
        # mistaken for a verified release by the checksum-validating publisher.
        for path in paths:
            destination = output / path.name
            path.replace(destination)
            final_paths.append(destination)
        return manifest, final_paths


def capacity(size):
    return {"encoded_chunk_bytes": size, "warning": size >= 300 * 1024 * 1024,
            "warning_threshold_bytes": 300 * 1024 * 1024,
            "note": "Encoded payload only; database indexes/metadata add overhead. D1 Free cap is 500 MB per database."}


def standby_changes(report, full, now):
    """What this pass tells the watchdog and the next pass about both databases."""
    clean = not any(error["stage"] in {"replication", "replica_audit"} for error in report["errors"])
    stamp = now.isoformat(timespec="seconds")
    changes = {"schema_version": 1, "last_pass_clean": clean}
    if "size_after" in report.get("replica_usage", {}):
        changes.update(checked_at=stamp, d1_bytes=report["replica_usage"]["size_after"],
                       payload_bytes=report.get("replica_capacity", {}).get("encoded_chunk_bytes"))
    if clean and full:
        changes["last_full_check_at"] = stamp
    if "primary_usage" in report:
        changes["primary_usage"] = {name: value for name, value in report["primary_usage"].items() if name != "jobs"}
    return changes


def run(args):
    report = {"started_at": datetime.now(timezone.utc).isoformat(), "mode": args.mode,
              "storage_stage": "turso_primary_with_d1_replica", "errors": [], "warnings": []}
    primary = SqliteClient(args.primary_sqlite) if args.primary_sqlite else TursoClient.from_env(budget_seconds=1500)
    replica = None
    full_replica_check = getattr(args, "full_replica_check", False)
    repository = os.environ.get("GITHUB_REPOSITORY", "danielet087/game-trend-radar-backend")
    token = os.environ.get("GH_TOKEN", "")
    record_standby = getattr(args, "record_standby", False) and args.mode in {"sync", "replicate"}
    if record_standby and full_check_due(repository, token, now=datetime.now(timezone.utc)):
        full_replica_check = True
    try:
        initialize(primary)
        index_waiting_projections(primary)
        usage.prepare(primary)
        if args.mode == "sync":
            report["sources"], errors = source_heads(primary)
            report["errors"].extend(errors)
        if args.mode == "export" or args.daily_backup:
            from radar_backend.storage.backup_release import (
                daily_backup_exists, hide_public_backups, publish_daily_backup)
            now = datetime.now(ZoneInfo("Asia/Taipei"))
            day = now.date().isoformat()
            # A backup made on request is kept beside the day's own one.
            label = now.strftime("export-%H%M%S") if args.mode == "export" else None
            try:
                if args.publish_backup and label is None and daily_backup_exists(repository, day, token):
                    report["backup"] = {"status": "already_verified_today"}
                elif set(_heads(primary)) != {source_id(spec) for spec in SOURCES}:
                    raise StorageError("INCOMPLETE_BACKUP", "All configured sources must have a complete snapshot before publishing a system backup.")
                else:
                    manifest, paths = make_backup(primary, args.backup_dir)
                    report["backup"] = {"status": "passed", "restore_verified": True,
                                        "file_count": manifest["file_count"], "raw_bytes": manifest["raw_bytes"],
                                        "left_out": manifest.get("export", {}).get("left_out", 0)}
                    if args.publish_backup:
                        report["backup"]["release"] = publish_daily_backup(repository, day, token, paths, label=label)
                    full_replica_check = True
            except Exception as error:
                _failure(report, "backup", error)
            if args.publish_backup:
                try:
                    hidden = hide_public_backups(repository, day, token)
                    if hidden:
                        report["backups_hidden"] = hidden
                except Exception as error:
                    _failure(report, "backup_visibility", error)
        if args.mode in {"sync", "replicate"}:
            try:
                replica = SqliteClient(args.replica_sqlite) if args.replica_sqlite else D1Client.from_env(budget_seconds=600)
                initialize(replica)
                index_waiting_projections(replica)
                # Every receipt is compared in a Taipei day's first pass, and again after a failed one.
                report["replication"] = sync_replica(primary, replica, max_events=100, full=full_replica_check)
                for error in report["replication"].get("errors", []):
                    report["errors"].append({"stage": "replication", **error})
                if report["replication"].get("events_pending_in_target", 0):
                    report["errors"].append({"stage": "replication", "code": "REPLICATION_PENDING"})
                report["consistency"] = verify_heads(primary, replica, require_complete=True,
                                                     target_heads=report["replication"]["target_heads"])
            except Exception as error:
                _failure(report, "replication", error)
        if args.mode == "verify" or (full_replica_check and replica is not None):
            try:
                if replica is None:
                    replica = SqliteClient(args.replica_sqlite) if args.replica_sqlite else D1Client.from_env(budget_seconds=600)
                if args.mode == "verify":
                    report["consistency"], report["verified_files"] = verify_snapshots(primary, replica, require_complete=True)
                else:
                    report["replica_audit"] = audit_replica(replica)
            except Exception as error:
                _failure(report, "replica_audit", error)
        if args.mode in {"sync", "replicate"}:
            for name, client, is_replica in (("primary", primary, False), ("replica", replica, True)):
                if client is None:
                    continue
                try:
                    gc = garbage_collect(client, max_delete=10000, replica_mode=is_replica, exclusive=True)
                    report[name + "_gc"] = gc
                    report[name + "_capacity"] = capacity(gc["encoded_chunk_bytes"])
                    if report[name + "_capacity"]["warning"]:
                        report["warnings"].append({"stage": name, "code": "CAPACITY_WARNING"})
                except Exception as error:
                    _failure(report, name + "_maintenance", error)
        if isinstance(replica, D1Client):
            report["replica_usage"] = replica.usage
        try:
            report["primary_usage"] = usage.month(primary, datetime.now(timezone.utc))
        except Exception as error:
            _failure(report, "primary_usage", error)
        if record_standby:
            try:
                report["standby_record"] = standby_changes(report, full_replica_check, datetime.now(timezone.utc))
                record_pass(repository, token, report["standby_record"])
            except Exception as error:
                _failure(report, "standby_record", error)
        report["status"] = "passed" if not report["errors"] else "degraded"
        return report
    finally:
        for client in (primary, replica):
            if isinstance(client, SqliteClient):
                client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("sync", "replicate", "verify", "export"), default="sync")
    parser.add_argument("--report-path", type=Path, required=True)
    parser.add_argument("--primary-sqlite", type=Path)
    parser.add_argument("--replica-sqlite", type=Path)
    parser.add_argument("--backup-dir", type=Path, default=Path("output/storage-backup"))
    parser.add_argument("--daily-backup", action="store_true")
    parser.add_argument("--publish-backup", action="store_true")
    parser.add_argument("--full-replica-check", action="store_true",
                        help="Read and verify every retained standby payload after syncing.")
    parser.add_argument("--record-standby", action="store_true",
                        help="Keep the standby's size and last full check for the watchdog and the next pass.")
    args = parser.parse_args(argv)
    try:
        report = run(args)
    except Exception as error:
        report = {"status": "failed", "errors": [{"stage": "initialization", "code": error.code if isinstance(error, StorageError) else "UNEXPECTED_ERROR"}]}
    args.report_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    args.report_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    for warning in report.get("warnings", []):
        print(f"::warning title=Radar storage capacity::{warning['stage']} encoded payload exceeds the warning threshold.")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("## Radar database storage\n\n```json\n" + text + "\n```\n")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
