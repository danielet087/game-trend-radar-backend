"""Reads and writes of a source's JSON documents in the primary database.

All database errors propagate: a file left in a checkout is never a substitute
for an unavailable or inactive source. ``storage.workspace`` publishes whole
batches from a directory.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from .sql import StorageError, TursoClient


def client():
    """A bounded client, without retaining a deadline across separate jobs."""
    return TursoClient.from_env(budget_seconds=600)


def source_id(repository, branch="main"):
    if not isinstance(repository, str):
        raise StorageError("INVALID_SOURCE", "A repository source is required.")
    if "@" in repository:
        repository, branch = repository.rsplit("@", 1)
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or not isinstance(branch, str) or not branch or ".." in branch
            or branch.startswith(("/", ".", "-")) or branch.endswith(("/", "."))
            or re.search(r"[^A-Za-z0-9_./-]", branch)):
        raise StorageError("INVALID_SOURCE", "A safe repository and branch are required.")
    return repository + "@" + branch


def _store():
    from . import primary_store
    return primary_store


def _active(db, source):
    if not _store().primary_status(db, source).get("active"):
        raise StorageError("PRIMARY_NOT_ACTIVE", "The requested database source has not been activated.")


def read_files(repository, paths=None, *, branch="main", revision=None, known_files=None):
    db, source = client(), source_id(repository, branch)
    _active(db, source)
    return _store().read_files(db, source, paths, revision=revision, known_files=known_files)


def read_json(repository, path, *, branch="main", revision=None):
    _, files = read_files(repository, [path], branch=branch, revision=revision)
    if path not in files:
        raise StorageError("FILE_NOT_FOUND", "The database source does not contain the requested document.")
    from .sources import validate_data
    validate_data(files[path], path)
    return json.loads(files[path])


def resolve_git_revision(repository, git_revision, *, branch="main"):
    db, source = client(), source_id(repository, branch)
    _active(db, source)
    return _store().resolve_git_revision(db, source, git_revision)


def write_files(repository, files, *, base_generation, deleted=(), operation_id,
                payload_revision=None, branch="main", projection_required=False):
    db, source = client(), source_id(repository, branch)
    _active(db, source)
    deleted = tuple(deleted)
    if not isinstance(files, dict) or any(not _managed(source, name) for name in (*files, *deleted)):
        raise StorageError("INVALID_PATH", "Primary patches must remain in the source data namespace.")
    from .sources import validate_data
    for name, raw in files.items():
        if not isinstance(raw, bytes):
            raise StorageError("INVALID_FILE_BYTES", "Primary patches require original document bytes.")
        validate_data(raw, name)
    return _store().publish_patch(db, source, base_generation=base_generation,
        changed=files, deleted=deleted, operation_id=operation_id,
        payload_revision=payload_revision, projection_required=projection_required)


def _safe_path(root, name):
    if (not isinstance(name, str) or not name or "\\" in name or "\x00" in name
            or name.startswith("/") or any(p in {"", ".", "..", ".git"} for p in name.split("/"))
            or str(PurePosixPath(name)) != name or not name.endswith((".json", ".jsonl", ".ndjson"))):
        raise StorageError("INVALID_PATH", "Primary documents require safe JSON paths.")
    path = root / name
    current = path
    while current != root:
        if current.is_symlink():
            raise StorageError("UNSAFE_WORKSPACE", "Primary documents cannot traverse symlinks.")
        current = current.parent
    if root not in path.resolve().parents:
        raise StorageError("UNSAFE_WORKSPACE", "Primary documents must remain inside the workspace.")
    return path


def _managed(source, path):
    if not isinstance(path, str):
        return False
    from .sources import SOURCES
    spec = next((item for item in SOURCES if source_id(item["repository"], item["branch"]) == source), None)
    prefixes = spec.get("prefixes", ("data/",)) if spec else ("data/",)
    files = spec.get("files", ()) if spec else ()
    return path.endswith((".json", ".jsonl", ".ndjson")) and (path in files or any(path.startswith(p) for p in prefixes))


def _selected(path, paths):
    return any(path == item.rstrip("/") or (not item.rstrip("/").endswith((".json", ".jsonl", ".ndjson"))
        and path.startswith(item.rstrip("/") + "/")) for item in paths)


def _patch(root, baseline, paths):
    root = Path(root).resolve()
    known = baseline["head"].get("manifest", {})
    candidates = {name for name in known if _selected(name, paths)}
    for item in paths:
        normalized = item.rstrip("/")
        if normalized.endswith((".json", ".jsonl", ".ndjson")):
            candidates.add(normalized)
        else:
            # Validate the directory itself even when it is empty.
            _safe_path(root, normalized + "/_scope.json")
            candidates.update(path.relative_to(root).as_posix() for path in (root / normalized).rglob("*")
                              if path.is_file() and path.suffix in {".json", ".jsonl", ".ndjson"})
    changed, deleted = {}, []
    for name in candidates:
        if not _managed(baseline["source_id"], name):
            raise StorageError("INVALID_PATH", "A patch is outside its source namespace.")
        path = _safe_path(root, name)
        if not path.exists():
            if name in known:
                deleted.append(name)
            continue
        raw = path.read_bytes()
        if name not in known or hashlib.sha256(raw).hexdigest() != known[name]["digest"]:
            from .sources import validate_data
            validate_data(raw, name)
            changed[name] = raw
    return changed, deleted
