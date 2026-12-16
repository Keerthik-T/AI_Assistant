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

    sub.add_parser("re-embed", help="Re-embed user memory collections with current embedding model")

    proj_p = sub.add_parser("project", help="Manage registered code projects")
    proj_sub = proj_p.add_subparsers(dest="project_cmd", required=True)
    proj_add = proj_sub.add_parser("add", help="Register a project directory")
    proj_add.add_argument("path")
    proj_add.add_argument("--name", default="")
    proj_add.add_argument("--test-cmd", default="")
    proj_add.add_argument("--branch-policy", default="feature_branch")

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
        from memory_manager import MemoryManager

        mm = MemoryManager()
        count = mm.re_embed()
        print(f"Re-embedded {count} documents.")
        return 0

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
