"""The flag that moved a source's documents from Git to the database.

Every source moved by 2026-12-10, and nothing publishes to Git any more, so no
publication looks at it. ``data/publication/data_home.json`` stays in the
database because the site deploy and the other repositories' pinned versions of
this package still read it: ``DatabaseWorkspace`` keeps refusing to change it
(``DATA_HOME_READ_ONLY``), and this module only reads it.
"""
from __future__ import annotations

import json

from .sql import StorageError

FLAG = "data/publication/data_home.json"
REPOSITORY = "danielet087/game-trend-radar"
BRANCH = "main"
SITES = ("git", "database")
FIELDS = {"schema_version", "site", "git_projection"}


def parse(raw):
    """The mode a flag document selects; ``None`` (no flag) keeps Git."""
    if raw is None:
        return {"site": "git", "git_projection": True}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = None
    if not (isinstance(value, dict) and set(value) == FIELDS
            and type(value["schema_version"]) is int and value["schema_version"] == 1
            and value["site"] in SITES and type(value["git_projection"]) is bool
            and (value["git_projection"] or value["site"] == "database")):
        raise StorageError("INVALID_DATA_HOME", "The data home flag is not a valid document.")
    return {"site": value["site"], "git_projection": value["git_projection"]}


def document(*, site, git_projection):
    raw = (json.dumps({"schema_version": 1, "site": site, "git_projection": git_projection},
                      indent=2) + "\n").encode("utf-8")
    parse(raw)
    return raw


def mode(database, source):
    """The mode recorded in a source's newest snapshot, read with ``database``."""
    from . import primary_store
    _, files = primary_store.read_files(database, source, [FLAG])
    return parse(files.get(FLAG))


def current(repository=REPOSITORY, *, branch=BRANCH):
    """``(head, mode, present)`` from the newest snapshot of an active source."""
    from . import primary
    head, files = primary.read_files(repository, [FLAG], branch=branch)
    return head, parse(files.get(FLAG)), FLAG in files
