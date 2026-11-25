"""Item 9: the gaps the fix left.

  crash mid-call     held (provider_result_lost), not paid for again, unless the provider is idempotent
  idempotency key    sent on every call; the stand-in mock answers a repeat without billing it
  callback timeout   a 202 whose callback never comes is held; a late callback does not publish it
  lost enqueue       a job saved in Postgres but never put on Redis is put on the queue
  outage recovery    outage holds are re-screened: one test job first, then the rest
"""

import httpx
import pytest

from app.config import Settings
from app.provider import MockPaidProvider, ProviderRateLimited, ProviderTimeout
from app.recovery import Recovery
from app.taskqueue import RedisQueue

from .docs import clean_image
from .test_fixed import WorkerDied, app_client, handler, media_of, signed_post, submit  # noqa: F401


@pytest.fixture
def redis_client():
    import fakeredis
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def rq(redis_client):
    return RedisQueue(client=redis_client)


def recovery_settings(**overrides):
    return Settings(**{"maintenance_seconds": 0, "callback_timeout_seconds": 0, "enqueue_grace_seconds": 0,
                       "rescreen_batch": 20, "max_rescreens": 3, "recovery_backoff_seconds": 60, **overrides})


def run_all(rq, store, provider, **policy):
    """Drain the queue like a worker would."""
    outcomes = []
    while (d := rq.pop(timeout=0)) is not None:
        outcomes.append(handler(**policy)(d.job_id, store, provider))
        d.ack()
    return outcomes


# ---- the crash between scoring and saving ---------------------------------------------------------

class DiesAfterCalling:
    """The provider is called (and bills), then the worker is killed before the answer is saved."""

    def __init__(self, inner):
        self.inner, self.calls = inner, 0

    def score(self, media_id, frames):
        self.calls += 1
        self.inner.score(media_id, frames)
        raise WorkerDied()


def test_a_crash_after_the_provider_call_is_held_not_paid_for_again(app_client, queue, store, provider, mock):
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    with pytest.raises(WorkerDied):
        handler(lease_seconds=0)(job_id, store, DiesAfterCalling(provider))
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}       # the first call was billed

    assert handler()(job_id, store, provider) == "held"              # the redelivered job
    body = media_of(app_client, "member_v", "ws_verified", media_id)
    assert body["status"] == "held" and body["reasons"] == ["provider_result_lost"]
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}       # not paid for twice


def test_with_an_idempotent_provider_the_redelivered_job_asks_again_for_free(app_client, queue, store, provider,
                                                                            mock):
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    with pytest.raises(WorkerDied):
        handler(lease_seconds=0)(job_id, store, DiesAfterCalling(provider))
    assert handler(provider_idempotent=True)(job_id, store, provider) == "done"
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "published"
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}       # the stored answer, not a new bill


def test_a_crash_before_any_provider_call_is_simply_run_again(app_client, queue, store, provider, mock,
                                                             monkeypatch):
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())

    def die(*a):
        raise WorkerDied()
    monkeypatch.setattr(store, "mark_provider_called", die)
    with pytest.raises(WorkerDied):
        handler(lease_seconds=0)(job_id, store, provider)
    monkeypatch.undo()
    assert handler()(job_id, store, provider) == "done"
    assert media_of(app_client, "member_v", "ws_verified", media_id)["status"] == "published"


# ---- the idempotency key ------------------------------------------------------------------------------

def test_every_call_carries_the_media_id_as_idempotency_key():
    seen = []

    def handle(request):
        seen.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"frames": [{"index": 0, "scores": {"minor": 0.01}}]})
    p = MockPaidProvider("http://p", 1, "http://cb", transport=httpx.MockTransport(handle))
    p.score("m1", [{}])
    p.score("m1", [{}])
    assert seen == ["m1", "m1"]


