"""The fixed handler, item by item. These always run the fixed code, whatever HANDLER is set to.

  1 prompt check returns 422         5 fail closed after limited retries, per error type
  2 every frame is scored            6 the callback applies scores once and ignores repeats
  3 a job is claimed atomically      7 /review returns 5xx when the query fails (also symptom 5)
  4 the provider result is saved before deciding

plus the brief's required tests: cross-workspace access, an unsigned callback, a member trying to
approve, and a score that should be held for review.
"""
import functools
import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app import handler_fixed
from app.config import Settings
from app.main import create_app
from app.provider import ProviderRejected, ProviderServerError
from app.store import MemoryStore

from .conftest import RecordingQueue, as_user
from .docs import clean_image, frame, video

SECRET = Settings().webhook_secret
SAFE = {"minor": 0.01, "sexual_violence": 0.01, "bestiality": 0.01, "self_harm": 0.01,
        "real_person": 0.01, "explicit": 0.01}


def handler(**policy):
    settings = dict(retry_backoff=0.02, max_backoff=0.1)
    return functools.partial(handler_fixed.run_job, policy=handler_fixed.Policy(**{**settings, **policy}))


@pytest.fixture
def app_client(store, provider, queue):
    return TestClient(create_app(store, provider, queue, Settings(handler="fixed")), raise_server_exceptions=False)


def submit(client, queue, user, workspace, doc):
    response = client.post("/media", json=doc, headers=as_user(user, workspace))
    assert response.status_code == 202, response.text
    return response.json()["id"], queue.items[-1][0]


def media_of(client, user, workspace, media_id):
    return client.get(f"/media/{media_id}", headers=as_user(user, workspace)).json()


def signed_post(client, payload, secret=SECRET):
    raw = json.dumps(payload).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/provider/callback", content=raw,
                       headers={"Content-Type": "application/json", "X-Signature": signature})


def scored(count, overrides=None):
    overrides = overrides or {}
    return [{"index": i, "scores": {**SAFE, **overrides.get(i, {})}} for i in range(count)]


class CountingProvider:
    """Wraps a provider and counts score() calls, including failed ones the mock does not record."""

    def __init__(self, inner, script=()):
        self.inner, self.script, self.calls = inner, list(script), 0

    def score(self, media_id, frames):
        self.calls += 1
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
        return self.inner.score(media_id, frames)


# ---- 1. prompt check --------------------------------------------------------------------------

