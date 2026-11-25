"""Storage. PgStore is what runs in docker compose. MemoryStore lets the rule and handler
tests run in milliseconds without a database; the same tests also run against Postgres (STORE=pg).

What the fixed handler relies on:
  claim_job     atomic: only one runner gets a queued job, or a running job whose lease has expired
  extend_lease  the worker's heartbeat keeps a long job's lease from expiring while it still runs
  save_scores   the first provider result for a media item wins; later ones are ignored
  decide_media  only changes media that is still pending, so a human decision is never overwritten
  rescreen      held -> pending plus a new job in one transaction, only for an outage hold

Recovery (app/recovery.py) also relies on:
  jobs.enqueued_at          set once the job is on the Redis queue; a queued job without it was lost
                            between Postgres and Redis and is put on the queue again (so is a running
                            job whose lease ran out long ago, in case Redis lost its data)
  jobs.provider_called_at   set before the first provider call; a redelivered job that finds it set
                            but no saved result crashed mid-call (the call may have been billed)
  media.rescreens           how many times an outage hold was sent back for screening
"""
import os
import threading
import time
import uuid

SEED_WORKSPACES = [("ws_verified", True), ("ws_unverified", False)]
SEED_USERS = [
    ("admin_v", "ws_verified", "admin"), ("member_v", "ws_verified", "member"),
    ("admin_u", "ws_unverified", "admin"), ("member_u", "ws_unverified", "member"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id text PRIMARY KEY,
    verified boolean NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id text PRIMARY KEY,
    workspace_id text NOT NULL REFERENCES workspaces(id),
    role text NOT NULL CHECK (role IN ('admin', 'member'))
);
CREATE TABLE IF NOT EXISTS media (
    id text PRIMARY KEY,
    workspace_id text NOT NULL REFERENCES workspaces(id),
    doc jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'published', 'held', 'blocked')),
    reasons jsonb NOT NULL DEFAULT '[]',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS jobs (
    id text PRIMARY KEY,
    media_id text NOT NULL REFERENCES media(id),
    state text NOT NULL DEFAULT 'queued',
    attempts integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_state_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_state_check
    CHECK (state IN ('queued', 'running', 'done', 'failed', 'awaiting_callback'));
CREATE TABLE IF NOT EXISTS provider_results (
    media_id text PRIMARY KEY REFERENCES media(id),
    frames jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS enqueued_at timestamptz;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS provider_called_at timestamptz;
ALTER TABLE media ADD COLUMN IF NOT EXISTS rescreens integer NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS jobs_open_idx ON jobs (state, updated_at)
    WHERE state IN ('queued', 'running', 'awaiting_callback');
CREATE INDEX IF NOT EXISTS media_held_idx ON media (workspace_id) WHERE status = 'held';
CREATE INDEX IF NOT EXISTS jobs_media_idx ON jobs (media_id);
"""


OUTAGE_PREFIX = "provider_unavailable:"


def new_id() -> str:
    return uuid.uuid4().hex


def is_outage_hold(media) -> bool:
    """Held only because the provider could not be reached: safe to send for screening again."""
    reasons = media.get("reasons") or []
    return media.get("status") == "held" and bool(reasons) and \
        all(isinstance(r, str) and r.startswith(OUTAGE_PREFIX) for r in reasons)


class MemoryStore:
    def __init__(self):
        self._lock = threading.Lock()
        self.workspaces = dict(SEED_WORKSPACES)
        self.users = {u: {"id": u, "workspace_id": w, "role": r} for u, w, r in SEED_USERS}
        self.media, self.jobs, self.results = {}, {}, {}

    def init_schema(self):
        pass

    def get_user(self, user_id):
        user = self.users.get(user_id)
        return {**user, "verified": self.workspaces[user["workspace_id"]]} if user else None

    def workspace_verified(self, workspace_id):
        return self.workspaces[workspace_id]

    def create_media(self, workspace_id, doc):
        media = {"id": new_id(), "workspace_id": workspace_id, "doc": doc, "status": "pending", "reasons": [],
                 "rescreens": 0, "created_at": time.time()}
        with self._lock:
            self.media[media["id"]] = media
        return dict(media)

    def get_media(self, media_id):
        with self._lock:
            media = self.media.get(media_id)
            return dict(media) if media else None

    def set_media_status(self, media_id, status, reasons):
        with self._lock:
            self.media[media_id].update(status=status, reasons=list(reasons))

    def update_media_doc(self, media_id, doc):
        with self._lock:
            self.media[media_id]["doc"] = doc

    def decide_media(self, media_id, status, reasons) -> bool:
        with self._lock:
            media = self.media[media_id]
            if media["status"] != "pending":
                return False
            media.update(status=status, reasons=list(reasons))
            return True

    def save_scores(self, media_id, frames) -> bool:
        with self._lock:
            if media_id in self.results:
                return False
            self.results[media_id] = [dict(f) for f in frames]
            return True

    def get_scores(self, media_id):
        with self._lock:
            frames = self.results.get(media_id)
            return [dict(f) for f in frames] if frames is not None else None

    def claim_job(self, job_id, lease_seconds):
        now = time.monotonic()
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return None
            expired = job["state"] == "running" and job.get("lease_until", 0) < now
            if job["state"] != "queued" and not expired:
                return None
            job.update(state="running", attempts=job["attempts"] + 1, lease_until=now + lease_seconds,
                       updated_at=time.time())
            return {"attempt": job["attempts"], "crashed": expired,
                    "provider_called": job.get("provider_called_at") is not None}

    def extend_lease(self, job_id, lease_seconds) -> bool:
        with self._lock:
            job = self.jobs.get(job_id)
            if not job or job["state"] != "running":
                return False
            job["lease_until"] = time.monotonic() + lease_seconds
            return True

    def await_callback(self, job_id) -> bool:
        """running -> awaiting_callback, unless the callback already arrived and finished the job."""
        with self._lock:
            job = self.jobs[job_id]
            if job["state"] != "running":
                return False
            job.update(state="awaiting_callback", updated_at=time.time())
            return True

    def job_for_media(self, media_id):
        with self._lock:
            jobs = [j for j in self.jobs.values() if j["media_id"] == media_id]
            return dict(jobs[-1]) if jobs else None

    def list_held(self, workspace_id):
        with self._lock:
            return [dict(m) for m in self.media.values()
                    if m["workspace_id"] == workspace_id and m["status"] == "held"]

    def create_job(self, media_id):
        now = time.time()
        job = {"id": new_id(), "media_id": media_id, "state": "queued", "attempts": 0, "created_at": now,
               "updated_at": now, "enqueued_at": None, "provider_called_at": None}
        with self._lock:
            self.jobs[job["id"]] = job
        return job["id"]

    def mark_enqueued(self, job_id):
        with self._lock:
            self.jobs[job_id]["enqueued_at"] = time.time()

    def mark_provider_called(self, job_id):
        with self._lock:
            job = self.jobs[job_id]
            job["provider_called_at"] = job.get("provider_called_at") or time.time()

    def lost_jobs(self, older_than_seconds, stale_seconds, limit=100):
        """Jobs nothing will deliver: queued but never put on Redis, or running with a lease that ran
        out long ago (stale_seconds) and not put back on the queue since (Redis lost its data)."""
        now, mono = time.time(), time.monotonic()

        def lost(j):
            if j["state"] == "queued":
                return j.get("enqueued_at") is None and j["created_at"] <= now - older_than_seconds
            return (j["state"] == "running" and j.get("lease_until", mono) < mono - stale_seconds
                    and (j.get("enqueued_at") or 0) < now - stale_seconds)
        with self._lock:
            jobs = sorted((j for j in self.jobs.values() if lost(j)), key=lambda j: j["created_at"])[:limit]
            return [{"id": j["id"], "workspace_id": self.media[j["media_id"]]["workspace_id"]} for j in jobs]

    def stale_callbacks(self, older_than_seconds, limit=100):
        cutoff = time.time() - older_than_seconds
        with self._lock:
            jobs = sorted((j for j in self.jobs.values()
                           if j["state"] == "awaiting_callback" and j["updated_at"] <= cutoff),
                          key=lambda j: j["updated_at"])[:limit]
            return [{"id": j["id"], "media_id": j["media_id"]} for j in jobs]

    def expire_callback(self, job_id) -> bool:
        """awaiting_callback -> failed, unless the callback arrived meanwhile."""
        with self._lock:
            job = self.jobs[job_id]
            if job["state"] != "awaiting_callback":
                return False
            job.update(state="failed", updated_at=time.time())
            return True

    def outage_held(self, max_rescreens, limit=100):
        with self._lock:
            held = sorted((m for m in self.media.values() if is_outage_hold(m) and m["rescreens"] < max_rescreens
                           and m["id"] not in self.results), key=lambda m: m["created_at"])
        # workspace by workspace in turn: the oldest of each, then the second oldest of each, ...
        rank, seen = {}, {}
        for m in held:
            seen[m["workspace_id"]] = seen.get(m["workspace_id"], 0) + 1
            rank[m["id"]] = seen[m["workspace_id"]]
        return [m["id"] for m in sorted(held, key=lambda m: (rank[m["id"]], m["created_at"]))[:limit]]

    def refund_rescreen(self, media_id):
        with self._lock:
            media = self.media[media_id]
            media["rescreens"] = max(0, media["rescreens"] - 1)

    def rescreen(self, media_id):
        """An outage hold back to pending with a new job. Returns the job id, or None if it is no longer
        an outage hold (a reviewer decided it, or another worker re-screened it first)."""
        with self._lock:
            media = self.media.get(media_id)
            if not media or not is_outage_hold(media):
                return None
            media.update(status="pending", reasons=[], rescreens=media["rescreens"] + 1)
        return self.create_job(media_id)

    def get_job(self, job_id):
        with self._lock:
            job = self.jobs.get(job_id)
            return dict(job) if job else None

    def start_attempt(self, job_id):
        with self._lock:
            self.jobs[job_id]["attempts"] += 1
            self.jobs[job_id].update(state="running", updated_at=time.time())
            return self.jobs[job_id]["attempts"]

    def finish_job(self, job_id, state):
        with self._lock:
            self.jobs[job_id].update(state=state, updated_at=time.time())


class PgStore:
    def __init__(self, dsn: str):
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
        # small per-process pools: the API, the worker and each test open one, and Postgres
        # allows 100 connections by default
        self.pool = ConnectionPool(dsn, kwargs={"row_factory": dict_row}, open=True,
                                   min_size=int(os.getenv("DB_POOL_MIN", "1")),
                                   max_size=int(os.getenv("DB_POOL_MAX", "5")))

    def close(self):
        self.pool.close()

    def init_schema(self):
        with self.pool.connection() as conn:
            # api and worker both start up; the advisory lock stops them running the DDL at the same time
            conn.execute("SELECT pg_advisory_lock(4201)")
            try:
                conn.execute(SCHEMA)
                for ws_id, verified in SEED_WORKSPACES:
                    conn.execute("INSERT INTO workspaces (id, verified) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                 (ws_id, verified))
                for user_id, ws_id, role in SEED_USERS:
                    conn.execute("INSERT INTO users (id, workspace_id, role) VALUES (%s, %s, %s) "
                                 "ON CONFLICT DO NOTHING", (user_id, ws_id, role))
            finally:
                conn.execute("SELECT pg_advisory_unlock(4201)")

    def _one(self, sql, params=()):
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchone()

    def _run(self, sql, params=()):
        with self.pool.connection() as conn:
            conn.execute(sql, params)

    def get_user(self, user_id):
        return self._one("SELECT u.id, u.workspace_id, u.role, w.verified FROM users u "
                         "JOIN workspaces w ON w.id = u.workspace_id WHERE u.id = %s", (user_id,))

    def workspace_verified(self, workspace_id):
        return self._one("SELECT verified FROM workspaces WHERE id = %s", (workspace_id,))["verified"]

    def create_media(self, workspace_id, doc):
        from psycopg.types.json import Json
        return self._one("INSERT INTO media (id, workspace_id, doc) VALUES (%s, %s, %s) "
                         "RETURNING id, workspace_id, doc, status, reasons", (new_id(), workspace_id, Json(doc)))

    def get_media(self, media_id):
        return self._one("SELECT id, workspace_id, doc, status, reasons FROM media WHERE id = %s", (media_id,))

    def set_media_status(self, media_id, status, reasons):
        from psycopg.types.json import Json
        self._run("UPDATE media SET status = %s, reasons = %s WHERE id = %s", (status, Json(list(reasons)), media_id))

    def update_media_doc(self, media_id, doc):
        from psycopg.types.json import Json
        self._run("UPDATE media SET doc = %s WHERE id = %s", (Json(doc), media_id))

    def decide_media(self, media_id, status, reasons) -> bool:
        from psycopg.types.json import Json
        row = self._one("UPDATE media SET status = %s, reasons = %s WHERE id = %s AND status = 'pending' "
                        "RETURNING id", (status, Json(list(reasons)), media_id))
        return row is not None

    def save_scores(self, media_id, frames) -> bool:
        from psycopg.types.json import Json
        row = self._one("INSERT INTO provider_results (media_id, frames) VALUES (%s, %s) "
                        "ON CONFLICT (media_id) DO NOTHING RETURNING media_id", (media_id, Json(list(frames))))
        return row is not None

    def get_scores(self, media_id):
        row = self._one("SELECT frames FROM provider_results WHERE media_id = %s", (media_id,))
        return row["frames"] if row else None

    def claim_job(self, job_id, lease_seconds):
        # FOR UPDATE makes a concurrent claim wait, then see the row as running and get nothing
        return self._one(
            "WITH prev AS (SELECT id, state FROM jobs WHERE id = %s FOR UPDATE) "
            "UPDATE jobs SET state = 'running', attempts = jobs.attempts + 1, updated_at = now(), "
            "    lease_until = now() + make_interval(secs => %s) "
            "FROM prev WHERE jobs.id = prev.id AND (prev.state = 'queued' OR "
            "    (prev.state = 'running' AND COALESCE(jobs.lease_until, '-infinity') < now())) "
            "RETURNING jobs.attempts AS attempt, prev.state = 'running' AS crashed, "
            "    jobs.provider_called_at IS NOT NULL AS provider_called",
            (job_id, lease_seconds))

    def extend_lease(self, job_id, lease_seconds) -> bool:
        row = self._one("UPDATE jobs SET lease_until = now() + make_interval(secs => %s), updated_at = now() "
                        "WHERE id = %s AND state = 'running' RETURNING id", (lease_seconds, job_id))
        return row is not None

    def await_callback(self, job_id) -> bool:
        """running -> awaiting_callback, unless the callback already arrived and finished the job."""
        row = self._one("UPDATE jobs SET state = 'awaiting_callback', updated_at = now() "
                        "WHERE id = %s AND state = 'running' RETURNING id", (job_id,))
        return row is not None

    def job_for_media(self, media_id):
        return self._one("SELECT id, media_id, state, attempts FROM jobs WHERE media_id = %s "
                         "ORDER BY created_at DESC LIMIT 1", (media_id,))

    def list_held(self, workspace_id):
        with self.pool.connection() as conn:
            return conn.execute("SELECT id, workspace_id, doc, status, reasons FROM media "
                                "WHERE workspace_id = %s AND status = 'held' ORDER BY created_at",
                                (workspace_id,)).fetchall()

    def create_job(self, media_id):
        return self._one("INSERT INTO jobs (id, media_id) VALUES (%s, %s) RETURNING id", (new_id(), media_id))["id"]

    def get_job(self, job_id):
        return self._one("SELECT id, media_id, state, attempts FROM jobs WHERE id = %s", (job_id,))

    def mark_enqueued(self, job_id):
        self._run("UPDATE jobs SET enqueued_at = now() WHERE id = %s", (job_id,))

    def mark_provider_called(self, job_id):
        self._run("UPDATE jobs SET provider_called_at = COALESCE(provider_called_at, now()) WHERE id = %s", (job_id,))

    def lost_jobs(self, older_than_seconds, stale_seconds, limit=100):
        """Jobs nothing will deliver: queued but never put on Redis, or running with a lease that ran
        out long ago (stale_seconds) and not put back on the queue since (Redis lost its data)."""
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT j.id, m.workspace_id FROM jobs j JOIN media m ON m.id = j.media_id WHERE "
                "(j.state = 'queued' AND j.enqueued_at IS NULL "
                " AND j.created_at <= now() - make_interval(secs => %s)) OR "
                "(j.state = 'running' AND j.lease_until < now() - make_interval(secs => %s) "
                " AND COALESCE(j.enqueued_at, '-infinity') < now() - make_interval(secs => %s)) "
                "ORDER BY j.created_at LIMIT %s",
                (older_than_seconds, stale_seconds, stale_seconds, limit)).fetchall()

    def stale_callbacks(self, older_than_seconds, limit=100):
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT id, media_id FROM jobs WHERE state = 'awaiting_callback' "
                "AND updated_at <= now() - make_interval(secs => %s) ORDER BY updated_at LIMIT %s",
                (older_than_seconds, limit)).fetchall()

    def expire_callback(self, job_id) -> bool:
        return self._one("UPDATE jobs SET state = 'failed', updated_at = now() "
                         "WHERE id = %s AND state = 'awaiting_callback' RETURNING id", (job_id,)) is not None

    _OUTAGE_HOLD_SQL = ("m.status = 'held' AND jsonb_array_length(m.reasons) > 0 AND NOT EXISTS ("
                        "SELECT 1 FROM jsonb_array_elements_text(m.reasons) r WHERE r NOT LIKE 'provider_unavailable:%%')")

    def outage_held(self, max_rescreens, limit=100):
        with self.pool.connection() as conn:
            # workspace by workspace in turn: the oldest of each, then the second oldest of each, ...
            rows = conn.execute(
                "SELECT id FROM (SELECT m.id, m.created_at, row_number() OVER "
                "    (PARTITION BY m.workspace_id ORDER BY m.created_at) AS turn "
                "  FROM media m WHERE " + self._OUTAGE_HOLD_SQL + " AND m.rescreens < %s "
                "  AND NOT EXISTS (SELECT 1 FROM provider_results p WHERE p.media_id = m.id)) held "
                "ORDER BY turn, created_at LIMIT %s", (max_rescreens, limit)).fetchall()
        return [r["id"] for r in rows]

    def refund_rescreen(self, media_id):
        self._run("UPDATE media SET rescreens = GREATEST(0, rescreens - 1) WHERE id = %s", (media_id,))

    def rescreen(self, media_id):
        """An outage hold back to pending with a new job, in one transaction. Returns the job id, or None
        if it is no longer an outage hold (a reviewer decided it, or another worker got there first)."""
        with self.pool.connection() as conn, conn.transaction():
            row = conn.execute("UPDATE media m SET status = 'pending', reasons = '[]', rescreens = rescreens + 1 "
                               "WHERE m.id = %s AND " + self._OUTAGE_HOLD_SQL + " RETURNING m.id",
                               (media_id,)).fetchone()
            if row is None:
                return None
            return conn.execute("INSERT INTO jobs (id, media_id) VALUES (%s, %s) RETURNING id",
                                (new_id(), media_id)).fetchone()["id"]

    def start_attempt(self, job_id):
        return self._one("UPDATE jobs SET attempts = attempts + 1, state = 'running', updated_at = now() "
                         "WHERE id = %s RETURNING attempts", (job_id,))["attempts"]

    def finish_job(self, job_id, state):
        self._run("UPDATE jobs SET state = %s, updated_at = now() WHERE id = %s", (state, job_id))
