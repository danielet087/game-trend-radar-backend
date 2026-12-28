"""The main database's monthly use: every job saves its own counts, the hourly sync adds them up."""
from datetime import datetime, timedelta, timezone
import io
import json
from unittest.mock import Mock, patch

import pytest

from radar_backend.storage.documents import initialize
from radar_backend.storage.sql import SqliteClient, StorageError, TursoClient
from radar_core.storage import usage
from radar_core.storage.primary_store import Lease, maintenance
from scripts import storage_sync as sync
from tests.test_storage_standby_status import Contents, record, run_pass


class Turso:
    """Turso's HTTP endpoint on a local database; every statement reads ten rows and writes one."""
    def __init__(self):
        self.database, self.requests, self.trouble = SqliteClient(), [], {}
        initialize(self.database)

    def open(self, request, *, timeout):
        """``trouble`` maps a request's number to what happens in place of its answer."""
        statements = [item["stmt"] for item in json.loads(request.data)["requests"][:-1]]
        self.requests.append([statement["sql"].split()[0] for statement in statements])
        trouble = self.trouble.pop(len(self.requests), None)
        if trouble == "never arrived":
            raise TimeoutError
        results = [self.answer(statement) for statement in statements]
        if trouble:
            trouble()
            raise TimeoutError
        return io.BytesIO(json.dumps({"results": [*results, {"type": "ok", "response": {"type": "close"}}]}).encode())

    def answer(self, statement):
        values = [int(arg["value"]) if arg["type"] == "integer" else arg["value"] for arg in statement["args"]]
        try:
            rows = self.database.execute(statement["sql"], values)
        except StorageError:
            return {"type": "error"}
        return {"type": "ok", "response": {"type": "execute", "result": {
            "cols": [{"name": name} for name in (rows[0] if rows else ())],
            "rows": [[{"type": "integer" if type(value) is int else "text", "value": str(value)}
                      for value in row.values()] for row in rows],
            "rows_read": 10, "rows_written": 1}}}

    def saved(self):
        return self.database.execute("SELECT job,rows_read,rows_written FROM radar_usage WHERE day=date('now')")


@pytest.fixture
def turso():
    return Turso()


@pytest.fixture
def client(turso, monkeypatch):
    monkeypatch.delenv("GITHUB_WORKFLOW", raising=False)
    return TursoClient("libsql://radar.turso.io", "token", opener=turso, sleep=lambda _seconds: None)


def test_a_job_saves_its_counts_in_the_request_that_gives_back_the_lease(turso, client, monkeypatch):
    usage.prepare(turso.database)
    monkeypatch.setenv("GITHUB_WORKFLOW", "Collect")
    with maintenance(client, "read"):
        client.execute("SELECT 1 AS one")
    assert turso.requests == [["INSERT"], ["SELECT"], ["UPDATE", "INSERT"]]
    assert turso.saved() == [{"job": "Collect", "rows_read": 20, "rows_written": 2}]
    # What giving it back cost is saved with the next lease, and nothing twice.
    with maintenance(client, "read"):
        pass
    assert turso.saved() == [{"job": "Collect", "rows_read": 50, "rows_written": 5}]
    monkeypatch.delenv("GITHUB_WORKFLOW")
    with maintenance(client, "read"):
        pass
    assert {row["job"] for row in turso.saved()} == {"Collect", "manual"}


def test_a_request_sent_again_does_not_count_a_lease_twice(turso, client):
    usage.prepare(turso.database)
    # The second and the fifth request give a lease back. Their answers are lost, the fifth's twice.
    turso.trouble = {2: lambda: None, 5: lambda: None, 6: lambda: None}
    with maintenance(client, "read"):
        pass
    assert turso.saved() == [{"job": "manual", "rows_read": 10, "rows_written": 1}]
    with maintenance(client, "read"):
        pass
    assert len(turso.requests) == 7
    assert turso.saved() == [{"job": "manual", "rows_read": 40, "rows_written": 4}]


def test_nor_when_another_run_of_the_job_has_saved_its_own_in_between(turso, client):
    usage.prepare(turso.database)

    def another_run():
        with maintenance(TursoClient("libsql://radar.turso.io", "token", opener=turso), "read"):
            pass

    turso.trouble = {2: another_run}
    with maintenance(client, "read"):
        pass
    assert turso.saved() == [{"job": "manual", "rows_read": 20, "rows_written": 2}]


def test_a_request_that_never_arrived_is_counted_when_it_does(turso, client):
    usage.prepare(turso.database)
    turso.trouble = {2: "never arrived"}
    with maintenance(client, "read"):
        pass
    assert turso.saved() == [{"job": "manual", "rows_read": 10, "rows_written": 1}]


def test_the_table_from_before_the_fences_keeps_its_counts(turso, client):
    turso.database.execute("CREATE TABLE radar_usage (day TEXT NOT NULL, job TEXT NOT NULL, rows_read INTEGER NOT NULL, "
                           "rows_written INTEGER NOT NULL, PRIMARY KEY (day,job))")
    turso.database.execute("INSERT INTO radar_usage VALUES (date('now'),'manual',500,50)")
    usage.prepare(turso.database)
    usage.prepare(turso.database)
    with maintenance(client, "read"):
        pass
    assert turso.saved() == [{"job": "manual", "rows_read": 510, "rows_written": 51}]


