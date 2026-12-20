"""FurinaOS CLI entrypoint (supports `furinaos serve`)."""

import argparse
import signal
import sys
import time

from core.server import DaemonAlreadyRunningError, DaemonServer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="furinaos", description="FurinaOS CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start the FurinaOS local daemon")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8765)

    fetch_p = sub.add_parser("fetch-models", help="Explicitly pre-download optional voice/embedder models")
    fetch_p.add_argument("--yes", action="store_true", help="Confirm download")

    re_p = sub.add_parser("re-embed", help="Re-embed user memory collections with current embedding model")
    re_p.add_argument("--user", default="default", help="Target user_id (default: default)")
    re_p.add_argument("--all-users", action="store_true", help="Re-embed all users under <data_dir>/users")

    proj_p = sub.add_parser("project", help="Manage registered code projects")
    proj_sub = proj_p.add_subparsers(dest="project_cmd", required=True)
    proj_add = proj_sub.add_parser("add", help="Register a project directory")
    proj_add.add_argument("path")
    proj_add.add_argument("--name", default="")
    proj_add.add_argument("--test-cmd", default="")
    proj_add.add_argument("--branch-policy", default="feature_branch")

    user_p = sub.add_parser("user", help="Manage per-user daemon tokens")
    user_sub = user_p.add_subparsers(dest="user_cmd", required=True)
    user_add = user_sub.add_parser("add", help="Create a bearer token for a user")
    user_add.add_argument("user_id")
    user_add.add_argument("--admin", action="store_true", help="Grant admin role to token")

    job_p = sub.add_parser("job", help="Manage background jobs")
    job_sub = job_p.add_subparsers(dest="job_cmd", required=True)
    job_add = job_sub.add_parser("add", help="Queue a new job")
    job_add.add_argument("--kind", required=True)
    job_add.add_argument("--user", default="default")
    job_add.add_argument("--params", default="{}")
    job_add.add_argument("--grant", action="append", default=[])
    job_add.add_argument("--cron", default="")
    job_list = job_sub.add_parser("list", help="List jobs for a user")
    job_list.add_argument("--user", default="default")
    job_show = job_sub.add_parser("show", help="Show a job by ID")
    job_show.add_argument("job_id")
    job_show.add_argument("--user", default="default")
    job_cancel = job_sub.add_parser("cancel", help="Cancel a job by ID")
    job_cancel.add_argument("job_id")
    job_cancel.add_argument("--user", default="default")
    job_cleanup = job_sub.add_parser("cleanup", help="Remove old worktrees and job logs")
    job_cleanup.add_argument("--older-than", default="7d", help="Age threshold (e.g. 7d, 24h)")
    job_approve = job_sub.add_parser("approve", help="Approve a coding job diff and run tests")
    job_approve.add_argument("job_id")
    job_approve.add_argument("--user", default="default")
    job_reject = job_sub.add_parser("reject", help="Reject a coding job diff")
    job_reject.add_argument("job_id")
    job_reject.add_argument("--user", default="default")

    audit_p = sub.add_parser("audit", help="Inspect per-user audit log")
    audit_sub = audit_p.add_subparsers(dest="audit_cmd", required=True)
    audit_tail = audit_sub.add_parser("tail", help="Show recent audit entries")
    audit_tail.add_argument("--user", default="default")
    audit_tail.add_argument("--limit", type=int, default=50)
    audit_verify = audit_sub.add_parser("verify", help="Verify audit log hash chain integrity")
    audit_verify.add_argument("--user", default="default")

    undo_p = sub.add_parser("undo", help="Restore a file from an undo snapshot")
    undo_p.add_argument("undo_id")
    undo_p.add_argument("--user", default="default")

    doctor_p = sub.add_parser("doctor", help="Diagnose sandbox, network, model context, and component health")
    doctor_p.add_argument("--strict", action="store_true", help="Exit non-zero on any warning")

    mail_p = sub.add_parser("mail", help="Mail diagnostics")
    mail_sub = mail_p.add_subparsers(dest="mail_cmd", required=True)
    mail_tc = mail_sub.add_parser("test-connection", help="Test IMAP connection with keyring credential")
    mail_tc.add_argument("--host", required=True)
    mail_tc.add_argument("--port", type=int, default=993)
    mail_tc.add_argument("--user", required=True, help="Mail username/address")
    mail_tc.add_argument("--user-id", default="default", help="FurinaOS user_id for keyring lookup")
    mail_tc.add_argument("--starttls", action="store_true")
    mail_tc.add_argument("--allow-insecure", action="store_true")

    pro_p = sub.add_parser("proactive", help="Inspect proactive engine status")
    pro_sub = pro_p.add_subparsers(dest="proactive_cmd", required=True)
    pro_st = pro_sub.add_parser("status", help="Show proactive budgets, DND, and trigger weights")
    pro_st.add_argument("--user", default="default")

    init_p = sub.add_parser("init", help="First-run companion setup wizard")
    init_p.add_argument("--user", default="default")
    init_p.add_argument("--name", default="")
    init_p.add_argument("--address-style", default="")
    init_p.add_argument("--persona", default="furina")
    init_p.add_argument("--voice", action="store_true")
    init_p.add_argument("--sources", default="projects,news")
    init_p.add_argument("--quiet-hours", default="")
    init_p.add_argument("--non-interactive", action="store_true")
    init_p.add_argument("--force", action="store_true")

    bench_p = sub.add_parser("bench-companion", help="Run companion evaluation suite")
    bench_p.add_argument("--model", default=None, help="Model tag to evaluate")

    args = parser.parse_args(argv)
    if args.command == "fetch-models":
        from config_loader import get_config
        from core.egress import EgressGate

        cfg = get_config()
        EgressGate.from_config(cfg).check(purpose="fetch-models")
        import download_models

        if hasattr(download_models, "main"):
            download_models.main()
        print("Model fetch complete.")
        return 0

    if args.command == "re-embed":
        from config_loader import get_config
        from core.runtime import re_embed_users

        cfg = get_config()
        counts = re_embed_users(
            user_id=args.user,
            all_users=args.all_users,
            cfg=cfg,
        )
        for uid, count in counts.items():
            print(f"Re-embedded {count} documents for user '{uid}'.")
        return 0

    if args.command == "user" and args.user_cmd == "add":
        from core.server import TokenStore

        role = "admin" if args.admin else "user"
        tok = TokenStore().add_token(args.user_id, role=role)
        print(f"Created {role} token for '{args.user_id}' (save now, shown once): {tok}")
        return 0

    if args.command == "audit" and args.audit_cmd == "tail":
        import json
        from core.audit import AuditLogger
        from core.user_context import UserContext

        records = AuditLogger(UserContext(args.user).root).tail(limit=args.limit)
        for rec in records:
            print(json.dumps(rec))
        return 0

    if args.command == "audit" and args.audit_cmd == "verify":
        from core.audit import AuditLogger
        from core.user_context import UserContext

        ok, msg = AuditLogger(UserContext(args.user).root).verify()
        print(msg)
        return 0 if ok else 1

    if args.command == "undo":
        from core.audit import UndoStore
        from core.user_context import UserContext

        restored = UndoStore(UserContext(args.user).root).restore(args.undo_id)
        print(f"Restored {restored}")
        return 0

    if args.command == "doctor":
        from config_loader import get_config
        from core.sandbox import probe_sandbox_capabilities
        from paths import data_dir

        cfg = get_config()
        sb = cfg.get("sandbox") or {}
        sb_backend = str(sb.get("backend", "native"))
        sb_mode = str(sb.get("mode", "strict"))
        net_ok, fs_ok = probe_sandbox_capabilities(backend=sb_backend)
        net_cfg = cfg.get("network") or {}
        net_mode = str(net_cfg.get("mode", "auto"))
        trusted = list(net_cfg.get("trusted_hosts") or [])
        emb_prov = str((cfg.get("embeddings") or {}).get("provider", "auto"))
        num_ctx = int(((cfg.get("llm") or {}).get("ollama") or {}).get("num_ctx", 4096))
        max_steps = int((cfg.get("agent") or {}).get("max_agent_steps", 5))
        audit_key_path = str((cfg.get("audit") or {}).get("key_path") or "").strip()

        has_warning = False
        print(f"Sandbox: backend={sb_backend} mode={sb_mode} net_enforced={net_ok} fs_confined={fs_ok}")
        print(f"Network: mode={net_mode} trusted_hosts={trusted}")
        print(f"Embeddings: provider={emb_prov}")
        print(f"Model limits: num_ctx={num_ctx} max_agent_steps={max_steps}")
        if num_ctx <= 4096 or max_steps <= 5:
            print("WARNING: num_ctx<=4096 or max_agent_steps<=5 may limit multi-step tasks.")
            has_warning = True

        users_dir = data_dir() / "users"
        local_keys = list(users_dir.glob("*/audit.key")) if users_dir.exists() else []
        if local_keys and not audit_key_path:
            print(
                "WARNING: Audit HMAC key is stored beside the audit log (tamper evidence is weakened); "
                "use OS keyring or set audit.key_path."
            )
            has_warning = True

        blocking = sb_mode == "strict" and not (net_ok and fs_ok)
        if blocking:
            print("BLOCKING: sandbox.mode=strict cannot enforce full isolation on this host.")
            return 1
        if getattr(args, "strict", False) and has_warning:
            print("STRICT: exiting non-zero due to warnings.")
            return 1
        print("Doctor status: OK")
        return 0

    if args.command == "mail" and args.mail_cmd == "test-connection":
        from core.mail_calendar import test_imap_connection

        use_ssl = not (args.starttls or args.allow_insecure)
        info = test_imap_connection(
            host=args.host,
            port=args.port,
            username=args.user,
            user_id=args.user_id,
            use_ssl=use_ssl,
            starttls=args.starttls,
            allow_insecure=args.allow_insecure,
        )
        print(f"UIDVALIDITY: {info['uidvalidity']}")
        print(f"Folders ({len(info['folders'])}):")
        for f in info["folders"]:
            print(f"  {f}")
        print(f"Total messages: {info['total_messages']} | would_sync: {info['would_sync']} | header_ok: {info['sample_header_ok']}")
        return 0

    if args.command == "proactive" and args.proactive_cmd == "status":
        import json
        from core.proactive import ProactiveEngine
        from core.user_context import UserContext

        st = ProactiveEngine(UserContext(args.user).root).get_status()
        print(json.dumps(st, indent=2))
        return 0

    if args.command == "init":
        import json
        from core.user_context import UserContext
        from core.user_profile import UserProfileStore

        ctx = UserContext(args.user)
        ctx.ensure_dirs()
        cfg_file = ctx.root / "init_config.json"
        if cfg_file.exists() and not args.force:
            if args.non_interactive:
                print(f"Existing config at {cfg_file}; pass --force to overwrite.", file=sys.stderr)
                return 1
            ans = input(f"Existing config found at {cfg_file}. Overwrite? [y/N]: ").strip().lower()
            if ans not in ("y", "yes"):
                print("Aborted without overwriting.")
                return 1

        pref_name = args.name or ("" if args.non_interactive else input("Preferred name: ").strip())
        addr_style = args.address_style or ("" if args.non_interactive else input("How should I address you?: ").strip())
        quiet_h = [q.strip() for q in (args.quiet_hours or "").split(",") if q.strip()]
        sources = [s.strip() for s in (args.sources or "").split(",") if s.strip()]

        pstore = UserProfileStore(ctx.root)
        if pref_name:
            pstore.set_field("preferred_name", pref_name, source="user_stated")
        if addr_style:
            pstore.set_field("address_style", addr_style, source="user_stated")

        init_data = {
            "user_id": ctx.user_id,
            "persona": args.persona,
            "voice_enabled": bool(args.voice),
            "sources": sources,
            "allow_remote": [],
            "quiet_hours": quiet_h,
        }
        cfg_file.write_text(json.dumps(init_data, indent=2), encoding="utf-8")
        print(f"Saved companion setup for '{ctx.user_id}' at {cfg_file}")
        main(["doctor"])
        return 0

    if args.command == "job":
        import json
        from core.jobs import JobStore

        store = JobStore()
        try:
            if args.job_cmd == "add":
                from policy import check_arbitrary_code_grants

                params = json.loads(args.params) if args.params else {}
                for w in check_arbitrary_code_grants(args.grant):
                    print(w, file=sys.stderr)
                jid = store.create_job(
                    kind=args.kind,
                    params=params,
                    grants=args.grant,
                    user_id=args.user,
                    schedule_cron=args.cron,
                )
                print(f"Created job {jid} (kind={args.kind}, user={args.user})")
                return 0
            if args.job_cmd == "list":
                for j in store.list_jobs(user_id=args.user):
                    print(f"{j['id']}  {j['kind']}  {j['state']}  user={j['user_id']}")
                return 0
            if args.job_cmd == "show":
                j = store.get_job(args.job_id, user_id=args.user)
                if j is None:
                    print("Job not found.", file=sys.stderr)
                    return 1
                print(json.dumps(j, indent=2))
                return 0
            if args.job_cmd == "cancel":
                j = store.cancel_job(args.job_id, user_id=args.user)
                if j is None:
                    print("Job not found.", file=sys.stderr)
                    return 1
                print(f"Cancelled job {j['id']} (state={j['state']})")
                return 0
            if args.job_cmd == "cleanup":
                import shutil
                from paths import data_dir

                raw_age = str(args.older_than).strip().lower()
                days = float(raw_age[:-1]) if raw_age.endswith("d") else (float(raw_age[:-1]) / 24.0 if raw_age.endswith("h") else float(raw_age))
                cutoff = time.time() - days * 86400.0
                removed = 0
                wt_root = data_dir() / "worktrees"
                if wt_root.exists():
                    for p in wt_root.glob("*/*"):
                        if p.is_dir() and p.stat().st_mtime < cutoff:
                            shutil.rmtree(p, ignore_errors=True)
                            removed += 1
                print(f"Cleaned up {removed} old worktrees.")
                return 0
            if args.job_cmd == "approve":
                from core.runtime import CoreRuntime

                rt = CoreRuntime()
                try:
                    j = rt.approve_job(args.job_id, user_id=args.user)
                finally:
                    rt.shutdown()
                if j is None:
                    print("Job not found.", file=sys.stderr)
                    return 1
                print(f"Approved job {j['id']} (state={j['state']})")
                return 0
            if args.job_cmd == "reject":
                from core.runtime import CoreRuntime

                rt = CoreRuntime()
                try:
                    j = rt.reject_job(args.job_id, user_id=args.user)
                finally:
                    rt.shutdown()
                if j is None:
                    print("Job not found.", file=sys.stderr)
                    return 1
                print(f"Rejected job {j['id']} (state={j['state']})")
                return 0
        finally:
            store.close()

    if args.command == "project" and args.project_cmd == "add":
        from core.projects import ProjectRegistry

        spec = ProjectRegistry().add(
            args.path,
            name=args.name or None,
            test_command=args.test_cmd,
            branch_policy=args.branch_policy,
        )
        print(f"Registered project '{spec.name}' at {spec.path}")
        return 0

    if args.command == "bench-companion":
        import os
        from pathlib import Path
        import tempfile
        from tests.test_wp_b6_companion_eval import run_companion_eval

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            old_home = os.environ.get("FURINAOS_HOME")
            os.environ["FURINAOS_HOME"] = td
            try:
                results = run_companion_eval(Path(td))
            finally:
                if old_home is None:
                    os.environ.pop("FURINAOS_HOME", None)
                else:
                    os.environ["FURINAOS_HOME"] = old_home
        total_ok = sum(ok for ok, _ in results.values())
        total_n = sum(n for _, n in results.values())
        if args.model:
            print(f"Model: {args.model}")
        for cat, (ok, n) in sorted(results.items()):
            pct = (100.0 * ok / n) if n else 0.0
            print(f"{cat}: {ok}/{n} ({pct:.0f}%)")
        total_pct = (100.0 * total_ok / total_n) if total_n else 0.0
        print(f"TOTAL: {total_ok}/{total_n} ({total_pct:.1f}%)")
        return 0 if total_n > 0 and (total_ok / total_n) >= 0.95 else 1

    if args.command == "serve":
        try:
            server = DaemonServer(host=args.host, port=args.port).start()
        except DaemonAlreadyRunningError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

        print(f"FurinaOS daemon listening on {server.base_url} (data_dir={server.data_root})")
        stop_flag = False

        def _handle_sig(_sig, _frame):
            nonlocal stop_flag
            stop_flag = True

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)

        try:
            while not stop_flag:
                time.sleep(0.25)
        finally:
            server.stop()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
