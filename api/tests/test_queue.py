"""The Redis job queue: workspaces taken in turn, acks, redelivery after a worker dies.

Inside docker compose (REDIS_URL set) these run against the real Redis, on database 15 so the dev
queue is untouched; elsewhere against fakeredis with its Lua engine.
"""
import os
import threading
import time

import pytest

from app import handler_fixed
from app.taskqueue import PROCESSING, RedisQueue
from app.worker import process


@pytest.fixture
def redis_client():
    url = os.getenv("REDIS_URL")
    if url:
        import redis
        client = redis.Redis.from_url(url.rsplit("/", 1)[0] + "/15", decode_responses=True)
    else:
        import fakeredis
        client = fakeredis.FakeRedis(decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture
def rq(redis_client):
    return RedisQueue(client=redis_client, visibility_seconds=30, max_deliveries=3)


def drain(q):
    order = []
    while (d := q.pop(timeout=0)) is not None:
        order.append((d.workspace_id, d.job_id))
        d.ack()
    return order


# ---- fairness ------------------------------------------------------------------------------------

def test_a_burst_from_one_workspace_does_not_starve_another(rq):
    for i in range(200):
        rq.enqueue(f"big{i}", "ws_big")
    rq.enqueue("small0", "ws_small")
    rq.enqueue("small1", "ws_small")
    order = [job for _, job in drain(rq)]
    assert order[:4] == ["big0", "small0", "big1", "small1"]      # small waits for 1 job, not 200
    assert order[4:] == [f"big{i}" for i in range(2, 200)]        # each workspace keeps its own order


def test_three_workspaces_take_turns(rq):
    for ws, n in (("a", 3), ("b", 1), ("c", 2)):
        for i in range(n):
            rq.enqueue(f"{ws}{i}", ws)
    assert [job for _, job in drain(rq)] == ["a0", "b0", "c0", "a1", "c1", "a2"]


def test_empty_queue_returns_none_after_waiting(rq):
    start = time.monotonic()
    assert rq.pop(timeout=1) is None
    assert time.monotonic() - start >= 0.9


def test_an_enqueue_wakes_a_waiting_worker(rq):
    got = []
    t = threading.Thread(target=lambda: got.append(rq.pop(timeout=5)))
    t.start()
    time.sleep(0.2)
    rq.enqueue("j1", "ws")
    t.join(3)
    assert got and got[0].job_id == "j1"


# ---- acks and redelivery -------------------------------------------------------------------------

def test_a_popped_job_stays_in_processing_until_acked(rq, redis_client):
    rq.enqueue("j1", "ws")
    d = rq.pop(timeout=0)
    assert redis_client.zcard(PROCESSING) == 1
    assert rq.requeue_expired() == (0, 0)                        # deadline not reached
    assert d.ack() and redis_client.zcard(PROCESSING) == 0
    assert rq.requeue_expired(now=time.time() + 999) == (0, 0)   # acked: nothing to redeliver


def test_an_unacked_job_comes_back_first_for_its_workspace(rq):
    rq.enqueue("j1", "ws")
    rq.enqueue("j2", "ws")
    first = rq.pop(timeout=0)                                    # the worker dies holding j1
    assert first.job_id == "j1"
    assert rq.requeue_expired(now=time.time() + 31) == (1, 0)
    again = rq.pop(timeout=0)
    assert (again.job_id, again.deliveries) == ("j1", 2)
    assert rq.pop(timeout=0).job_id == "j2"


def test_heartbeat_keeps_a_long_job_from_being_redelivered(rq, redis_client):
    rq.enqueue("j1", "ws")
    d = rq.pop(timeout=0)
    before = redis_client.zscore(PROCESSING, "ws|j1")
    time.sleep(0.05)
    assert rq.extend("ws", "j1")
    assert redis_client.zscore(PROCESSING, "ws|j1") > before
    d.ack()
    assert not rq.extend("ws", "j1")                             # acked jobs are not brought back


def test_a_job_that_keeps_killing_workers_is_dead_lettered(rq, redis_client):
    rq.enqueue("poison", "ws")
    for _ in range(3):
        assert rq.pop(timeout=0).job_id == "poison"
        rq.requeue_expired(now=time.time() + 31)
    assert rq.pop(timeout=0) is None
    assert redis_client.lrange("q:dead", 0, -1) == ["ws|poison"]
    assert rq.stats()["dead"] == 1


# ---- the worker: ack after the handler, crash recovery end to end ----------------------------------

def make_media(store, workspace="ws_verified"):
    doc = {"type": "image", "source": "upload",
           "frames": [{"skin_ratio": 0.05, "face_count": 0, "est_age": [], "phash": "0" * 16, "motion": 0.0,
                       "ocr_text": "", "scene_change": False}]}
    media = store.create_media(workspace, doc)
    return media["id"], store.create_job(media["id"])


def test_worker_acks_after_the_handler_finishes(rq, store, provider, redis_client):
    media_id, job_id = make_media(store)
    rq.enqueue(job_id, "ws_verified")
    assert process(rq.pop(timeout=0), store, provider, handler_fixed.run_job, lease_seconds=60)
    assert store.get_media(media_id)["status"] == "published"
    assert redis_client.zcard(PROCESSING) == 0


def test_a_worker_crash_mid_job_loses_nothing(rq, store, provider, redis_client):
    media_id, job_id = make_media(store)
    rq.enqueue(job_id, "ws_verified")
    rq.pop(timeout=0)                                            # worker 1 takes the job ...
    assert store.claim_job(job_id, lease_seconds=0.05)           # ... claims it, then the process dies
    time.sleep(0.1)                                              # its lease runs out; no ack ever comes
    assert rq.requeue_expired(now=time.time() + 31) == (1, 0)
    delivery = rq.pop(timeout=0)                                 # worker 2
    assert delivery.deliveries == 2
    assert process(delivery, store, provider, handler_fixed.run_job, lease_seconds=60)
    assert store.get_media(media_id)["status"] == "published"
    assert store.get_job(job_id)["state"] == "done" and store.get_job(job_id)["attempts"] == 2


def test_heartbeat_extends_the_job_lease_while_the_handler_runs(rq, store, provider):
    _, job_id = make_media(store)
    rq.enqueue(job_id, "ws_verified")
    seen = {}

    def slow_handler(job, st, prov):
        st.claim_job(job, lease_seconds=0.05)
        time.sleep(0.3)                                          # longer than the lease, beats every 0.05 s
        seen["reclaimable"] = st.claim_job(job, lease_seconds=60) is not None
        st.finish_job(job, "done")

    assert process(rq.pop(timeout=0), store, provider, slow_handler, lease_seconds=0.2, heartbeat=0.05)
    assert seen["reclaimable"] is False                          # a second worker could not have taken it


def test_a_job_whose_failure_cannot_be_recorded_is_left_for_redelivery(rq, store, provider, redis_client):
    _, job_id = make_media(store)
    rq.enqueue(job_id, "ws_verified")

    class DatabaseDown:
        def __getattr__(self, name):
            def fail(*a, **k):
                raise ConnectionError("database unavailable")
            return fail

    def crashing_handler(job, st, prov):
        raise RuntimeError("boom")

    assert not process(rq.pop(timeout=0), DatabaseDown(), provider, crashing_handler, lease_seconds=60)
    assert redis_client.zcard(PROCESSING) == 1                   # not acked: it comes back later


def test_jobs_left_in_the_old_single_list_are_moved_on_startup(rq, redis_client):
    redis_client.lpush("jobs", "j1", "gone", "j2")
    assert rq.migrate_legacy({"j1": "a", "j2": "b"}.get) == 2
    assert [job for _, job in drain(rq)] == ["j1", "j2"]
    assert redis_client.llen("jobs") == 0


def test_with_fairness_off_one_shared_list_is_first_in_first_out(redis_client):
    q = RedisQueue(client=redis_client, fair=False)
    for i in range(3):
        q.enqueue(f"big{i}", "ws_big")
    q.enqueue("small0", "ws_small")
    assert [job for _, job in drain(q)] == ["big0", "big1", "big2", "small0"]
