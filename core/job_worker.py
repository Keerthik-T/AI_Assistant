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

        if kind == "consolidate":
            from conversation_store import ConversationStore
            from core.user_context import UserContext
            from core.user_profile import UserProfileStore

            user_id = str(job.get("user_id") or "default")
            ctx = UserContext(user_id, base_dir=store.db_path.parent)
            cstore = ConversationStore(db_path=ctx.conversation_db)
            try:
                turns = cstore.load_recent_user_turns(limit=50, user_id=user_id)
            finally:
                cstore.close()
            pstore = UserProfileStore(ctx.root)
            added = pstore.consolidate_turns(
                [{"user_text": t.user_text, "tainted": False} for t in turns]
            )
            store.update_state(
                job_id,
                "succeeded",
                append_log=f"Consolidated {len(added)} episodic memories into pending review.",
                pid=0,
            )
            return 0

        if kind == "research":
            from config_loader import get_config
            from core.egress import EgressGate
            from core.research import ResearchStore
            from core.user_context import UserContext

            user_id = str(job.get("user_id") or "default")
            ctx = UserContext(user_id, base_dir=store.db_path.parent)
            cfg = get_config()
            gate = EgressGate.from_config(cfg)
            r_store = ResearchStore(ctx.root)
            try:
                topic = str(params.get("topic") or params.get("topics") or "general").strip()
                sources = list(params.get("sources") or [])
                budgets = dict(params.get("budgets") or {})
                meta = r_store.run_research(topic, sources, budgets=budgets, egress=gate)
            finally:
                r_store.close()
            if meta.get("status") == "skipped_offline":
                store.update_state(
                    job_id,
                    "skipped_offline",
                    append_log=f"Research '{meta['topic']}' skipped_offline (network.mode=offline).",
                    pid=0,
                )
                return 0
            if meta.get("status") == "failed":
                store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Research '{meta['topic']}' failed: all sources failed/blocked ({meta.get('source_results')}).",
                    pid=0,
                )
                return 1
            if meta.get("status") == "partial":
                store.update_state(
                    job_id,
                    "partial",
                    append_log=(
                        f"Research digest '{meta['topic']}' partial: "
                        f"ok={meta.get('ok_count')} error={meta.get('error_count')} blocked={meta.get('blocked_count')} ({meta['items']} items)."
                    ),
                    pid=0,
                )
                return 0
            store.update_state(
                job_id,
                "succeeded",
                append_log=f"Research digest '{meta['topic']}' updated ({meta['items']} items).",
                pid=0,
            )
            return 0

        if kind == "mail_sync":
            from config_loader import get_config
            from core.egress import EgressGate
            from core.mail_calendar import MailCalendarStore
            from core.unified_index import UnifiedIndex
            from core.user_context import UserContext

            user_id = str(job.get("user_id") or "default")
            ctx = UserContext(user_id, base_dir=store.db_path.parent)
            cfg = get_config()
            gate = EgressGate.from_config(cfg)
            mc_store = MailCalendarStore(ctx.root, user_id=user_id)
            idx = UnifiedIndex(ctx.root)
            try:
                mail_count = 0
                cal_count = 0
                host = str(params.get("host", "")).strip()
                username = str(params.get("username", "")).strip()
                if host and username:
                    mail_count = mc_store.sync_imap(
                        host=host,
                        port=int(params.get("port", 993)),
                        username=username,
                        use_ssl=bool(params.get("use_ssl", True)),
                        starttls=bool(params.get("starttls", False)),
                        allow_insecure=bool(params.get("allow_insecure", False)),
                        folder=str(params.get("folder", "INBOX")),
                        folder_allowlist=params.get("folder_allowlist"),
                        batch_size=int(params.get("batch_size", 20)),
                        batch_delay=float(params.get("batch_delay", 0.0)),
                        max_messages_per_run=int(params.get("max_messages_per_run", 50)),
                        egress=gate,
                        unified_index=idx,
                    )
                ics_url = str(params.get("ics_url", "")).strip()
                if ics_url:
                    cal_count = mc_store.sync_ics(ics_url, egress=gate)
            finally:
                mc_store.close()
                idx.close()
            store.update_state(
                job_id,
                "succeeded",
                append_log=f"Synced {mail_count} emails and {cal_count} calendar events.",
                pid=0,
            )
            return 0

        if kind == "index_sync":
            from core.unified_index import UnifiedIndex
            from core.user_context import UserContext

            user_id = str(job.get("user_id") or "default")
            ctx = UserContext(user_id, base_dir=store.db_path.parent)
            idx = UnifiedIndex(ctx.root)
            try:
                counts = idx.sync_all(paths=params.get("paths") or [])
            finally:
                idx.close()
            store.update_state(job_id, "succeeded", append_log=f"Unified index synced: {counts}", pid=0)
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
            from core.maintenance import run_maintenance_digest_with_result

            project_path = str(params.get("project_path", ""))
            test_cmd = str(params.get("test_command", ""))
            if test_cmd and not _check_exec_grant(test_cmd, grants):
                store.update_params(
                    job_id,
                    {"tests_started": False, "tests_passed": False, "exit_code": -1, "test_output": "Denied: missing exec: grant"},
                )
                store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Denied: missing exec: grant for test_command '{test_cmd}'.",
                    pid=0,
                )
                return 1
            digest_dir = params.get("digest_dir")
            out, test_meta = run_maintenance_digest_with_result(
                project_name=str(params.get("project_name", "project")),
                project_path=project_path,
                test_command=test_cmd,
                digest_dir=digest_dir,
            )
            store.update_params(job_id, {**test_meta, "digest_path": str(out)})
            if test_cmd and not test_meta.get("tests_passed", False):
                store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Maintenance tests failed (exit={test_meta.get('exit_code')}): Digest written: {out}",
                    pid=0,
                )
                return 1
            store.update_state(job_id, "succeeded", append_log=f"Digest written: {out}", pid=0)
            return 0

        if kind == "coding":
            import os
            from config_loader import get_config
            from core.coding_agent import LocalCodingAdapter, run_coding_job
            from core.projects import ProjectRegistry, ProjectSpec
            from core.user_context import UserContext
            from providers.registry import get_provider_registry
            from settings_store import SettingsStore

            proj_name = str(params.get("project_name", ""))
            spec = ProjectRegistry().get(proj_name) if proj_name else None
            if spec is None:
                spec = ProjectSpec(
                    name=proj_name or "project",
                    path=str(params.get("project_path", "")),
                    test_command=str(params.get("test_command", "")),
                )

            cfg = get_config()
            adapter = None
            hook_spec = os.environ.get("FURINAOS_CODING_ADAPTER", "").strip()
            if hook_spec and ":" in hook_spec:
                import importlib

                mod_name, fn_name = hook_spec.split(":", 1)
                adapter = getattr(importlib.import_module(mod_name), fn_name)()
            if adapter is None:
                llm_cfg = dict(cfg.get("llm") or {})
                provider_id = str(llm_cfg.get("provider", "ollama"))
                model_name = str(llm_cfg.get("model", "gemma4:e2b"))
                user_settings = SettingsStore(path=UserContext(job["user_id"]).settings_path)
                if user_settings.get("model"):
                    model_name = str(user_settings.get("model"))
                provider = get_provider_registry().create(provider_id, llm_cfg)
                adapter = LocalCodingAdapter(provider=provider, model=model_name)

            res = run_coding_job(
                spec,
                task=str(params.get("task", "")),
                adapter=adapter,
                grants=grants,
                job_id=job_id,
                user_id=job["user_id"],
                approve_diff=False,
            )
            if res.get("status") == "failed":
                store.update_state(job_id, "failed", append_log=f"Coding job failed: {res}", pid=0)
                return 1
            if res.get("diff_summary"):
                import subprocess

                wt = res.get("worktree_path", "")
                st_proc = subprocess.run(
                    ["git", "-C", str(wt), "diff", "--stat", "HEAD~1", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                diffstat = (st_proc.stdout or "").strip() or res["diff_summary"]
                store.update_params(
                    job_id,
                    {
                        "worktree_path": wt,
                        "branch": res.get("branch", ""),
                        "patch_path": res.get("patch_path", ""),
                        "commit_sha": res.get("commit_sha", ""),
                        "diffstat": diffstat,
                        "pending_approval": True,
                    },
                )
                return 0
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
