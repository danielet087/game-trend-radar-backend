"""Offline checks for releasing dispatch intents that wait for a Git push."""
import json

import pytest

from radar_core.storage import data_home, documents, primary_store
from radar_core.storage.sql import SqliteClient, StorageError
from scripts import storage_release_projections as release

SOURCE = release.SOURCE
CHECKPOINT = "experiments/steam_official_daily_catchup/checkpoint.json"


def doc(value):
    return (json.dumps(value) + "\n").encode()


def write(db, operation, changed, *, projection):
    head, _ = primary_store.read_files(db, SOURCE, paths=())
    return primary_store.publish_patch(db, SOURCE, base_generation=head["generation"], changed=changed,
                                       operation_id=operation, projection_required=projection)


@pytest.fixture
def db():
    client = SqliteClient()
    documents.initialize(client)
    primary_store.bootstrap_primary(client, SOURCE, {
        CHECKPOINT: doc({"n": 0}),
        data_home.FLAG: data_home.document(site="database", git_projection=False)}, "a" * 40)
    write(client, "steam-content-1", {CHECKPOINT: doc({"n": 1})}, projection=True)
    write(client, "steam-content-2", {CHECKPOINT: doc({"n": 2})}, projection=True)
    write(client, "other-writer", {CHECKPOINT: doc({"n": 3})}, projection=True)
    write(client, "steam-growth-4", {CHECKPOINT: doc({"n": 4})}, projection=False)
    yield client
    client.close()


def targets(db):
    return {row["operation_id"]: row["delivery_target"] for row in db.execute(
        "SELECT operation_id,delivery_target FROM radar_operations")}


def test_report_changes_nothing(db):
    before = targets(db)
    report = release.run(db)
    assert (report["status"], report["pending"], report["changed"]) == ("passed", 2, 0)
    assert targets(db) == before


def test_apply_changes_only_waiting_intents_and_replica_gc_follows(db):
    replica = SqliteClient()
    documents.initialize(replica)
    assert not documents.sync_replica(db, replica, max_events=100)["errors"]
    documents.garbage_collect(db, exclusive=True)
    documents.garbage_collect(replica, replica_mode=True, exclusive=True)
    _, current = primary_store.read_files(db, SOURCE)

    report = release.run(db, apply=True, expected=2)
    assert (report["status"], report["changed"], report["pending_after"]) == ("passed", 2, 0)
    assert targets(db) == {"steam-content-1": "database_only", "steam-content-2": "database_only",
                           "other-writer": "git", "steam-growth-4": "database_only"}

    assert not documents.sync_replica(db, replica, max_events=100)["errors"]
    assert targets(replica) == targets(db)
    for client, is_replica in ((db, False), (replica, True)):
        result = documents.garbage_collect(client, replica_mode=is_replica, exclusive=True)
        assert result["objects_deleted"] == 4  # two manifests and two checkpoints
        assert primary_store.read_files(client, SOURCE)[1] == current
        documents.audit_replica(client)
    replica.close()


def test_apply_refuses_a_different_count_and_a_live_projection(db):
    before = targets(db)
    assert release.run(db, apply=True, expected=3)["status"] == "refused"
    with pytest.raises(ValueError):
        release.run(db, apply=True)
    assert targets(db) == before
    write(db, "switch-on", {data_home.FLAG: data_home.document(site="database", git_projection=True)},
          projection=True)
    with pytest.raises(StorageError) as error:
        release.run(db, apply=True, expected=2)
    assert error.value.code == "GIT_PROJECTION_ON"
