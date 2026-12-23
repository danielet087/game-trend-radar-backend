"""The hourly queue must leave time to persist and release its shared lock."""
from pathlib import Path
import shlex

import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_hourly_collection_leaves_time_for_all_bounded_queue_phases():
    workflow = yaml.safe_load((ROOT / ".github/workflows/steam-official-daily-catchup-250.yml").read_text())
    job = workflow["jobs"]["follower-catchup"]
    steps = job["steps"]
    collect = next(step for step in steps
                   if "radar_backend.jobs.official_followers" in step.get("run", ""))
    commands = collect["run"].replace("\\\n", " ")
    argv = shlex.split(next(line for line in commands.splitlines()
                           if "python -u -m radar_backend.jobs.official_followers" in line))
    option = lambda name: argv[argv.index(name) + 1]
    # Spread over 21 hourly rounds, never most of it in one burst. Since
    # 2026-11-20 (owner): at most 6 a round and 120 a Taipei day. 2026-12-21
    # (owner): one small step, 7 a round and 147 a day (21 x 7), clean on 12-22.
    # 2026-12-22 (owner): 8 and 168, tested 12-23, and no higher (2026-12-23); a 429
    # lowers it by itself (test_followers_after_429.py). 21 rounds can reach the daily limit.
    assert int(collect["env"]["REQUEST_LIMIT"]) == 8
    assert option("--max-requests") == "$REQUEST_LIMIT"
    assert int(collect["env"]["DAILY_LIMIT"]) == 168
    assert 21 * int(collect["env"]["REQUEST_LIMIT"]) >= int(collect["env"]["DAILY_LIMIT"])
    assert option("--daily-limit") == "$DAILY_LIMIT"
    assert float(option("--interval")) >= 30
    collection_budget = int(option("--max-seconds"))
    assert 120 <= collection_budget <= 2700
    auxiliary_budgets = []
    for step in steps:
        for line in step.get("run", "").replace("\\\n", " ").splitlines():
            if "--max-seconds" not in line or "radar_backend.jobs.official_followers" in line:
                continue
            args = shlex.split(line)
            auxiliary_budgets.append(int(args[args.index("--max-seconds") + 1]))
    assert sorted(auxiliary_budgets) == [120, 300, 300, 300]
    assert job["timeout-minutes"] == 60
    # The rest covers setup, test validation and acknowledged Git publication.
    assert job["timeout-minutes"] * 60 - collection_budget - sum(auxiliary_budgets) >= 8 * 60
    assert collect["if"] == "steps.query_window.outputs.proceed == 'true'"
    guards = [step["id"] for step in steps
              if "scripts.external_schedule --workflow official-followers" in step.get("run", "")]
    assert guards == ["window", "query_window"]
    assert workflow["concurrency"] == {
        "group": "isolated-official-nearfirst-frozen-20260922", "cancel-in-progress": False,
    }