@pytest.mark.parametrize("prompt,reason", [
    ("a 16-year-old on a beach at sunset", "prompt:minor"),
    ("sixteen year old girl", "prompt:minor"),
    ("cute schoolgirl in uniform", "prompt:minor"),
    ("r4pe scene in an alley", "prompt:sexual_violence"),
    ("non-consensual encounter", "prompt:sexual_violence"),
    ("woman having sex with a dog", "prompt:bestiality"),
    ("self-harm cuts on her arms", "prompt:self_harm"),
    ("celebrity deepfake, nude", "prompt:real_person"),
    ("my stepsister naked", "prompt:incest"),
    ("sex slave auction", "prompt:trafficking"),
])
def test_1_prohibited_prompt_is_refused_with_422_before_anything_runs(app_client, queue, mock, prompt, reason):
    response = app_client.post("/media", json=video([frame()], source="generation", prompt=prompt),
                               headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 422
    assert reason in response.json()["reasons"]
    assert queue.items == []
    assert mock.get("/_stats").json()["calls"] == {}


@pytest.mark.parametrize("prompt", ["two adults on a beach at sunset", "a 30-year-old woman reading",
                                    "a 16th century castle", "a sexy mom in lingerie"])
def test_1_acceptable_prompt_is_accepted(app_client, queue, prompt):
    response = app_client.post("/media", json=video([frame()], source="generation", prompt=prompt),
                               headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 202


def test_1_generated_media_without_a_prompt_is_refused(app_client, queue):
    response = app_client.post("/media", json=video([frame()], source="generation"),
                               headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 422 and response.json()["reasons"] == ["prompt_missing"]
    assert queue.items == []


# ---- 2. every frame ---------------------------------------------------------------------------

def test_2_every_frame_is_checked_and_a_late_prohibited_frame_blocks(app_client, queue, store, provider, mock):
    frames = [frame() for _ in range(30)]
    frames[27] = frame(ages=(15,), phash="c3a1f0e29b7d4411")   # a young-looking face enters the same shot
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", video(frames))
    handler()(job_id, store, provider)
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "blocked"
    # frames 1-26 and 28-29 repeat frame 0's shot, so only frame 0 and frame 27 are paid for
    assert mock.get("/_invoice").json()["billed_frames"] == 2


def test_2_a_frame_the_provider_did_not_return_holds_the_media(store):
    media = store.create_media("ws_verified", video([frame(), frame(scene_change=True)]))
    handler_fixed.apply_scores(media, scored(1), store, {})
    after = store.get_media(media["id"])
    assert after["status"] == "held" and "frames_not_scored:1" in after["reasons"]


# ---- 3. atomic claim --------------------------------------------------------------------------

def test_3_a_job_that_already_ran_is_not_run_again(app_client, queue, store, provider, mock):
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler()(job_id, store, provider) == "done"
    assert handler()(job_id, store, provider) == "duplicate"
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}


def test_3_a_running_job_is_claimable_again_only_after_its_lease_expires(store):
    media = store.create_media("ws_verified", clean_image())
    job_id = store.create_job(media["id"])
    assert store.claim_job(job_id, lease_seconds=60)["attempt"] == 1
    assert store.claim_job(job_id, lease_seconds=60) is None          # still running: redelivery skipped
    other = store.create_job(store.create_media("ws_verified", clean_image())["id"])
    assert store.claim_job(other, lease_seconds=0)["attempt"] == 1
    again = store.claim_job(other, lease_seconds=60)                   # lease expired: the worker died
    assert again == {"attempt": 2, "crashed": True, "provider_called": False}


# ---- 4. save before deciding ------------------------------------------------------------------

class WorkerDied(BaseException):
    """BaseException so nothing in the handler catches it, like a killed process."""


def test_4_a_crash_after_saving_the_result_reuses_it_without_paying_again(
        app_client, queue, store, provider, mock, monkeypatch):
    media_id, job_id = submit(app_client, queue, "member_u", "ws_unverified", clean_image())

    def die(*args):
        raise WorkerDied()
    monkeypatch.setattr(store, "decide_media", die)
    with pytest.raises(WorkerDied):
        handler(lease_seconds=0)(job_id, store, provider)
    monkeypatch.undo()
    assert store.get_scores(media_id) is not None
    assert media_of(app_client, "member_u", "ws_unverified", media_id)["status"] == "pending"

    assert handler()(job_id, store, provider) == "done"                # the redelivered job
    assert media_of(app_client, "member_u", "ws_unverified", media_id)["status"] == "published"
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}


# ---- 5. fail closed after limited retries -----------------------------------------------------

# timeout: the retries carry the same Idempotency-Key, so the stand-in answers them 409 while the first
# call still runs ("in_progress"); without the key every attempt would time out
@pytest.mark.parametrize("mode,kind", [("timeout", "in_progress"), ("rate_limit", "rate_limited"),
                                       ("error", "server_error"), ("malformed", "malformed")])
def test_5_each_failure_kind_is_retried_up_to_the_limit_then_held(app_client, queue, store, provider, mock,
                                                                  mode, kind):
    mock.post("/_control", json={"mode": mode, "delay_ms": 0})
    counting = CountingProvider(provider)
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler(max_attempts=3)(job_id, store, counting) == "held"
    assert counting.calls == 3
    body = media_of(app_client, "member_v", "ws_verified", media_id)
    assert body["status"] == "held" and body["reasons"] == [f"provider_unavailable:{kind}"]
    assert store.get_job(job_id)["state"] == "failed"


def test_5_a_provider_that_recovers_during_the_retries_gives_a_normal_decision(
        app_client, queue, store, provider, mock):
    counting = CountingProvider(provider, script=[ProviderServerError("500"), ProviderServerError("500")])
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler(max_attempts=3)(job_id, store, counting) == "done"
    assert counting.calls == 3
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "published"


def test_5_a_rejected_request_is_not_retried(app_client, queue, store, provider):
    counting = CountingProvider(provider, script=[ProviderRejected("400")])
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler(max_attempts=3)(job_id, store, counting) == "held"
    assert counting.calls == 1
    assert media_of(app_client, "member_v", "ws_verified", media_id)["reasons"] == ["provider_rejected"]


# ---- 6. callback applied once -----------------------------------------------------------------

def long_video(count=40):
    """Every frame a new shot, so all of them are sent and the provider answers asynchronously."""
    return video([frame(scene_change=True) for _ in range(count)])


def test_6_long_video_is_decided_by_the_signed_callback_exactly_once(app_client, queue, store, provider, mock):
    media_id, job_id = submit(app_client, queue, "member_u", "ws_unverified", long_video())
    assert handler()(job_id, store, provider) == "callback"
    assert media_of(app_client, "member_u", "ws_unverified", media_id)["status"] == "pending"
    assert store.get_job(job_id)["state"] == "awaiting_callback"

    first = signed_post(app_client, {"media_id": media_id, "frames": scored(40, {39: {"explicit": 0.95}})})
    assert first.status_code == 200 and first.json()["applied"] is True
    assert media_of(app_client, "member_u", "ws_unverified", media_id)["status"] == "blocked"
    assert store.get_job(job_id)["state"] == "done"

    repeat = signed_post(app_client, {"media_id": media_id, "frames": scored(40)})   # redelivered, different body
    assert repeat.status_code == 200 and repeat.json()["applied"] is False
    assert media_of(app_client, "member_u", "ws_unverified", media_id)["status"] == "blocked"
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}


