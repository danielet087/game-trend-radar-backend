"""Workflow values reach the shell as environment variables, never as script text."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github/workflows").glob("*.yml"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_expression_is_pasted_into_a_shell_script(path):
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    pasted = [step.get("name") for job in jobs.values() for step in job.get("steps", ())
              if "${{" in step.get("run", "")]
    assert pasted == []