def test_without_the_table_the_lease_is_given_back_and_the_counts_wait(turso, client):
    with maintenance(client, "read"):
        pass
    assert turso.database.execute("SELECT expires_at FROM radar_leases") == [{"expires_at": 0}]
    usage.prepare(turso.database)
    with maintenance(client, "read"):
        pass
    assert turso.saved() == [{"job": "manual", "rows_read": 30, "rows_written": 3}]


def test_only_the_main_database_is_counted():
    standby = Mock()
    Lease(standby, "read").release()
    standby.execute.assert_called_once()
    standby.batch.assert_not_called()


@pytest.mark.parametrize("counts", [
    {}, {"rows_read": None, "rows_written": "7"}, {"rows_read": True, "rows_written": -1},
])
def test_an_answer_without_counts_is_still_an_answer(counts):
    body = {"results": [{"type": "ok", "response": {"type": "execute", "result": {"cols": [], "rows": [], **counts}}},
                        {"type": "ok", "response": {"type": "close"}}]}
    client = TursoClient("libsql://radar.turso.io", "token",
                         opener=Mock(open=lambda _request, timeout: io.BytesIO(json.dumps(body).encode())))
    assert client.execute("SELECT 1") == []
    assert client.usage == {"rows_read": 0, "rows_written": 0}


def month(now, *rows):
    client = SqliteClient()
    usage.prepare(client)
    for day, job, read, written in rows:
        client.execute("INSERT INTO radar_usage (day,job,rows_read,rows_written) VALUES (?,?,?,?)", (day, job, read, written))
    return usage.month(client, now)


def test_the_month_goes_on_at_the_pace_of_the_last_seven_full_days():
    now = datetime(2027, 1, 10, 12, tzinfo=timezone.utc)
    week = [(f"2027-01-{day:02}", job, 50, 5) for day in range(3, 10) for job in ("Collect", "Sync")]
    report = month(now, ("2026-12-31", "Sync", 9999, 999), ("2027-01-01", "Sync", 2000, 10), *week,
                   ("2027-01-10", "Collect", 1030, 3))
    assert report == {
        "month": "2027-01",
        "rows_read": 2000 + 700 + 1030, "rows_read_by_month_end": 3730 + 2150,  # 21.5 days at 100
        "rows_written": 83, "rows_written_by_month_end": 83 + 215,
        "jobs": {"Collect": {"rows_read": 1380, "rows_written": 38}, "Sync": {"rows_read": 2350, "rows_written": 45}}}
    assert list(report["jobs"]) == ["Sync", "Collect"]  # the one that reads most comes first


def test_a_new_month_starts_from_the_pace_of_the_old_one():
    now = datetime(2027, 1, 2, tzinfo=timezone.utc)
    report = month(now, *((f"2026-12-{day}", "Sync", 70, 7) for day in range(26, 32)), ("2027-01-01", "Sync", 140, 0))
    assert (report["rows_read"], report["rows_read_by_month_end"]) == (140, 140 + 80 * 30)
    # The month is Turso's, not Taipei's: 07:00 on January 1st there is still December.
    taipei = datetime(2027, 1, 1, 7, tzinfo=timezone(timedelta(hours=8)))
    assert month(taipei, ("2026-12-31", "Sync", 24, 0))["month"] == "2026-12"


@pytest.mark.parametrize("now, days_left", [
    (datetime(2027, 2, 3, tzinfo=timezone.utc), 26), (datetime(2028, 2, 3, tzinfo=timezone.utc), 27),
    (datetime(2027, 4, 30, 12, tzinfo=timezone.utc), 0.5), (datetime(2027, 12, 30, tzinfo=timezone.utc), 2),
])
def test_the_first_day_after_going_live_is_its_own_pace_whatever_the_month(now, days_left):
    yesterday = (now - timedelta(days=1)).date().isoformat()
    assert month(now, (yesterday, "Sync", 100, 0))["rows_read_by_month_end"] == 100 + 100 * days_left


def test_nothing_saved_yet_is_zero():
    assert month(datetime(2027, 1, 2, tzinfo=timezone.utc)) == {
        "month": "2027-01", "rows_read": 0, "rows_read_by_month_end": 0,
        "rows_written": 0, "rows_written_by_month_end": 0, "jobs": {}}


def test_the_watchdog_gets_the_sums_and_the_report_every_job():
    contents, sums = Contents(record()), {"month": "2027-01", "rows_read": 5}
    with patch.object(sync.usage, "month", return_value={**sums, "jobs": {"Sync": {}}}):
        assert run_pass(contents)["primary_usage"] == {**sums, "jobs": {"Sync": {}}}
    assert contents.record["primary_usage"] == sums
    with patch.object(sync.usage, "month", side_effect=StorageError("BROKEN")):
        assert run_pass(contents)["errors"] == [{"stage": "primary_usage", "code": "BROKEN"}]
    assert contents.record["primary_usage"] == sums


def test_the_sync_makes_the_table():
    assert run_pass(Contents(record()))["primary_usage"]["jobs"] == {}
