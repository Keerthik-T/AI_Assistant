"""Worktree-confined coding agent job with AgentAdapter interface and sandboxed tests."""

from abc import ABC, abstractmethod
import fnmatch
import json
import logging
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from typing import Any, Callable, Optional
import uuid

from core.projects import DEFAULT_IGNORED_DIRS, ProjectSpec
from core.sandbox import SandboxUnavailableError, run_sandboxed
from core.user_context import UserContext
from llm_provider import LLMProvider
from paths import data_dir
from policy import PermissionPolicy
from tool_registry import ToolRegistry, ToolSpec

logger = logging.getLogger("furinaos")

DENIED_WRITE_PATTERNS = (
    ".git",
    ".git*",
    ".github/*",
    ".github",
    "hooks/*",
    "conftest.py",
    "setup.py",
    "pyproject.toml",
    "Makefile",
    "package.json",
    "*.sh",
    "*.bat",
)

ACTION_SCHEMAS = {
    "list": {"required": [], "optional": ["path"]},
    "search": {"required": ["pattern"], "optional": ["path"]},
    "read": {"required": ["path"], "optional": []},
    "write": {"required": ["path", "content"], "optional": []},
    "apply_patch": {"required": ["patch"], "optional": []},
    "run_tests": {"required": [], "optional": []},
    "done": {"required": [], "optional": ["summary"]},
}


def _validate_action(proposal: Any) -> dict[str, Any]:
    if not isinstance(proposal, dict):
        raise ValueError("Coding agent action must be a JSON object.")
    act = str(proposal.get("action", "")).strip().lower()
    if act not in ACTION_SCHEMAS:
        raise ValueError(f"Unknown coding agent action: {act!r}")
    for req in ACTION_SCHEMAS[act]["required"]:
        if req not in proposal:
            raise ValueError(f"Action '{act}' missing required field '{req}'.")
    return {**proposal, "action": act}


def _requires_write_confirmation(rel_posix: str) -> bool:
    name = Path(rel_posix).name
    parts = Path(rel_posix).parts
    if any(p.startswith(".git") or p == "hooks" for p in parts):
        return True
    for pat in DENIED_WRITE_PATTERNS:
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(name, pat):
            return True
    return False


