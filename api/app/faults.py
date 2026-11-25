"""Fault injection for the crash demo (scripts/crash_after_scoring_demo.sh). TEST ONLY: off unless
FAULT_INJECT is set, and never set in docker-compose.yml's defaults.

FAULT_INJECT=after_score ends the worker process the moment the provider has answered, before the
answer is saved: the brief's "worker dies after the provider has scored a video but before the result
is saved". os._exit skips every finally block, atexit hook and pending write, like a kill. (A real
SIGKILL cannot be used: the worker is PID 1 in its container, and the kernel ignores a SIGKILL that
PID 1 sends itself.) It fires once (a Redis key), so the restarted worker can show the recovery.
"""
import os

from .log import event

EXIT_CODE = 137   # what a SIGKILLed process exits with


def maybe_crash(point: str, **ctx) -> None:
    if os.getenv("FAULT_INJECT") != point:
        return
    import redis
    client = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"))
    if not client.set(f"q:fault:{point}", "1", nx=True, ex=3600):
        return                                   # already fired once
    event("fault_injected", point=point, exit_code=EXIT_CODE, **ctx)
    os._exit(EXIT_CODE)
