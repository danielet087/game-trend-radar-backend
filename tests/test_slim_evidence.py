"""The one-time slimming of older evidence pins, against a local SQLite database."""
from datetime import datetime, timedelta, timezone
import hashlib
import json

import pytest

from radar_backend.jobs.reconcile_twitch_official_queue import (
    FRONTEND_SOURCE as SOURCE, PROOF_PATHS, PROOF_PIN, TWITCH_INPUTS,
)
from radar_core.storage import documents, primary_store
from radar_core.storage.sql import SqliteClient, StorageError
from scripts import slim_evidence as slim

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
LEGACY = "legacy-git:" + "1" * 64
ROUNDS = 4


def body(path, version):
    # Hash text barely compresses, so each version really takes space.
    noise = [hashlib.sha256(f"{path}{version}{i}".encode()).hexdigest() for i in range(1500)]
    return json.dumps({"path": path, "version": version, "noise": noise}).encode()


@pytest.fixture
def db():
    client = SqliteClient()
    documents.initialize(client)
    primary_store.bootstrap_primary(client, SOURCE, {path: body(path, 0) for path in TWITCH_INPUTS}, "a" * 40,
                                    captured_at=T0.isoformat())
    yield client
    client.close()


def fill(db):
    """Four hourly pins of all four files, the way they were made before; the last one is current."""
    origins = []
    for version in range(ROUNDS):
        head, _ = primary_store.read_files(db, SOURCE, paths=())
        if version:
            primary_store.publish_patch(
                db, SOURCE, base_generation=head["generation"], operation_id=f"op-{version}",
                changed={path: body(path, version) for path in TWITCH_INPUTS},
                captured_at=(T0 + timedelta(hours=version)).isoformat(), projection_required=False)
            head, _ = primary_store.read_files(db, SOURCE, paths=())
        primary_store.pin_evidence(db, SOURCE, revision=head["manifest_digest"], paths=TWITCH_INPUTS,
                                   evidence_id="steam-twitch-" + head["manifest_digest"])
        origins.append(head["manifest_digest"])
    with primary_store.maintenance(db, "write"):
        db.execute("INSERT INTO radar_evidence SELECT ?,source_id,?,0,revision,captured_at,"
                   "manifest_digest,?,?,? FROM radar_evidence WHERE evidence_id=?",
                   (LEGACY, "2" * 64, *primary_store.proof(db), "steam-twitch-" + origins[0]))
    return origins


def pins(db):
    return {row["evidence_id"]: dict(row) for row in db.execute("SELECT * FROM radar_evidence")}


def stored(db):
    return db.execute("SELECT SUM(LENGTH(payload)) AS n FROM radar_chunks")[0]["n"]


def collect_garbage(db):
    with primary_store.maintenance(db, "replicate"):
        head, _ = primary_store.read_files(db, SOURCE, paths=())
        documents._ack(db, SOURCE, head["generation"])
    documents.garbage_collect(db, exclusive=True)


def test_a_report_changes_nothing(db):
    fill(db)
    before = pins(db), stored(db)
    report = slim.run(db)
    assert (report["older_pins"], report["replaced"]) == (ROUNDS, 0)
    assert (pins(db), stored(db)) == before


def test_apply_keeps_every_proof_readable_and_frees_what_the_report_said(db):
    origins = fill(db)
    old = pins(db)
    collect_garbage(db)
    before = stored(db)
    report = slim.run(db, apply=True)
    assert report["replaced"] == ROUNDS
    now = pins(db)
    assert set(now) == {LEGACY} | {PROOF_PIN + origin for origin in origins}
    assert now[LEGACY] == old[LEGACY]
    collect_garbage(db)
    freed = before - stored(db)
    # The new pins' own manifests are the only addition, a few hundred bytes each.
    assert 0 < report["reclaimable_bytes"] - freed < 1000 * ROUNDS
    for version, origin in enumerate(origins):
        head, files = primary_store.read_files(db, SOURCE, PROOF_PATHS, revision=origin)
        assert files == {path: body(path, version) for path in PROOF_PATHS}
        row = old["steam-twitch-" + origin]
        assert (head["manifest_digest"], head["generation"]) == (origin, row["generation"])
        assert all(now[PROOF_PIN + origin][key] == row[key] for key in slim.SAME)
    assert slim.run(db, apply=True) == {"mode": "apply", "older_pins": 0, "reclaimable_bytes": 0,
                                        "stored_bytes": None, "replaced": 0}


@pytest.mark.parametrize("step", ["pin_evidence", "release_evidence"])
@pytest.mark.parametrize("after", [False, True])
def test_a_run_broken_anywhere_is_finished_by_the_next(db, monkeypatch, step, after):
    origins = fill(db)
    original, calls = getattr(primary_store, step), []

    def broken(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            if after:
                original(*args, **kwargs)
            raise StorageError("HTTP_ERROR", "cut off")
        return original(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(primary_store, step, broken)
        with pytest.raises(StorageError):
            slim.run(db, apply=True)
    slim.run(db, apply=True)
    collect_garbage(db)
    assert set(pins(db)) == {LEGACY} | {PROOF_PIN + origin for origin in origins}
    for version, origin in enumerate(origins):
        assert primary_store.read_files(db, SOURCE, PROOF_PATHS, revision=origin)[1] == {
            path: body(path, version) for path in PROOF_PATHS}


def test_a_replacement_that_differs_keeps_the_original(db, monkeypatch):
    origins = fill(db)
    original = slim.pin_row
    monkeypatch.setattr(slim, "pin_row", lambda client, evidence_id: {
        **original(client, evidence_id), **({"generation": 99} if evidence_id.startswith(PROOF_PIN) else {})})
    with pytest.raises(StorageError):
        slim.run(db, apply=True)
    assert {"steam-twitch-" + origin for origin in origins} <= set(pins(db))


def test_a_replacement_with_other_bytes_keeps_the_original(db, monkeypatch):
    origins = fill(db)
    original = slim.contents
    monkeypatch.setattr(slim, "contents", lambda client, digest: {
        path: {**entry, "digest": "0" * 64} if len(original(client, digest)) == 2 else entry
        for path, entry in original(client, digest).items()})
    with pytest.raises(StorageError):
        slim.run(db, apply=True)
    assert {"steam-twitch-" + origin for origin in origins} <= set(pins(db))
