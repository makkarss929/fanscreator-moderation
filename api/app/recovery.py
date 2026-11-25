"""Recovery checks a worker runs every MAINTENANCE_SECONDS (one worker at a time, by a Redis lock).

  lost jobs         a job saved in Postgres whose Redis enqueue failed is put on the queue, and so is
                    a running job whose lease ran out long ago with nothing to redeliver it (Redis
                    lost its data); the job claim makes a duplicate delivery harmless
  callback timeout  a 202 whose signed callback never came is held (callback_timeout), so the media
                    does not sit in pending forever; a late callback is still stored, not applied
  outage holds      media held only because the provider was unreachable (provider_unavailable:*)
                    is screened again once the provider is back:
                      1. one test job: the oldest outage hold is re-screened on its own
                      2. if it got a real answer, the rest follow, RESCREEN_BATCH per run, taken
                         workspace by workspace in turn (a 200-video backlog does not go first)
                      3. if it was held for the outage again, wait RECOVERY_BACKOFF_SECONDS (doubled
                         each time, up to 2 minutes) and try one test job again
                    The test job is only sent when the circuit breaker would let it call the
                    provider, and straight away once live traffic has closed the circuit. A failed
                    test job does not count against the item; a batch re-screen does, and an item is
                    re-screened at most MAX_RESCREENS times, after which a human decides.
                    A re-screen only ever turns a held item back to pending, never a decided one,
                    and a reviewer's approve or reject in the meantime wins.

The test job's progress lives in Redis (q:recovery:*), so any worker can pick up where another stopped.
"""
import socket
import time

from .log import event
from .store import is_outage_hold

LOCK = "q:maintenance:lock"
CANARY = "q:recovery:canary"            # media id of the test job in flight
RETRY_AT = "q:recovery:retry_at"        # no new test job before this (unix seconds)
FAILURES = "q:recovery:failures"        # test jobs failed in a row, for the backoff
HEALTHY = "q:recovery:healthy"          # set while the provider is known to answer
MAX_BACKOFF_SECONDS = 120
HEALTHY_SECONDS = 300


class Recovery:
    def __init__(self, store, queue, settings, clock=time.time, breaker=None):
        self.store, self.queue, self.settings, self.clock, self.breaker = store, queue, settings, clock, breaker
        self.redis = queue.redis
        self.owner = f"{socket.gethostname()}:{id(self)}"
        self._next = 0.0

    def maybe_run(self) -> dict | None:
        """Run the checks if it is time and no other worker is running them."""
        now = self.clock()
        if now < self._next:
            return None
        self._next = now + self.settings.maintenance_seconds
        ms = max(1000, int(self.settings.maintenance_seconds * 1000))
        if not self.redis.set(LOCK, self.owner, nx=True, px=ms):
            return None
        return self.run()

    def run(self) -> dict:
        report = {"enqueued": self.enqueue_lost(), "callback_timeouts": self.expire_callbacks()}
        report.update(self.rescreen_outage_holds())
        if any(v for k, v in report.items() if k != "recovery"):
            event("recovery_run", **report)
        return report

    # ---- jobs that never reached Redis ---------------------------------------------------------------

    def enqueue_lost(self) -> int:
        # running jobs are normally redelivered by the queue; past twice its deadline, Redis lost them
        jobs = self.store.lost_jobs(self.settings.enqueue_grace_seconds, 2 * self.settings.visibility_seconds)
        for job in jobs:
            self.queue.enqueue(job["id"], job["workspace_id"])
            self.store.mark_enqueued(job["id"])
            event("job_enqueued_late", job=job["id"], workspace=job["workspace_id"])
        return len(jobs)

    # ---- callbacks that never arrive ------------------------------------------------------------------

    def expire_callbacks(self) -> int:
        held = 0
        for job in self.store.stale_callbacks(self.settings.callback_timeout_seconds):
            if not self.store.expire_callback(job["id"]):
                continue                           # the callback arrived meanwhile
            if self.store.decide_media(job["media_id"], "held", ["callback_timeout"]):
                held += 1
                event("media_held", reasons=["callback_timeout"], media=job["media_id"], job=job["id"],
                      waited_seconds=self.settings.callback_timeout_seconds)
        return held

    # ---- outage holds -----------------------------------------------------------------------------------

    def rescreen_outage_holds(self) -> dict:
        canary = self.redis.get(CANARY)
        if canary:
            media = self.store.get_media(canary)
            if media is not None and media["status"] == "pending":
                return {"recovery": "test job running", "rescreened": 0}
            self.redis.delete(CANARY)
            if media is not None and is_outage_hold(media):
                self.store.refund_rescreen(canary)     # a failed test does not use up the item's re-screens
                failures = self.redis.incr(FAILURES)
                wait = min(self.settings.recovery_backoff_seconds * 2 ** (failures - 1), MAX_BACKOFF_SECONDS)
                self.redis.set(RETRY_AT, self.clock() + wait)
                event("recovery_test_failed", media=canary, reasons=media["reasons"], retry_in=wait)
                return {"recovery": "provider still down", "rescreened": 0}
            self.redis.delete(FAILURES, RETRY_AT)
            self.redis.set(HEALTHY, "1", ex=HEALTHY_SECONDS)
            event("recovery_test_passed", media=canary, status=media and media["status"])

        if self.breaker is not None and self.breaker.is_open():
            # the provider failed again: stop the batches (they would only be held at once and use up
            # their re-screens) and go back to a single test job once the circuit lets calls through
            if self.redis.delete(HEALTHY):
                event("recovery_paused", why="circuit open")
            return {"recovery": "circuit open", "rescreened": 0}

        if self.redis.exists(HEALTHY):
            ids = self.store.outage_held(self.settings.max_rescreens, limit=self.settings.rescreen_batch)
            n = sum(self._rescreen(media_id) is not None for media_id in ids)
            if not ids:
                self.redis.delete(HEALTHY)
            return {"recovery": "rescreening" if ids else "idle", "rescreened": n}

        retry_at = float(self.redis.get(RETRY_AT) or 0)
        closed_by_traffic = self.breaker is not None and retry_at and self.breaker.closed_since_failure()
        if self.clock() < retry_at and not closed_by_traffic:
            return {"recovery": "waiting to retry", "rescreened": 0}
        for media_id in self.store.outage_held(self.settings.max_rescreens, limit=5):
            if self._rescreen(media_id, test=True) is not None:
                self.redis.set(CANARY, media_id)
                return {"recovery": "test job sent", "rescreened": 1}
        return {"recovery": "idle", "rescreened": 0}

    def _rescreen(self, media_id: str, test: bool = False):
        job_id = self.store.rescreen(media_id)
        if job_id is None:
            return None                            # decided by a reviewer, or already re-screened
        media = self.store.get_media(media_id)
        self.queue.enqueue(job_id, media["workspace_id"])
        self.store.mark_enqueued(job_id)
        event("media_rescreened", media=media_id, job=job_id, workspace=media["workspace_id"], test_job=test)
        return job_id
