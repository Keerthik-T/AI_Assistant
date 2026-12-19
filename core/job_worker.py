"""Subprocess job worker entrypoint (`python -m core.job_worker`)."""

import argparse
import sys

from core.jobs import JobStore
from policy import PermissionPolicy
from tool_registry import ToolSpec


def _check_exec_grant(test_cmd: str, grants: list[str]) -> bool:
    if not (test_cmd or "").strip():
        return True
    policy = PermissionPolicy()
    spec = ToolSpec(name="execute", risk="DESTRUCTIVE", non_user_allowed=True)
    return policy.decide(spec, {"command": test_cmd}, origin="job", grants=grants) == "ALLOW"


def execute_job(store: JobStore, job_id: str) -> int:
    job = store.get_job(job_id)
    if job is None:
        return 1
    store.update_state(job_id, "running", append_log=f"Worker started for kind={job['kind']}")
    try:
        kind = job["kind"]
        params = job["params"] or {}
        grants = list(job.get("grants") or [])

        if kind == "reminder":
            msg = str(params.get("message", ""))
            store.update_state(job_id, "succeeded", append_log=f"Reminder triggered: {msg}", pid=0)
            return 0

        if kind == "noop":
            emit_bytes = int(params.get("emit_bytes", 0) or 0)
            if emit_bytes > 0:
                sys.stdout.write("x" * emit_bytes)
                sys.stdout.flush()
            store.update_state(job_id, "succeeded", append_log="Noop job completed.", pid=0)
            return 0

        if kind == "index_project":
            from core.projects import CodeIndexer, ProjectRegistry

            proj_name = str(params.get("project_name", ""))
            proj_path = str(params.get("project_path", ""))
            if not proj_path and proj_name:
                spec = ProjectRegistry().get(proj_name)
                if spec is None:
                    store.update_state(job_id, "failed", append_log=f"Unknown project: {proj_name}", pid=0)
                    return 1
                proj_path = spec.path
            count = CodeIndexer().index_project(proj_name or "project", proj_path)
            store.update_state(job_id, "succeeded", append_log=f"Indexed {count} files.", pid=0)
            return 0

        if kind == "maintenance":
            from core.maintenance import run_maintenance_digest

            project_path = str(params.get("project_path", ""))
            test_cmd = str(params.get("test_command", ""))
            if test_cmd and not _check_exec_grant(test_cmd, grants):
                store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Denied: missing exec: grant for test_command '{test_cmd}'.",
                    pid=0,
                )
                return 1
            digest_dir = params.get("digest_dir")
            out = run_maintenance_digest(
                project_name=str(params.get("project_name", "project")),
                project_path=project_path,
                test_command=test_cmd,
                digest_dir=digest_dir,
            )
            store.update_state(job_id, "succeeded", append_log=f"Digest written: {out}", pid=0)
            return 0

        if kind == "coding":
            from core.coding_agent import run_coding_job
            from core.projects import ProjectRegistry, ProjectSpec

            proj_name = str(params.get("project_name", ""))
            spec = ProjectRegistry().get(proj_name) if proj_name else None
            if spec is None:
                spec = ProjectSpec(
                    name=proj_name or "project",
                    path=str(params.get("project_path", "")),
                    test_command=str(params.get("test_command", "")),
                )
            if spec.test_command and not _check_exec_grant(spec.test_command, grants):
                store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Denied: missing exec: grant for test_command '{spec.test_command}'.",
                    pid=0,
                )
                return 1
            res = run_coding_job(
                spec,
                task=str(params.get("task", "")),
                grants=grants,
                job_id=job_id,
                user_id=job["user_id"],
            )
            store.update_state(job_id, "succeeded", append_log=f"Coding job finished: {res}", pid=0)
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
