"""Offline-safe project maintenance digest generator."""

from pathlib import Path
import re
import shlex
import subprocess
from typing import Optional

from core.projects import DEFAULT_IGNORED_DIRS
from paths import data_dir


def _scan_lockfiles_offline(root: Path) -> list[str]:
    findings: list[str] = []
    for req in sorted(root.glob("requirements*.txt")):
        lines = [
            ln.strip()
            for ln in req.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("-r")
        ]
        unpinned = [ln for ln in lines if "==" not in ln]
        findings.append(
            f"{req.name}: {len(lines)} deps ({len(unpinned)} without exact '==' pin)"
        )
    if (root / "package-lock.json").exists():
        findings.append("package-lock.json: present (offline check)")
    if (root / "pyproject.toml").exists():
        findings.append("pyproject.toml: present (offline check)")
    return findings


def _scan_todos(root: Path, limit: int = 50) -> list[str]:
    hits: list[str] = []
    pat = re.compile(r"\b(TODO|FIXME)\b[:\s]*(.*)")
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".py", ".js", ".ts", ".md"):
            continue
        rel = path.relative_to(root)
        if any(part in DEFAULT_IGNORED_DIRS for part in rel.parts):
            continue
        for idx, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
        ):
            m = pat.search(line)
            if m:
                hits.append(f"{rel.as_posix()}:{idx}: {m.group(1)} {m.group(2).strip()}")
                if len(hits) >= limit:
                    return hits
    return hits


def run_maintenance_digest_with_result(
    project_name: str,
    project_path: Path | str,
    test_command: str = "",
    digest_dir: Optional[Path | str] = None,
) -> tuple[Path, dict]:
    """Generate an offline-safe per-project maintenance digest and return (path, test_meta)."""
    from config_loader import get_config
    from core.sandbox import SandboxUnavailableError, run_sandboxed
    from policy import _split_cmd_argv

    root = Path(project_path).resolve()
    out_dir = Path(digest_dir).resolve() if digest_dir is not None else (data_dir() / "digests")
    out_dir.mkdir(parents=True, exist_ok=True)

    git_status = "(not a git repository)"
    branches = "(not a git repository)"
    if (root / ".git").exists():
        st = subprocess.run(
            ["git", "-C", str(root), "status", "--short"],
            capture_output=True,
            text=True,
            check=False,
        )
        git_status = st.stdout.strip() or "(clean)"
        br = subprocess.run(
            ["git", "-C", str(root), "branch", "--list"],
            capture_output=True,
            text=True,
            check=False,
        )
        branches = br.stdout.strip() or "(none)"

    test_meta = {
        "tests_started": False,
        "tests_passed": True,
        "exit_code": 0,
        "test_output": "",
    }
    test_result = "(no test command configured)"
    if (test_command or "").strip():
        cfg = get_config()
        sb_cfg = cfg.get("sandbox") or {}
        sb_mode = str(sb_cfg.get("mode", "strict"))
        sb_backend = str(sb_cfg.get("backend", "native"))
        cmd_parts = [tok.strip("\"'") for tok in _split_cmd_argv(test_command)]
        try:
            proc_res = run_sandboxed(
                cmd_parts,
                cwd=root,
                timeout=60.0,
                net="none",
                mode=sb_mode,
                backend=sb_backend,
            )
            rc = int(proc_res["returncode"])
            passed = rc == 0 and not proc_res["timed_out"]
            combined = (proc_res["stdout"] + "\n" + proc_res["stderr"]).strip()[:2048]
            test_meta = {
                "tests_started": True,
                "tests_passed": passed,
                "exit_code": rc,
                "test_output": combined,
            }
            banner = "TESTS PASSED" if passed else "TESTS FAILED"
            test_result = f"{banner} (exit={rc})\n{combined}"
        except (SandboxUnavailableError, OSError) as exc:
            err_txt = str(exc)[:2048]
            test_meta = {
                "tests_started": False,
                "tests_passed": False,
                "exit_code": -1,
                "test_output": err_txt,
            }
            test_result = f"TESTS FAILED (not started: {err_txt})"

    lock_notes = _scan_lockfiles_offline(root)
    todos = _scan_todos(root)

    lines = [
        f"# Maintenance Digest: {project_name}",
        "",
        "## Git Status",
        "```",
        git_status,
        "```",
        "",
        "## Branches",
        "```",
        branches,
        "```",
        "",
        "## Tests",
        "```",
        test_result,
        "```",
        "",
        "## Lockfile / Dependency Report (Offline)",
        *(f"- {item}" for item in (lock_notes or ["No lockfiles found."])),
        "",
        "## TODO / FIXME Scan",
        *(f"- {t}" for t in (todos or ["None found."])),
        "",
    ]
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", project_name)
    out_path = out_dir / f"{safe_name}_digest.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path, test_meta


def run_maintenance_digest(
    project_name: str,
    project_path: Path | str,
    test_command: str = "",
    digest_dir: Optional[Path | str] = None,
) -> Path:
    """Generate an offline-safe per-project maintenance digest."""
    out_path, _ = run_maintenance_digest_with_result(
        project_name=project_name,
        project_path=project_path,
        test_command=test_command,
        digest_dir=digest_dir,
    )
    return out_path
