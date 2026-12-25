"""Database workspaces: the Git publisher's contract with no checkout, clone or push."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from radar_core.publication import (
    PublicationReceipt, PublicationScopeError, SubprocessGitRepository, publish_with_retry, snapshot_revision,
)
from radar_core.storage import data_home, documents, primary, primary_store, workspace
from radar_core.storage.sql import SqliteClient, StorageError
from radar_core.storage.workspace import BASELINE, DatabaseWorkspace, hydrate_directory, hydrated_head

SOURCE = "example/radar@main"
OFF = data_home.document(site="database", git_projection=False)
SEED = {"data/live.json": b'{"db": 1}\n', "data/other.json": b'{"independent": true}\n', data_home.FLAG: OFF}
OBSERVATION = "遊戲 103582791429521430"


def update(root):
    path = root / "data/live.json"
    data = json.loads(path.read_bytes())
    data["observation"] = OBSERVATION
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


def tree(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and path.name != BASELINE}


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.database = self.sqlite({SOURCE: SEED})
        self.addCleanup(patch.stopall)
        patch.object(primary, "client", return_value=self.database).start()

    def sqlite(self, sources):
        database = SqliteClient()
        self.addCleanup(database.close)
        documents.initialize(database)
        for source, files in sources.items():
            primary_store.bootstrap_primary(database, source, files, "a" * 40)
        return database

    def workspace(self, root=None, source=SOURCE):
        return DatabaseWorkspace(root or self.work, source, disposable_workspace=True)

    def publish(self, apply, repository=None, run=1, paths=("data/live.json",), **options):
        return publish_with_retry(repository or self.workspace(), apply, paths=list(paths), message="test",
                                  input_revision="input", payload_revision=snapshot_revision({"run": run}), **options)

    def stored(self, source=SOURCE):
        return primary_store.read_files(self.database, source)

    def commit(self, operation, **change):
        head, _ = self.stored()
        primary_store.publish_patch(self.database, SOURCE, base_generation=head["generation"],
                                    operation_id=operation, projection_required=False, **change)

    def test_publishes_to_the_database_without_git(self):
        with patch("subprocess.run", side_effect=AssertionError("no Git")), \
                patch("subprocess.Popen", side_effect=AssertionError("no Git")):
            receipt = self.publish(update)
        head, files = self.stored()
        self.assertEqual(json.loads(files["data/live.json"]), {"db": 1, "observation": OBSERVATION})
        self.assertEqual(receipt.published_revision, head["manifest_digest"])
        self.assertEqual((receipt.target_ref, receipt.attempts, receipt.changed), ("refs/heads/main", 1, True))
        self.assertEqual(receipt.target_snapshot_revision, snapshot_revision({
            "data/live.json": {"present": True, "payload": {"db": 1, "observation": OBSERVATION}}}))
        self.assertEqual(PublicationReceipt.from_dict(receipt.to_dict()), receipt)
        self.assertEqual([row["delivery_target"] for row in self.database.execute(
            "SELECT delivery_target FROM radar_operations WHERE source_id=?", (SOURCE,))], ["database_only"])
        self.assertEqual(primary_store.projection_pending(self.database, SOURCE), [])
        # The directory holds exactly the committed snapshot.
        self.assertEqual(tree(self.work), files)
        self.assertFalse((self.work / ".git").exists())

    def test_concurrent_writer_replays_the_frozen_apply_on_the_new_generation(self):
        calls = []

        def apply(root):
            if not calls:
                self.commit("other-writer", changed={"data/live.json": b'{"db": 1, "concurrent": 2}\n'})
            calls.append(True)
            update(root)

        receipt = self.publish(apply)
        self.assertEqual((receipt.attempts, len(calls)), (2, 2))
        _, files = self.stored()
        self.assertEqual(json.loads(files["data/live.json"]), {"db": 1, "concurrent": 2, "observation": OBSERVATION})

    def test_a_repeated_or_empty_publication_changes_nothing(self):
        first = self.publish(update)
        again = self.publish(update)
        empty = self.publish(lambda root: None, run=2)
        self.assertEqual([first.changed, again.changed, empty.changed], [True, False, False])
        self.assertEqual({first.published_revision, again.published_revision, empty.published_revision},
                         {self.stored()[0]["manifest_digest"]})
        self.assertEqual(len(self.database.execute("SELECT * FROM radar_operations WHERE source_id=?", (SOURCE,))), 2)

    def test_a_repeated_operation_cannot_commit_a_different_candidate(self):
        self.publish(update)
        receipt = self.publish(lambda root: (root / "data/live.json").write_text('{"unauthorized": 1}\n'))
        self.assertFalse(receipt.changed)
        self.assertNotIn(b"unauthorized", self.stored()[1]["data/live.json"])
        # The directory receives what the database holds, not the candidate.
        self.assertNotIn("unauthorized", (self.work / "data/live.json").read_text())

    def test_apply_may_only_touch_its_owned_paths(self):
        staged = self.work / "output/frozen.json"
        staged.parent.mkdir()
        staged.write_text('{"frozen": true}')
        self.publish(update)
        self.assertEqual(staged.read_text(), '{"frozen": true}')
        generation = self.stored()[0]["generation"]
        cases = {
            "projected": lambda root: (root / "data/other.json").write_text('{"changed": true}\n'),
            "projected removed": lambda root: (root / "data/other.json").unlink(),
            "kept": lambda root: (root / "output/frozen.json").write_text('{"frozen": false}'),
            "kept removed": lambda root: (root / "output/frozen.json").unlink(),
            "new": lambda root: (root / "output/new.json").write_text("{}"),
            "non-JSON in scope": lambda root: (root / "data/history").mkdir() or (root / "data/history/a.txt").write_text("x"),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                work = self.root / name.replace(" ", "-")
                (work / "output").mkdir(parents=True)
                (work / "output/frozen.json").write_text('{"frozen": true}')

                def apply(root, change=change):
                    update(root)
                    change(root)

                with self.assertRaises(PublicationScopeError):
                    self.publish(apply, self.workspace(work), run=2, paths=("data/live.json", "data/history/"))
                self.assertEqual(self.stored()[0]["generation"], generation)

    def test_owned_leftovers_are_removed_before_apply(self):
        (self.work / "data").mkdir()
        (self.work / "data/stale.json").write_text('{"old": true}')
        seen = []
        receipt = self.publish(lambda root: seen.append((root / "data/stale.json").exists()),
                               paths=("data/live.json", "data/stale.json"))
        self.assertEqual(seen, [False])
        self.assertFalse((self.work / "data/stale.json").exists())
        self.assertEqual(receipt.target_snapshot_revision, snapshot_revision({
            "data/live.json": {"present": True, "payload": {"db": 1}}, "data/stale.json": {"present": False}}))

    def test_the_snapshot_cannot_overwrite_a_kept_file(self):
        cases = {"file": "data/other.json", "inside a document path": "data/other.json/notes.txt", "a directory": "data"}
        for name, kept in cases.items():
            with self.subTest(name=name):
                work = self.root / name.replace(" ", "-")
                (work / kept).parent.mkdir(parents=True, exist_ok=True)
                (work / kept).write_text("local")
                calls = []
                with self.assertRaises(PublicationScopeError):
                    self.publish(lambda root: calls.append(True), self.workspace(work))
                self.assertEqual((calls, (work / kept).read_text()), ([], "local"))
                self.assertFalse((work / BASELINE).exists())

    def test_symlinks_are_refused_before_apply(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.json").write_text('{"original": true}')
        cases = {
            "owned directory": ("data/calendar", ("data/calendar/",)),
            "nested in an owned directory": ("data/calendar/archive", ("data/calendar/",)),
            "ancestor of an owned file": ("data/calendar", ("data/calendar/keep.json",)),
        }
        for name, (link, paths) in cases.items():
            with self.subTest(name=name):
                work = self.root / name.replace(" ", "-")
                (work / link).parent.mkdir(parents=True)
                (work / link).symlink_to(outside, target_is_directory=True)
                calls = []
                with self.assertRaises(PublicationScopeError):
                    self.publish(lambda root: calls.append(True), self.workspace(work), paths=paths)
                self.assertEqual(calls, [])
                self.assertEqual((outside / "keep.json").read_text(), '{"original": true}')

    def test_sources_still_projected_to_git_are_refused_before_any_change(self):
        flags = {"no flag": None, "projection on": data_home.document(site="database", git_projection=True)}
        for number, (name, flag) in enumerate(flags.items()):
            with self.subTest(name=name):
                source = f"example/projected-{number}@main"
                files = {"data/live.json": b'{"db": 1}\n', **({data_home.FLAG: flag} if flag else {})}
                primary_store.bootstrap_primary(self.database, source, files, "b" * 40)
                work = self.root / f"projected-{number}"
                work.mkdir()
                calls = []
                with self.assertRaises(StorageError) as raised:
                    self.publish(lambda root: calls.append(True), self.workspace(work, source))
                self.assertEqual((raised.exception.code, calls), ("GIT_PROJECTION_ON", []))
                self.assertEqual(sorted(path.name for path in work.iterdir()), [])
                self.assertEqual(self.stored(source)[0]["generation"], 1)

    def test_invalid_flag_stops_before_any_change(self):
        primary_store.bootstrap_primary(self.database, "example/invalid@main", {
            "data/live.json": b"{}\n", data_home.FLAG: b'{"schema_version": 1, "site": "database", "git_projection": "off"}\n',
        }, "c" * 40)
        with self.assertRaises(StorageError) as raised:
            self.publish(update, self.workspace(source="example/invalid@main"))
        self.assertEqual(raised.exception.code, "INVALID_DATA_HOME")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_database_only_sources_need_no_flag(self):
        views = "danielet087/game-trend-radar@twitch-views"
        primary_store.bootstrap_primary(self.database, views, {"data/twitch_series/a.json": b'{"a": 1}\n'}, "d" * 40)
        receipt = self.publish(lambda root: (root / "data/twitch_series/a.json").write_text('{"a": 2}\n'),
                               self.workspace(source=views), paths=("data/twitch_series/a.json",))
        self.assertEqual(receipt.target_ref, "refs/heads/twitch-views")
        self.assertEqual(self.stored(views)[1]["data/twitch_series/a.json"], b'{"a": 2}\n')

    def test_publications_cannot_change_or_remove_the_flag(self):
        switch = data_home.document(site="database", git_projection=True)
        for name, apply in {"change": lambda root: (root / data_home.FLAG).write_bytes(switch),
                            "remove": lambda root: (root / data_home.FLAG).unlink()}.items():
            with self.subTest(name=name):
                work = self.root / name
                work.mkdir()
                with self.assertRaises(StorageError) as raised:
                    self.publish(apply, self.workspace(work), paths=("data/publication/",))
                self.assertEqual(raised.exception.code, "DATA_HOME_READ_ONLY")
        self.assertEqual(self.stored()[1][data_home.FLAG], OFF)

    def test_invalid_json_is_not_committed(self):
        for number, raw in enumerate(('{"n": NaN}', '{"a": 1, "a": 2}', "broken")):
            with self.subTest(raw=raw):
                work = self.root / f"invalid-{number}"
                work.mkdir()
                with self.assertRaises(StorageError):
                    self.publish(lambda root: (root / "data/live.json").write_text(raw), self.workspace(work))
                self.assertEqual(self.stored()[0]["generation"], 1)

    def test_directory_scopes_add_and_delete_documents(self):
        def apply(root):
            (root / "data/history").mkdir()
            (root / "data/history/2026-12-01.json").write_text('{"new": true}\n')
            (root / "data/live.json").unlink()

        receipt = self.publish(apply, paths=("data/history/", "data/live.json"))
        files = self.stored()[1]
        self.assertEqual((files["data/history/2026-12-01.json"], "data/live.json" in files), (b'{"new": true}\n', False))
        self.assertIn("data/other.json", files)
        self.assertFalse((self.work / "data/live.json").exists())
        self.assertEqual(receipt.target_snapshot_revision, snapshot_revision({
            "data/history/2026-12-01.json": {"present": True, "payload": {"new": True}},
            "data/live.json": {"present": False}}))

    def test_one_directory_serves_publications_with_different_scopes(self):
        self.publish(update)
        self.publish(lambda root: (root / "data/other.json").write_text('{"other": 2}\n'), paths=("data/other.json",))
        self.assertEqual(tree(self.work), self.stored()[1])
        # An edit the next publication does not own stops it before its apply runs.
        (self.work / "data/other.json").write_text('{"edited": true}\n')
        calls = []
        with self.assertRaises(PublicationScopeError):
            self.publish(lambda root: calls.append(True), run=3)
        self.assertEqual(calls, [])

    def test_hydrated_directory_follows_the_database_and_is_the_publication_baseline(self):
        raw = b'{ "id" : "103582791429521430", "name":"\xe9\x81\x8a\xe6\x88\xb2" }\r\n'
        self.commit("raw-bytes", changed={"data/live.json": raw})
        target = self.root / "created/later"
        head = hydrate_directory(target, SOURCE)
        self.assertEqual(((target / "data/live.json").read_bytes(), head["generation"]), (raw, 2))
        self.commit("remove-other", changed={}, deleted=("data/other.json",))
        head = hydrate_directory(target, SOURCE)
        self.assertFalse((target / "data/other.json").exists())
        self.assertEqual(tree(target), self.stored()[1])
        repository = self.workspace(target)
        self.assertEqual(repository.head_revision(), head["manifest_digest"])
        receipt = self.publish(lambda root: None, repository)
        self.assertFalse(receipt.changed)
        # Without a hydrated baseline the revision is the database's newest snapshot.
        self.assertEqual(self.workspace().head_revision(), head["manifest_digest"])

    def test_the_loaded_snapshot_is_named_without_a_database(self):
        self.assertIsNone(hydrated_head(self.work, SOURCE))
        loaded = hydrate_directory(self.work, SOURCE)
        repository = self.workspace()
        with patch.object(primary, "client", side_effect=AssertionError("no database")):
            self.assertEqual(hydrated_head(self.work, SOURCE), loaded)
            with self.assertRaises(StorageError) as raised:
                hydrated_head(self.work, "example/second")
        self.assertEqual(raised.exception.code, "UNSAFE_WORKSPACE")
        receipt = self.publish(update, repository)
        self.assertEqual(hydrated_head(self.work, SOURCE)["manifest_digest"], receipt.published_revision)

    def test_hydration_refuses_symlinks_before_writing(self):
        hydrate_directory(self.work, SOURCE)
        outside = self.root / "outside.json"
        outside.write_text('{"untouched": true}')
        (self.work / "data/live.json").unlink()
        (self.work / "data/live.json").symlink_to(outside)
        with self.assertRaises(StorageError) as raised:
            hydrate_directory(self.work, SOURCE)
        self.assertEqual(raised.exception.code, "UNSAFE_WORKSPACE")
        self.assertEqual(outside.read_text(), '{"untouched": true}')

    def test_a_directory_belongs_to_one_source(self):
        hydrate_directory(self.work, SOURCE)
        primary_store.bootstrap_primary(self.database, "example/second@main", {"data/x.json": b"{}\n", data_home.FLAG: OFF}, "e" * 40)
        with self.assertRaises(StorageError) as raised:
            self.publish(update, self.workspace(source="example/second@main"))
        self.assertEqual(raised.exception.code, "UNSAFE_WORKSPACE")

    def test_command_line_hydration(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = workspace.main(["hydrate", "--root", str(self.root / "cli"), "--source", SOURCE])
        self.assertEqual((code, json.loads(output.getvalue())),
                         (0, {"status": "hydrated", "source_id": SOURCE, "generation": 1}))
        self.assertEqual(tree(self.root / "cli"), SEED)
        output = io.StringIO()
        with redirect_stdout(output):
            code = workspace.main(["hydrate", "--root", str(self.root / "none"), "--source", "example/missing@main"])
        self.assertEqual((code, json.loads(output.getvalue())), (1, {"status": "error", "code": "PRIMARY_NOT_ACTIVE"}))

    def test_construction_requires_a_disposable_directory_and_an_active_source(self):
        with self.assertRaises(ValueError):
            DatabaseWorkspace(self.work, SOURCE)
        with self.assertRaises(ValueError):
            self.workspace(self.root / "missing")
        with self.assertRaises(StorageError) as raised:
            self.workspace(source="example/missing@main")
        self.assertEqual(raised.exception.code, "PRIMARY_NOT_ACTIVE")
        with patch.object(primary, "client", side_effect=StorageError("INVALID_CONFIG")):
            with self.assertRaises(StorageError):
                self.workspace()

    def test_matches_the_git_publisher_operation_for_operation(self):
        """The same frozen batch writes the same database commit either way."""
        remote, seed, checkout = self.root / "remote.git", self.root / "seed", self.root / "checkout"

        def git(cwd, *args):
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                           cwd=cwd, check=True, capture_output=True)

        git(self.root, "init", "--bare", "--initial-branch=main", str(remote))
        git(self.root, "init", "--initial-branch=main", str(seed))
        (seed / "README.md").write_text("application code only; the data lives in the database\n")
        git(seed, "add", ".")
        git(seed, "commit", "-m", "initial")
        git(seed, "push", str(remote), "HEAD:main")
        git(self.root, "clone", str(remote), str(checkout))
        git_database = self.sqlite({SOURCE: SEED})

        def apply(root):
            update(root)
            (root / "data/history").mkdir(exist_ok=True)
            (root / "data/history/2026-12-01.json").write_text('{"batch": 2}\n')
            (root / "data/other.json").unlink()

        paths = ("data/live.json", "data/history/", "data/other.json")
        through_git = self.publish(apply, SubprocessGitRepository(
            checkout, disposable_checkout=True, primary=primary.GitPrimary(SOURCE, git_database)), paths=paths)
        through_database = self.publish(apply, paths=paths)
        self.assertEqual(through_git.to_dict(), through_database.to_dict())

        def commits(database):
            head, files = primary_store.read_files(database, SOURCE)
            operations = [(row["operation_id"], row["payload_revision"], row["change_manifest_json"],
                           row["deleted_json"], row["delivery_target"], row["generation"])
                          for row in database.execute("SELECT * FROM radar_operations ORDER BY generation")]
            return (head["generation"], head["revision"], head["manifest_digest"]), files, operations

        self.assertEqual(commits(git_database), commits(self.database))


if __name__ == "__main__":
    unittest.main()
