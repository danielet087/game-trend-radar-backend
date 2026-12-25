"""Daily capacity and fresh JSON inputs for queued growth workflow runs.

The growth state comes from the backend source's newest database snapshot. The
step's hydration is radar-core's own CLI, reading a SQLite file here instead of
Turso.
"""
import json
import os
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import shlex
import subprocess
import sys

import yaml

from radar_backend.state.official_followers import read_state
from radar_backend.publication.checkpoint_delivery import publish_growth_checkpoint
from radar_core.storage.sql import SqliteClient
from tests.backend_database import SOURCE, BackendDatabase


ROOT = Path(__file__).resolve().parents[1]
STATE_PATHS = (
    "experiments/steam_official_daily_catchup/checkpoint.json",
    "experiments/steam_official_nearfirst_20260922/checkpoint.json",
    "experiments/steam_official_followers_20260922/checkpoint.json",
    "data/steam_followers_cache.json",
    "data/steam_prefilter_state.json",
)
CODE_PATH = "radar_backend/jobs/growth.py"
HYDRATE = "python -m radar_core.storage.workspace hydrate --root . --source " + SOURCE
FROZEN_PATHS = {
    STATE_PATHS[1]: "output/growth-inputs/legacy-checkpoint.json",
    STATE_PATHS[2]: "output/growth-inputs/original-checkpoint.json",
    STATE_PATHS[3]: "output/growth-inputs/official-cache.json",
    STATE_PATHS[4]: "output/growth-inputs/group-state.json",
}


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/steam-public-growth.yml").read_text())


def step(step_id):
    return next(item for item in workflow()["jobs"]["observe"]["steps"] if item.get("id") == step_id)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def queued_checkout(tmp_path):
    """The code a queued run checked out; its state comes only from the database."""
    runner = tmp_path / "runner"
    write(runner / CODE_PATH, "PINNED_CODE = 'queued-version'\n")
    return runner


def state(marker, *, removed=None):
    return {name: {"marker": marker, "path": name} for name in STATE_PATHS if name != removed}


def backend_database(tmp_path, files):
    """The backend source with ``files`` as its newest snapshot, in a SQLite file."""
    path = tmp_path / "backend.sqlite"
    return path, BackendDatabase(files, client=SqliteClient(path))


def refresh(runner, database):
    """Run the step; its hydration is the real CLI with the SQLite file behind ``primary.client()``."""
    script = step("growth_state")["run"]
    assert script.count(HYDRATE) == 1
    local = (f'"{sys.executable}" -c "import sys; from radar_core.storage import primary, sql, workspace; '
             'primary.client = lambda *a, **k: sql.SqliteClient(sys.argv[1]); '
             f'sys.exit(workspace.main(sys.argv[2:]))" "{database}" '
             + HYDRATE.split("radar_core.storage.workspace ", 1)[1])
    return subprocess.run(["bash", "-c", script.replace(HYDRATE, local)], cwd=runner,
                          env=dict(os.environ), capture_output=True, text=True)


def test_daily_budget_covers_the_cold_cohort_without_holding_a_slot_for_cooldown():
    command = step("collect")["run"].replace("\\\n", " ")
    argv = shlex.split(next(line for line in command.splitlines()
                           if line.strip().startswith("python -m radar_backend.jobs.growth")))
    option = lambda flag: argv[argv.index(flag) + 1]
    requests = int(option("--max-requests"))
    seconds = int(option("--max-seconds"))
    interval = int(option("--interval"))
    cooldown_wait = int(option("--max-cooldown-wait"))
    # October 12 grew to 138 eligible games, above the old 120/3600 budget.
    cold_cohort = 138
    assert requests == 250 and requests >= cold_cohort
    assert interval >= 30
    # Keep the resumable report wrapper, but defer an active shared cooldown
    # to the next six-hour check instead of sleeping while holding the slot.
    assert "--wait-for-cooldown" in argv and cooldown_wait == 0
    assert seconds == 9000 and (cold_cohort - 1) * interval + cooldown_wait < seconds
    assert workflow()["jobs"]["observe"]["timeout-minutes"] * 60 >= seconds + 15 * 60
    assert workflow()["concurrency"] == {
        "group": "isolated-official-nearfirst-frozen-20260922", "cancel-in-progress": False,
    }


