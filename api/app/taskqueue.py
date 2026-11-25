"""Job queue on Redis: one list per workspace, taken in turn, with acknowledgements.

Keys (all under "q:"):
  q:ws:<workspace>   list of job ids waiting for that workspace (pushed left, taken from the right)
  q:ring             workspaces that have waiting jobs, in turn order; each appears once
  q:processing       sorted set "<workspace>|<job>" -> deadline (unix seconds): handed to a worker, not acked
  q:deliveries       hash job -> times handed out
  q:dead             jobs handed out max_deliveries times without an ack (logged, kept for a human)
  q:wake             a token list a waiting worker blocks on, so an idle worker wakes when a job arrives

Fairness: pop takes the workspace at the head of the ring, hands out one job from it, and puts the
workspace back at the tail if it still has jobs. A workspace with 200 jobs and one with 1 alternate;
the second never waits behind the first's backlog.

No lost jobs: pop moves the job into q:processing in the same atomic step (a Lua script), and the job
leaves it only when the worker acks after the handler finished. If the worker dies first, the deadline
passes and requeue_expired puts the job back at the front of its workspace's list. The handler's job
claim (store.claim_job) makes the redelivery safe: it runs again only if the first attempt's lease
has expired too, and the stored provider result means it is never paid for twice.

Every move between keys is one Lua script, so a crash between two Redis calls cannot drop or
duplicate a job.

QUEUE_FAIR=false puts every job in one shared list, first in first out, as the starter's queue did.
It exists only so the workload can measure the "before" case (scripts/workload.sh).
"""
import time

PREFIX = "q:"
RING, PROCESSING, DELIVERIES, DEAD, WAKE = (PREFIX + k for k in ("ring", "processing", "deliveries", "dead", "wake"))
LEGACY_KEY = "jobs"
POP_BLOCK_SECONDS = 5
# The socket read timeout must be longer than the blocking wait. redis-py 8.x defaults socket_timeout
# to 5 s, the same as the block, so an empty queue raised TimeoutError and killed the worker.
SOCKET_TIMEOUT_SECONDS = POP_BLOCK_SECONDS + 10
VISIBILITY_SECONDS = 120     # an unacked job is redelivered after this; longer than the job lease (60 s)
MAX_DELIVERIES = 5           # then it goes to q:dead rather than crashing workers forever


SHARED = "_all"              # the one list used when fairness is off


def ws_key(workspace_id: str) -> str:
    return f"{PREFIX}ws:{workspace_id}"


# KEYS: ring, ws list, wake   ARGV: workspace, job
_ENQUEUE = """
redis.call('LPUSH', KEYS[2], ARGV[2])
if redis.call('LPOS', KEYS[1], ARGV[1]) == false then
  redis.call('RPUSH', KEYS[1], ARGV[1])
end
redis.call('LPUSH', KEYS[3], '1')
redis.call('LTRIM', KEYS[3], 0, 99)
return 1
"""

# KEYS: ring, processing, deliveries   ARGV: prefix for ws lists, deadline
# returns {workspace, job, deliveries} or nil
_POP = """
while true do
  local ws = redis.call('LPOP', KEYS[1])
  if not ws then return nil end
  local job = redis.call('RPOP', ARGV[1] .. ws)
  if job then
    if redis.call('LLEN', ARGV[1] .. ws) > 0 then redis.call('RPUSH', KEYS[1], ws) end
    redis.call('ZADD', KEYS[2], ARGV[2], ws .. '|' .. job)
    local n = redis.call('HINCRBY', KEYS[3], job, 1)
    return {ws, job, n}
  end
end
"""

# KEYS: processing, deliveries   ARGV: workspace|job, job
_ACK = """
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[2])
return removed
"""

