"""Pops job ids from Redis and runs the screening handler. Run with: python -m app.worker"""
from .config import Settings
from .log import event
from .provider import build_provider
from .store import PgStore
from .taskqueue import RedisQueue


def load_handler(name: str):
    if name == "broken":
        from . import handler_broken
        return handler_broken.run_job
    raise NotImplementedError("HANDLER=fixed is added in the next commit")


def main() -> None:
    settings = Settings.from_env()
    store = PgStore(settings.database_url)
    store.init_schema()
    queue, provider, run_job = RedisQueue(settings.redis_url), build_provider(settings), load_handler(settings.handler)
    event("worker_started", handler=settings.handler)
    while True:
        job_id = queue.pop()
        if job_id is None:
            continue
        try:
            run_job(job_id, store, provider)
        except Exception as exc:
            store.finish_job(job_id, "failed")
            event("job_failed", job=job_id, error=str(exc))


if __name__ == "__main__":
    main()