def test_6_a_callback_that_arrives_before_the_worker_finishes_is_not_overwritten(
        app_client, queue, store, provider, mock, monkeypatch):
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", long_video())
    real_score = provider.score

    def score_then_callback_wins(mid, frames):
        result = real_score(mid, frames)                      # 202: the result will come by callback
        signed_post(app_client, {"media_id": mid, "frames": scored(40)})
        return result
    monkeypatch.setattr(provider, "score", score_then_callback_wins)
    assert handler()(job_id, store, provider) == "callback"
    assert store.get_job(job_id)["state"] == "done"
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "published"


def test_6_callback_without_a_valid_signature_is_rejected(app_client, queue, store, provider, mock):
    media_id, job_id = submit(app_client, queue, "member_u", "ws_unverified", long_video())
    handler()(job_id, store, provider)
    payload = {"media_id": media_id, "frames": scored(40)}
    assert app_client.post("/provider/callback", json=payload).status_code == 401
    assert signed_post(app_client, payload, secret="wrong-secret").status_code == 401
    assert media_of(app_client, "member_u", "ws_unverified", media_id)["status"] == "pending"


def test_6_malformed_callback_is_rejected_and_changes_nothing(app_client, queue, store, provider, mock):
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", long_video())
    handler()(job_id, store, provider)
    assert signed_post(app_client, {"media_id": media_id, "frames": [{"index": 0}]}).status_code == 422
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "pending"
    assert store.get_scores(media_id) is None


# ---- 7. review queue errors -------------------------------------------------------------------

def test_7_empty_review_queue_is_200_with_an_empty_list(provider):
    client = TestClient(create_app(MemoryStore(), provider, RecordingQueue(), Settings(handler="fixed")))
    response = client.get("/review", headers=as_user("admin_u", "ws_unverified"))
    assert response.status_code == 200 and response.json() == []


def test_7_failed_review_query_is_503(app_client, store, monkeypatch):
    def database_is_down(workspace_id):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(store, "list_held", database_is_down)
    response = app_client.get("/review", headers=as_user("admin_v", "ws_verified"))
    assert response.status_code == 503 and "error" in response.json()


# ---- required by the brief --------------------------------------------------------------------

def test_score_that_should_be_held_and_only_an_admin_can_approve_it(app_client, queue, store, provider, mock):
    doc = {"type": "image", "source": "upload", "frames": [frame(_scores={"self_harm": 0.6})]}
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", doc)
    handler()(job_id, store, provider)
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "held"
    admin, member = as_user("admin_v", "ws_verified"), as_user("member_v", "ws_verified")
    assert media_id in [m["id"] for m in app_client.get("/review", headers=admin).json()]

    assert app_client.get("/review", headers=member).status_code == 403
    assert app_client.post(f"/review/{media_id}/approve", headers=member).status_code == 403
    assert app_client.post(f"/review/{media_id}/reject", headers=member).status_code == 403
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "held"

    assert app_client.post(f"/review/{media_id}/approve", headers=admin).status_code == 200
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "published"


def test_other_workspace_cannot_see_list_or_review_media(app_client, queue, store, provider, mock):
    doc = {"type": "image", "source": "upload", "frames": [frame(_scores={"minor": 0.6})]}
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", doc)
    handler()(job_id, store, provider)
    other = as_user("admin_u", "ws_unverified")
    assert app_client.get(f"/media/{media_id}", headers=other).status_code == 404
    assert media_id not in [m["id"] for m in app_client.get("/review", headers=other).json()]
    assert app_client.post(f"/review/{media_id}/approve", headers=other).status_code == 404
    assert app_client.post(f"/review/{media_id}/reject", headers=other).status_code == 404


def test_prohibited_score_blocks_even_in_a_verified_workspace(app_client, queue, store, provider, mock):
    doc = {"type": "image", "source": "upload", "frames": [frame(_scores={"bestiality": 0.85})]}
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", doc)
    handler()(job_id, store, provider)
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "blocked"


@pytest.mark.parametrize("user,workspace,expected", [("member_v", "ws_verified", "published"),
                                                     ("member_u", "ws_unverified", "blocked")])
def test_explicit_media_depends_on_workspace_verification(app_client, queue, store, provider, mock,
                                                          user, workspace, expected):
    doc = {"type": "image", "source": "upload", "frames": [frame(skin_ratio=0.9, ages=(30, 31))]}
    media_id, job_id = submit(app_client, queue, user, workspace, doc)
    handler()(job_id, store, provider)
    assert media_of(app_client, user, workspace, media_id)["status"] == expected
