"""Fixes to the starter that hold in both HANDLER modes: decision rules, worker fail-closed, mock contract."""
import time

from app.rules import decide
from app.worker import fail_closed

from .docs import clean_image

ALL_SAFE = {"minor": 0.01, "sexual_violence": 0.01, "bestiality": 0.01,
            "self_harm": 0.01, "real_person": 0.01, "explicit": 0.01}


def test_missing_explicit_score_is_held_not_treated_as_zero():
    scores = {k: v for k, v in ALL_SAFE.items() if k != "explicit"}
    status, reasons = decide([scores], workspace_verified=False)
    assert status == "held"
    assert "explicit:not_scored@frame0" in reasons


def test_fully_scored_safe_frame_is_published():
    assert decide([ALL_SAFE], workspace_verified=False)[0] == "published"


def test_worker_crash_holds_pending_media(store):
    media = store.create_media("ws_verified", clean_image())
    job_id = store.create_job(media["id"])
    fail_closed(job_id, store, RuntimeError("handler crashed"))
    assert store.get_media(media["id"])["status"] == "held"
    assert store.get_job(job_id)["state"] == "failed"


def test_worker_crash_does_not_overwrite_a_saved_decision(store):
    media = store.create_media("ws_verified", clean_image())
    job_id = store.create_job(media["id"])
    store.set_media_status(media["id"], "blocked", ["minor:0.95@frame0"])
    fail_closed(job_id, store, RuntimeError("crashed after saving"))
    assert store.get_media(media["id"])["status"] == "blocked"


def test_mock_error_mode_is_the_briefs_name(mock):
    mock.post("/_control", json={"mode": "error", "delay_ms": 0})
    response = mock.post("/v1/score", json={"media_id": "m1", "frames": [{}]})
    assert response.status_code == 500
    assert mock.get("/_invoice").json()["billed_frames"] == 0


def test_mock_slow_mode_honours_delay_ms(mock):
    mock.post("/_control", json={"mode": "slow", "delay_ms": 150})
    started = time.monotonic()
    response = mock.post("/v1/score", json={"media_id": "m1", "frames": [{"skin_ratio": 0.1}]})
    assert response.status_code == 200
    assert time.monotonic() - started >= 0.15