# KEYS: processing, ring, deliveries, dead   ARGV: prefix for ws lists, now, max deliveries, limit
# returns {requeued, dead}
_REQUEUE_EXPIRED = """
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[2], 'LIMIT', 0, tonumber(ARGV[4]))
local requeued, dead = 0, 0
for _, member in ipairs(expired) do
  redis.call('ZREM', KEYS[1], member)
  local sep = string.find(member, '|', 1, true)
  local ws, job = string.sub(member, 1, sep - 1), string.sub(member, sep + 1)
  local n = tonumber(redis.call('HGET', KEYS[3], job) or '0')
  if n >= tonumber(ARGV[3]) then
    redis.call('LPUSH', KEYS[4], member)
    redis.call('HDEL', KEYS[3], job)
    dead = dead + 1
  else
    redis.call('RPUSH', ARGV[1] .. ws, job)          -- the front of its list: taken next for that workspace
    if redis.call('LPOS', KEYS[2], ws) == false then redis.call('LPUSH', KEYS[2], ws) end
    requeued = requeued + 1
  end
end
return {requeued, dead}
"""


class Delivery:
    """One job handed to a worker. Call ack() once the handler is finished with it."""

    def __init__(self, queue: "RedisQueue", workspace_id: str, job_id: str, deliveries: int):
        self.queue, self.workspace_id, self.job_id, self.deliveries = queue, workspace_id, job_id, deliveries

    def ack(self) -> bool:
        return self.queue.ack(self.workspace_id, self.job_id)


class RedisQueue:
    def __init__(self, url: str = "", client=None, visibility_seconds: float = VISIBILITY_SECONDS,
                 max_deliveries: int = MAX_DELIVERIES, fair: bool = True):
        if client is None:
            import redis
            client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=SOCKET_TIMEOUT_SECONDS)
        self.redis = client
        self.visibility_seconds, self.max_deliveries, self.fair = visibility_seconds, max_deliveries, fair
        self._enqueue = client.register_script(_ENQUEUE)
        self._pop = client.register_script(_POP)
        self._ack = client.register_script(_ACK)
        self._requeue = client.register_script(_REQUEUE_EXPIRED)

    def enqueue(self, job_id: str, workspace_id: str) -> None:
        workspace_id = workspace_id if self.fair else SHARED
        self._enqueue(keys=[RING, ws_key(workspace_id), WAKE], args=[workspace_id, job_id])

    def pop(self, timeout: float = POP_BLOCK_SECONDS) -> Delivery | None:
        """The next job, taking workspaces in turn; waits up to timeout seconds for one to arrive."""
        delivery = self._try_pop()
        if delivery is None and timeout > 0:
            self.redis.brpop(WAKE, timeout=timeout)    # woken by an enqueue, or times out
            delivery = self._try_pop()
        return delivery

    def _try_pop(self) -> Delivery | None:
        item = self._pop(keys=[RING, PROCESSING, DELIVERIES],
                         args=[PREFIX + "ws:", time.time() + self.visibility_seconds])
        return Delivery(self, item[0], item[1], int(item[2])) if item else None

    def ack(self, workspace_id: str, job_id: str) -> bool:
        return bool(self._ack(keys=[PROCESSING, DELIVERIES], args=[f"{workspace_id}|{job_id}", job_id]))

    def extend(self, workspace_id: str, job_id: str) -> bool:
        """Push back the redelivery deadline of a job still being worked on (the worker's heartbeat)."""
        member = f"{workspace_id}|{job_id}"
        return bool(self.redis.zadd(PROCESSING, {member: time.time() + self.visibility_seconds}, xx=True, ch=True))

    def requeue_expired(self, now: float | None = None, limit: int = 100) -> tuple[int, int]:
        """Put jobs whose worker never acked back on their workspace's list. Returns (requeued, dead)."""
        requeued, dead = self._requeue(keys=[PROCESSING, RING, DELIVERIES, DEAD],
                                       args=[PREFIX + "ws:", time.time() if now is None else now,
                                             self.max_deliveries, limit])
        return int(requeued), int(dead)

    def migrate_legacy(self, workspace_of) -> int:
        """Move jobs left in the single list used before workspaces were taken in turn ("jobs").
        workspace_of(job_id) returns the job's workspace, or None for a job that no longer exists."""
        moved = 0
        while (job_id := self.redis.rpop(LEGACY_KEY)) is not None:
            workspace = workspace_of(job_id)
            if workspace is not None:
                self.enqueue(job_id, workspace)
                moved += 1
        return moved

    def stats(self) -> dict:
        ring = self.redis.lrange(RING, 0, -1)
        return {"waiting": {ws: self.redis.llen(ws_key(ws)) for ws in ring},
                "processing": self.redis.zcard(PROCESSING), "dead": self.redis.llen(DEAD)}