def test_newest_database_state_is_frozen_before_baseline_without_changing_code(tmp_path):
    runner = queued_checkout(tmp_path)
    path, database = backend_database(tmp_path, state("queued-old"))
    # The run waited for the shared lock: other jobs committed in the meantime.
    database.commit(state("database-newest"))
    result = refresh(runner, path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "hydrated", "source_id": SOURCE, "generation": 2}
    assert (runner / CODE_PATH).read_text() == "PINNED_CODE = 'queued-version'\n"
    assert read_state(runner / STATE_PATHS[0]) == {"marker": "database-newest", "path": STATE_PATHS[0]}
    for source, frozen in FROZEN_PATHS.items():
        assert read_state(runner / frozen) == {"marker": "database-newest", "path": source}
    argv = shlex.split(step("collect")["run"].split("python -m radar_backend.jobs.growth", 1)[1].replace("\\\n", " "))
    for flag, frozen in (
        ("--official-cache", FROZEN_PATHS[STATE_PATHS[3]]),
        ("--legacy-checkpoint", FROZEN_PATHS[STATE_PATHS[1]]),
        ("--group-state", FROZEN_PATHS[STATE_PATHS[4]]),
        ("--original-checkpoint", FROZEN_PATHS[STATE_PATHS[2]]),
    ):
        assert argv[argv.index(flag) + 1] == frozen
    collect_setup = step("collect")["run"].split("python -m radar_backend.jobs.growth", 1)[0]
    prepared = subprocess.run(["bash", "-c", collect_setup], cwd=runner,
                              capture_output=True, text=True)
    assert prepared.returncode == 0, prepared.stderr
    assert read_state(runner / "output/growth-checkpoint-baseline.json")["marker"] == "database-newest"
    ids = [item.get("id") for item in workflow()["jobs"]["observe"]["steps"]]
    assert ids.index("catalog") < ids.index("growth_state") < ids.index("collect")


def test_refreshed_inputs_allow_real_checkpoint_publication_with_its_original_owned_scope(tmp_path, monkeypatch):
    runner = queued_checkout(tmp_path)
    path, database = backend_database(tmp_path, state("latest-after-lock"))
    database.install(monkeypatch)
    result = refresh(runner, path)
    assert result.returncode == 0, result.stderr
    baseline = read_state(runner / STATE_PATHS[0])
    observed = deepcopy(baseline)
    observation = {
        "appid": 1, "group_id64": "103582791429521531", "official_followers": 5001,
        "official_checked_at_taipei": "2026-10-12T01:20:00Z",
        "official_source": "Steam Community XML memberCount",
    }
    observed["official_growth_observations"] = {"1": observation}
    write(runner / STATE_PATHS[0], json.dumps(observed))
    report = {"reason": "completed", "errors": [], "eligible": 1,
              "measurements": [{"appid": 1, "followers": 5001, "at": "2026-10-12T01:20:00Z"}],
              "events": [{"status": "ok", "observed_at": "2026-10-12T01:20:00Z"}]}
    frozen_contents = {name: (runner / name).read_text() for name in FROZEN_PATHS.values()}
    receipt = publish_growth_checkpoint(
        runner, baseline, observed, report, input_revision=database.digest(),
        now=datetime(2026, 10, 12, 2, tzinfo=timezone.utc),
    )
    persisted = database.json(STATE_PATHS[0])
    assert persisted["official_growth_observations"]["1"] == observation
    assert persisted["marker"] == "latest-after-lock"
    assert receipt.published_revision == database.digest()
    for source, frozen in FROZEN_PATHS.items():
        assert database.json(source) == {"marker": "latest-after-lock", "path": source}
        assert (runner / frozen).read_text() == frozen_contents[frozen]
    # The committed snapshot is what later steps read from the checkout.
    assert read_state(runner / STATE_PATHS[0]) == persisted
    assert (runner / CODE_PATH).read_text() == "PINNED_CODE = 'queued-version'\n"


def test_missing_newest_state_path_stops_the_step_before_collection(tmp_path):
    runner = queued_checkout(tmp_path)
    # The database refuses malformed JSON, so a missing document is the one
    # broken input left.
    path, _ = backend_database(tmp_path, state("database-newest", removed=STATE_PATHS[-1]))
    result = refresh(runner, path)
    assert result.returncode != 0
    assert not (runner / STATE_PATHS[-1]).exists()
    assert not (runner / FROZEN_PATHS[STATE_PATHS[-1]]).exists()


def test_full_coverage_gate_and_durable_delivery_order_are_preserved():
    steps = workflow()["jobs"]["observe"]["steps"]
    names = [item.get("name") for item in steps]
    assert names.count("Require complete growth coverage") == 1
    assert names.index("Record durable state and publication acknowledgements") < names.index("Require complete growth coverage")
    gate = next(item for item in steps if item.get("name") == "Require complete growth coverage")
    assert "growth_collection_complete(result, datetime.now(timezone.utc))" in gate["run"]
    assert "raise SystemExit" in gate["run"]
    assert "next six-hour check" in gate["run"]
