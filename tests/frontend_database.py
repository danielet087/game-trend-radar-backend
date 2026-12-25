"""The frontend source in a local SQLite database, as the Steam publications reach it.

Since 2026-12-04 the catalog and growth publications commit to the frontend
source through a ``DatabaseWorkspace``: nothing is cloned or pushed. Tests put a
``FrontendDatabase`` behind ``primary.client()`` and run the real workspace, so
they need neither Turso, Git nor the network. The seed matches production: the
frontend source lives in the database with its Git projection off.
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path

from radar_core.storage import data_home, documents, primary, primary_store
from radar_core.storage.sql import SqliteClient
from radar_core.storage.workspace import DatabaseWorkspace

REPOSITORY = "danielet087/game-trend-radar"
SOURCE = REPOSITORY + "@main"
PROJECTION_OFF = data_home.document(site="database", git_projection=False)
_writers = itertools.count(1)


def encoded(files):
    """Documents as the bytes a source stores; values that are not bytes are JSON."""
    return {path: raw if isinstance(raw, bytes) else
            (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            for path, raw in files.items()}


class FrontendDatabase:
    """One frontend source; ``install`` puts it behind ``primary.client()``."""

    repository = REPOSITORY

    def __init__(self, files=None, *, client=None):
        self.source = self.repository + "@main"
        self.client = client or SqliteClient()
        documents.initialize(self.client)
        primary_store.bootstrap_primary(
            self.client, self.source, {**encoded(files or {}), data_home.FLAG: PROJECTION_OFF}, "a" * 40)

    def install(self, monkeypatch):
        monkeypatch.setattr(primary, "client", lambda *args, **kwargs: self.client)
        return self

    def head(self):
        return primary_store.read_files(self.client, self.source, [data_home.FLAG])[0]

    def files(self):
        return primary_store.read_files(self.client, self.source)[1]

    def json(self, path):
        return json.loads(self.files()[path])

    def commit(self, changed=None, deleted=()):
        """Another job's commit on the newest snapshot."""
        primary_store.publish_patch(
            self.client, self.source, base_generation=self.head()["generation"], changed=encoded(changed or {}),
            deleted=list(deleted), operation_id=f"another-writer-{next(_writers)}", projection_required=False)

    def commits(self):
        """Everything publications left in the source, for comparing two publishers."""
        current, files = primary_store.read_files(self.client, self.source)
        operations = [(row["operation_id"], row["payload_revision"], row["change_manifest_json"],
                       row["deleted_json"], row["delivery_target"], row["generation"])
                      for row in self.client.execute("SELECT * FROM radar_operations WHERE source_id=? "
                                                     "ORDER BY generation, rowid", (self.source,))]
        return (current["generation"], current["revision"], current["manifest_digest"]), files, operations

    def close(self):
        self.client.close()


class HookedWorkspace(DatabaseWorkspace):
    """The production workspace, calling ``before_commit(workspace, attempt)`` before each commit.

    A hook that commits through ``FrontendDatabase.commit`` makes that attempt
    lose to a concurrent writer, as a push race did with a Git checkout.
    """

    def __init__(self, root, before_commit, repository=REPOSITORY):
        Path(root).mkdir(parents=True, exist_ok=True)
        super().__init__(root, repository, disposable_workspace=True)
        self.before_commit, self.attempt = before_commit, 0

    def stage_commit(self, paths, message):
        self.attempt += 1
        self.before_commit(self, self.attempt)
        return super().stage_commit(paths, message)


def race_once(database, changed=None, deleted=()):
    """A ``before_commit`` hook: one concurrent commit just before the first attempt's."""
    def before_commit(workspace, attempt):
        if attempt == 1:
            database.commit(changed, deleted)
    return before_commit
