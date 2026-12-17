from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import Job, JobStatus, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    priority INTEGER NOT NULL DEFAULT 0,
    progress REAL NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    result TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 1,
    worker_id TEXT,
    lease_token TEXT,
    scope_key TEXT,
    request_fingerprint TEXT,
    resource TEXT NOT NULL DEFAULT 'cpu',
    depends_on TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    heartbeat_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim
    ON jobs(status, priority DESC, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS resource_leases (
    name TEXT PRIMARY KEY,
    job_id TEXT,
    owner TEXT NOT NULL,
    acquired_at TEXT NOT NULL
);
"""

TERMINAL: set[JobStatus] = {"succeeded", "failed", "cancelled"}

# GPU-resident job types. Everything else is CPU work and may run alongside an
# API-side local-LLM call; the set stays conservative (Fake renders included)
# so a project switching engines cannot accidentally double-occupy VRAM.
GPU_JOB_TYPES = {
    "stem.render",
    "stem.render.breeze",
    "reference.design",
    "reference.design.breeze",
    "stem.extract",
}
API_LEASE_TTL = timedelta(minutes=15)


class JobConflict(Exception):
    """An active job already covers this scope with different inputs."""

    def __init__(self, existing_id: str, message: str) -> None:
        super().__init__(message)
        self.existing_id = existing_id


class ResourceBusy(Exception):
    """A cross-process resource (for example the GPU) is already in use."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _fingerprint(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _auto_scope_key(job_type: str, payload: dict[str, Any]) -> str | None:
    project_id = payload.get("project_id")
    if not project_id:
        return None
    if payload.get("stem_id"):
        part = f"stem:{payload['stem_id']}"
    elif payload.get("speaker"):
        part = f"speaker:{payload['speaker']}"
    elif job_type == "mix.preview_scene" and payload.get("scene") is not None:
        part = f"scene:{payload['scene']}"
    else:
        part = "project"
    return f"{job_type}:{project_id}:{part}"


def _job_resource(job_type: str, payload: dict[str, Any]) -> str:
    if job_type in GPU_JOB_TYPES:
        # Suno extraction downloads a clip (no local GPU); Demucs does use it,
        # so only skip GPU for the remote-stem method.
        if job_type == "stem.extract" and payload.get("method") == "suno":
            return "cpu"
        return "gpu"
    return "cpu"


class JobQueue:
    """SQLite-backed job queue shared by the API and the worker process.

    A single connection guarded by a re-entrant lock is enough for one local
    user. WAL mode keeps the API responsive while the worker writes progress.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), timeout=30, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)
        # Additive migrations for databases created before lease fencing and
        # scoped jobs. Existing rows default to CPU with no scope.
        columns = {
            str(row[1]) for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        for name, definition in (
            ("lease_token", "TEXT"),
            ("scope_key", "TEXT"),
            ("request_fingerprint", "TEXT"),
            ("resource", "TEXT NOT NULL DEFAULT 'cpu'"),
            ("depends_on", "TEXT"),
        ):
            if name not in columns:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        self._conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active_scope
            ON jobs(scope_key)
            WHERE scope_key IS NOT NULL AND status IN ('queued', 'running')
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ write

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any] | None = None,
        *,
        priority: int = 0,
        max_attempts: int = 1,
        job_id: str | None = None,
        depends_on: list[str] | None = None,
        scope_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> Job:
        body = payload or {}
        job_id = job_id or uuid.uuid4().hex
        created = utcnow()
        scope = _auto_scope_key(job_type, body) if scope_key is None else scope_key
        fingerprint = request_fingerprint or _fingerprint(body)
        resource = _job_resource(job_type, body)
        dependencies = [str(item) for item in (depends_on or []) if item]
        existing_id: str | None = None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if scope is not None:
                    row = self._conn.execute(
                        """
                        SELECT id, request_fingerprint FROM jobs
                        WHERE scope_key = ? AND status IN ('queued', 'running')
                        LIMIT 1
                        """,
                        (scope,),
                    ).fetchone()
                    if row is not None:
                        self._conn.rollback()
                        if row["request_fingerprint"] == fingerprint:
                            existing_id = str(row["id"])
                        else:
                            raise JobConflict(
                                str(row["id"]),
                                f"a different {job_type} job is already queued or running",
                            )
                    else:
                        self._insert_job(
                            job_id, job_type, body, priority, max_attempts,
                            created, scope, fingerprint, resource, dependencies,
                        )
                        self._conn.commit()
                else:
                    self._insert_job(
                        job_id, job_type, body, priority, max_attempts,
                        created, scope, fingerprint, resource, dependencies,
                    )
                    self._conn.commit()
            except JobConflict:
                raise
            except sqlite3.IntegrityError:
                self._conn.rollback()
                if scope is None:
                    raise
                row = self._conn.execute(
                    """
                    SELECT id, request_fingerprint FROM jobs
                    WHERE scope_key = ? AND status IN ('queued', 'running')
                    LIMIT 1
                    """,
                    (scope,),
                ).fetchone()
                if row is None or row["request_fingerprint"] != fingerprint:
                    if row is None:
                        raise
                    raise JobConflict(
                        str(row["id"]),
                        f"a different {job_type} job is already queued or running",
                    ) from None
                existing_id = str(row["id"])
            except Exception:
                self._conn.rollback()
                raise
        return self.get(existing_id or job_id)

    def _insert_job(
        self,
        job_id: str,
        job_type: str,
        payload: dict[str, Any],
        priority: int,
        max_attempts: int,
        created: datetime,
        scope: str | None,
        fingerprint: str,
        resource: str,
        depends_on: list[str],
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO jobs (
                id, type, payload, status, priority, max_attempts, created_at,
                scope_key, request_fingerprint, resource, depends_on
            )
            VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                job_type,
                json.dumps(payload, ensure_ascii=False),
                priority,
                max(1, max_attempts),
                _iso(created),
                scope,
                fingerprint,
                resource,
                json.dumps(depends_on) if depends_on else None,
            ),
        )

    @staticmethod
    def _lease_clause(lease_token: str | None) -> tuple[str, tuple[Any, ...]]:
        if lease_token is None:
            return " AND lease_token IS NULL", ()
        return " AND lease_token = ?", (lease_token,)

    def claim(self, worker_id: str) -> Job | None:
        now = utcnow()
        now_iso = _iso(now)
        lease_token = uuid.uuid4().hex
        chosen: str | None = None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'queued'
                    ORDER BY priority DESC, created_at ASC
                    """
                ).fetchall()
                for row in rows:
                    depends = json.loads(row["depends_on"] or "[]")
                    if depends:
                        placeholders = ",".join("?" for _ in depends)
                        dep_rows = self._conn.execute(
                            f"SELECT id, status FROM jobs WHERE id IN ({placeholders})",
                            tuple(depends),
                        ).fetchall()
                        statuses = {str(item["id"]): str(item["status"]) for item in dep_rows}
                        blocked = [
                            dep
                            for dep in depends
                            if dep not in statuses
                            or statuses[dep] in {"failed", "cancelled"}
                        ]
                        if blocked:
                            self._conn.execute(
                                """
                                UPDATE jobs
                                SET status = 'failed', error = ?, finished_at = ?,
                                    heartbeat_at = ?, worker_id = NULL,
                                    lease_token = NULL, message = 'dependency failed'
                                WHERE id = ? AND status = 'queued'
                                """,
                                (
                                    f"dependency failed or missing: {', '.join(blocked)}",
                                    now_iso,
                                    now_iso,
                                    row["id"],
                                ),
                            )
                            self._release_lease_locked(str(row["id"]))
                            continue
                        if any(statuses.get(dep) != "succeeded" for dep in depends):
                            continue
                    if row["resource"] == "gpu":
                        lease = self._conn.execute(
                            "SELECT * FROM resource_leases WHERE name = 'gpu'"
                        ).fetchone()
                        if lease is not None:
                            acquired = _parse(lease["acquired_at"])
                            stale_api_lease = (
                                lease["job_id"] is None
                                and (acquired is None or utcnow() - acquired >= API_LEASE_TTL)
                            )
                            if not stale_api_lease:
                                continue
                            self._conn.execute(
                                "DELETE FROM resource_leases WHERE name = 'gpu' AND job_id IS NULL"
                            )
                    self._conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'running',
                            worker_id = ?,
                            lease_token = ?,
                            started_at = ?,
                            heartbeat_at = ?,
                            progress = 0,
                            message = '',
                            result = NULL,
                            error = NULL,
                            cancel_requested = 0,
                            attempts = attempts + 1
                        WHERE id = ? AND status = 'queued'
                        """,
                        (worker_id, lease_token, now_iso, now_iso, row["id"]),
                    )
                    if row["resource"] == "gpu":
                        self._conn.execute(
                            """
                            INSERT INTO resource_leases (name, job_id, owner, acquired_at)
                            VALUES ('gpu', ?, ?, ?)
                            """,
                            (row["id"], worker_id, now_iso),
                        )
                    chosen = str(row["id"])
                    break
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get(chosen) if chosen is not None else None

    def _release_lease_locked(self, job_id: str) -> None:
        self._conn.execute("DELETE FROM resource_leases WHERE job_id = ?", (job_id,))

    def heartbeat(self, job_id: str, lease_token: str | None = None) -> bool:
        clause, params = self._lease_clause(lease_token)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE jobs SET heartbeat_at = ? WHERE id = ? AND status = 'running'"
                + clause,
                (_iso(utcnow()), job_id, *params),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def progress(
        self,
        job_id: str,
        progress: float,
        message: str = "",
        lease_token: str | None = None,
    ) -> bool:
        value = max(0.0, min(1.0, float(progress)))
        clause, params = self._lease_clause(lease_token)
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE jobs
                SET progress = ?, message = ?, heartbeat_at = ?
                WHERE id = ? AND status = 'running'
                """
                + clause,
                (value, message, _iso(utcnow()), job_id, *params),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def complete(
        self,
        job_id: str,
        result: dict[str, Any] | None = None,
        lease_token: str | None = None,
    ) -> Job:
        now = utcnow()
        clause, params = self._lease_clause(lease_token)
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE jobs
                SET status = 'succeeded', progress = 1, result = ?,
                    error = NULL, finished_at = ?, heartbeat_at = ?
                WHERE id = ? AND status = 'running'
                """
                + clause,
                (
                    json.dumps(result or {}, ensure_ascii=False),
                    _iso(now),
                    _iso(now),
                    job_id,
                    *params,
                ),
            )
            if cursor.rowcount > 0:
                self._release_lease_locked(job_id)
            self._conn.commit()
        return self.get(job_id)

    def fail(
        self,
        job_id: str,
        error: str,
        *,
        retryable: bool = True,
        lease_token: str | None = None,
    ) -> Job:
        now = utcnow()
        clause, params = self._lease_clause(lease_token)
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts, max_attempts, status FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job {job_id}")
            # Only the worker holding this execution's lease may move it.
            if row["status"] != "running":
                return self.get(job_id)
            owned = self._conn.execute(
                "SELECT 1 FROM jobs WHERE id = ? AND status = 'running'" + clause,
                (job_id, *params),
            ).fetchone()
            if owned is None:
                return self.get(job_id)
            if retryable and row["attempts"] < row["max_attempts"]:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'queued', worker_id = NULL, lease_token = NULL,
                        started_at = NULL, heartbeat_at = NULL, progress = 0,
                        error = ?
                    WHERE id = ?
                    """,
                    (error, job_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed', error = ?, finished_at = ?,
                        heartbeat_at = ?, worker_id = NULL, lease_token = NULL
                    WHERE id = ?
                    """,
                    (error, _iso(now), _iso(now), job_id),
                )
            self._release_lease_locked(job_id)
            self._conn.commit()
        return self.get(job_id)

    def mark_cancelled(self, job_id: str, lease_token: str | None = None) -> Job:
        now = utcnow()
        clause, params = self._lease_clause(lease_token)
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE jobs
                SET status = 'cancelled', finished_at = ?, heartbeat_at = ?,
                    worker_id = NULL, lease_token = NULL
                WHERE id = ? AND status NOT IN ('succeeded', 'failed', 'cancelled')
                """
                + clause,
                (_iso(now), _iso(now), job_id, *params),
            )
            if cursor.rowcount > 0:
                self._release_lease_locked(job_id)
            self._conn.commit()
        return self.get(job_id)

    def cancel(self, job_id: str) -> Job:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job {job_id}")
            if row["status"] == "queued":
                return self.mark_cancelled(job_id)
            if row["status"] == "running":
                self._conn.execute(
                    "UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,)
                )
                self._conn.commit()
        return self.get(job_id)

    def recover_stale(self, older_than_s: float = 300) -> int:
        """Requeue or terminally close jobs whose lease expired.

        Recovery runs inside one immediate transaction and re-checks the
        heartbeat before touching a row, so a heartbeat racing the pass keeps
        its lease. A cancel request survives recovery, and a job that has used
        all of its attempts fails instead of being requeued forever.
        """
        cutoff = utcnow() - timedelta(seconds=older_than_s)
        recovered = 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT id, started_at, heartbeat_at, cancel_requested,
                           attempts, max_attempts
                    FROM jobs WHERE status = 'running'
                    """
                ).fetchall()
                for row in rows:
                    stamp = _parse(row["heartbeat_at"] or row["started_at"])
                    if stamp is not None and stamp >= cutoff:
                        continue
                    job_id = row["id"]
                    if row["cancel_requested"]:
                        self._conn.execute(
                            """
                            UPDATE jobs
                            SET status = 'cancelled', worker_id = NULL,
                                lease_token = NULL, finished_at = ?,
                                heartbeat_at = ?, message = 'cancelled after stale lease'
                            WHERE id = ? AND status = 'running'
                            """,
                            (_iso(utcnow()), _iso(utcnow()), job_id),
                        )
                    elif int(row["attempts"]) >= int(row["max_attempts"]):
                        self._conn.execute(
                            """
                            UPDATE jobs
                            SET status = 'failed', worker_id = NULL,
                                lease_token = NULL, finished_at = ?,
                                heartbeat_at = ?,
                                error = 'lease expired after the final attempt'
                            WHERE id = ? AND status = 'running'
                            """,
                            (_iso(utcnow()), _iso(utcnow()), job_id),
                        )
                    else:
                        self._conn.execute(
                            """
                            UPDATE jobs
                            SET status = 'queued', worker_id = NULL,
                                lease_token = NULL, started_at = NULL,
                                heartbeat_at = NULL, progress = 0,
                                message = 'recovered after stale lease'
                            WHERE id = ? AND status = 'running'
                            """,
                            (job_id,),
                        )
                    self._release_lease_locked(job_id)
                    recovered += 1
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return recovered

    # ------------------------------------------------------------------- read

    def get(self, job_id: str) -> Job:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"unknown job {job_id}")
        return self._to_job(row)

    def find(self, job_id: str) -> Job | None:
        try:
            return self.get(job_id)
        except KeyError:
            return None

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def list_jobs(
        self, status: JobStatus | None = None, limit: int = 50
    ) -> list[Job]:
        sql = "SELECT * FROM jobs"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(500, limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._to_job(row) for row in rows]

    def list_project_jobs(self, project_id: str, limit: int = 50) -> list[Job]:
        """Newest jobs for one project, filtered in SQL before applying limit."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE json_extract(payload, '$.project_id') = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (project_id, max(1, min(200, limit))),
            ).fetchall()
        return [self._to_job(row) for row in rows]

    def has_active_jobs(self, project_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE status IN ('queued', 'running')
                  AND json_extract(payload, '$.project_id') = ?
                LIMIT 1
                """,
                (project_id,),
            ).fetchone()
        return row is not None

    def active_project_jobs(
        self,
        project_id: str,
        job_type: str | None = None,
        *,
        stem_id: str | None = None,
        speaker: str | None = None,
    ) -> list[Job]:
        """All queued/running jobs for a project, optionally narrowed."""
        sql = """
            SELECT * FROM jobs
            WHERE status IN ('queued', 'running')
              AND json_extract(payload, '$.project_id') = ?
        """
        params: list[Any] = [project_id]
        if job_type is not None:
            sql += " AND type = ?"
            params.append(job_type)
        if stem_id is not None:
            sql += " AND json_extract(payload, '$.stem_id') = ?"
            params.append(stem_id)
        if speaker is not None:
            sql += " AND json_extract(payload, '$.speaker') = ?"
            params.append(speaker)
        sql += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._to_job(row) for row in rows]

    def has_active_gpu_jobs(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE status IN ('queued', 'running') AND resource = 'gpu'
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def acquire_gpu_lease(self, owner: str) -> None:
        """Reserve the GPU for an API-side local-LLM call.

        Fails if a GPU job is queued/running or a worker holds the GPU lease.
        An API lease left behind by a crashed process expires after
        ``API_LEASE_TTL`` and is reclaimed on the next acquisition/claim.
        """
        now = utcnow()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                lease = self._conn.execute(
                    "SELECT * FROM resource_leases WHERE name = 'gpu'"
                ).fetchone()
                if lease is not None:
                    acquired = _parse(lease["acquired_at"])
                    stale_api = (
                        lease["job_id"] is None
                        and (acquired is None or now - acquired >= API_LEASE_TTL)
                    )
                    if not stale_api:
                        raise ResourceBusy("GPU is in use")
                    self._conn.execute(
                        "DELETE FROM resource_leases WHERE name = 'gpu' AND job_id IS NULL"
                    )
                active = self._conn.execute(
                    """
                    SELECT 1 FROM jobs
                    WHERE status IN ('queued', 'running') AND resource = 'gpu'
                    LIMIT 1
                    """
                ).fetchone()
                if active is not None:
                    raise ResourceBusy("a GPU job is queued or running")
                self._conn.execute(
                    """
                    INSERT INTO resource_leases (name, job_id, owner, acquired_at)
                    VALUES ('gpu', NULL, ?, ?)
                    """,
                    (owner, _iso(now)),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def release_gpu_lease(self, owner: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                DELETE FROM resource_leases
                WHERE name = 'gpu' AND job_id IS NULL AND owner = ?
                """,
                (owner,),
            )
            self._conn.commit()

    @contextmanager
    def gpu_lease(self, owner: str) -> Iterator[None]:
        token = f"{owner}:{uuid.uuid4().hex}"
        self.acquire_gpu_lease(token)
        try:
            yield
        finally:
            self.release_gpu_lease(token)

    def stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
            ).fetchall()
        counts = {status: 0 for status in ("queued", "running", "succeeded", "failed", "cancelled")}
        counts.update({str(row["status"]): int(row["n"]) for row in rows})
        return counts

    def _to_job(self, row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            type=row["type"],
            payload=json.loads(row["payload"]),
            status=row["status"],
            priority=row["priority"],
            resource=row["resource"] or "cpu",
            depends_on=json.loads(row["depends_on"]) if row["depends_on"] else [],
            progress=row["progress"],
            message=row["message"],
            result=json.loads(row["result"]) if row["result"] else None,
            error=row["error"],
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            worker_id=row["worker_id"],
            lease_token=row["lease_token"],
            cancel_requested=bool(row["cancel_requested"]),
            created_at=_parse(row["created_at"]),
            started_at=_parse(row["started_at"]),
            finished_at=_parse(row["finished_at"]),
        )


def enqueue_vocal_extraction(
    queue: JobQueue,
    project_id: str,
    stem_id: str,
    take_id: str,
    *,
    method: str = "demucs",
    align: bool = True,
) -> Job:
    """Queue a ``stem.extract`` job; shared by the API and the render handler."""
    return queue.enqueue(
        "stem.extract",
        {
            "project_id": project_id,
            "stem_id": stem_id,
            "take_id": take_id,
            "method": method,
            "align": align,
        },
        priority=10,
    )