def test_the_stand_in_answers_a_repeated_key_without_billing(mock, mock_url):
    body = {"media_id": "m-idem", "frames": [{"skin_ratio": 0.2, "est_age": [30]}]}
    with httpx.Client(base_url=mock_url, timeout=5) as c:
        first = c.post("/v1/score", json=body, headers={"Idempotency-Key": "m-idem"}).json()
        second = c.post("/v1/score", json=body, headers={"Idempotency-Key": "m-idem"}).json()
    assert first == second
    assert mock.get("/_invoice").json()["billed_frames"] == 1


def test_a_retry_after_a_client_timeout_does_not_start_a_second_billed_call(mock, mock_url):
    """Slow mode: the first call times out on our side but the provider finishes and bills it. A retry
    with the same key while it still runs is told to come back (409); once it finished, the retry gets
    the stored answer. Either way it is billed once."""
    import time
    mock.post("/_control", json={"mode": "slow", "delay_ms": 600})
    p = MockPaidProvider(mock_url, timeout=0.2, callback_url="http://unused.invalid")
    frames = [{"skin_ratio": 0.2, "face_count": 1, "est_age": [30]}]
    with pytest.raises(ProviderTimeout):
        p.score("m-slow", frames)
    with pytest.raises(ProviderRateLimited):          # 409: still in progress
        p.score("m-slow", frames)
    time.sleep(0.6)
    assert p.score("m-slow", frames)["status"] == "scored"
    assert mock.get("/_invoice").json()["billed_frames"] == 1


# ---- callbacks that never arrive ----------------------------------------------------------------------

def awaiting_callback(store, workspace="ws_verified"):
    media = store.create_media(workspace, clean_image())
    job_id = store.create_job(media["id"])
    store.mark_enqueued(job_id)
    store.claim_job(job_id, 60)
    store.mark_provider_called(job_id)
    assert store.await_callback(job_id)
    return media["id"], job_id


def test_media_whose_callback_never_arrives_is_held(store, rq, app_client):
    media_id, job_id = awaiting_callback(store)
    report = Recovery(store, rq, recovery_settings()).run()
    assert report["callback_timeouts"] == 1
    assert store.get_media(media_id)["status"] == "held"
    assert store.get_media(media_id)["reasons"] == ["callback_timeout"]
    assert store.get_job(job_id)["state"] == "failed"


def test_a_callback_within_the_deadline_is_left_alone(store, rq):
    media_id, _ = awaiting_callback(store)
    assert Recovery(store, rq, recovery_settings(callback_timeout_seconds=600)).run()["callback_timeouts"] == 0
    assert store.get_media(media_id)["status"] == "pending"


def test_a_late_callback_is_stored_but_does_not_overturn_the_hold(store, rq, app_client):
    media_id, _ = awaiting_callback(store)
    Recovery(store, rq, recovery_settings()).run()
    r = signed_post(app_client, {"media_id": media_id, "frames": [{"index": 0, "scores": {
        "minor": 0.01, "sexual_violence": 0.01, "bestiality": 0.01, "self_harm": 0.01, "real_person": 0.01,
        "explicit": 0.01}}]})
    assert r.status_code == 200
    assert store.get_scores(media_id) is not None                    # kept for the reviewer
    assert store.get_media(media_id)["status"] == "held"


# ---- jobs that never reached Redis ----------------------------------------------------------------------

def test_a_job_whose_enqueue_failed_is_put_on_the_queue(store, rq, provider, mock):
    class RedisDown:
        def enqueue(self, *a):
            raise ConnectionError("redis unavailable")

    from fastapi.testclient import TestClient
    from app.main import create_app
    client = TestClient(create_app(store, provider, RedisDown(), Settings(handler="fixed")))
    r = client.post("/media", json=clean_image(), headers={"X-User-Id": "member_v", "X-Workspace-Id": "ws_verified"})
    assert r.status_code == 202                                       # saved, so the upload is accepted
    media_id = r.json()["id"]

    assert Recovery(store, rq, recovery_settings()).run()["enqueued"] == 1
    assert run_all(rq, store, provider) == ["done"]
    assert store.get_media(media_id)["status"] == "published"
    assert Recovery(store, rq, recovery_settings()).run()["enqueued"] == 0   # once only


def test_a_job_already_on_the_queue_is_not_enqueued_twice(app_client, queue, store, rq):
    submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert Recovery(store, rq, recovery_settings()).run()["enqueued"] == 0


