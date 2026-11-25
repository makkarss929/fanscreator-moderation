"""Job queue on Redis. One list for now; per-workspace fairness comes in a later commit."""

QUEUE_KEY = "jobs"


class RedisQueue:
    def __init__(self, url: str):
        import redis
        self.redis = redis.Redis.from_url(url, decode_responses=True)

    def enqueue(self, job_id: str, workspace_id: str) -> None:
        self.redis.lpush(QUEUE_KEY, job_id)

    def pop(self, timeout: int = 5):
        item = self.redis.brpop(QUEUE_KEY, timeout=timeout)
        return item[1] if item else None
