"""What the jobs read and wrote in the main database (Turso).

Its free plan allows a number of rows of each per calendar month (UTC), then
blocks the database. Every job adds its counts to ``radar_usage`` as it gives
back the lease, in that same request, and the hourly sync adds up the month.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import os

COUNTS = ("rows_read", "rows_written")


def prepare(client):
    client.execute("CREATE TABLE IF NOT EXISTS radar_usage (day TEXT NOT NULL, job TEXT NOT NULL, "
                   "rows_read INTEGER NOT NULL, rows_written INTEGER NOT NULL, "
                   "fence INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day,job))")
    if "fence" not in {column["name"] for column in client.execute("PRAGMA table_info(radar_usage)")}:
        client.execute("ALTER TABLE radar_usage ADD COLUMN fence INTEGER NOT NULL DEFAULT 0")


def saving(counts, fence):
    """The statement that adds a client's counts to this job's day, once for each lease.

    The request is sent again when its answer is lost. The row keeps the fence
    of the last lease it counted, and fences only go up, so that adds nothing.
    """
    return ("INSERT INTO radar_usage (day,job,rows_read,rows_written,fence) VALUES (?,?,?,?,?) "
            "ON CONFLICT(day,job) DO UPDATE SET rows_read=rows_read+excluded.rows_read,"
            "rows_written=rows_written+excluded.rows_written,fence=excluded.fence "
            "WHERE excluded.fence>radar_usage.fence",
            (datetime.now(timezone.utc).date().isoformat(), os.environ.get("GITHUB_WORKFLOW") or "manual",
             *(counts[name] for name in COUNTS), fence))


def month(client, now):
    """This month's counts, where the last seven full days would take them, and each job's share."""
    today = now.astimezone(timezone.utc).date()
    first, week_ago = today.replace(day=1), today - timedelta(days=7)
    next_month = datetime.combine((first + timedelta(days=31)).replace(day=1), time(), timezone.utc)
    rows = client.execute("SELECT * FROM radar_usage WHERE day>=?", (min(first, week_ago).isoformat(),))
    full_days = [row for row in rows if week_ago.isoformat() <= row["day"] < today.isoformat()]
    rows = [row for row in rows if row["day"] >= first.isoformat()]
    report, jobs = {"month": first.isoformat()[:7]}, {}
    for name in COUNTS:
        used = report[name] = sum(row[name] for row in rows)
        a_day = sum(row[name] for row in full_days) / max(1, len({row["day"] for row in full_days}))
        report[name + "_by_month_end"] = round(used + a_day * ((next_month - now) / timedelta(days=1)))
    for row in rows:
        job = jobs.setdefault(row["job"], dict.fromkeys(COUNTS, 0))
        for name in COUNTS:
            job[name] += row[name]
    report["jobs"] = dict(sorted(jobs.items(), key=lambda item: -item[1]["rows_read"]))
    return report