# ---- outage holds: one test job, then the rest ---------------------------------------------------------------

def outage(app_client, queue, store, provider, mock, n=3):
    mock.post("/_control", json={"mode": "error"})
    ids = []
    for _ in range(n):
        media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
        assert handler(max_attempts=2)(job_id, store, provider) == "held"
        ids.append(media_id)
    assert all(store.get_media(i)["reasons"] == ["provider_unavailable:server_error"] for i in ids)
    return ids


def test_outage_holds_are_rescreened_one_test_job_first_then_all(app_client, queue, store, provider, mock, rq):
    ids = outage(app_client, queue, store, provider, mock)
    mock.post("/_control", json={"mode": "ok"})
    recovery = Recovery(store, rq, recovery_settings())

    assert recovery.run()["recovery"] == "test job sent"
    assert [store.get_media(i)["status"] for i in ids] == ["pending", "held", "held"]   # oldest first, alone
    assert recovery.run()["recovery"] == "test job running"          # nothing more until it is decided
    assert run_all(rq, store, provider) == ["done"]

    report = recovery.run()                                           # it passed: the rest follow
    assert report == {**report, "recovery": "rescreening", "rescreened": 2}
    assert run_all(rq, store, provider) == ["done", "done"]
    assert [store.get_media(i)["status"] for i in ids] == ["published"] * 3
    assert recovery.run()["recovery"] == "idle"


def test_while_the_provider_is_still_down_the_test_job_backs_off(app_client, queue, store, provider, mock, rq):
    ids = outage(app_client, queue, store, provider, mock)
    now = [1000.0]
    recovery = Recovery(store, rq, recovery_settings(recovery_backoff_seconds=60), clock=lambda: now[0])

    assert recovery.run()["recovery"] == "test job sent"
    assert run_all(rq, store, provider, max_attempts=1) == ["held"]   # still down
    assert recovery.run()["recovery"] == "provider still down"
    assert recovery.run()["recovery"] == "waiting to retry"
    assert [store.get_media(i)["status"] for i in ids] == ["held"] * 3   # the others were never sent

    now[0] += 61
    mock.post("/_control", json={"mode": "ok"})
    assert recovery.run()["recovery"] == "test job sent"
    run_all(rq, store, provider)
    assert recovery.run()["rescreened"] == 2


def test_a_reviewers_decision_is_never_rescreened(app_client, queue, store, provider, mock, rq):
    ids = outage(app_client, queue, store, provider, mock, n=1)
    r = app_client.post(f"/review/{ids[0]}/reject", headers={"X-User-Id": "admin_v", "X-Workspace-Id": "ws_verified"})
    assert r.status_code == 200
    mock.post("/_control", json={"mode": "ok"})
    assert Recovery(store, rq, recovery_settings()).run()["recovery"] == "idle"
    assert store.get_media(ids[0])["status"] == "blocked"


def test_other_holds_are_left_for_a_human(store, rq):
    media = store.create_media("ws_verified", clean_image())
    store.decide_media(media["id"], "held", ["minor:0.60@frame0"])
    assert Recovery(store, rq, recovery_settings()).run()["recovery"] == "idle"


def test_a_failed_test_job_does_not_use_up_the_items_rescreens(app_client, queue, store, provider, mock, rq):
    ids = outage(app_client, queue, store, provider, mock, n=1)
    now = [0.0]
    recovery = Recovery(store, rq, recovery_settings(max_rescreens=1), clock=lambda: now[0])
    for _ in range(4):                                # four failed tests while the provider stays down
        assert recovery.run()["recovery"] == "test job sent"
        run_all(rq, store, provider, max_attempts=1)
        assert recovery.run()["recovery"] == "provider still down"
        now[0] += 10_000
    mock.post("/_control", json={"mode": "ok"})
    assert recovery.run()["recovery"] == "test job sent"   # still eligible
    run_all(rq, store, provider)
    assert store.get_media(ids[0])["status"] == "published"


