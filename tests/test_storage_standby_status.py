"""The standby record: what the watchdog reads, and when the next pass must check everything."""
import base64
from argparse import Namespace
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch

import pytest
import requests

from radar_backend.adapters import standby_status
from radar_backend.storage import documents as store
from radar_backend.storage.sources import SOURCES, source_id
from radar_backend.storage.sql import SqliteClient, StorageError
from radar_core.storage import primary_store
from scripts import storage_sync as sync

REPOSITORY = "owner/backend"
NOW = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)  # 09:00 in Taipei


class Contents:
    """GitHub's contents API for the one file; the first ``conflicts`` writes lose a race."""
    def __init__(self, record=None, *, conflicts=0, status=200):
        self.record, self.conflicts, self.status = record, conflicts, status
        self.version, self.requests = 1, []

    def __call__(self, method, url, **options):
        self.requests.append((method, url, options))
        response = requests.Response()
        response.status_code, body = self.status, {}
        if self.status != 200:
            pass
        elif method == "GET":
            response.status_code = 200 if self.record is not None else 404
            body = {"sha": str(self.version), "content": base64.encodebytes(json.dumps(self.record).encode()).decode()}
        elif self.conflicts:
            self.conflicts, self.version, response.status_code = self.conflicts - 1, self.version + 1, 409
        else:
            sent = options["json"]
            assert sent["branch"] == "radar-notification-state"
            assert sent.get("sha") == (str(self.version) if self.record is not None else None)
            self.record, self.version = json.loads(base64.b64decode(sent["content"])), self.version + 1
        response._content = json.dumps(body).encode()
        return response


def github(contents):
    return patch.object(standby_status.requests, "request", contents)


def record(checked=NOW, **values):
    return {"last_pass_clean": True, "last_full_check_at": checked.isoformat(timespec="seconds"), **values}


@pytest.mark.parametrize("contents,due", [
    (Contents(record()), False),
    (Contents(record(NOW - timedelta(hours=8, minutes=59))), False),  # 00:01 today in Taipei, yesterday in UTC
    (Contents(record(NOW - timedelta(hours=9, minutes=1))), True),    # 23:59 yesterday in Taipei
    (Contents(record(last_pass_clean=False)), True),                  # a failed copy may have left a gap
    (Contents({"last_pass_clean": True}), True),                      # no full check has passed yet
    (Contents(), True), (Contents(status=503), True), (Contents([]), True),
])
def test_a_full_check_is_due_until_one_passes_each_taipei_day(contents, due):
    with github(contents):
        assert standby_status.full_check_due(REPOSITORY, "token", now=NOW) is due


def test_an_unreachable_record_counts_as_due():
    with patch.object(standby_status.requests, "request", side_effect=requests.ConnectionError):
        assert standby_status.full_check_due(REPOSITORY, "token", now=NOW) is True


def test_a_pass_is_merged_into_the_record_even_when_another_workflow_moved_the_branch():
    contents, waits = Contents(conflicts=2), []
    with github(contents):
        standby_status.record_pass(REPOSITORY, "token", {"d1_bytes": 1, "last_full_check_at": "x"}, sleep=waits.append)
        standby_status.record_pass(REPOSITORY, "token", {"d1_bytes": 2}, sleep=waits.append)
    assert contents.record == {"d1_bytes": 2, "last_full_check_at": "x"}
    assert waits == [1, 2]
    assert all(url == "https://api.github.com/repos/owner/backend/contents/storage/standby.json"
               and options["allow_redirects"] is False for _, url, options in contents.requests)


@pytest.mark.parametrize("contents", [Contents(status=403), Contents(conflicts=5)])
def test_a_record_that_cannot_be_saved_is_an_error(contents):
    with github(contents), pytest.raises(requests.HTTPError):
        standby_status.record_pass(REPOSITORY, "token", {}, sleep=lambda _: None)


