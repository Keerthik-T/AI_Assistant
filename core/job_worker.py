"""Subprocess job worker entrypoint (`python -m core.job_worker`)."""

import argparse
import sys

from core.jobs import JobStore


def execute_job(store: JobStore, job_id: str) -> int:
    job = store.get_job(job_id)
    if job is None:
        return 1
    store.update_state(job_id, "running", append_log=f"Worker started for kind={job['kind']}")
    try:
        kind = job["kind"]
        params = job["params"]
        if kind == "reminder":
            msg = str(params.get("message", ""))
            store.update_state(job_id, "succeeded", append_log=f"Reminder triggered: {msg}", pid=0)
            return 0
        if kind == "noop":
            store.update_state(job_id, "succeeded", append_log="Noop job completed.", pid=0)
            return 0
        if kind == "maintenance":
            from core.maintenance import run_maintenance_digest

            project_path = params.get("project_path", "")
            test_cmd = params.get("test_command", "")
            digest_dir = params.get("digest_dir")
            out = run_maintenance_digest(
                project_name=str(params.get("project_name", "project")),
                project_path=project_path,
                test_command=test_cmd,
                digest_dir=digest_dir,
            )
            store.update_state(job_id, "succeeded", append_log=f"Digest written: {out}", pid=0)
            return 0
        store.update_state(job_id, "failed", append_log=f"Unknown job kind: {kind}", pid=0)
        return 1
    except Exception as e:
        store.update_state(job_id, "failed", append_log=f"Worker error: {e}", pid=0)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args(argv)
    store = JobStore(db_path=args.db)
    try:
        return execute_job(store, args.job_id)
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
