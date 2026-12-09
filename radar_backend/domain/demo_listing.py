"""Twitch games Steam sells later, with a free demo out now (2026-12-07, the owner's approach A).

The queue takes a Steam game only with an exact Taiwan day. A game Twitch
brought in whose Steam page gives only an estimate (a month, a quarter, a
year or 「即將推出」) is listed too when Steam lists a released free demo with
it (Store Browse ``related_items.demo_appid``: Steam lists only released
demos there), unless the estimate lies wholly more than a year ahead (the
new-game window's upper end, as for a game with a day). Steam's Taiwan page
text and Store Browse's display must say the same thing.

Such a game has no Steam calendar day, so it never joins the Steam master
catalog: its listing (``demo_listing``) is kept with its queue state and the
site shows it through its Steam reference page. It is looked at again every
day; once Steam gives an exact day it takes the normal path.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
import re

METHOD = "steam_demo_without_exact_date_v1"
REASON = "steam_demo_listed"
RECHECK_HOURS = 24
NEW_GAME_DAYS = 365
# Store Browse's display of a date it does not give in full, by the precision it stands for.
DISPLAYS = {"date_month": "month", "date_quarter": "quarter", "date_year": "year",
            "text_comingsoon": "unknown", "text_tba": "unknown"}
# Steam's Taiwan page (appdetails l=tchinese) for a game without a date.
UNDATED_TEXTS = frozenset({"即將推出", "待公布", "待公佈", "待宣布", "待宣佈"})
# Games the owner keeps out of this rule until they decide (Twitch's interest may be another game).
HELD = {
    4547180: "擁有者 12/07 14:20：Rest Stop 之後再討論怎麼處理（Twitch 熱度可能是同名的 CH13: Rest Stop），"
             "Steam 11/30 出了 Demo 也先不收",
}
_QUARTERS = {"1": 1, "2": 2, "3": 3, "4": 4, "一": 1, "二": 2, "三": 3, "四": 4}
TAIPEI = timezone(timedelta(hours=8))


def demo_appid(item: object) -> int | None:
    """The AppID of the released demo Steam lists with the game, or None."""
    related = item.get("related_items") if isinstance(item, dict) else None
    ids = related.get("demo_appid") if isinstance(related, dict) else None
    return next((value for value in ids if type(value) is int and value > 0), None) if isinstance(ids, list) else None


def taiwan_estimate(text: object) -> tuple[str, date | None, date | None] | None:
    """(precision, first day, last day) of Steam's Taiwan page text; None when not an estimate.

    「2027 第 1 季」「2027 年第一季」→ quarter, 「2027」「2027 年」→ year,
    「2027 年 3 月」→ month, 「即將推出」→ unknown (no window).
    """
    if not isinstance(text, str):
        return None
    value = " ".join(text.split())
    if value in UNDATED_TEXTS:
        return "unknown", None, None
    match = re.fullmatch(r"(\d{4}) ?年? ?第 ?([1-4一二三四]) ?季", value)
    if match:
        year, quarter = int(match[1]), _QUARTERS[match[2]]
        end_month = quarter * 3
        return "quarter", date(year, end_month - 2, 1), date(year, end_month, calendar.monthrange(year, end_month)[1])
    match = re.fullmatch(r"(\d{4}) ?年 ?(\d{1,2}) ?月", value)
    if match and 1 <= int(match[2]) <= 12:
        year, month = int(match[1]), int(match[2])
        return "month", date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    match = re.fullmatch(r"(\d{4}) ?年?", value)
    if match:
        year = int(match[1])
        return "year", date(year, 1, 1), date(year, 12, 31)
    return None


def steam_estimate(item: dict, details: dict) -> dict | None:
    """Steam's estimate for a game still to come, when its Taiwan page and Store Browse agree."""
    release = item.get("release") if isinstance(item, dict) else None
    visible = details.get("release_date") if isinstance(details, dict) else None
    if not isinstance(release, dict) or not isinstance(visible, dict):
        return None
    if release.get("is_coming_soon") is not True or visible.get("coming_soon") is not True:
        return None
    raw = " ".join(str(visible.get("date") or "").split())
    parsed = taiwan_estimate(raw)
    display = release.get("coming_soon_display")
    if parsed is None or DISPLAYS.get(display) != parsed[0]:
        return None
    precision, start, end = parsed
    if start is not None:
        # Store Browse dates an estimate by a moment inside it (the last day, US time).
        stamp = release.get("steam_release_date")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, str)) or not str(stamp).isdigit():
            return None
        try:
            day = datetime.fromtimestamp(int(stamp), timezone.utc).astimezone(TAIPEI).date()
        except (OverflowError, OSError, ValueError):
            return None
        if not start <= day <= end:
            return None
    return {"release_raw": raw, "release_precision": precision,
            "release_start": start.isoformat() if start else None,
            "release_end": end.isoformat() if end else None,
            "release_display_precision": display}


def listing(appid: int, item: dict, details: dict, now: datetime, *, stamp,
            held: dict | None = None) -> tuple[dict | None, str]:
    """(listing, reason) for a verified game whose Taiwan page has no exact day.

    The caller has already checked identity, type and the adult rule. The
    reason is ``steam_demo_listed`` when listed, ``outside_new_game_window``
    when the whole estimate is more than a year ahead, otherwise why not.
    """
    if appid in (HELD if held is None else held):
        return None, "owner_held"
    estimate = steam_estimate(item, details)
    if estimate is None:
        return None, "no_steam_estimate"
    demo = demo_appid(item)
    if demo is None:
        return None, "no_released_demo"
    today = now.astimezone(TAIPEI).date()
    if estimate["release_start"] and date.fromisoformat(estimate["release_start"]) > today + timedelta(days=NEW_GAME_DAYS):
        return None, "outside_new_game_window"
    name = str(item.get("name") or details.get("name") or "").strip()
    if not name:
        return None, "no_steam_estimate"
    return {"method": METHOD, "appid": appid, "name": name, **estimate,
            "demo_appid": demo, "verified_at": stamp(now)}, REASON


def valid_listing(value: object, appid: int) -> bool:
    """A stored listing as ``listing`` writes it."""
    if not isinstance(value, dict) or value.get("method") != METHOD or value.get("appid") != appid:
        return False
    precision = value.get("release_precision")
    start, end = value.get("release_start"), value.get("release_end")
    try:
        first = date.fromisoformat(start) if start is not None else None
        last = date.fromisoformat(end) if end is not None else None
    except (TypeError, ValueError):
        return False
    dated = precision in {"month", "quarter", "year"}
    return (DISPLAYS.get(value.get("release_display_precision")) == precision
            and (first is not None and last is not None and first <= last if dated else first is last is None)
            and isinstance(value.get("release_raw"), str) and value["release_raw"] != ""
            and isinstance(value.get("name"), str) and value["name"].strip() != ""
            and type(value.get("demo_appid")) is int and value["demo_appid"] > 0
            and isinstance(value.get("verified_at"), str))
