"""Test wiring.

The tests talk to the paid-API mock over real HTTP, so timeouts are real.
  - Inside docker compose: MOCK_URL points at the `mock` service and STORE=pg uses Postgres.
  - Outside compose: the stand-in from ../mock_provider is started on a free port, and the
    in-memory store is used.
"""
import importlib.util
import os
import pathlib
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.provider import MockPaidProvider
from app.store import MemoryStore
from app.worker import load_handler

HANDLER = os.getenv("HANDLER", "fixed")   # HANDLER=broken reproduces the incident


def _start_local_mock() -> str:
    import uvicorn
    path = pathlib.Path(__file__).resolve().parents[2] / "mock_provider" / "main.py"
    spec = importlib.util.spec_from_file_location("mock_provider_main", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE.update(slow_seconds=0.4, timeout_seconds=2.0)   # keep the suite fast
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(module.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    return f"http://127.0.0.1:{port}"


@pytest.fixture(scope="session")
def mock_url() -> str:
    return os.getenv("MOCK_URL") or _start_local_mock()


@pytest.fixture
def mock(mock_url):
    """Control and read the paid-API mock: mock.post('/_control', ...), mock.get('/_stats')."""
    with httpx.Client(base_url=mock_url, timeout=5) as client:
        client.post("/_reset")
        yield client
        client.post("/_reset")


@pytest.fixture(scope="session")
def test_database_url():
    """STORE=pg tests use their own database (moderation_test), never the one the running stack uses."""
    import psycopg
    url = Settings.from_env().database_url
    base, _, name = url.rpartition("/")
    test_name = f"{name}_test"
    with psycopg.connect(url, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (test_name,)).fetchone():
            conn.execute(f'CREATE DATABASE "{test_name}"')
    return f"{base}/{test_name}"


@pytest.fixture
def store(request):
    if os.getenv("STORE") == "pg":
        from app.store import PgStore
        pg = PgStore(request.getfixturevalue("test_database_url"))
        pg.init_schema()
        with pg.pool.connection() as conn:   # each test starts empty, apart from the seeded users
            conn.execute("TRUNCATE provider_results, jobs, media")
        yield pg
        pg.close()   # one pool per test; left open they exhaust Postgres's connection limit
        return
    yield MemoryStore()


class RecordingQueue:
    """Stands in for Redis: remembers what was enqueued so a test can run the job itself."""

    def __init__(self):
        self.items = []

    def enqueue(self, job_id, workspace_id):
        self.items.append((job_id, workspace_id))


@pytest.fixture
def queue():
    return RecordingQueue()


@pytest.fixture
def make_provider(mock_url):
    def _make(timeout: float = 0.5):
        # the Idempotency-Key is part of the fix; the broken handler reproduces the incident without it
        return MockPaidProvider(mock_url, timeout, callback_url="http://unused.invalid/provider/callback",
                                idempotency_key=HANDLER == "fixed")
    return _make


@pytest.fixture
def provider(make_provider):
    return make_provider()


@pytest.fixture
def client(store, provider, queue):
    settings = Settings(handler=HANDLER)
    return TestClient(create_app(store, provider, queue, settings), raise_server_exceptions=False)


# Short back-offs keep the suite fast; the retry counts and logic are the production ones.
TEST_SETTINGS = dict(retry_backoff=0.02, max_backoff=0.1)


@pytest.fixture
def run_job():
    return load_handler(HANDLER, Settings(handler=HANDLER, **TEST_SETTINGS))


def as_user(user_id: str, workspace_id: str) -> dict:
    return {"X-User-Id": user_id, "X-Workspace-Id": workspace_id}
