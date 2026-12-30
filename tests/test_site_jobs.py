"""The site's hourly jobs run here from other repositories. These logs are public and that code is not."""
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
QUIET = ROOT / "scripts/quiet.sh"
SITE_JOBS = ("pages-deploy.yml", "radar-insights.yml", "radar-watchdog.yml")
SECRET = "hidden_rule"


def workflow(name):
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def steps(text):
    """Each step of a workflow as its own text block."""
    return re.split(r"\n      - ", text)[1:]


@pytest.mark.parametrize("name", SITE_JOBS)
def test_a_site_job_leaves_no_trace_of_the_code(name):
    text = workflow(name)
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  (\w+):", triggers, re.M) == (
        ["schedule", "workflow_dispatch"] if name == "radar-watchdog.yml" else ["workflow_dispatch"])
    checkout = next(step for step in steps(text) if "repository: danielet087/game-trend-radar\n" in step)
    assert "ref: main\n" in checkout and "persist-credentials: false" in checkout
    assert "token: ${{ secrets.FRONTEND_READ_TOKEN }}" in checkout
    assert text.count("FRONTEND_READ_TOKEN") == 1
    assert "upload-artifact" not in text and "actions/cache" not in text and "cache:" not in text


@pytest.mark.parametrize("name", SITE_JOBS)
def test_every_command_that_runs_the_code_is_quiet(name):
    for step in steps(workflow(name)):
        if "run: " not in step:
            continue
        script = step.split("run: ", 1)[1]
        assert "${{" not in script
        lines = [line for line in script.splitlines() if not line.strip().startswith("#")]
        runs = [line for line in lines if re.search(r"\b(python3?|node) (-m )?scripts[./]", line)]
        assert all(re.search(r"\bquiet (timeout \d+ )?(python|node) ", line) for line in runs), runs
        assert not runs or "source ../scripts/quiet.sh" in script


def test_the_deploy_publishes_no_source_file():
    # Owner 2026-12-22: the site's code must not be readable on the site. Its own tests use the same list.
    text = workflow("pages-deploy.yml")
    assert "| grep -E '^([^/]+\\.html|robots\\.txt|assets/.+)$' > \"$RUNNER_TEMP/public-files.txt\"" in text
    assert 'tar -x -C _site -T "$RUNNER_TEMP/public-files.txt"' in text
    assert "_site/scripts" not in text and "_site/cloudflare" not in text
    # The visitor count goes in after the first screens, whose Chrome is not a visitor.
    assert text.index("first_screens.mjs _site") < text.index("visitor_stats.py _site") < text.index("cloudflare_site.py prepare _site")


def test_the_youtube_look_runs_another_repositorys_code_without_a_secret():
    job = workflow("radar-watchdog.yml").split("\n  youtube:\n", 1)[1]
    assert "repository: danielet087/game-trend-radar-youtube-backend\n" in job and "persist-credentials: false" in job
    assert re.search(r"^    permissions:\n      contents: read\n      issues: write\n    steps:", job, re.M)
    assert "secrets." not in job


def quiet(*command):
    return subprocess.run(["bash", "-eo", "pipefail", "-c", f'source "{QUIET}"; quiet "$@"', "_", *map(str, command)],
                          capture_output=True, text=True)


@pytest.mark.parametrize("suffix, code", [
    (".py", f"{SECRET} = 1\nraise ValueError({SECRET})\n"), (".py", f"{SECRET} = = 1\n"),
    (".mjs", f"const {SECRET} = 1;\nthrow new Error('x', {{ cause: {SECRET} }});\n"), (".mjs", f"const {SECRET} = = 1;\n"),
])
def test_an_error_keeps_its_place_and_kind_but_no_code(tmp_path, suffix, code):
    program = sys.executable if suffix == ".py" else shutil.which("node")
    if not program:
        pytest.skip("node is not installed")
    file = tmp_path / f"job{suffix}"
    file.write_text(code)
    done = quiet(program, file)
    assert done.returncode == 1 and SECRET not in done.stdout + done.stderr
    assert "Error" in done.stderr


