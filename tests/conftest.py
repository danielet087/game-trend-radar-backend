"""Offline contracts require injected sources instead of live network access."""

import ipaddress
import socket
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from radar_backend.adapters import follower_checkpoint_database
from radar_backend.application.follower_checkpoint import persist_follower_checkpoint
from radar_backend.state import adult_exclusions

# Five rows of the audited ledger. Jobs read the copy hydrated from the
# database into data/; offline tests never depend on a copy in the checkout.
ADULT_EXCLUSION_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "steam_adult_exclusion.json"


@pytest.fixture(autouse=True)
def offline_adult_exclusion_ledger(monkeypatch):
    monkeypatch.setattr(adult_exclusions, "EXCLUSION_PATH", ADULT_EXCLUSION_FIXTURE)


@pytest.fixture(autouse=True)
def require_offline_sources(monkeypatch):
    attempts = []

    def local(host):
        if host in (None, "", "localhost"):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def deny():
        attempts.append(True)
        raise AssertionError("Offline contracts must inject their external source")

    original_request = requests.sessions.Session.request
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def request(session, method, url, *args, **kwargs):
        if not local(urlsplit(url).hostname):
            deny()
        return original_request(session, method, url, *args, **kwargs)

    def connect(sock, address):
        if isinstance(address, tuple) and not local(address[0]):
            deny()
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if isinstance(address, tuple) and not local(address[0]):
            deny()
        return original_connect_ex(sock, address)

    def getaddrinfo(host, *args, **kwargs):
        if not local(host):
            deny()
        return original_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(requests.sessions.Session, "request", request)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    # A transport may catch the initial error. That must still fail its test.
    assert not attempts, "An offline contract attempted an external request"


@pytest.fixture
def follower_database(monkeypatch):
    """The Steam collector's two database sources, empty: for tests about its other rules."""
    saved = SimpleNamespace(games={}, metadata={})

    def persist(frozen, *, merge_records, **_):
        result = persist_follower_checkpoint(frozen, read_latest=lambda: saved, merge_records=merge_records,
                                             write_merged=lambda previous, payload: "acknowledged")
        saved.games = result.payload["games"]
        return result

    monkeypatch.setattr(follower_checkpoint_database, "load_database_follower_cache", lambda **_: {})
    monkeypatch.setattr(follower_checkpoint_database, "load_database_follower_checkpoint", lambda **_: dict(saved.games))
    monkeypatch.setattr(follower_checkpoint_database, "persist_database_follower_checkpoint", persist)
    return saved
