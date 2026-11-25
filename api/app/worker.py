"""Takes jobs from Redis, workspaces in turn, and runs the screening handler. Run with: python -m app.worker

A job is acked only after the handler (or fail_closed) is done with it. While it runs, a heartbeat
pushes back both the queue's redelivery deadline and the job's lease, so a long video is not handed
to a second worker. If this process dies, neither is pushed back: the queue redelivers the job and
the next worker's claim succeeds because the lease has expired.

Between jobs the worker also runs the recovery checks (app/recovery.py).
"""
import functools
import threading
import time

from .config import Settings
from .log import event
from .breaker import CircuitBreaker
from .provider import build_provider
from .recovery import Recovery
from .store import PgStore
from .taskqueue import RedisQueue


def load_handler(name: str, settings: Settings | None = None, breaker=None):
    """run_job(job_id, store, provider) for HANDLER=fixed (default) or HANDLER=broken (the incident)."""
    if name == "broken":
        from . import handler_broken
        return handler_broken.run_job
    if name == "fixed":
        from . import handler_fixed
        policy = handler_fixed.Policy.from_settings(settings or Settings())
        return functools.partial(handler_fixed.run_job, policy=policy, breaker=breaker)
    raise ValueError(f"unknown HANDLER {name!r}: use fixed or broken")


def fail_closed(job_id: str, store, exc: Exception) -> None:
    """A job crashed without a decision. Rule 5: the media is held, never left pending or published.

    Only pending media is touched, so a decision the handler already saved is never overwritten.
    """
    store.finish_job(job_id, "failed")
    job = store.get_job(job_id)
    media = store.get_media(job["media_id"]) if job else None
    if media and media["status"] == "pending":
        store.set_media_status(media["id"], "held", ["screening_error"])
    event("job_failed", job=job_id, media=job and job["media_id"],
          held=bool(media and media["status"] == "pending"), error=str(exc))


HEARTBEAT_SECONDS = 15


def process(delivery, store, provider, run_job, lease_seconds: float, heartbeat: float = HEARTBEAT_SECONDS) -> bool:
    """Run one delivered job and ack it. Returns False when it was left unacked for redelivery."""
    job_id = delivery.job_id
    event("job_delivered", job=job_id, workspace=delivery.workspace_id, delivery=delivery.deliveries)
    done = threading.Event()

    def beat():
        while not done.wait(heartbeat):
            try:
                delivery.queue.extend(delivery.workspace_id, job_id)
                store.extend_lease(job_id, lease_seconds)
            except Exception as exc:     # a missed beat only risks a harmless redelivery
                event("heartbeat_failed", job=job_id, error=str(exc))

    beater = threading.Thread(target=beat, daemon=True)
    beater.start()
    try:
        try:
            run_job(job_id, store, provider)
        except Exception as exc:
            try:
                fail_closed(job_id, store, exc)
            except Exception as inner:   # e.g. the database is down too: leave it unacked, it comes back
                event("fail_closed_failed", job=job_id, error=str(inner))
                return False
    finally:
        done.set()
    delivery.ack()
    return True


def _workspace_of(store, job_id):
    job = store.get_job(job_id)
    media = store.get_media(job["media_id"]) if job else None
    return media["workspace_id"] if media else None


def main() -> None:
    settings = Settings.from_env()
    store = PgStore(settings.database_url)
    store.init_schema()
    queue = RedisQueue(settings.redis_url, visibility_seconds=settings.visibility_seconds, fair=settings.queue_fair)
    breaker = CircuitBreaker(queue.redis, settings.breaker_threshold, settings.breaker_open_seconds)
    provider, run_job = build_provider(settings), load_handler(settings.handler, settings, breaker)
    event("worker_started", handler=settings.handler)
    # recovery is part of the fix: the broken handler runs without it, as during the incident
    recovery = Recovery(store, queue, settings, breaker=breaker) if settings.handler == "fixed" else None
    moved = queue.migrate_legacy(lambda job_id: _workspace_of(store, job_id))
    if moved:
        event("legacy_jobs_moved", jobs=moved)
    while True:
        try:
            if recovery is not None:
                recovery.maybe_run()
        except Exception as exc:   # never let a recovery check stop the worker from screening
            event("recovery_failed", error=str(exc))
        try:
            requeued, dead = queue.requeue_expired()
            if requeued or dead:
                event("jobs_redelivered", requeued=requeued, dead_lettered=dead)
            delivery = queue.pop()
        except Exception as exc:   # Redis restarting or unreachable: log, back off, keep the worker alive
            event("queue_pop_failed", error=str(exc))
            time.sleep(1)
            continue
        if delivery is not None:
            process(delivery, store, provider, run_job, settings.lease_seconds)


if __name__ == "__main__":
    main()
