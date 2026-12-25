"""Publish and read a source's documents in a plain directory, without Git.

``DatabaseWorkspace`` takes the place of ``SubprocessGitRepository`` in
``publish_with_retry``. Every attempt writes the source's newest committed
database snapshot into the directory, runs the same frozen ``apply``, checks
that it only touched its owned paths, and commits the difference with a
compare-and-swap on the generation it read; a concurrent writer makes the
attempt retry through ``STALE_GENERATION``, as it does with a checkout.
Nothing is cloned, fetched or pushed, so no Git credentials are needed, and
every revision is a committed database manifest digest, which database reads
accept. The operation identity matches the Git publisher's, so repeating a
batch after a publisher switches is recognized as the same operation.

Only sources that no longer publish to Git can use it: the data home flag
must switch the Git projection off, or the source must be database-only. A
source still projected to Git is refused before anything changes.

``hydrate_directory`` writes the newest snapshot into a directory for jobs
that only read inputs; a later workspace on the same directory starts from it.

The directory records the snapshot it last received in ``.radar-workspace.json``
so a later workspace knows which files came from the database. Everything else
is kept as it is: inputs a job staged there survive, ``apply`` may not change
them, and a snapshot may not overwrite them.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath

from ..publication import (
    PublicationError, PublicationScopeError, _hash, _is_owned, _nonempty, _pairs,
    _paths, _reject_constant, _validate_json, snapshot_revision,
)
from . import data_home, primary
from .sources import SOURCES, git_backed, source_id as spec_source, validate_data
from .sql import StorageError

BASELINE = ".radar-workspace.json"
_RESERVED = {BASELINE, BASELINE + ".tmp"}


def _scan(root):
    """Every file and symlink below ``root``, except Git internals and the baseline."""
    found = set()
    for current, directories, names in os.walk(root):
        here = Path(current)
        for name in list(directories):
            if name == ".git":
                directories.remove(name)
            elif (here / name).is_symlink():
                found.add((here / name).relative_to(root).as_posix())
        found.update((here / name).relative_to(root).as_posix() for name in names if name != ".git")
    return found - _RESERVED


def _fingerprint(path):
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if path.is_file():
        return "file:" + hashlib.sha256(path.read_bytes()).hexdigest()
    return "other"


def _load_baseline(root, source):
    """The head the directory last received for ``source``, or ``None``."""
    path = root / BASELINE
    if path.is_symlink():
        raise StorageError("UNSAFE_WORKSPACE", "The workspace baseline cannot be a symlink.")
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError):
        value = None
    head = value.get("head") if isinstance(value, dict) else None
    if not (isinstance(head, dict) and value.get("schema_version") == 1
            and type(head.get("generation")) is int and isinstance(head.get("manifest_digest"), str)
            and isinstance(head.get("manifest"), dict)
            and all(isinstance(entry, dict) and isinstance(entry.get("digest"), str)
                    for entry in head["manifest"].values())):
        raise StorageError("INVALID_WORKSPACE", "The workspace baseline is not valid.")
    if value.get("source_id") != source:
        raise StorageError("UNSAFE_WORKSPACE", "The workspace holds another source's documents.")
    return head


def hydrated_head(root, repository, *, branch="main"):
    """The snapshot ``root`` last received for a source, or ``None``. Reads no database."""
    return _load_baseline(Path(root).resolve(), primary.source_id(repository, branch))


def _save_baseline(root, source, head):
    raw = json.dumps({"schema_version": 1, "source_id": source, "head": head},
                     ensure_ascii=False, sort_keys=True).encode("utf-8")
    temporary = root / (BASELINE + ".tmp")
    if temporary.is_symlink():
        temporary.unlink()
    temporary.write_bytes(raw)
    os.replace(temporary, root / BASELINE)


def _check_collisions(files, keep):
    """Refuse a snapshot that would replace a kept path or need one as its directory."""
    directories = set()
    for name in files:
        parts = name.split("/")
        directories.update("/".join(parts[:end]) for end in range(1, len(parts)))
    for path in keep:
        parts = path.split("/")
        if (path in files or path in directories
                or any("/".join(parts[:end]) in files for end in range(1, len(parts)))):
            raise PublicationScopeError("the database snapshot would overwrite a file the workspace keeps")


def _project(root, source, files, remove, keep=None):
    """Write ``files`` and delete the ``remove`` entries the snapshot lacks.

    Every location is checked before any file changes.
    """
    if any(not primary._managed(source, name) for name in files):
        raise StorageError("INVALID_PATH", "A database document is outside its repository data namespace.")
    if keep:
        _check_collisions(files, keep)
    names = set(files) | set(remove)
    locations = {name: primary._safe_path(root, name) for name in names}
    for name, raw in files.items():
        validate_data(raw, name)
    for name in sorted(names):
        path, raw = locations[name], files.get(name)
        if raw is None:
            path.unlink(missing_ok=True)
        elif not path.is_file() or path.read_bytes() != raw:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)


def _projects_to_git(source, files):
    spec = next((item for item in SOURCES if spec_source(item) == source), None)
    if spec is not None and not git_backed(spec):
        return False
    return data_home.parse(files.get(data_home.FLAG))["git_projection"]


def hydrate_directory(root, repository, *, branch="main"):
    """Write a source's newest snapshot into ``root`` (created if missing).

    Files an earlier hydration or publication wrote there that the snapshot no
    longer has are removed; the snapshot replaces files at its own paths, and
    nothing else in the directory changes. Returns the snapshot's head.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    source = primary.source_id(repository, branch)
    db = primary.client()
    primary._active(db, source)
    previous = _load_baseline(root, source)
    manifest = previous["manifest"] if previous else {}
    known = {}
    for name in manifest:
        path = primary._safe_path(root, name)
        if path.is_file():
            known[name] = path.read_bytes()
    head, files = primary._store().read_files(db, source, known_files=known)
    _project(root, source, files, set(manifest))
    _save_baseline(root, source, head)
    return head


