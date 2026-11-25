"""Pops job ids from Redis and runs the screening handler. Run with: python -m app.worker"""
import functools
import time

from .config import Settings
from .log import event
from .provider import build_provider
from .store import PgStore
from .taskqueue import RedisQueue


def load_handler(name: str, settings: Settings | None = None):
    """run_job(job_id, store, provider) for HANDLER=fixed (default) or HANDLER=broken (the incident)."""
    if name == "broken":
        from . import handler_broken
        return handler_broken.run_job
    if name == "fixed":
        from . import handler_fixed
        policy = handler_fixed.Policy.from_settings(settings or Settings())
        return functools.partial(handler_fixed.run_job, policy=policy)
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


def main() -> None:
    settings = Settings.from_env()
    store = PgStore(settings.database_url)
    store.init_schema()
    queue, provider, run_job = RedisQueue(settings.redis_url), build_provider(settings), load_handler(settings.handler, settings)
    event("worker_started", handler=settings.handler)
    while True:
        try:
            job_id = queue.pop()
        except Exception as exc:   # Redis restarting or unreachable: log, back off, keep the worker alive
            event("queue_pop_failed", error=str(exc))
            time.sleep(1)
            continue
        if job_id is None:
            continue
        try:
            run_job(job_id, store, provider)
        except Exception as exc:
            try:
                fail_closed(job_id, store, exc)
            except Exception as inner:   # e.g. the database is down too; keep the worker alive
                event("fail_closed_failed", job=job_id, error=str(inner))


if __name__ == "__main__":
    main()
