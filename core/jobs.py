"""SQLite-backed persistent job queue, atomic dispatcher, and subprocess worker supervisor."""

from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Optional

import psutil

from core.user_context import UserContext
from paths import data_dir

logger = logging.getLogger("furinaos")

VALID_JOB_STATES = frozenset(
    {
        "queued",
        "running",
        "waiting_confirmation",
        "waiting_approval",
        "succeeded",
        "partial",
        "failed",
        "cancelled",
        "skipped_offline",
    }
)

KIND_DEFAULT_TIMEOUTS = {
    "reminder": 15.0,
    "noop": 15.0,
    "index_project": 120.0,
    "maintenance": 300.0,
    "coding": 600.0,
}

IDEMPOTENT_KINDS = frozenset({"reminder", "noop", "index_project"})


def _kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    try:
        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for ch in children:
            try:
                ch.kill()
            except Exception:
                pass
        try:
            parent.kill()
        except Exception:
            pass
    except Exception:
        pass


def compute_next_run(
    schedule_cron: str = "",
    interval_seconds: float = 0.0,
    now: Optional[float] = None,
) -> Optional[float]:
    """Compute next run timestamp for interval or cron schedule, or None if one-shot."""
    base = time.time() if now is None else float(now)
    if interval_seconds and interval_seconds > 0:
        return base + float(interval_seconds)
    expr = (schedule_cron or "").strip()
    if not expr:
        return None
    if expr.startswith("@every ") or expr.startswith("interval:"):
        raw = expr.split(" ", 1)[1] if " " in expr else expr.split(":", 1)[1]
        raw = raw.strip().lower()
        mult = 1.0
        if raw.endswith("s"):
            raw = raw[:-1]
        elif raw.endswith("m"):
            raw = raw[:-1]
            mult = 60.0
        elif raw.endswith("h"):
            raw = raw[:-1]
            mult = 3600.0
        return base + float(raw) * mult

    parts = expr.split()
    if len(parts) != 5:
        return None
    # Simple 5-field cron matcher: minute hour dom month dow
    def _match(field: str, val: int) -> bool:
        if field == "*":
            return True
        for seg in field.split(","):
            if seg.startswith("*/"):
                step = int(seg[2:])
                if step > 0 and val % step == 0:
                    return True
            elif seg.isdigit() and int(seg) == val:
                return True
        return False

    dt = datetime.fromtimestamp(base).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(60 * 24 * 7):
        if (
            _match(parts[0], dt.minute)
            and _match(parts[1], dt.hour)
            and _match(parts[2], dt.day)
            and _match(parts[3], dt.month)
            and _match(parts[4], (dt.weekday() + 1) % 7)
        ):
            return dt.timestamp()
        dt += timedelta(minutes=1)
    return None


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
                    idempotent INTEGER NOT NULL DEFAULT 0,
                    next_run_at REAL NOT NULL DEFAULT 0.0,
                    interval_seconds REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "idempotent" not in cols:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN idempotent INTEGER NOT NULL DEFAULT 0")
            if "next_run_at" not in cols:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN next_run_at REAL NOT NULL DEFAULT 0.0")
            if "interval_seconds" not in cols:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN interval_seconds REAL NOT NULL DEFAULT 0.0")
            self._conn.commit()

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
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
            "idempotent": bool(row["idempotent"]),
            "next_run_at": float(row["next_run_at"] or 0.0),
            "interval_seconds": float(row["interval_seconds"] or 0.0),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_job(
        self,
        kind: str,
        params: Optional[dict[str, Any]] = None,
        grants: Optional[list[str]] = None,
        user_id: str = "default",
        schedule_cron: str = "",
        idempotent: Optional[bool] = None,
        next_run_at: float = 0.0,
        interval_seconds: float = 0.0,
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        is_idem = (kind in IDEMPOTENT_KINDS) if idempotent is None else bool(idempotent)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    id, user_id, kind, params_json, state, grants_json, log_text,
                    schedule_cron, pid, idempotent, next_run_at, interval_seconds,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'queued', ?, '', ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    user_id,
                    kind,
                    json.dumps(params or {}),
                    json.dumps(list(grants or [])),
                    schedule_cron,
                    1 if is_idem else 0,
                    float(next_run_at or 0.0),
                    float(interval_seconds or 0.0),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return job_id

    def get_job(self, job_id: str, user_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            if user_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND user_id = ?", (job_id, user_id)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
        return self._row_to_dict(row) if row is not None else None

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
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC", args
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def claim_next_job(self, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        """Atomically claim the next due queued job using BEGIN IMMEDIATE."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT id FROM jobs
                    WHERE state = 'queued' AND (next_run_at IS NULL OR next_run_at <= ?)
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (ts,),
                ).fetchone()
                if row is None:
                    self._conn.rollback()
                    return None
                jid = row["id"]
                cur = self._conn.execute(
                    "UPDATE jobs SET state = 'running', updated_at = ? WHERE id = ? AND state = 'queued'",
                    (ts, jid),
                )
                if cur.rowcount != 1:
                    self._conn.rollback()
                    return None
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_job(jid)

    def update_state(
        self,
        job_id: str,
        state: str,
        append_log: str = "",
        pid: Optional[int] = None,
        next_run_at: Optional[float] = None,
    ) -> None:
        if state not in VALID_JOB_STATES:
            raise ValueError(f"Invalid job state: {state!r}")
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT log_text, pid, next_run_at FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return
            new_log = row["log_text"]
            if append_log:
                new_log = f"{new_log}\n{append_log}".strip()
            new_pid = int(pid) if pid is not None else int(row["pid"])
            new_next = float(next_run_at) if next_run_at is not None else float(row["next_run_at"] or 0.0)
            self._conn.execute(
                "UPDATE jobs SET state = ?, log_text = ?, pid = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
                (state, new_log, new_pid, new_next, now, job_id),
            )
            self._conn.commit()

    def update_params(self, job_id: str, extra: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT params_json FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return
            params = json.loads(row["params_json"])
            params.update(extra)
            self._conn.execute(
                "UPDATE jobs SET params_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(params), now, job_id),
            )
            self._conn.commit()

    def cancel_job(self, job_id: str, user_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        job = self.get_job(job_id, user_id=user_id)
        if job is None:
            return None
        if job["state"] in ("succeeded", "partial", "failed", "cancelled", "skipped_offline"):
            return job
        if job["pid"] > 0:
            _kill_process_tree(job["pid"])
        self.update_state(job_id, "cancelled", append_log="Cancelled by user.", pid=0)
        return self.get_job(job_id, user_id=user_id)

    def recover_interrupted_jobs(self, requeue: bool = True) -> list[str]:
        """Recover jobs left in 'running' state after an unclean daemon exit."""
        recovered: list[str] = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, idempotent FROM jobs WHERE state = 'running'"
            ).fetchall()
            items = [(row["id"], bool(row["idempotent"])) for row in rows]
        for jid, is_idem in items:
            recovered.append(jid)
            if requeue and is_idem:
                self.update_state(
                    jid,
                    "queued",
                    append_log="Recovered interrupted idempotent job -> queued",
                    pid=0,
                )
            else:
                self.update_state(
                    jid,
                    "failed",
                    append_log="Recovered interrupted non-idempotent job -> failed (worktree preserved if applicable)",
                    pid=0,
                )
        return recovered

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class JobRunner:
    """Spawns and supervises job worker subprocesses with per-job log files."""

    def __init__(
        self,
        store: JobStore,
        project_root_dir: Optional[Path] = None,
        data_root: Optional[Path] = None,
    ) -> None:
        self.store = store
        self.project_root_dir = (
            Path(project_root_dir)
            if project_root_dir
            else Path(__file__).resolve().parent.parent
        )
        self.data_root = (
            Path(data_root).resolve()
            if data_root is not None
            else self.store.db_path.parent.resolve()
        )

    def job_dir(self, job: dict[str, Any]) -> Path:
        ctx = UserContext(user_id=job.get("user_id", "default"), base_dir=self.data_root)
        jdir = ctx.root / "jobs" / job["id"]
        jdir.mkdir(parents=True, exist_ok=True)
        return jdir

    def run_and_wait(self, job_id: str, timeout: Optional[float] = None) -> int:
        job = self.store.get_job(job_id)
        if job is None:
            return 1
        eff_timeout = (
            float(timeout)
            if timeout is not None
            else KIND_DEFAULT_TIMEOUTS.get(job["kind"], 60.0)
        )
        jdir = self.job_dir(job)
        stdout_path = jdir / "stdout.log"
        stderr_path = jdir / "stderr.log"
        cmd = [
            sys.executable,
            "-m",
            "core.job_worker",
            "--db",
            str(self.store.db_path),
            "--job-id",
            job_id,
        ]
        with open(stdout_path, "ab") as out_f, open(stderr_path, "ab") as err_f:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.project_root_dir),
                stdout=out_f,
                stderr=err_f,
            )
            self.store.update_state(job_id, "running", pid=proc.pid)
            try:
                return proc.wait(timeout=eff_timeout)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc.pid)
                proc.wait()
                self.store.update_state(
                    job_id, "failed", append_log=f"Worker timed out after {eff_timeout}s.", pid=0
                )
                return -1


class JobService:
    """Background dispatcher claiming queued jobs and enforcing max concurrency."""

    def __init__(
        self,
        store: JobStore,
        runner: JobRunner,
        on_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
        max_concurrency: int = 2,
        poll_interval: float = 0.25,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self.store = store
        self.runner = runner
        self.on_event = on_event
        self.max_concurrency = max(1, int(max_concurrency))
        self.poll_interval = float(poll_interval)
        self.stop_event = stop_event or threading.Event()
        self._active_lock = threading.Lock()
        self._active_count = 0
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.store.recover_interrupted_jobs(requeue=True)
        self._thread = threading.Thread(
            target=self._dispatch_loop, name="furinaos-job-dispatcher", daemon=True
        )
        self._thread.start()

    def _emit_job_event(self, ev_type: str, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(ev_type, payload)
            except Exception:
                logger.exception("JobService event callback failed for %s", ev_type)

    def _run_job_thread(self, job: dict[str, Any]) -> None:
        jid = job["id"]
        uid = job["user_id"]
        try:
            self._emit_job_event(
                "job_update", {"job_id": jid, "user_id": uid, "state": "running", "kind": job["kind"]}
            )
            self.runner.run_and_wait(jid)
            updated = self.store.get_job(jid)
            if updated is not None:
                up_params = updated.get("params") or {}
                if up_params.get("pending_approval") and updated["state"] == "running":
                    patch_path = up_params.get("patch_path", "")
                    patch_preview = ""
                    if patch_path and Path(patch_path).exists():
                        lines = Path(patch_path).read_text(encoding="utf-8", errors="replace").splitlines()
                        patch_preview = "\n".join(lines[:200])
                    ev_payload: dict[str, Any] = {
                        "job_id": jid,
                        "user_id": uid,
                        "state": "waiting_approval",
                        "kind": updated["kind"],
                        "diffstat": up_params.get("diffstat", ""),
                        "patch_preview": patch_preview,
                    }
                    # Commit waiting_approval to DB first, then emit job_update event
                    self.store.update_state(
                        jid,
                        "waiting_approval",
                        append_log=f"Coding diff ready for approval ({up_params.get('branch', '')}).",
                        pid=0,
                    )
                    self._emit_job_event("job_update", ev_payload)
                    updated = self.store.get_job(jid)
                else:
                    ev_payload = {
                        "job_id": jid,
                        "user_id": uid,
                        "state": updated["state"],
                        "kind": updated["kind"],
                    }
                    self._emit_job_event("job_update", ev_payload)
                if updated["kind"] == "reminder" and updated["state"] == "succeeded":
                    self._emit_job_event(
                        "reminder_due",
                        {
                            "user_id": uid,
                            "message": str((updated.get("params") or {}).get("message", "")),
                            "job_id": jid,
                        },
                    )
                if updated["state"] == "succeeded" and (
                    updated.get("schedule_cron") or updated.get("interval_seconds", 0) > 0
                ):
                    nxt = compute_next_run(
                        schedule_cron=updated.get("schedule_cron", ""),
                        interval_seconds=updated.get("interval_seconds", 0.0),
                    )
                    if nxt is not None:
                        self.store.create_job(
                            kind=updated["kind"],
                            params=updated["params"],
                            grants=updated["grants"],
                            user_id=uid,
                            schedule_cron=updated.get("schedule_cron", ""),
                            idempotent=updated.get("idempotent"),
                            next_run_at=nxt,
                            interval_seconds=updated.get("interval_seconds", 0.0),
                        )
        finally:
            with self._active_lock:
                self._active_count -= 1

    def _dispatch_loop(self) -> None:
        while not self.stop_event.is_set():
            with self._active_lock:
                slots = self.max_concurrency - self._active_count
            if slots > 0:
                job = self.store.claim_next_job()
                if job is not None:
                    with self._active_lock:
                        self._active_count += 1
                    threading.Thread(
                        target=self._run_job_thread, args=(job,), daemon=True
                    ).start()
                    continue
            self.stop_event.wait(self.poll_interval)