class DatabaseWorkspace:
    """A ``publish_with_retry`` target that commits only to the database."""

    database_only = True

    def __init__(self, root, source, *, disposable_workspace=False, db=None):
        if disposable_workspace is not True:
            raise ValueError("publication requires an explicitly disposable workspace")
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError("the workspace must be an existing directory")
        self.source = primary.source_id(source)
        self.target_ref = "refs/heads/" + self.source.rsplit("@", 1)[1]
        self.db = db if db is not None else primary.client()
        primary._active(self.db, self.source)
        self.head, self.files = None, {}
        self.operation_id = self.payload_revision = None
        self._kept, self._read = {}, None

    def begin_publication(self, *, input_revision: str, payload_revision: str, paths) -> None:
        self.payload_revision = payload_revision
        self.operation_id = snapshot_revision({
            "input_revision": input_revision, "payload_revision": payload_revision,
            "paths": sorted(_paths(paths)),
        })

    def _safe_owned(self, relative):
        path = self.root.joinpath(*PurePosixPath(relative).parts)
        if self.root not in path.resolve().parents:
            raise PublicationScopeError("owned JSON must remain inside the workspace")
        current = path
        while current != self.root:
            if current.is_symlink():
                raise PublicationScopeError("owned JSON cannot use symlinks")
            current = current.parent
        return path

    def _check_owned_locations(self, owned):
        # Before ``apply`` runs: it must not be able to write through a link.
        for relative in owned:
            path = self._safe_owned(relative)
            if not relative.endswith(".json") and path.is_dir():
                for candidate in path.rglob("*"):
                    if candidate.is_symlink():
                        self._safe_owned(candidate.relative_to(self.root).as_posix())

    def refresh(self, paths) -> None:
        owned = _paths(paths)
        primary._active(self.db, self.source)
        previous = _load_baseline(self.root, self.source)
        manifest = previous["manifest"] if previous else {}
        entries = _scan(self.root)
        disk = {}
        for name, entry in manifest.items():
            path = self.root / name
            if name in entries and not path.is_symlink() and path.is_file():
                disk[name] = path.read_bytes()
            if not _is_owned(name, owned) and (
                    name not in disk or hashlib.sha256(disk[name]).hexdigest() != entry["digest"]):
                raise PublicationScopeError("workspace has changes outside the owned JSON paths")
        self._check_owned_locations(owned)
        stale = {name for name in entries - set(manifest) if _is_owned(name, owned)}
        kept = {name: _fingerprint(self.root / name) for name in entries - set(manifest) - stale}
        self.head, self.files = primary._store().read_files(
            self.db, self.source, known_files={**disk, **self.files})
        if _projects_to_git(self.source, self.files):
            raise StorageError("GIT_PROJECTION_ON",
                               "This source still publishes to Git; use a Git checkout until its projection is off.")
        _project(self.root, self.source, self.files, set(manifest) | stale, kept)
        _save_baseline(self.root, self.source, self.head)
        self._kept, self._read = kept, self.head["manifest_digest"]

    def stage_commit(self, paths, message: str) -> bool:
        """Commit the owned changes; True when the source's snapshot changed."""
        owned = _paths(paths)
        _nonempty(message, "message")
        if self._read is None:
            raise PublicationError("workspace must be refreshed before staging")
        if self.operation_id is None:
            raise PublicationError("begin_publication must identify the operation before staging")
        self._check_owned_locations(owned)
        entries = _scan(self.root)
        manifest = self.head["manifest"]
        for name, entry in manifest.items():
            if not _is_owned(name, owned) and (
                    name not in entries or _fingerprint(self.root / name) != "file:" + entry["digest"]):
                raise PublicationScopeError("apply changed a file outside its owned JSON paths")
        for name in entries - set(manifest):
            if not _is_owned(name, owned) and self._kept.get(name) != _fingerprint(self.root / name):
                raise PublicationScopeError("apply changed a file outside its owned JSON paths")
        if any(name not in entries for name in self._kept):
            raise PublicationScopeError("apply removed a file outside its owned JSON paths")
        changed, deleted = primary._patch(self.root, {"source_id": self.source, "head": self.head}, owned)
        if data_home.FLAG in changed or data_home.FLAG in deleted:
            raise StorageError("DATA_HOME_READ_ONLY", "Publications cannot change the data home flag.")
        primary._store().publish_patch(
            self.db, self.source, base_generation=self.head["generation"], changed=changed,
            deleted=deleted, operation_id=self.operation_id, payload_revision=self.payload_revision,
            projection_required=False)
        # A repeated operation may refer to an older commit: the directory then
        # receives what the database holds, never the uncommitted candidate.
        stale = set(manifest) | {name for name in entries if _is_owned(name, owned)}
        self.head, self.files = primary._store().read_files(
            self.db, self.source, known_files={**self.files, **changed})
        _project(self.root, self.source, self.files, stale, self._kept)
        _save_baseline(self.root, self.source, self.head)
        return self.head["manifest_digest"] != self._read

    def head_revision(self) -> str:
        """The snapshot the directory holds; before any refresh, its hydrated or newest one."""
        if self.head is not None:
            revision = self.head["manifest_digest"]
        elif (baseline := _load_baseline(self.root, self.source)) is not None:
            revision = baseline["manifest_digest"]
        else:
            revision = primary._store().read_files(self.db, self.source, [data_home.FLAG])[0]["manifest_digest"]
        _hash(revision, "HEAD", git=True)
        return revision

    def target_snapshot_revision(self, paths) -> str:
        owned = _paths(paths)
        if self.head is None:
            raise PublicationError("workspace must be refreshed before hashing its snapshot")
        manifest = self.head["manifest"]
        selected = {name for name in manifest if _is_owned(name, owned)}
        selected.update(name for name in owned if name.endswith(".json"))
        snapshot = {}
        for name in sorted(selected):
            if name not in manifest:
                snapshot[name] = {"present": False}
                continue
            payload = json.loads(self.files[name], parse_constant=_reject_constant, object_pairs_hook=_pairs)
            _validate_json(payload)
            snapshot[name] = {"present": True, "payload": payload}
        return snapshot_revision(snapshot)

    def push(self, revision: str | None = None) -> bool:
        # The database commit already is the publication.
        _hash(self.head_revision() if revision is None else revision, "push revision", git=True)
        return True

    def acknowledge_projection(self, revision: str) -> None:
        """Nothing was projected to Git, so nothing waits for acknowledgement."""

    def published_revision(self, revision: str) -> str:
        return revision


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write a source's newest database snapshot into a directory.")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("hydrate")
    command.add_argument("--root", required=True, type=Path)
    command.add_argument("--source", required=True)
    args = parser.parse_args(argv)
    try:
        head = hydrate_directory(args.root, args.source)
    except StorageError as error:
        print(json.dumps({"status": "error", "code": error.code}))
        return 1
    print(json.dumps({"status": "hydrated", "source_id": head["source_id"], "generation": head["generation"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
