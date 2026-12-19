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


def run_maintenance_digest(
    project_name: str,
    project_path: Path | str,
    test_command: str = "",
    digest_dir: Optional[Path | str] = None,
) -> Path:
    """Generate an offline-safe per-project maintenance digest."""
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

    test_result = "(no test command configured)"
    if test_command:
        from core.sandbox import SandboxUnavailableError, run_sandboxed

        try:
            proc_res = run_sandboxed(
                shlex.split(test_command),
                cwd=root,
                timeout=60.0,
                net="none",
                mode="strict",
            )
            test_result = (
                f"exit={proc_res['returncode']}\n"
                f"{(proc_res['stdout'] + proc_res['stderr']).strip()[:1000]}"
            )
        except SandboxUnavailableError as exc:
            test_result = f"sandbox_refused: {exc}"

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
    return out_path
