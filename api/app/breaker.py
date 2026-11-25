"""Circuit breaker for the paid provider, shared by all workers through Redis.

  closed     calls go through; BREAKER_THRESHOLD outage failures in a row (timeouts, connection
             errors, 5xx) open it
  open       for BREAKER_OPEN_SECONDS no call is made: a job that needs the provider is held at once
             (provider_unavailable:circuit_open) instead of spending its retries on a provider that
             is down, so the queue keeps moving and other workspaces' uploads are not stuck behind it.
             Those holds are re-screened automatically once the provider is back (recovery.py).
  probe      after the open window one job, and only one, makes a single call. Success closes the
             circuit; failure opens it again for another window.

429s and malformed answers do not count: the provider is up, and the handler's retries deal with them.
"""
import time

from .log import event

FAILURES, OPEN_UNTIL, PROBE = "q:breaker:failures", "q:breaker:open_until", "q:breaker:probe"


class CircuitBreaker:
    def __init__(self, redis, threshold: int = 3, open_seconds: float = 10.0, probe_seconds: float = 60.0,
                 clock=time.time):
        self.redis, self.threshold, self.open_seconds = redis, threshold, open_seconds
        self.probe_seconds, self.clock = probe_seconds, clock

    def allow(self) -> str:
        """closed: call as usual. probe: make one call, no retries. open: do not call."""
        open_until = float(self.redis.get(OPEN_UNTIL) or 0)
        if not open_until:
            return "closed"
        if self.clock() < open_until:
            return "open"
        # one probe at a time; probe_seconds frees it if the probing worker dies
        if self.redis.set(PROBE, "1", nx=True, ex=max(1, int(self.probe_seconds))):
            return "probe"
        return "open"

    def success(self) -> None:
        if self.redis.get(OPEN_UNTIL):
            event("circuit_closed")
        self.redis.delete(FAILURES, OPEN_UNTIL, PROBE)

    def failure(self, probing: bool = False) -> bool:
        """Record an outage failure. Returns True if the circuit is now open."""
        failures = self.redis.incr(FAILURES)
        if probing or failures >= self.threshold:
            until = self.clock() + self.open_seconds
            self.redis.set(OPEN_UNTIL, until)
            self.redis.delete(PROBE)
            event("circuit_opened", failures=failures, probe_failed=probing, open_seconds=self.open_seconds)
            return True
        return False

    def end_probe(self) -> None:
        """The probe got an answer that says nothing about an outage (429, malformed, 4xx): let the
        next job probe instead of waiting for the probe lock to expire."""
        self.redis.delete(PROBE)

    def closed_since_failure(self) -> bool:
        """True when no outage failure is on record: a live call succeeded after the last one."""
        return not self.redis.exists(OPEN_UNTIL) and not self.redis.exists(FAILURES)

    def is_open(self) -> bool:
        return self.clock() < float(self.redis.get(OPEN_UNTIL) or 0)
