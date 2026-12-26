"""The data home flag that the site deploy still reads."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from radar_core.storage import data_home, documents, primary, primary_store
from radar_core.storage.sql import SqliteClient, StorageError

SOURCE = data_home.REPOSITORY + "@" + data_home.BRANCH


class ParseTests(unittest.TestCase):
    def test_missing_flag_keeps_git(self):
        self.assertEqual(data_home.parse(None), {"site": "git", "git_projection": True})

    def test_valid_documents_round_trip(self):
        for site, projection in (("git", True), ("database", True), ("database", False)):
            with self.subTest(site=site, projection=projection):
                raw = data_home.document(site=site, git_projection=projection)
                self.assertEqual(data_home.parse(raw), {"site": site, "git_projection": projection})

    def test_invalid_documents_are_rejected(self):
        valid = {"schema_version": 1, "site": "database", "git_projection": False}
        cases = [
            {**valid, "site": "git"},  # the site would be built from a Git copy nobody updates
            {**valid, "schema_version": 2}, {**valid, "schema_version": True},
            {**valid, "site": "r2"}, {**valid, "git_projection": "false"}, {**valid, "git_projection": 0},
            {key: value for key, value in valid.items() if key != "site"}, {**valid, "note": "extra"},
        ]
        for raw in [json.dumps(case).encode() for case in cases] + [b"[]", b"not json", b"\xff"]:
            with self.subTest(raw=raw):
                with self.assertRaises(StorageError) as raised:
                    data_home.parse(raw)
                self.assertEqual(raised.exception.code, "INVALID_DATA_HOME")
        with self.assertRaises(StorageError):
            data_home.document(site="git", git_projection=False)


class ReadTests(unittest.TestCase):
    def test_the_newest_flag_is_read_from_the_source(self):
        database = SqliteClient()
        self.addCleanup(database.close)
        documents.initialize(database)
        flag = {data_home.FLAG: data_home.document(site="database", git_projection=False)}
        primary_store.bootstrap_primary(database, SOURCE, flag, "a" * 40)
        with patch.object(primary, "client", return_value=database):
            head, selected, present = data_home.current()
        self.assertEqual((head["generation"], selected, present), (1, {"site": "database", "git_projection": False}, True))


if __name__ == "__main__":
    unittest.main()