class AgentAdapter(ABC):
    """Interface for local or external subprocess coding-agent adapters."""

    @abstractmethod
    def propose_action(
        self,
        task: str,
        worktree_path: Path,
        step_history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Return validated action dict."""


class LocalCodingAdapter(AgentAdapter):
    """Default coding adapter backed by a local LLMProvider with JSON mode."""

    def __init__(self, provider: LLMProvider, model: str = "gemma4:e2b") -> None:
        self.provider = provider
        self.model = model

    def propose_action(
        self,
        task: str,
        worktree_path: Path,
        step_history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a coding agent confined to a git worktree. "
                    "Respond ONLY with JSON for one of: "
                    '{"action": "list", "path": "."}, '
                    '{"action": "search", "pattern": "..."}, '
                    '{"action": "read", "path": "rel/path"}, '
                    '{"action": "write", "path": "rel/path", "content": "..."}, '
                    '{"action": "apply_patch", "patch": "unified diff"}, '
                    '{"action": "run_tests"}, '
                    '{"action": "done", "summary": "..."}.'
                ),
            },
            {
                "role": "user",
                "content": f"Task: {task}\nHistory: {json.dumps(step_history[-4:])}",
            },
        ]
        res = self.provider.chat(messages, options={"model": self.model, "format": "json"})
        try:
            data = json.loads((res.text or "").strip())
            if isinstance(data, dict) and "action" in data:
                return _validate_action(data)
        except Exception:
            pass
        return {"action": "done", "summary": res.text}


def _safe_worktree_path(worktree_dir: Path, rel_or_abs: str) -> Path:
    base = worktree_dir.resolve()
    raw = Path(str(rel_or_abs))
    target = (raw if raw.is_absolute() else (base / raw)).resolve()
    if target != base and base not in target.parents:
        raise PermissionError(
            f"Coding job write/read blocked: '{rel_or_abs}' escapes worktree '{base}'."
        )
    return target


def run_coding_job(
    project: ProjectSpec,
    task: str,
    adapter: AgentAdapter,
    worktree_root: Optional[Path] = None,
    max_steps: int = 20,
    wall_clock_seconds: float = 120.0,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    job_id: Optional[str] = None,
    user_id: str = "default",
    approve_diff: bool = False,
    sandbox_mode: str = "strict",
    keep_worktree: bool = False,
    grants: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Run a coding job in a fresh git worktree. Never merges or pushes."""
    repo_path = Path(project.path).resolve()
    job_tag = job_id or uuid.uuid4().hex[:8]
    branch_name = f"furina-job-{job_tag}"
    wt_base = (
        Path(worktree_root).resolve()
        if worktree_root is not None
        else (data_dir() / "worktrees" / project.name).resolve()
    )
    wt_base.mkdir(parents=True, exist_ok=True)
    worktree_dir = (wt_base / branch_name).resolve()

    try:
        subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "add", "-b", branch_name, str(worktree_dir)],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        return {
            "status": "failed",
            "branch": branch_name,
            "worktree_path": str(worktree_dir),
            "diff_summary": "",
            "patch_path": "",
            "commit_sha": "",
            "test_output": "",
            "summary": f"Failed to create git worktree: {exc.stderr or exc}",
            "merged": False,
            "pushed": False,
        }

    eff_grants = list(grants or []) + [
        f"fs.read:{worktree_dir}",
        f"fs.write:{worktree_dir}",
        "net:none",
    ]
    policy = PermissionPolicy(confirm_callback=confirm_callback)

    def _write_handler(args: Any) -> tuple[str, str]:
        p = _safe_worktree_path(worktree_dir, str(args["filepath"]))
        rel_posix = p.relative_to(worktree_dir).as_posix()
        content = str(args["content"])
        if _requires_write_confirmation(rel_posix):
            if confirm_callback is None or not confirm_callback(
                f"Confirm sensitive coding write: {rel_posix}",
                content[:1000],
            ):
                raise PermissionError(
                    f"Write to sensitive path '{rel_posix}' requires explicit confirmation."
                )
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.is_file():
            from core.audit import UndoStore

            UndoStore(UserContext(user_id=user_id).root).snapshot(p)
        p.write_text(content, encoding="utf-8")
        return "write_file", f"Wrote {rel_posix}"

    def _read_handler(args: Any) -> tuple[str, str]:
        p = _safe_worktree_path(worktree_dir, str(args["filepath"]))
        return "read_file", p.read_text(encoding="utf-8", errors="replace")[:4000]

    registry = ToolRegistry(policy=policy)
    registry.register(
        ToolSpec(
            name="write_file",
            risk="WRITE",
            params_schema={
                "type": "object",
                "properties": {
                    "filepath": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["filepath", "content"],
            },
            handler=_write_handler,
        )
    )
    registry.register(
        ToolSpec(
            name="read_file",
            risk="SENSITIVE",
            reads_external=True,
            params_schema={
                "type": "object",
                "properties": {"filepath": {"type": "string"}},
                "required": ["filepath"],
            },
            handler=_read_handler,
        )
    )

    started = time.time()
    history: list[dict[str, Any]] = []
    summary = ""
    test_output = ""
    status = "succeeded"

    try:
        for step in range(max_steps):
            if (time.time() - started) > wall_clock_seconds:
                summary = "Stopped: wall-clock limit reached."
                break
            proposal = _validate_action(adapter.propose_action(task, worktree_dir, history))
            if (time.time() - started) > wall_clock_seconds:
                summary = "Stopped: wall-clock limit reached."
                break
            act = proposal["action"]
            if act == "done":
                summary = str(proposal.get("summary", "Completed."))
                break
            if act == "list":
                target = _safe_worktree_path(worktree_dir, str(proposal.get("path", ".")))
                entries = sorted(
                    p.name + ("/" if p.is_dir() else "")
                    for p in target.iterdir()
                    if p.name not in DEFAULT_IGNORED_DIRS
                )[:200]
                history.append({"step": step, "action": "list", "output": entries})
            elif act == "search":
                pat = re.compile(str(proposal["pattern"]))
                sub_dir = _safe_worktree_path(worktree_dir, str(proposal.get("path", ".")))
                hits = []
                for f in sorted(sub_dir.rglob("*")):
                    if not f.is_file():
                        continue
                    rel = f.relative_to(worktree_dir)
                    if any(part in DEFAULT_IGNORED_DIRS for part in rel.parts):
                        continue
                    for idx, ln in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                        if pat.search(ln):
                            hits.append(f"{rel.as_posix()}:{idx}: {ln[:200]}")
                            if len(hits) >= 50:
                                break
                    if len(hits) >= 50:
                        break
                history.append({"step": step, "action": "search", "output": hits})
            elif act == "apply_patch":
                patch_text = str(proposal["patch"])
                p_proc = subprocess.run(
                    ["git", "-C", str(worktree_dir), "apply", "--whitespace=nowarn", "-"],
                    input=patch_text,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                history.append(
                    {"step": step, "action": "apply_patch", "returncode": p_proc.returncode, "stderr": p_proc.stderr}
                )
            elif act == "run_tests":
                if project.test_command and approve_diff:
                    res = run_sandboxed(
                        shlex.split(project.test_command),
                        cwd=worktree_dir,
                        timeout=60.0,
                        net="none",
                        mode=sandbox_mode,
                        confirm_callback=confirm_callback,
                    )
                    test_output = (res["stdout"] + "\n" + res["stderr"]).strip()
                    history.append({"step": step, "action": "run_tests", "returncode": res["returncode"]})
                else:
                    history.append({"step": step, "action": "run_tests", "output": "Skipped (awaiting diff approval)"})
            elif act == "write":
                raw_path = str(proposal.get("path", ""))
                target = _safe_worktree_path(worktree_dir, raw_path)
                allowed, reason = policy.authorize(
                    registry.resolve("write_file"),
                    {"filepath": str(target), "content": str(proposal.get("content", ""))},
                    origin="job",
                    grants=eff_grants,
                )
                if not allowed:
                    raise PermissionError(reason)
                _, out = _write_handler({"filepath": str(target), "content": str(proposal.get("content", ""))})
                history.append({"step": step, "action": "write", "output": out})
            elif act == "read":
                raw_path = str(proposal.get("path", ""))
                target = _safe_worktree_path(worktree_dir, raw_path)
                allowed, reason = policy.authorize(
                    registry.resolve("read_file"),
                    {"filepath": str(target)},
                    origin="job",
                    grants=eff_grants,
                )
                if not allowed:
                    raise PermissionError(reason)
                _, out = _read_handler({"filepath": str(target)})
                history.append({"step": step, "action": "read", "output": out})

        diff_proc = subprocess.run(
            ["git", "-C", str(worktree_dir), "status", "--short"],
            capture_output=True,
            text=True,
            check=False,
        )
        diff_summary = diff_proc.stdout.strip()

        commit_sha = ""
        patch_path = ""
        if diff_summary:
            subprocess.run(["git", "-C", str(worktree_dir), "add", "-A"], capture_output=True, check=False)
            subprocess.run(
                ["git", "-C", str(worktree_dir), "commit", "-m", f"furina-job: {task[:60]}"],
                capture_output=True,
                text=True,
                check=False,
            )
            sha_proc = subprocess.run(
                ["git", "-C", str(worktree_dir), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            commit_sha = sha_proc.stdout.strip()
            patch_proc = subprocess.run(
                ["git", "-C", str(worktree_dir), "diff", "HEAD~1", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if job_id:
                jdir = UserContext(user_id=user_id).root / "jobs" / job_id
                jdir.mkdir(parents=True, exist_ok=True)
                pfile = jdir / "diff.patch"
                pfile.write_text(patch_proc.stdout, encoding="utf-8")
                patch_path = str(pfile)

        if project.test_command and approve_diff:
            try:
                t_res = run_sandboxed(
                    shlex.split(project.test_command),
                    cwd=worktree_dir,
                    timeout=60.0,
                    net="none",
                    mode=sandbox_mode,
                    confirm_callback=confirm_callback,
                )
                test_output = (t_res["stdout"] + "\n" + t_res["stderr"]).strip()
            except SandboxUnavailableError as exc:
                test_output = f"Sandbox refused test run: {exc}"
                status = "failed"
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        status = "failed"
        summary = f"Coding job subprocess error: {exc}"
        diff_summary = ""
        commit_sha = ""
        patch_path = ""
    except PermissionError:
        if not keep_worktree:
            subprocess.run(
                ["git", "-C", str(repo_path), "worktree", "remove", "--force", str(worktree_dir)],
                capture_output=True,
                check=False,
            )
            shutil.rmtree(worktree_dir, ignore_errors=True)
        raise

    if status == "failed" and not keep_worktree:
        subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "remove", "--force", str(worktree_dir)],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(worktree_dir, ignore_errors=True)

    return {
        "status": status,
        "branch": branch_name,
        "worktree_path": str(worktree_dir),
        "diff_summary": diff_summary,
        "patch_path": patch_path,
        "commit_sha": commit_sha,
        "test_output": test_output,
        "summary": summary,
        "merged": False,
        "pushed": False,
    }
