"""Offline delivery tests, never Steam APIs.

Since 2026-12-04 the catalog and growth publications commit to the frontend
source's database through a ``DatabaseWorkspace``; here that database is SQLite
(tests/frontend_database.py) and a concurrent writer's commit plays the part a
push race did. The backend's own queue still publishes through a Git checkout
until stage 3, so its tests keep real local bare Git remotes.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import itertools
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from radar_core.publication import PublicationError, SubprocessGitRepository, snapshot_revision
from radar_core.storage import primary, primary_store
from radar_core.storage.sql import StorageError
from radar_backend.jobs.publish_steam import main, parser
from radar_backend.publication.checkpoint_delivery import CHECKPOINT, publish_queue_batch
from radar_backend.publication.activity_origins import ACTIVITY_ORIGINS_PATH, freeze_activity_context
from radar_backend.publication.steam import CATALOG_PATHS, publish_catalog, publish_growth, read_json, write_json
from tests.frontend_database import SOURCE, FrontendDatabase, HookedWorkspace, race_once
from tests.test_unified_twitch_followers import current_daily, queue_inputs

ADULT_EXCLUSION_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "steam_adult_exclusion.json"


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def published_json(remote, path):
    """A document the backend's own queue pushed to its Git remote (until stage 3)."""
    return json.loads(git(remote, "show", f"main:{path}"))


def seed_files():
    release = (datetime.now(timezone.utc) + timedelta(days=10)).date().isoformat()
    row = {"appid": 123456789, "name": "Test Game", "followers": 5500,
           "follower_checked_at": "2026-10-02T01:00:00Z", "release_start": release,
           "release_end": release, "release_precision": "day",
           "release_display_precision": "date_full", "sexual_content_screened": True,
           "tags": ["preserved"], "content_enriched_at": "2026-10-02T02:00:00Z"}
    files = {f"data/games/{row['appid']}.json": row,
             "data/index.json": {"version": 2, "release_date_audited": True},
             "data/excluded_date_appids.json": {"appids": []}}
    source = {"version": 2, "generated_at": "2026-10-02T03:00:00Z",
              "games": [{key: value for key, value in row.items()
                         if key not in {"tags", "content_enriched_at"}}]}
    return files, source


def frontend(tmp_path, monkeypatch, files=None):
    """The frontend source in SQLite behind ``primary.client()``, and the job's empty folder."""
    seed, source = seed_files()
    database = FrontendDatabase({**seed, **(files or {})}).install(monkeypatch)
    return database, tmp_path / "frontend", source


