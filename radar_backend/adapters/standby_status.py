"""The standby's size and last full check and the main database's use this month: one small public record.

Every storage sync rewrites it on the notification-state branch. The radar watchdog
warns from it before D1 is full, before the main database reaches its monthly limit
or when the daily full check stops passing, and the next sync reads it to see
whether that check is still due. Numbers and times only.
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import time
from zoneinfo import ZoneInfo

import requests

BRANCH = "radar-notification-state"
PATH = "storage/standby.json"
TAIPEI = ZoneInfo("Asia/Taipei")


def _contents(method, repository, token, **options):
    return requests.request(
        method, f"https://api.github.com/repos/{repository}/contents/{PATH}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "game-trend-radar-storage"},
        timeout=20, allow_redirects=False, **options)


def _read(repository, token):
    """The saved record and its blob id; empty before the first pass."""
    response = _contents("GET", repository, token, params={"ref": BRANCH})
    if response.status_code == 404:
        return {}, None
    response.raise_for_status()
    saved = response.json()
    return json.loads(base64.b64decode(saved["content"])), saved["sha"]


def full_check_due(repository, token, *, now):
    """True until a full check has passed on this Taipei day, and after a pass that failed.

    An unreadable record counts as due: one full check too many is harmless.
    """
    try:
        record, _ = _read(repository, token)
        checked = datetime.fromisoformat(record["last_full_check_at"]).astimezone(TAIPEI)
        return record["last_pass_clean"] is not True or checked.date() != now.astimezone(TAIPEI).date()
    except (requests.RequestException, KeyError, TypeError, ValueError):
        return True


def record_pass(repository, token, changes, *, sleep=time.sleep):
    """Merge one pass into the record; what this pass did not learn keeps its last value."""
    for attempt in range(5):
        record, sha = _read(repository, token)
        content = json.dumps({**record, **changes}, indent=2) + "\n"
        response = _contents("PUT", repository, token, json={
            "branch": BRANCH, "message": "Record the standby database's size and last full check",
            "content": base64.b64encode(content.encode()).decode(), **({"sha": sha} if sha else {})})
        # 409/422: another workflow moved the branch or the file; read it again.
        if response.status_code not in {409, 422} or attempt == 4:
            response.raise_for_status()
            return
        sleep(attempt + 1)