def test_an_error_code_stays_and_a_message_goes():
    script = "import sys; print('radar_core.StorageError: LEASE_BUSY', file=sys.stderr); raise KeyError('hidden_rule')"
    done = quiet(sys.executable, "-c", script)
    assert done.stderr.splitlines()[0] == "radar_core.StorageError LEASE_BUSY"
    assert done.stderr.splitlines()[-1] == "KeyError" and SECRET not in done.stderr


def test_a_quiet_command_keeps_its_output_and_plain_messages():
    done = quiet("bash", "-c", "echo '{\"games\": 3}'; echo 'Storage lease is busy; retrying in 9 seconds.' >&2; "
                               "echo 'The lease is busy.' >&2; exit 7")
    assert (done.returncode, done.stdout, done.stderr) == (7, '{"games": 3}\n', "The lease is busy.\n")


def test_the_hourly_collection_shows_only_what_its_script_prints():
    text = workflow("collect.yml")
    job = yaml.safe_load(text)["jobs"]["collect"]
    checkout, python, prepare, collect = job["steps"]
    assert checkout["with"] == {"repository": "danielet087/game-trend-radar-twitch-backend", "ref": "main", "path": "collector",
                                "token": "${{ secrets.FRONTEND_READ_TOKEN }}", "persist-credentials": False}
    # No cache of its packages and no attachment.
    assert python["with"] == {"python-version": "3.12"}
    assert job["defaults"]["run"]["working-directory"] == "collector"
    assert (prepare["run"], collect["run"]) == ("bash scripts/hourly.sh prepare", "bash scripts/hourly.sh collect")
    assert collect["if"] == "steps.prepare.outputs.due == 'true'"
    # The scheduler and the 排程觀測 page tell the hours apart by the run's name.
    assert "| slot=${{ inputs.target_slot || 'automatic' }} |" in text
    assert re.findall(r"^  (\w+):", text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0], re.M) == ["workflow_dispatch"]


def test_the_deploy_never_uses_the_standby_databases_account():
    deploy = next(step for step in steps(workflow("pages-deploy.yml")) if step.startswith("name: Deploy to the Cloudflare Worker"))
    assert "CLOUDFLARE_API_TOKEN: ${{ secrets.SITE_CLOUDFLARE_API_TOKEN }}" in deploy
    assert "secrets.CLOUDFLARE_ACCOUNT_ID" not in workflow("pages-deploy.yml")


def test_the_console_collections_offline_tests_cannot_reach_the_database():
    tested = [step for step in steps(workflow("collect-nintendo.yml")) if "python -m pytest" in step]
    assert tested
    for step in tested:
        assert "TURSO_DATABASE_URL: ''" in step and "TURSO_AUTH_TOKEN: ''" in step and "secrets." not in step


def test_the_hourly_launch_looks_hold_no_secret_and_share_their_cache_with_the_daily_collection():
    looks, daily = workflow("watch-nintendo-launches.yml"), workflow("collect-nintendo.yml")
    assert "secrets." not in looks and "TURSO" not in looks and "schedule:" not in looks
    assert "slot=${{ inputs.target_slot || 'manual' }}" in looks

    def caches(text, action):
        return {(re.search(r"path: (\S+)", step)[1], re.search(r"key: (nintendo-watch-\w+-)", step)[1])
                for step in steps(text) if f"actions/cache/{action}@" in step}
    names = {("nintendo/watch/list", "nintendo-watch-list-"), ("nintendo/watch/seen", "nintendo-watch-seen-")}
    # GitHub finds a cache only under the very path it was saved with.
    assert caches(looks, "restore") == caches(daily, "restore") == names
    assert caches(looks, "save") | caches(daily, "save") == names and not caches(looks, "save") & caches(daily, "save")
    for text in (looks, daily):
        for step in steps(text):
            if "actions/cache/restore@" in step:
                assert re.search(r"restore-keys: (\S+)", step)[1] == re.search(r"key: (nintendo-watch-\w+-)", step)[1]
        assert "watch/list/list.json" in text and "watch/seen/seen.json" in text
    # What an input holds reaches the shell only as an environment variable.
    assert "${{ inputs.probe }}" not in looks.split("run: |", 1)[1]
