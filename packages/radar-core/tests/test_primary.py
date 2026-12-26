"""Reads and writes of single documents in the primary database."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from radar_core.storage import documents, primary, primary_store
from radar_core.storage.sql import SqliteClient, StorageError

SOURCE = "example/radar@main"
FILES = {"data/live.json": b'{"db": 1}\n', "data/other.json": b'{"independent": true}\n'}


class PrimaryTests(unittest.TestCase):
    def setUp(self):
        self.database = SqliteClient()
        self.addCleanup(self.database.close)
        documents.initialize(self.database)
        primary_store.bootstrap_primary(self.database, SOURCE, FILES, "a" * 40)
        connection = patch.object(primary, "client", return_value=self.database)
        connection.start()
        self.addCleanup(connection.stop)

    def write(self, files, operation="one", **options):
        head, _ = primary.read_files(SOURCE)
        return primary.write_files(SOURCE, files, base_generation=head["generation"], operation_id=operation, **options)

    def code(self, expected, call):
        with self.assertRaises(StorageError) as raised:
            call()
        self.assertEqual(raised.exception.code, expected)

    def test_read_helpers_missing_file_and_same_snapshot(self):
        head, files = primary.read_files("example/radar", ["data/live.json", "data/other.json"])
        self.assertEqual((head["generation"], files), (1, FILES))
        self.assertEqual(primary.read_json(SOURCE, "data/live.json"), {"db": 1})
        self.code("FILE_NOT_FOUND", lambda: primary.read_json(SOURCE, "data/missing.json"))

    def test_a_write_is_readable_now_and_by_its_revision_later(self):
        receipt = self.write({"data/live.json": '{"id":"103582791429521430","name":"遊戲"}\n'.encode()})
        self.assertEqual((receipt["generation"], receipt["changed"], receipt["delivery_target"]), (2, True, "database_only"))
        self.write({"data/live.json": b'{"db": 2}\n'}, operation="two", deleted=("data/other.json",))
        self.assertEqual(primary.read_json(SOURCE, "data/live.json"), {"db": 2})
        self.code("FILE_NOT_FOUND", lambda: primary.read_json(SOURCE, "data/other.json"))
        self.assertEqual(primary.read_json(SOURCE, "data/live.json", revision=receipt["manifest_digest"])["name"], "遊戲")

    def test_writes_stay_in_the_source_and_hold_valid_json(self):
        self.code("INVALID_PATH", lambda: self.write({"README.json": b"{}"}))
        self.code("INVALID_FILE_BYTES", lambda: self.write({"data/live.json": "{}"}))
        self.code("INVALID_SOURCE_JSON", lambda: self.write({"data/live.json": b'{"n": NaN}'}))
        self.assertEqual(primary.read_files(SOURCE)[1], FILES)

    def test_inactive_sources_and_unsafe_names_are_refused(self):
        self.code("PRIMARY_NOT_ACTIVE", lambda: primary.read_files("example/missing"))
        for name in ("radar", "example/radar@../main", "example/radar@-main", None):
            with self.subTest(name=name):
                self.code("INVALID_SOURCE", lambda: primary.source_id(name))

    def test_nothing_can_ask_for_a_push_to_git(self):
        self.code("INVALID_PATCH", lambda: self.write({"data/live.json": b"{}"}, projection_required=True))


if __name__ == "__main__":
    unittest.main()
