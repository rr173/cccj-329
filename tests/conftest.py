"""Shared pytest fixtures: isolated temp DB + FastAPI test client."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

# Pin the service clock: all test license/release windows are relative to a
# fixed "now" in the future, so time-based validity checks are deterministic.
PINNED_NOW = datetime(2027, 6, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def pin_clock():
    from app import timeutil

    previous = timeutil._now_override
    timeutil._now_override = PINNED_NOW
    yield
    timeutil._now_override = previous


@pytest.fixture()
def db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(path)
    yield path
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(path + suffix)
        except FileNotFoundError:
            pass


@pytest.fixture()
def client(db_path, monkeypatch):
    # Point the app module's path at this test's isolated DB. The dependency
    # reads main.DB_PATH per request, so every connection hits the temp DB.
    from app import main
    from app.main import app

    monkeypatch.setattr(main, "DB_PATH", db_path)
    with TestClient(app) as c:
        yield c
