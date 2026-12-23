"""One page of the Steam Store search as JSON, retried and rate-limit aware.

Shared by the wishlist rank and Taiwan's daily charts. The address is the one
behind the Store's own search page, not a documented interface: callers must
survive its disappearing. It is never the Community group XML, so reading it
spends nothing of the 120-a-day Followers budget.
"""
from __future__ import annotations

import time

import requests

SEARCH_URL = "https://store.steampowered.com/search/results/"
PAGE_SIZE = 100
ATTEMPTS = 4
RATE_LIMIT_WAIT = 60


class StoreSearchError(RuntimeError):
    """No attempt returned a JSON page."""


def retry_after(response):
    value = str((getattr(response, "headers", None) or {}).get("Retry-After", "")).strip()
    return min(int(value), 600) if value.isdigit() else 0


def fetch_page(session, params, *, interval, sleep=time.sleep):
    """The page ``params`` ask for, as Taiwan sees it."""
    error = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = session.get(SEARCH_URL, params={
                "json": 1, "count": PAGE_SIZE, "cc": "TW", **params}, timeout=30)
        except requests.RequestException as exc:
            error = type(exc).__name__
        else:
            if response.status_code == 429:
                # Store search limits bursts (a 1.5 s crawl hit 429 after
                # ~30 pages on 2026-12-17): wait it out, then resume.
                error = "http_429"
                if attempt < ATTEMPTS:
                    sleep(max(RATE_LIMIT_WAIT * attempt, retry_after(response)))
                continue
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError:
                    error = "not_json"
            else:
                error = f"http_{response.status_code}"
        if attempt < ATTEMPTS:
            sleep(interval * 4 * attempt)
    raise StoreSearchError(error)
