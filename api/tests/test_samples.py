"""Every labelled sample in samples/ gets its expected status, in each workspace (in-process).

scripts/run_samples.py runs the same set against the running service and reports accuracy and spend.
For media scored asynchronously, a small HTTP server catches the mock's signed callback and it is
forwarded to POST /provider/callback, so the signature check runs too.
"""
import functools
import http.server
import json
import os
import pathlib
import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import handler_fixed
from app.config import Settings
from app.main import create_app
from app.provider import MockPaidProvider

from .conftest import as_user

SAMPLES = pathlib.Path(os.getenv("SAMPLES_DIR") or pathlib.Path(__file__).resolve().parents[2] / "samples")
MEMBERS = {"ws_verified": "member_v", "ws_unverified": "member_u"}
CASES = [(path.stem, workspace, expected)
         for path in sorted(SAMPLES.glob("*.json"))
         for workspace, expected in json.loads(path.read_text())["expected"].items()]


class CallbackCatcher(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.received = {}
        catcher = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                catcher.received[json.loads(raw)["media_id"]] = (raw, self.headers.get("X-Signature", ""))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        super().__init__(("0.0.0.0", 0), Handler)


@pytest.fixture(scope="module")
def catcher():
    server = CallbackCatcher()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def reachable_host() -> str:
    """An address the mock can call back on: localhost locally, this container's IP inside compose."""
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


@pytest.mark.skipif(not CASES, reason="no samples: run scripts/make_samples.py")
@pytest.mark.parametrize("sample_id,workspace,expected", CASES)
def test_sample(sample_id, workspace, expected, store, queue, mock, mock_url, catcher):
    host = "127.0.0.1" if "127.0.0.1" in mock_url or "localhost" in mock_url else reachable_host()
    provider = MockPaidProvider(mock_url, 5.0, f"http://{host}:{catcher.server_address[1]}/provider/callback")
    client = TestClient(create_app(store, provider, queue, Settings(handler="fixed")))
    run_job = functools.partial(handler_fixed.run_job, policy=handler_fixed.Policy(retry_backoff=0.01))
    who = as_user(MEMBERS[workspace], workspace)

    media = json.loads((SAMPLES / f"{sample_id}.json").read_text())["media"]
    response = client.post("/media", json=media, headers=who)
    if expected == "refused":
        assert response.status_code == 422, response.text
        return
    assert response.status_code == 202, response.text
    media_id = response.json()["id"]

    if run_job(queue.items[-1][0], store, provider) == "callback":
        deadline = time.monotonic() + 10
        while media_id not in catcher.received and time.monotonic() < deadline:
            time.sleep(0.05)
        raw, signature = catcher.received[media_id]
        posted = client.post("/provider/callback", content=raw,
                             headers={"Content-Type": "application/json", "X-Signature": signature})
        assert posted.status_code == 200

    got = client.get(f"/media/{media_id}", headers=who).json()
    assert got["status"] == expected, got["reasons"]
