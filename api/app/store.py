"""Storage. PgStore is what runs in docker compose. MemoryStore lets the rule and handler
tests run in milliseconds without a database; the same tests also run against Postgres (STORE=pg).

What the fixed handler relies on:
  claim_job     atomic: only one runner gets a queued job, or a running job whose lease has expired
  extend_lease  the worker's heartbeat keeps a long job's lease from expiring while it still runs
  save_scores   the first provider result for a media item wins; later ones are ignored
  decide_media  only changes media that is still pending, so a human decision is never overwritten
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
CREATE INDEX IF NOT EXISTS media_held_idx ON media (workspace_id) WHERE status = 'held';
CREATE INDEX IF NOT EXISTS jobs_media_idx ON jobs (media_id);
"""


def new_id() -> str:
    return uuid.uuid4().hex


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
        media = {"id": new_id(), "workspace_id": workspace_id, "doc": doc, "status": "pending", "reasons": []}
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
            job.update(state="running", attempts=job["attempts"] + 1, lease_until=now + lease_seconds)
            return {"attempt": job["attempts"], "crashed": expired}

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
            job["state"] = "awaiting_callback"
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
        job = {"id": new_id(), "media_id": media_id, "state": "queued", "attempts": 0}
        with self._lock:
            self.jobs[job["id"]] = job
        return job["id"]

    def get_job(self, job_id):
        with self._lock:
            job = self.jobs.get(job_id)
            return dict(job) if job else None

    def start_attempt(self, job_id):
        with self._lock:
            self.jobs[job_id]["attempts"] += 1
            self.jobs[job_id]["state"] = "running"
            return self.jobs[job_id]["attempts"]

    def finish_job(self, job_id, state):
        with self._lock:
            self.jobs[job_id]["state"] = state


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
            "RETURNING jobs.attempts AS attempt, prev.state = 'running' AS crashed",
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

    def start_attempt(self, job_id):
        return self._one("UPDATE jobs SET attempts = attempts + 1, state = 'running', updated_at = now() "
                         "WHERE id = %s RETURNING attempts", (job_id,))["attempts"]

    def finish_job(self, job_id, state):
        self._run("UPDATE jobs SET state = %s, updated_at = now() WHERE id = %s", (state, job_id))