def run_pass(contents, broken=None):
    """One replicate pass between two local databases, recorded like in the workflow."""
    primary, replica = SqliteClient(), SqliteClient()
    replica.usage = {"rows_read": 5, "size_after": 279_000_000}
    store.initialize(primary)
    for spec in SOURCES:
        store.publish_snapshot(primary, source_id(spec), "first", {"data/x.json": b"{}"}, "2026-12-23T00:00:00Z")
    args = Namespace(mode="replicate", primary_sqlite=None, replica_sqlite=None, daily_backup=False,
                     publish_backup=False, record_standby=True)
    failure = StorageError("BROKEN", "")
    with github(contents), patch.object(sync.TursoClient, "from_env", return_value=primary), \
            patch.object(sync, "D1Client", SqliteClient), \
            patch.object(SqliteClient, "from_env", create=True, return_value=replica,
                         side_effect=failure if broken == "connection" else None), \
            patch.object(sync, "audit_replica", side_effect=failure if broken == "audit" else store.audit_replica):
        return sync.run(args)


def test_the_first_pass_of_a_day_checks_everything_once():
    contents = Contents(record(datetime.now(timezone.utc) - timedelta(days=1)))
    first = run_pass(contents)
    assert first["status"] == "passed" and first["replica_audit"]["status"] == "passed"
    assert contents.record["d1_bytes"] == 279_000_000 and contents.record["payload_bytes"] > 0
    assert contents.record["last_full_check_at"] == contents.record["checked_at"]
    second = run_pass(contents)
    assert second["status"] == "passed" and "replica_audit" not in second


def test_a_failed_full_check_is_tried_again_by_the_next_pass():
    before = record(datetime.now(timezone.utc) - timedelta(days=1))
    contents = Contents(before)
    assert run_pass(contents, broken="audit")["errors"] == [{"stage": "replica_audit", "code": "BROKEN"}]
    assert contents.record["last_full_check_at"] == before["last_full_check_at"]
    assert contents.record["last_pass_clean"] is False
    assert run_pass(contents)["replica_audit"]["status"] == "passed"
    assert contents.record["last_pass_clean"] is True


def test_an_unreachable_standby_keeps_its_last_known_size_and_gets_a_full_check_next():
    known = record(datetime.now(timezone.utc), checked_at="an hour ago", d1_bytes=7)
    contents = Contents(known)
    assert run_pass(contents, broken="connection")["status"] == "degraded"
    assert contents.record == {**known, "schema_version": 1, "last_pass_clean": False,
                               "primary_usage": contents.record["primary_usage"]}
    assert run_pass(contents)["replica_audit"]["status"] == "passed"


def test_a_record_that_cannot_be_saved_is_reported_without_hiding_the_pass():
    report = run_pass(Contents(status=503))
    assert report["replica_audit"]["status"] == "passed"  # unreadable, so everything was checked
    assert report["errors"] == [{"stage": "standby_record", "code": "UNEXPECTED_ERROR"}]


def test_receipts_lost_by_a_failed_copy_are_filled_in_by_the_next_pass(tmp_path):
    args = Namespace(mode="replicate", primary_sqlite=tmp_path / "primary.sqlite", replica_sqlite=tmp_path / "standby.sqlite",
                     daily_backup=False, publish_backup=False, record_standby=True)
    source = source_id(SOURCES[0])
    primary = SqliteClient(args.primary_sqlite)
    store.initialize(primary)
    for spec in SOURCES:
        store.publish_snapshot(primary, source_id(spec), "first", {"data/x.json": b"{}"}, "2026-12-23T00:00:00Z")
    primary_store.activate_primary(primary, source)

    def write(count):
        for _ in range(count):
            generation = store._head(primary, source)["generation"]
            primary_store.publish_patch(primary, source, base_generation=generation, projection_required=False,
                                        changed={"data/x.json": str(generation).encode()}, operation_id=f"write-{generation}")

    def receipts(path):
        client = SqliteClient(path)
        rows = client.execute("SELECT operation_id FROM radar_operations ORDER BY operation_id")
        client.close()
        return [row["operation_id"] for row in rows]

    with github(Contents(record(datetime.now(timezone.utc)))):  # today's full check has passed
        assert sync.run(args)["status"] == "passed"
        write(2)
        with patch.object(primary_store, "install_metadata", side_effect=StorageError("LEASE_LOST", "")):
            assert sync.run(args)["errors"] == [{"stage": "replication", "source_id": "metadata", "code": "LEASE_LOST"}]
        write(1)  # the standby already has the generations of the two lost receipts
        healed, quiet = sync.run(args), sync.run(args)
    primary.close()
    assert (healed["replication"]["full"], quiet["replication"]["full"]) == (True, False)
    assert receipts(args.replica_sqlite) == receipts(args.primary_sqlite) != []
