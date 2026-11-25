"""Job queue on Redis. One list for now; per-workspace fairness comes in a later commit."""

QUEUE_KEY = "jobs"
POP_BLOCK_SECONDS = 5
# The socket read timeout must be longer than the BRPOP block. redis-py 8.x defaults socket_timeout
# to 5 s, the same as the block, so an empty queue raised TimeoutError and killed the worker.
SOCKET_TIMEOUT_SECONDS = POP_BLOCK_SECONDS + 10


class RedisQueue:
    def __init__(self, url: str):
        import redis
        self.redis = redis.Redis.from_url(url, decode_responses=True, socket_timeout=SOCKET_TIMEOUT_SECONDS)

    def enqueue(self, job_id: str, workspace_id: str) -> None:
        self.redis.lpush(QUEUE_KEY, job_id)

    def pop(self, timeout: int = POP_BLOCK_SECONDS):
        item = self.redis.brpop(QUEUE_KEY, timeout=timeout)
        return item[1] if item else None