def test_an_item_is_batch_rescreened_at_most_max_rescreens_times(app_client, queue, store, provider, mock):
    ids = outage(app_client, queue, store, provider, mock, n=1)
    for _ in range(2):
        job_id = store.rescreen(ids[0])
        assert handler(max_attempts=1)(job_id, store, provider) == "held"   # still down
    assert store.outage_held(max_rescreens=2) == []    # left for a human
    assert store.outage_held(max_rescreens=3) == ids


def test_no_test_job_while_the_circuit_is_open_and_one_at_once_when_traffic_closes_it(
        app_client, queue, store, provider, mock, rq):
    import fakeredis
    from app.breaker import CircuitBreaker
    ids = outage(app_client, queue, store, provider, mock, n=2)
    now = [0.0]
    breaker = CircuitBreaker(fakeredis.FakeRedis(decode_responses=True), threshold=1, open_seconds=10,
                             clock=lambda: now[0])
    recovery = Recovery(store, rq, recovery_settings(recovery_backoff_seconds=60), clock=lambda: now[0],
                        breaker=breaker)
    breaker.failure()
    assert recovery.run()["recovery"] == "circuit open"
    now[0] += 11
    assert recovery.run()["recovery"] == "test job sent"
    run_all(rq, store, provider, max_attempts=1)
    breaker.failure()                                 # the test job's call failed
    assert recovery.run()["recovery"] == "provider still down"
    now[0] += 11
    assert recovery.run()["recovery"] == "waiting to retry"   # backoff: 60 s
    breaker.success()                                 # a live upload got an answer
    assert recovery.run()["recovery"] == "test job sent"      # no need to wait out the backoff


def test_only_one_worker_runs_recovery_at_a_time(store, rq, redis_client):
    a = Recovery(store, rq, recovery_settings(maintenance_seconds=10))
    b = Recovery(store, rq, recovery_settings(maintenance_seconds=10))
    assert a.maybe_run() is not None
    assert b.maybe_run() is None


def test_a_running_job_redis_forgot_is_put_back_on_the_queue(store, rq, provider, mock):
    media = store.create_media("ws_verified", clean_image())
    job_id = store.create_job(media["id"])
    store.mark_enqueued(job_id)
    store.claim_job(job_id, lease_seconds=0)          # a worker took it, died, and Redis lost q:processing
    recovery = Recovery(store, rq, recovery_settings(visibility_seconds=0))
    assert recovery.run()["enqueued"] == 1
    assert run_all(rq, store, provider) == ["done"]
    assert store.get_media(media["id"])["status"] == "published"


def test_a_running_job_inside_its_lease_is_not_touched(store, rq):
    media = store.create_media("ws_verified", clean_image())
    job_id = store.create_job(media["id"])
    store.mark_enqueued(job_id)
    store.claim_job(job_id, lease_seconds=60)
    assert Recovery(store, rq, recovery_settings(visibility_seconds=0)).run()["enqueued"] == 0


def test_batches_stop_when_the_circuit_opens_again(app_client, queue, store, provider, mock, rq):
    import fakeredis
    from app.breaker import CircuitBreaker
    ids = outage(app_client, queue, store, provider, mock, n=3)
    mock.post("/_control", json={"mode": "ok"})
    breaker = CircuitBreaker(fakeredis.FakeRedis(decode_responses=True), threshold=1, open_seconds=10)
    recovery = Recovery(store, rq, recovery_settings(rescreen_batch=1), breaker=breaker)
    recovery.run()
    run_all(rq, store, provider)                      # the test job passes
    breaker.failure()                                 # ... then the provider fails again
    assert recovery.run()["recovery"] == "circuit open"
    assert store.outage_held(max_rescreens=3) == ids[1:]  # untouched, budget intact


def test_the_crash_hook_does_nothing_unless_switched_on(monkeypatch):
    from app import faults
    monkeypatch.delenv("FAULT_INJECT", raising=False)
    faults.maybe_crash("after_score")                 # returns: the test process is still here
    monkeypatch.setenv("FAULT_INJECT", "something_else")
    faults.maybe_crash("after_score")
