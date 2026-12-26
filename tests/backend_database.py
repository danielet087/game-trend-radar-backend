"""The backend's own source in a local SQLite database, and a job checkout loaded from it.

The Steam jobs load the backend source into their checkout and publish from that
same folder. ``BackendDatabase`` stands behind ``primary.client()`` like
``FrontendDatabase``; ``load`` is the workflow's hydrate step.
"""
from __future__ import annotations

from pathlib import Path

from radar_core.storage import primary_store
from radar_core.storage.sql import StorageError
from radar_core.storage.workspace import hydrate_directory

from radar_backend.publication.official_checkpoint import CHECKPOINT
from radar_backend.publication.steam import BACKEND
from tests.frontend_database import FrontendDatabase, HookedWorkspace

SOURCE = BACKEND + "@main"


class BackendDatabase(FrontendDatabase):
    repository = BACKEND

    def digest(self):
        """What a publication acknowledged now would report as its published revision."""
        return self.head()["manifest_digest"]

    def load(self, root):
        hydrate_directory(root, BACKEND)
        return root


def holding_checkpoint(path):
    """A database holding the checkpoint a job was given, as right after the hydrate step."""
    return BackendDatabase({CHECKPOINT: Path(path).read_bytes()})


def hooked_workspace(root, before_commit):
    """The jobs' workspace, calling ``before_commit(workspace, attempt)`` before each commit."""
    return HookedWorkspace(root, before_commit, BACKEND)


def refuse_commits(monkeypatch):
    """Every database commit fails; undo it with ``monkeypatch.undo`` in a nested context."""
    def refuse(*args, **kwargs):
        raise StorageError("DATABASE_UNAVAILABLE", "The database refused the commit.")
    monkeypatch.setattr(primary_store, "publish_patch", refuse)