def test_catalog_commit_covers_all_projections_and_receipt_is_the_database_head(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    original = deepcopy(source)
    clock = datetime(2026, 10, 3, tzinfo=timezone.utc)
    with monkeypatch.context() as no_git:
        no_git.setattr(subprocess, "run", lambda *a, **k: pytest.fail("no Git or subprocess"))
        receipt = publish_catalog(root, source, input_revision="backend-source", now=clock,
                                  activity_source="steam_daily_search")
    assert source == original
    assert receipt.published_revision == database.head()["manifest_digest"]
    assert (receipt.attempts, receipt.changed) == (1, True)
    assert receipt.payload_revision == snapshot_revision({"steam_master": source,
        "activity_context": freeze_activity_context(now=clock, activity_source="steam_daily_search")})
    index = database.json("data/index.json")
    catalog = database.json("data/catalog.json")
    game = database.json(f"data/games/{source['games'][0]['appid']}.json")
    assert game["tags"] == ["preserved"]
    assert index["catalog_revision"] == catalog["revision"]
    assert index["game_count"] == catalog["count"] == 1
    assert database.json("data/steam_upcoming.json")["games"][0]["appid"] == game["appid"]
    assert database.json("data/lists/upcoming.json")["appids"] == [game["appid"]]
    assert "published_revision" not in catalog  # Commit receipts cannot self-reference.
    assert receipt.target_snapshot_revision
    origins = database.json(ACTIVITY_ORIGINS_PATH)
    assert origins["events"] == [{"appid": game["appid"], "type": "added",
        "date": game["release_start"], "at": "2026-10-03T00:00:00Z",
        "update_reason": "steam_daily_search", "payload_revision": receipt.payload_revision}]
    assert ACTIVITY_ORIGINS_PATH in CATALOG_PATHS
    assert not (root / ".git").exists()


def test_catalog_refresh_preserves_concurrent_rich_metadata_then_acknowledges_noop(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    row_path = f"data/games/{source['games'][0]['appid']}.json"
    row = database.json(row_path)
    row["tags"] = ["latest metadata"]
    database.commit({row_path: row})
    clock = datetime(2026, 10, 3, tzinfo=timezone.utc)
    first = publish_catalog(root, source, input_revision="backend-source", now=clock,
                            activity_source="steam_daily_search")
    assert database.json(row_path)["tags"] == ["latest metadata"]
    origins = database.json(ACTIVITY_ORIGINS_PATH)
    second = publish_catalog(root, source, input_revision="backend-source", now=clock,
                             activity_source="steam_official_verification")
    assert second.published_revision == first.published_revision == database.head()["manifest_digest"]
    assert second.changed is False
    assert second.attempts == 1
    assert second.target_snapshot_revision == first.target_snapshot_revision
    assert second.payload_revision != first.payload_revision
    assert database.json(ACTIVITY_ORIGINS_PATH) == origins


def test_commit_race_rebuilds_frozen_source_against_concurrent_metadata_without_recollection(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    row_path = f"data/games/{source['games'][0]['appid']}.json"
    concurrent_origin = {"appid": 9999, "type": "added", "date": "2026-10-20",
                         "at": "2026-10-02T00:00:00Z", "update_reason": "steam_metadata_refresh"}
    row = database.json(row_path)
    row["tags"] = ["arrived during the first commit"]
    workspace = HookedWorkspace(root, race_once(database, {
        row_path: row, ACTIVITY_ORIGINS_PATH: {"schema_version": 1, "events": [concurrent_origin]}}))
    clock = datetime(2026, 10, 3, tzinfo=timezone.utc)
    receipt = publish_catalog(root, source, input_revision="frozen-source", repository=workspace,
                              now=clock, activity_source="steam_official_verification")
    assert receipt.attempts == 2
    assert receipt.published_revision == database.head()["manifest_digest"]
    assert database.json(row_path)["tags"] == ["arrived during the first commit"]
    assert receipt.payload_revision == snapshot_revision({"steam_master": source,
        "activity_context": freeze_activity_context(now=clock, activity_source="steam_official_verification")})
    origins = database.json(ACTIVITY_ORIGINS_PATH)["events"]
    assert len(origins) == 2
    assert origins[0] == concurrent_origin
    assert origins[1]["payload_revision"] == receipt.payload_revision


def test_catalog_retry_uses_one_taiwan_day_even_if_system_clock_crosses_midnight(tmp_path, monkeypatch):
    import radar_backend.publication.steam as module
    database, root, source = frontend(tmp_path, monkeypatch)
    row_path = f"data/games/{source['games'][0]['appid']}.json"
    monkeypatch.setenv("GITHUB_WORKFLOW", "Steam candidates then Followers")
    # At 23:59 Taiwan this game belongs to upcoming, at 00:00 it belongs to
    # released. A commit race must not change the batch's frozen projection day.
    source["games"][0]["release_start"] = "2026-10-08"
    source["games"][0]["release_end"] = "2026-10-08"
    times = []
    real_build = module.build
    def capture_build(*args, **kwargs):
        times.append(kwargs["now"])
        return real_build(*args, **kwargs)
    monkeypatch.setattr(module, "build", capture_build)
    def midnight_race(workspace, attempt):
        if attempt == 1:
            monkeypatch.setenv("GITHUB_WORKFLOW", "Steam official Followers - hourly auto 250")
            row = database.json(row_path)
            row["tags"] = ["midnight race"]
            database.commit({row_path: row})
    clock = datetime(2026, 10, 8, 15, 59, 59, tzinfo=timezone.utc)
    clock_calls = []
    class CrossingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            clock_calls.append(True)
            return clock if len(clock_calls) == 1 else clock + timedelta(seconds=2)
    monkeypatch.setattr(module, "datetime", CrossingClock)
    receipt = publish_catalog(root, source, input_revision="frozen",
                              repository=HookedWorkspace(root, midnight_race))
    assert receipt.attempts == 2
    assert times == [clock, clock]
    assert len(clock_calls) == 1
    assert database.json("data/lists/upcoming.json")["appids"] == [source["games"][0]["appid"]]
    origins = database.json(ACTIVITY_ORIGINS_PATH)["events"]
    assert len(origins) == 1
    assert origins[0]["update_reason"] == "steam_daily_search"
    assert origins[0]["at"] == "2026-10-08T15:59:59Z"


def test_catalog_stale_followers_cannot_roll_back_newer_published_measurement(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    source["games"][0]["follower_checked_at"] = "2026-10-01T01:00:00Z"
    before = database.head()
    with pytest.raises(ValueError, match="Stale official Followers"):
        publish_catalog(root, source, input_revision="old-source")
    assert database.head() == before


def test_catalog_date_origin_compares_delivered_catalog_and_preserves_earlier_enrollment(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    first_clock = datetime(2026, 10, 3, tzinfo=timezone.utc)
    publish_catalog(root, source, input_revision="initial", now=first_clock,
                    activity_source="steam_daily_search")
    prior = database.json("data/catalog.json")["games"][0]
    before_events = database.json(ACTIVITY_ORIGINS_PATH)["events"]
    next_date = (datetime.fromisoformat(prior["release_start"]) + timedelta(days=1)).date().isoformat()
    source["games"][0].update(release_start=next_date, release_end=next_date,
                              followers=5600, follower_checked_at="2026-10-04T01:00:00Z")
    receipt = publish_catalog(root, source, input_revision="date-correction",
        now=datetime(2026, 10, 4, 2, tzinfo=timezone.utc),
        activity_source="steam_official_verification")
    catalog = database.json("data/catalog.json")
    origins = database.json(ACTIVITY_ORIGINS_PATH)["events"]
    assert catalog["games"][0]["release_start"] == next_date
    assert origins[:-1] == before_events
    assert origins[-1] == {"appid": prior["appid"], "type": "release_date",
        "date": next_date, "previous_date": prior["release_start"],
        "update_reason": "steam_official_verification", "at": "2026-10-04T02:00:00Z",
        "payload_revision": receipt.payload_revision}
    assert database.json(f"data/games/{prior['appid']}.json")["release_start"] == next_date


def test_catalog_does_not_publish_over_an_invalid_existing_origin_ledger(tmp_path, monkeypatch):
    ledger = {"schema_version": 2, "events": []}
    database, root, source = frontend(tmp_path, monkeypatch, {ACTIVITY_ORIGINS_PATH: ledger})
    before = database.head()
    with pytest.raises(ValueError, match="activity origins sidecar"):
        publish_catalog(root, source, input_revision="source")
    assert database.head() == before
    assert database.json(ACTIVITY_ORIGINS_PATH) == ledger


@pytest.mark.parametrize("malformed", ['{"games":[]}', '{"games":[],"games":[]}', '{"games": NaN}'])
def test_corrupt_source_is_not_an_empty_authoritative_replacement(tmp_path, malformed):
    path = tmp_path / "bad.json"
    path.write_text(malformed)
    with pytest.raises((ValueError, TypeError)):
        publish_catalog(tmp_path, read_json(path), input_revision="bad-source")


def test_corrupt_latest_public_file_cannot_be_replaced_with_builder_default(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    # The database refuses invalid JSON, so the file breaks in the folder,
    # between the workspace's refresh and the catalog's apply.
    class Corrupting(HookedWorkspace):
        def refresh(self, paths):
            super().refresh(paths)
            (self.root / "data/index.json").write_text("{broken")
    before = database.head()
    with pytest.raises(ValueError):
        publish_catalog(root, source, input_revision="source", repository=Corrupting(root, lambda *_: None))
    assert database.head() == before


def test_catalog_that_loses_every_race_never_returns_a_receipt(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    def always_lose(workspace, attempt):
        database.commit({"data/unrelated.json": {"attempt": attempt}})
    with pytest.raises(PublicationError):
        publish_catalog(root, source, input_revision="source", max_attempts=2,
                        repository=HookedWorkspace(root, always_lose))
    assert database.head()["generation"] == 3  # the seed and the two concurrent commits
    assert "data/catalog.json" not in database.files()


def test_failed_database_commit_never_returns_a_receipt(tmp_path, monkeypatch):
    database, root, source = frontend(tmp_path, monkeypatch)
    before = database.head()
    def refuse(*args, **kwargs):
        raise StorageError("DATABASE_UNAVAILABLE", "The database refused the commit.")
    monkeypatch.setattr(primary_store, "publish_patch", refuse)
    with pytest.raises(StorageError):
        publish_catalog(root, source, input_revision="source", max_attempts=2)
    assert database.head() == before


GROWTH_BUILDER = (
    "import argparse,json\nfrom pathlib import Path\nfrom datetime import datetime,timedelta\n"
    "p=argparse.ArgumentParser();p.add_argument('--data-dir');p.add_argument('--measurements');p.add_argument('--observed-at');a=p.parse_args()\n"
    "rows=json.loads(Path(a.data_dir,'catalog.json').read_text())['games'];r=rows[0]\n"
    "m=json.loads(Path(a.measurements).read_text())['measurements']\n"
    "s={'started_at':a.observed_at,'records':{str(r['appid']):{'first_seen_at':a.observed_at}}}\n"
    "Path(a.data_dir,'insights-state.json').write_text(json.dumps(s))\n"
    "Path(a.data_dir,'activity.json').write_text(json.dumps({'clock':a.observed_at}))\n"
    "day=(datetime.fromisoformat(a.observed_at)+timedelta(hours=8)).date().isoformat()\n"
    "Path(a.data_dir,'growth.json').write_text(json.dumps({'as_of':day,'measurements':m}))\n"
    "Path(a.data_dir,'followers.json').write_text(json.dumps({'schema_version':1,'games':{str(x['appid']):[x['followers'],x['at']] for x in m}}))\n")


def frontend_code(tmp_path, builder=GROWTH_BUILDER):
    """The frontend's code checkout. A subprocess port fixture stands in for
    scripts/build_radar_insights.py: the frontend tests its real builder, so
    this offline backend CI needs no sibling checkout or API access."""
    code = tmp_path / "frontend-code"
    (code / "scripts").mkdir(parents=True)
    (code / "scripts/build_radar_insights.py").write_text(builder, encoding="utf-8")
    return code


def test_growth_retry_passes_one_frozen_observation_clock_and_keeps_metadata(tmp_path, monkeypatch):
    import radar_backend.publication.steam as module
    database, root, source = frontend(tmp_path, monkeypatch)
    row = {**source["games"][0], "release_start": "2026-10-09", "release_end": "2026-10-09"}
    database.commit({"data/catalog.json": {"count": 1, "games": [row]}})
    code = frontend_code(tmp_path)
    clock = datetime(2026, 10, 8, 15, 59, 59, tzinfo=timezone.utc)
    calls, rendered = [], []
    class CrossingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            calls.append(True)
            return clock if len(calls) == 1 else clock + timedelta(seconds=2)
    monkeypatch.setattr(module, "datetime", CrossingClock)
    def growth_race(workspace, attempt):
        rendered.append(read_json(workspace.root / "data/insights-state.json")["started_at"])
        if attempt == 1:
            database.commit({"data/unrelated.json": {"latest": True}})
    frozen = {"reason": "completed", "measurements": [{"appid": row["appid"], "followers": 5600,
              "at": "2026-10-08T15:00:00Z", "source": "steam_community"}]}
    receipt = publish_growth(root, frozen, input_revision="catalog-source", code=code,
                             repository=HookedWorkspace(root, growth_race))
    assert receipt.attempts == 2
    assert calls == [True, True]  # Coverage is checked anew on the retry.
    assert rendered == [clock.isoformat()] * 2
    assert receipt.published_revision == database.head()["manifest_digest"]
    assert database.json("data/growth.json")["as_of"] == "2026-10-08"
    # The small latest-count file for list pages is published with the growth report.
    assert database.json("data/followers.json")["games"] == {str(row["appid"]): [5600, "2026-10-08T15:00:00Z"]}
    assert database.json("data/insights-state.json")["records"][str(row["appid"])]["first_seen_at"] == clock.isoformat()
    assert database.json("data/unrelated.json") == {"latest": True}
    assert not list(code.rglob("*.pyc"))
    assert not (root / "scripts").exists()  # The data folder holds no code.


def test_growth_requires_the_frontend_code_checkout(tmp_path, monkeypatch):
    database, root, _ = frontend(tmp_path, monkeypatch)
    before = database.head()
    with pytest.raises(ValueError, match="insights builder"):
        publish_growth(root, {"reason": "completed", "measurements": []}, input_revision="catalog",
                       code=tmp_path / "missing-code")
    assert database.head() == before


def compare_publishers(tmp_path, monkeypatch, files, steps):
    """Run the same publications through the old publisher and the new one.

    Until 2026-12-04 the Steam publications went through a fresh clone of the
    frontend repository (code only since 11-25) bridged to the database; now
    through a DatabaseWorkspace in a fresh folder. Each step receives the
    job's folder and the repository to use (None: the default workspace).
    Two identically seeded databases must end with the same commits. Returns
    the receipts each publisher gave, as dictionaries.
    """
    remote, code = tmp_path / "remote.git", tmp_path / "code"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "--initial-branch=main", str(code)], check=True, capture_output=True)
    (code / "README.md").write_text("application code only\n")
    git(code, "add", ".")
    git(code, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "initial")
    git(code, "push", str(remote), "HEAD:main")
    through_git, through_workspace = FrontendDatabase(files), FrontendDatabase(files)
    current, folders = {}, itertools.count(1)
    monkeypatch.setattr(primary, "client", lambda *args, **kwargs: current["database"].client)

    def bridged_clone():
        checkout = tmp_path / f"checkout-{next(folders)}"
        subprocess.run(["git", "clone", str(remote), str(checkout)], check=True, capture_output=True)
        return checkout, SubprocessGitRepository(checkout, disposable_checkout=True,
                                                 primary=primary.GitPrimary(SOURCE, through_git.client))

    current["database"] = through_git
    old = [step(*bridged_clone()).to_dict() for step in steps]
    current["database"] = through_workspace
    new = [step(tmp_path / f"workspace-{next(folders)}", None).to_dict() for step in steps]
    assert through_git.commits() == through_workspace.commits()
    generation = through_workspace.head()["generation"]
    through_git.close()
    through_workspace.close()
    return old, new, generation


def test_the_database_workspace_writes_the_catalog_the_git_publisher_wrote(tmp_path, monkeypatch):
    """The same frozen catalogs leave the same commits either way, run after run."""
    files, source = seed_files()
    later = deepcopy(source)
    later["games"][0].update(followers=5600, follower_checked_at="2026-10-04T01:00:00Z")
    first_clock = datetime(2026, 10, 3, tzinfo=timezone.utc)
    later_clock = datetime(2026, 10, 4, 2, tzinfo=timezone.utc)
    runs = [(source, "backend-1", first_clock, "steam_daily_search"),
            (later, "backend-2", later_clock, "steam_official_verification"),
            (later, "backend-2", later_clock, "steam_official_verification")]
    old, new, generation = compare_publishers(tmp_path, monkeypatch, files, [
        lambda root, repository, run=run: publish_catalog(
            root, run[0], input_revision=run[1], now=run[2], activity_source=run[3], repository=repository)
        for run in runs])
    assert old[:2] == new[:2] and all(receipt["changed"] for receipt in new[:2])
    # The third run repeats the second and writes nothing. The bridge reported
    # whether its checkout received files; the workspace reports whether the
    # source changed. Everything else in the receipt is the same.
    assert new[2]["changed"] is False
    assert {**old[2], "changed": False} == new[2]
    assert generation == 3  # two commits after the seed


def test_the_database_workspace_writes_the_growth_report_the_git_publisher_wrote(tmp_path, monkeypatch):
    files, source = seed_files()
    row = {**source["games"][0], "release_start": "2026-10-09", "release_end": "2026-10-09"}
    files["data/catalog.json"] = {"count": 1, "games": [row]}
    code = frontend_code(tmp_path)
    clock = datetime(2026, 10, 8, 15, tzinfo=timezone.utc)
    reports = [{"reason": "completed", "generated_at": "2026-10-08T14:00:00+00:00", "measurements": [
                   {"appid": row["appid"], "followers": followers, "at": at, "source": "steam_community"}]}
               for followers, at in ((5600, "2026-10-08T13:00:00Z"), (5700, "2026-10-08T14:00:00Z"))]
    old, new, generation = compare_publishers(tmp_path, monkeypatch, files, [
        lambda root, repository, report=report, n=n: publish_growth(
            root, report, input_revision=f"catalog-{n}", code=code, now=clock, repository=repository)
        for n, report in enumerate(reports)])
    assert old == new and all(receipt["changed"] for receipt in new)
    assert generation == 3
    assert not list(code.rglob("*.pyc"))


def test_frontend_input_writes_the_newest_snapshot_and_its_revision(tmp_path, monkeypatch):
    database, root, _ = frontend(tmp_path, monkeypatch)
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert main(["frontend-input", "--root", str(root)]) == 0
    assert output.read_text() == f"revision={database.head()['manifest_digest']}\n"
    assert read_json(root / "data/index.json") == {"version": 2, "release_date_audited": True}
    # A publication on the same folder starts from this snapshot.
    publish_catalog(root, seed_files()[1], input_revision=database.head()["manifest_digest"],
                    now=datetime(2026, 10, 3, tzinfo=timezone.utc), activity_source="steam_daily_search")
    assert database.json("data/catalog.json")["count"] == 1


@pytest.mark.parametrize("kind,batch", [
    ("groups", {"schema_version": 1, "results": []}),
    ("twitch", {"schema_version": 1, "records": [], "state_updates": []}),
    ("dispatch", {"schema_version": 1, "records": [{}], "state_updates": {}}),
    ("dispatch", {"schema_version": 1, "records": [], "state_updates": {}, "follower_candidates": []}),
])
def test_malformed_queue_batch_rejected_before_remote_or_network_operations(tmp_path, kind, batch):
    with pytest.raises(ValueError):
        publish_queue_batch(tmp_path, batch, kind=kind, input_revision="source")


def test_cli_defaults_preserve_production_paths_and_retry_budgets():
    assert parser().parse_args(["catalog"]).input == Path("data/steam_upcoming_master.json")
    assert parser().parse_args(["catalog"]).max_attempts == 8
    for command in ("growth", "growth-checkpoint"):
        assert parser().parse_args([command]).max_attempts == 5
    assert parser().parse_args(["growth"]).report == Path("output/public-growth.json")


def test_discovery_only_cli_removes_old_receipt_without_claiming_publication(tmp_path, monkeypatch):
    receipt = tmp_path / "receipt.json"
    receipt.write_text('{"published":true}')
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert main(["catalog", "--skip-missing-batch", str(tmp_path / "missing.json"),
                 "--receipt", str(receipt)]) == 0
    assert not receipt.exists()
    assert not output.exists()


@pytest.mark.parametrize("command,flag", [("catalog", "--input"), ("growth", "--report"),
                                        ("growth-checkpoint", "--baseline"), ("queue", "--batch")])
def test_receipt_input_collision_never_deletes_the_frozen_input(tmp_path, command, flag):
    path = tmp_path / "frozen.json"
    original = '{"retained":true}'
    path.write_text(original)
    args = [command, flag, str(path), "--receipt", str(path)]
    if command == "queue":
        args += ["--kind", "twitch"]
    with pytest.raises(ValueError, match="immutable input"):
        main(args)
    assert path.read_text() == original


@pytest.mark.parametrize("kind", ["twitch", "groups", "dispatch"])
def test_real_queue_apply_cli_and_projection_share_one_acknowledged_commit(tmp_path, kind):
    # This fixture executes the actual queue CLI and export graph. Its Steam
    # inputs are small offline stand-ins for the frozen source ledgers (the
    # jobs read the database copies), with no collector.
    source_root = Path(__file__).resolve().parents[1]
    remote = tmp_path / "queue.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)],
                   check=True, capture_output=True)
    root = tmp_path / "backend"
    subprocess.run(["git", "clone", str(remote), str(root)], check=True, capture_output=True)
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    for name in ("scripts", "radar_backend", "collectors"):
        shutil.copytree(source_root / name, root / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copyfile(source_root / ".gitignore", root / ".gitignore")
    frozen, legacy, groups = queue_inputs()
    eligible, prefilter = current_daily(200)
    for path, value in {
        "experiments/steam_official_nearfirst_20260922/source_queue.json": frozen,
        "experiments/steam_official_nearfirst_20260922/checkpoint.json": legacy,
        "experiments/steam_official_nearfirst_20260922/source_unresolved.json": groups,
        "experiments/steam_official_followers_20260922/checkpoint.json": {"verified": {}},
        "data/steam_candidates_eligible.json": eligible, "data/steam_prefilter_state.json": prefilter,
        "data/steam_followers_cache.json": {"games": {}},
    }.items():
        write_json(root / path, value)
    shutil.copyfile(ADULT_EXCLUSION_FIXTURE, root / "data/steam_adult_exclusion.json")
    checkpoint = {"official_results": {}, "pending_candidates": {}, "private_future_field": "retained"}
    write_json(root / CHECKPOINT, checkpoint)
    write_json(root / "data/steam_upcoming_master.json", {"games": []})
    write_json(root / "data/twitch_steam_import_state.json", {})
    # Dispatch owns only receipts/status. Valid compact source formatting must
    # survive exactly, rather than being rewritten by the generic queue CLI.
    if kind == "dispatch":
        (root / CHECKPOINT).write_text(json.dumps(checkpoint, separators=(",", ":")))
        (root / "data/steam_upcoming_master.json").write_text('{"games":[]}')
    original_checkpoint_bytes = (root / CHECKPOINT).read_bytes()
    original_master_bytes = (root / "data/steam_upcoming_master.json").read_bytes()
    git(root, "add", ".")
    git(root, "commit", "-m", "seed complete offline runtime")
    git(root, "push", "origin", "HEAD:main")
    batch = {"schema_version": 1, "generated_at": "2026-10-02T01:00:00Z",
             "records": [], "state_updates": {}, "stop_reason": "complete"}
    if kind == "groups":
        batch = {"schema_version": 1, "generated_at": "2026-10-02T01:00:00Z",
                 "results": {}, "requests_this_run": 0, "stop_reason": "complete"}
    clock = datetime(2026, 10, 8, 15, 59, 59, tzinfo=timezone.utc)
    rendered = []
    repository = None
    if kind == "groups":
        writer = tmp_path / "queue-writer"
        subprocess.run(["git", "clone", str(remote), str(writer)], check=True, capture_output=True)
        git(writer, "config", "user.name", "Test")
        git(writer, "config", "user.email", "test@example.com")
        class QueueRace(SubprocessGitRepository):
            raced = False
            def _run(self, *args, push=False):
                if push:
                    rendered.append(read_json(root / "data/scheduler_queue_status.json")["generated_at"])
                    if not self.raced:
                        self.raced = True
                        write_json(writer / CHECKPOINT, {**checkpoint, "remote_unknown_field": "latest"})
                        git(writer, "add", CHECKPOINT)
                        git(writer, "commit", "-m", "race after queue projection")
                        git(writer, "push", "origin", "HEAD:main")
                return super()._run(*args, push=push)
        repository = QueueRace(root, disposable_checkout=True)
    receipt = publish_queue_batch(root, batch, kind=kind, input_revision="frozen-batch", now=clock,
                                  repository=repository)
    assert receipt.published_revision == git(remote, "rev-parse", "main")
    assert published_json(remote, CHECKPOINT)["private_future_field"] == "retained"
    assert published_json(remote, "data/scheduler_queue_status.json")["schema_version"] == 1
    if kind == "groups":
        assert receipt.attempts == 2
        assert rendered == ["2026-10-08T15:59:59Z"] * 2
        assert published_json(remote, CHECKPOINT)["remote_unknown_field"] == "latest"
    if kind == "dispatch":
        assert (root / CHECKPOINT).read_bytes() == original_checkpoint_bytes
        assert (root / "data/steam_upcoming_master.json").read_bytes() == original_master_bytes
    assert not list(root.rglob("*.pyc"))
