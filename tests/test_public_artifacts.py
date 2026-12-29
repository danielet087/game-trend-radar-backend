"""Attachments of this public repository are public, so datasets stay out of them."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github/workflows").glob("*.yml"))
# Receipts and reports; anything else is attached only when saving it failed.
PUBLIC = {
    "storage-report.json", "evidence-retention.json", "report.json", "*-publication.json",
    "checkpoint-publication.json", "daily-reset-publication.json", "daily-state-publication.json",
    "public-growth.json", "growth-collection-original.json", "steam-growth-checkpoint-publication.json",
    "steam-growth-publication.json", "steam-catalog-publication.json",
    "nintendo_refresh_status.json", "publication_summary.json",
}


def uploads():
    for path in WORKFLOWS:
        for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                    yield pytest.param(step, id=f"{path.stem}: {step['name']}")


@pytest.mark.parametrize("step", uploads())
def test_attachments_hold_receipts_only_unless_a_save_failed(step):
    names = {line.strip().rsplit("/", 1)[-1] for line in step["with"]["path"].splitlines() if line.strip()}
    if not names <= PUBLIC:
        assert "== 'failure'" in str(step.get("if")) and step["with"]["retention-days"] == 1
