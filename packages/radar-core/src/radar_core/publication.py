"""Publish frozen JSON batches against a source's newest database snapshot.

Collection and freezing the input batch happen before publication; ``apply``
only replays that batch. It must not make network collection requests or
change its observation clock. ``storage.workspace.DatabaseWorkspace`` is the
publication target.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Sequence

from .storage.sql import StorageError

if TYPE_CHECKING:
    from .storage.workspace import DatabaseWorkspace


class PublicationError(RuntimeError):
    """Publication has no acknowledged result; callers must not claim success."""


class PublicationScopeError(PublicationError):
    """An apply callback or an earlier step changed a file the publication does not own."""


def _validate_json(value: object) -> None:
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("snapshot contains a non-finite number")
        return
    if type(value) is list:
        for item in value:
            _validate_json(item)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError("snapshot object keys must be strings")
            _validate_json(item)
        return
    raise TypeError("snapshot must contain only JSON values")


def snapshot_revision(payload: object) -> str:
    """Hash canonical JSON (UTF-8, sorted keys, compact, no NaN or Infinity)."""
    _validate_json(payload)
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _nonempty(value: object, field: str) -> None:
    if type(value) is not str:
        raise TypeError(f"{field} must be a string")
    if not value.strip():
        raise ValueError(f"{field} must not be empty")


def _hash(value: object, field: str, *, git: bool = False) -> None:
    _nonempty(value, field)
    pattern = r"(?:[0-9a-f]{40}|[0-9a-f]{64})" if git else r"[0-9a-f]{64}"
    if re.fullmatch(pattern, value) is None:
        raise ValueError(f"{field} has an invalid revision")


def _branch(value: object) -> None:
    _nonempty(value, "branch")
    if (
        value.startswith(("-", "/")) or value.endswith(("/", "."))
        or value == "@" or ".." in value or "@{" in value
        or any(ord(char) < 33 or ord(char) == 127 for char in value)
        or any(char in value for char in "~^:?*[\\")
        or any(not part or part.startswith(".") or part.endswith(".lock")
               for part in value.split("/"))
    ):
        raise ValueError("branch is not a valid Git branch name")


@dataclass(frozen=True)
class PublicationReceipt:
    """Evidence returned only after the database committed the batch.

    ``payload_revision`` identifies the frozen batch. ``target_snapshot_revision``
    hashes the resulting owned JSON files, including newer data preserved by the
    callback. ``published_revision`` is the committed database manifest digest,
    which database reads accept as a revision; receipts saved before the data
    left Git hold a 40-character Git commit instead.
    """

    input_revision: str
    payload_revision: str
    published_revision: str
    target_ref: str
    changed: bool
    attempts: int
    target_snapshot_revision: str

    def __post_init__(self) -> None:
        _nonempty(self.input_revision, "input_revision")
        _hash(self.payload_revision, "payload_revision")
        _hash(self.published_revision, "published_revision", git=True)
        _hash(self.target_snapshot_revision, "target_snapshot_revision")
        _nonempty(self.target_ref, "target_ref")
        if not self.target_ref.startswith("refs/heads/"):
            raise ValueError("target_ref must name a branch")
        _branch(self.target_ref.removeprefix("refs/heads/"))
        if type(self.changed) is not bool:
            raise TypeError("changed must be a boolean")
        if type(self.attempts) is not int:
            raise TypeError("attempts must be an integer")
        if not 1 <= self.attempts <= 20:
            raise ValueError("attempts must be between 1 and 20")

    def to_dict(self) -> dict[str, str | bool | int]:
        return {
            "schema_version": 1,
            "input_revision": self.input_revision,
            "payload_revision": self.payload_revision,
            "published_revision": self.published_revision,
            "target_ref": self.target_ref,
            "changed": self.changed,
            "attempts": self.attempts,
            "target_snapshot_revision": self.target_snapshot_revision,
        }

    @classmethod
    def from_dict(cls, value: object) -> PublicationReceipt:
        if type(value) is not dict:
            raise TypeError("publication receipt must be a dictionary")
        fields = {
            "input_revision", "payload_revision", "published_revision",
            "target_ref", "changed", "attempts", "target_snapshot_revision",
        }
        if set(value) != fields | {"schema_version"}:
            raise ValueError("publication receipt fields do not match its schema")
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("unsupported publication receipt schema_version")
        return cls(**{field: value[field] for field in fields})


def _paths(paths: Sequence[str]) -> tuple[str, ...]:
    if isinstance(paths, (str, bytes)) or not paths:
        raise ValueError("paths must be a nonempty sequence of owned paths")
    owned = []
    for raw in paths:
        _nonempty(raw, "owned path")
        normalized = raw.rstrip("/")
        parts = normalized.split("/")
        if (
            raw.startswith("/") or "\\" in raw or "\x00" in raw
            or any(part in ("", ".", "..", ".git") for part in parts)
            or str(PurePosixPath(normalized)) != normalized
        ):
            raise ValueError("owned path must be a safe relative path")
        if normalized.startswith("data/"):
            if not normalized.endswith(".json") and PurePosixPath(normalized).suffix:
                raise ValueError("owned data files must be JSON")
        elif not (
            normalized.startswith("experiments/")
            and normalized.endswith("/checkpoint.json")
        ):
            raise ValueError("only data JSON scopes and explicit checkpoints are owned")
        owned.append(normalized)
    return tuple(dict.fromkeys(owned))


def _is_owned(path: str, owned: tuple[str, ...]) -> bool:
    if not path.endswith(".json") or any(p in ("", ".", "..", ".git") for p in path.split("/")):
        return False
    return any(path == item or (not item.endswith(".json") and path.startswith(item + "/"))
               for item in owned)


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("published JSON contains duplicate object keys")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("published JSON contains a non-finite number")


def publish_with_retry(
    repository: DatabaseWorkspace, apply: Callable[[Path], None], *,
    paths: Sequence[str], message: str, input_revision: str, payload_revision: str,
    max_attempts: int = 5,
) -> PublicationReceipt:
    """Replay a frozen batch and return evidence only after its database commit.

    A concurrent writer (``STALE_GENERATION``) makes it start again from the
    newest snapshot. Apply, JSON validation, read, scope and commit failures
    stop immediately.
    """
    owned = _paths(paths)
    _nonempty(message, "message")
    _nonempty(input_revision, "input_revision")
    _hash(payload_revision, "payload_revision")
    if type(max_attempts) is not int or not 1 <= max_attempts <= 20:
        raise ValueError("max_attempts must be between 1 and 20")
    if not callable(apply):
        raise TypeError("apply must be callable")
    repository.begin_publication(input_revision=input_revision,
                                 payload_revision=payload_revision, paths=owned)
    for attempt in range(1, max_attempts + 1):
        repository.refresh(owned)
        apply(repository.root)
        try:
            changed = repository.stage_commit(owned, message)
        except StorageError as error:
            if error.code == "STALE_GENERATION":
                continue
            raise
        return PublicationReceipt(
            input_revision=input_revision, payload_revision=payload_revision,
            published_revision=repository.head_revision(), target_ref=repository.target_ref,
            changed=changed, attempts=attempt,
            target_snapshot_revision=repository.target_snapshot_revision(owned),
        )
    raise PublicationError(f"publication was not acknowledged after {max_attempts} attempts")
