"""Taiwan's Steam Store charts, one reading per Taiwan day, kept side by side.

The Store shows a chart only as it is now, so a day nobody read is gone for
good. Nothing uses the record yet: no page shows it and it lists no game. No
network, disk or wall clock is used here.
"""
from __future__ import annotations

from datetime import timedelta

from radar_backend.domain.wishlist_rank import TAIPEI, appid_from_logo

# A document of the frontend source: the site serves it, so an analysis can
# read it without a database key.
CHARTS_PATH = "data/steam_tw_charts.json"
# Each chart's Store search, first page only (100 games).
CHARTS = {
    "top_sellers": {"filter": "topsellers"},
    "new_and_trending": {"filter": "popularnew", "sort_by": "Released_DESC"},
}
SCHEMA_VERSION = 1
KEEP_DAYS = 180
# Far fewer games than a page holds means a broken format, not a short chart.
MIN_GAMES = 50


def chart_rows(payload):
    """(AppID, name) in the Store's order. A bundle has no AppID but keeps its place."""
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not all(
            isinstance(item, dict) and isinstance(item.get("name"), str) for item in items):
        raise ValueError("unexpected page format")
    rows = [(appid_from_logo(item.get("logo")), item["name"]) for item in items]
    games = sum(appid is not None for appid, _ in rows)
    if games < MIN_GAMES:
        raise ValueError(f"only {games} games on the page")
    return rows


def _checked(document):
    if document is None:
        return {"schema_version": SCHEMA_VERSION, "days": {}, "names": {}}
    if (not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION
            or not isinstance(document.get("days"), dict) or not isinstance(document.get("names"), dict)):
        raise ValueError("The saved Taiwan charts are not in a known format")
    return document


def unread_today(document, now):
    """The charts today's entry still lacks: a later check reads only those."""
    today = _checked(document)["days"].get(now.astimezone(TAIPEI).date().isoformat()) or {}
    return [chart for chart in CHARTS if chart not in today]


def add_reading(document, charts, now):
    """The document with ``charts`` ({chart: rows}) under today, without the days past KEEP_DAYS."""
    document = _checked(document)
    today = now.astimezone(TAIPEI).date()
    oldest = (today - timedelta(days=KEEP_DAYS - 1)).isoformat()
    days = {day: entry for day, entry in sorted(document["days"].items()) if day >= oldest}
    names = dict(document["names"])
    entry = dict(days.get(today.isoformat()) or {})
    for chart, rows in charts.items():
        entry[chart] = {"read_at": now.isoformat(), "apps": [appid and int(appid) for appid, _ in rows]}
        names.update({appid: name for appid, name in rows if appid is not None})
    days[today.isoformat()] = entry
    shown = {str(appid) for day in days.values() for chart in day.values() for appid in chart["apps"]}
    return {
        "schema_version": SCHEMA_VERSION, "source": "steam_store_search_tw",
        # When every chart of a day was last in: one broken chart must show too.
        "completed_at": now.isoformat() if set(entry) >= set(CHARTS) else document.get("completed_at"),
        "days": days,
        "names": {appid: names[appid] for appid in sorted(names, key=int) if appid in shown},
    }
