"""The data-home switch reaches every Git-backed source, and only those (2026-12-04).

Each source's projection is switched off one at a time with the owner's
approval; the workflow's choices must follow the source list.
"""
from pathlib import Path
import os
import subprocess

import yaml

from radar_core.storage.sources import SOURCES

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/data-home.yml"


def workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def test_the_choices_are_exactly_the_git_backed_sources_and_the_frontend_stays_the_default():
    source = workflow()[True]["workflow_dispatch"]["inputs"]["source"]
    git_backed = [f"{spec['repository']}@{spec['branch']}" for spec in SOURCES if not spec.get("database_only")]
    assert source["type"] == "choice"
    assert source["options"] == git_backed
    assert source["default"] == "danielet087/game-trend-radar@main"


def test_the_command_switches_the_chosen_source(tmp_path):
    step = next(step for step in workflow()["jobs"]["data-home"]["steps"]
                if step.get("name") == "Show or switch the data home flag")
    stub = tmp_path / "bin"
    stub.mkdir()
    # A stand-in python records the arguments instead of reaching the database.
    (stub / "python").write_text('#!/bin/sh\necho "$@" > "$RUNNER_TEMP/args.txt"\necho "{}"\n')
    (stub / "python").chmod(0o755)
    summary = tmp_path / "summary.md"
    for action, expected in (
        ("set", "-m radar_core.storage.data_home --repository danielet087/game-trend-radar-backend "
                "--branch steam-state set --site database --git-projection false"),
        ("show", "-m radar_core.storage.data_home --repository danielet087/game-trend-radar-backend "
                 "--branch steam-state show"),
    ):
        environment = {**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path),
                       "GITHUB_STEP_SUMMARY": str(summary), "SOURCE": "danielet087/game-trend-radar-backend@steam-state",
                       "ACTION": action, "SITE": "database", "GIT_PROJECTION": "false"}
        subprocess.run(["bash", "-c", step["run"]], env=environment, check=True, capture_output=True, text=True)
        assert (tmp_path / "args.txt").read_text().strip() == expected
