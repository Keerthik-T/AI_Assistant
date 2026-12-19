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

    if args.command == "job":
        import json
        from core.jobs import JobStore

        store = JobStore()
        try:
            if args.job_cmd == "add":
                params = json.loads(args.params) if args.params else {}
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
