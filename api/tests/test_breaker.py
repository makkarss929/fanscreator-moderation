"""The circuit breaker: during an outage jobs are held at once instead of each spending its retries."""
import fakeredis
import pytest

from app.breaker import CircuitBreaker
from app.provider import ProviderRateLimited, ProviderServerError, ProviderTimeout
from app.recovery import Recovery

from .docs import clean_image
from .test_fixed import CountingProvider, app_client, handler, submit  # noqa: F401
from .test_recovery import recovery_settings, rq, redis_client  # noqa: F401


@pytest.fixture
def clock():
    return [1000.0]


@pytest.fixture
def breaker(clock):
    return CircuitBreaker(fakeredis.FakeRedis(decode_responses=True), threshold=3, open_seconds=10,
                          clock=lambda: clock[0])


def test_three_outage_failures_in_a_row_open_it_and_a_success_resets_the_count(breaker):
    assert breaker.allow() == "closed"
    breaker.failure(), breaker.failure()
    breaker.success()
    breaker.failure(), breaker.failure()
    assert breaker.allow() == "closed"
    assert breaker.failure() is True
    assert breaker.allow() == "open"


def test_after_the_window_one_probe_only_then_success_closes_it(breaker, clock):
    for _ in range(3):
        breaker.failure()
    clock[0] += 11
    assert breaker.allow() == "probe"
    assert breaker.allow() == "open"                 # a second job does not probe at the same time
    breaker.success()
    assert breaker.allow() == "closed"


def test_a_failed_probe_opens_it_for_another_window(breaker, clock):
    for _ in range(3):
        breaker.failure()
    clock[0] += 11
    assert breaker.allow() == "probe"
    assert breaker.failure(probing=True) is True
    assert breaker.allow() == "open"
    clock[0] += 11
    assert breaker.allow() == "probe"


def test_while_open_a_job_is_held_at_once_without_calling(app_client, queue, store, provider, breaker):
    for _ in range(3):
        breaker.failure()
    counting = CountingProvider(provider)
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler()(job_id, store, counting, breaker=breaker) == "held"
    assert counting.calls == 0
    assert store.get_media(media_id)["reasons"] == ["provider_unavailable:circuit_open"]
    assert store.get_job(job_id)["attempts"] == 1


def test_the_job_that_opens_it_stops_retrying(app_client, queue, store, provider, breaker):
    breaker.failure(), breaker.failure()             # two earlier jobs failed
    counting = CountingProvider(provider, script=[ProviderTimeout("t")] * 3)
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler(max_attempts=3)(job_id, store, counting, breaker=breaker) == "held"
    assert counting.calls == 1                       # the third failure in a row: no more retries
    assert store.get_media(media_id)["reasons"] == ["provider_unavailable:timeout"]


def test_a_probe_job_calls_once_and_a_success_closes_the_circuit(app_client, queue, store, provider, mock, breaker,
                                                                 clock):
    for _ in range(3):
        breaker.failure()
    clock[0] += 11
    counting = CountingProvider(provider)
    media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    assert handler()(job_id, store, counting, breaker=breaker) == "done"
    assert counting.calls == 1 and store.get_media(media_id)["status"] == "published"
    assert breaker.allow() == "closed"


def test_rate_limits_do_not_open_it_and_release_a_probe(app_client, queue, store, provider, breaker, clock):
    counting = CountingProvider(provider, script=[ProviderRateLimited("429", 0)] * 3)
    _, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    handler(max_attempts=3)(job_id, store, counting, breaker=breaker)
    assert breaker.allow() == "closed"

    for _ in range(3):
        breaker.failure()
    clock[0] += 11
    probe = CountingProvider(provider, script=[ProviderRateLimited("429", 0)])
    _, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
    handler()(job_id, store, probe, breaker=breaker)
    assert breaker.allow() == "probe"                # the next job may probe straight away


def test_circuit_open_holds_are_rescreened_after_recovery(app_client, queue, store, provider, mock, breaker, rq,
                                                          clock):
    for _ in range(3):
        breaker.failure()
    ids = []
    for _ in range(2):
        media_id, job_id = submit(app_client, queue, "member_v", "ws_verified", clean_image())
        handler()(job_id, store, provider, breaker=breaker)
        ids.append(media_id)
    breaker.success()
    recovery = Recovery(store, rq, recovery_settings())
    for _ in range(3):
        recovery.run()
        while (d := rq.pop(timeout=0)) is not None:
            handler()(d.job_id, store, provider, breaker=breaker)
            d.ack()
    assert [store.get_media(i)["status"] for i in ids] == ["published", "published"]


def test_rescreening_takes_workspaces_in_turn(store, app_client, queue, provider, mock, breaker):
    for _ in range(3):
        breaker.failure()
    order = [("member_u", "ws_unverified")] * 4 + [("member_v", "ws_verified")] * 2
    ids = {}
    for user, ws in order:
        media_id, job_id = submit(app_client, queue, user, ws, clean_image())
        handler()(job_id, store, provider, breaker=breaker)
        ids[media_id] = ws
    picked = [ids[i] for i in store.outage_held(max_rescreens=3, limit=4)]
    assert picked == ["ws_unverified", "ws_verified", "ws_unverified", "ws_verified"]
