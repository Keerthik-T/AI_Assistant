"""SQLite-backed persistent job queue and subprocess worker supervisor."""

import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Optional

from paths import data_dir

logger = logging.getLogger("furinaos")

VALID_JOB_STATES = frozenset(
    {
        "queued",
        "running",
        "waiting_confirmation",
        "succeeded",
        "failed",
        "cancelled",
    }
)


class JobStore:
    """Thread-safe SQLite store for background jobs (reminders, coding, maintenance)."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else (data_dir() / "jobs.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    grants_json TEXT NOT NULL,
                    log_text TEXT NOT NULL DEFAULT '',
                    schedule_cron TEXT NOT NULL DEFAULT '',
                    pid INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def create_job(
        self,
        kind: str,
        params: Optional[dict[str, Any]] = None,
        grants: Optional[list[str]] = None,
        user_id: str = "default",
        schedule_cron: str = "",
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (id, user_id, kind, params_json, state, grants_json, log_text, schedule_cron, pid, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'queued', ?, '', ?, 0, ?, ?)
                """,
                (
                    job_id,
                    user_id,
                    kind,
                    json.dumps(params or {}),
                    json.dumps(list(grants or [])),
                    schedule_cron,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return job_id

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "kind": row["kind"],
            "params": json.loads(row["params_json"]),
            "state": row["state"],
            "grants": json.loads(row["grants_json"]),
            "log": row["log_text"],
            "schedule_cron": row["schedule_cron"],
            "pid": row["pid"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_jobs(
        self, user_id: Optional[str] = None, state: Optional[str] = None
    ) -> list[dict[str, Any]]:
        clauses = []
        args: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            args.append(user_id)
        if state is not None:
            clauses.append("state = ?")
            args.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT id FROM jobs {where} ORDER BY created_at DESC", args
            ).fetchall()
        return [j for r in rows if (j := self.get_job(r["id"])) is not None]

    def update_state(
        self,
        job_id: str,
        state: str,
        append_log: str = "",
        pid: Optional[int] = None,
    ) -> None:
        if state not in VALID_JOB_STATES:
            raise ValueError(f"Invalid job state: {state!r}")
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT log_text, pid FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return
            new_log = row["log_text"]
            if append_log:
                new_log = f"{new_log}\n{append_log}".strip()
            new_pid = int(pid) if pid is not None else int(row["pid"])
            self._conn.execute(
                "UPDATE jobs SET state = ?, log_text = ?, pid = ?, updated_at = ? WHERE id = ?",
                (state, new_log, new_pid, now, job_id),
            )
            self._conn.commit()

    def recover_interrupted_jobs(self, requeue: bool = True) -> list[str]:
        """Recover jobs left in 'running' state after an unclean daemon exit."""
        target_state = "queued" if requeue else "failed"
        recovered: list[str] = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM jobs WHERE state = 'running'"
            ).fetchall()
            for row in rows:
                recovered.append(row["id"])
        for jid in recovered:
            self.update_state(
                jid,
                target_state,
                append_log=f"Recovered interrupted running job -> {target_state}",
                pid=0,
            )
        return recovered

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class JobRunner:
    """Spawns and supervises job worker subprocesses."""

    def __init__(self, store: JobStore, project_root_dir: Optional[Path] = None) -> None:
        self.store = store
        self.project_root_dir = Path(project_root_dir) if project_root_dir else Path(__file__).resolve().parent.parent

    def spawn_worker(self, job_id: str) -> subprocess.Popen:
        """Launch a separate Python subprocess to execute the job."""
        cmd = [
            sys.executable,
            "-m",
            "core.job_worker",
            "--db",
            str(self.store.db_path),
            "--job-id",
            job_id,
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.project_root_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.store.update_state(job_id, "running", pid=proc.pid)
        return proc

    def run_and_wait(self, job_id: str, timeout: float = 30.0) -> int:
        proc = self.spawn_worker(job_id)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.store.update_state(job_id, "failed", append_log="Worker timed out.", pid=0)
            return -1
