"""Worktree-confined coding agent job with AgentAdapter interface."""

from abc import ABC, abstractmethod
import json
from pathlib import Path
import shlex
import subprocess
import time
from typing import Any, Optional
import uuid

from core.projects import ProjectSpec
from llm_provider import LLMProvider
from policy import PermissionPolicy
from tool_registry import ToolRegistry, ToolSpec


class AgentAdapter(ABC):
    """Interface for local or external subprocess coding-agent adapters."""

    @abstractmethod
    def propose_action(
        self,
        task: str,
        worktree_path: Path,
        step_history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Return {'action': 'write'|'read'|'done', ...}."""


class LocalCodingAdapter(AgentAdapter):
    """Default coding adapter backed by a local LLMProvider."""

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
                    'Respond ONLY with JSON: {"action": "write", "path": "rel/path", "content": "..."} '
                    'or {"action": "read", "path": "rel/path"} or {"action": "done", "summary": "..."}.'
                ),
            },
            {
                "role": "user",
                "content": f"Task: {task}\nHistory: {json.dumps(step_history[-4:])}",
            },
        ]
        res = self.provider.chat(messages, options={"model": self.model})
        try:
            data = json.loads((res.text or "").strip())
            if isinstance(data, dict) and "action" in data:
                return data
        except ValueError:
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
    max_steps: int = 5,
    wall_clock_seconds: float = 120.0,
) -> dict[str, Any]:
    """Run a coding job in a fresh git worktree. Never merges or pushes."""
    repo_path = Path(project.path).resolve()
    job_tag = uuid.uuid4().hex[:8]
    branch_name = f"furina-job-{job_tag}"
    wt_base = (
        Path(worktree_root).resolve()
        if worktree_root is not None
        else (repo_path.parent / f".furina_worktrees")
    )
    wt_base.mkdir(parents=True, exist_ok=True)
    worktree_dir = (wt_base / branch_name).resolve()

    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "-b", branch_name, str(worktree_dir)],
        capture_output=True,
        text=True,
        check=True,
    )

    grants = [
        f"fs.read:{worktree_dir}",
        f"fs.write:{worktree_dir}",
        "net:none",
    ]
    policy = PermissionPolicy()

    def _write_handler(args: Any) -> tuple[str, str]:
        p = _safe_worktree_path(worktree_dir, str(args["filepath"]))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(args["content"]), encoding="utf-8")
        return "write_file", f"Wrote {p.relative_to(worktree_dir)}"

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

    for step in range(max_steps):
        if (time.time() - started) > wall_clock_seconds:
            summary = "Stopped: wall-clock limit reached."
            break
        proposal = adapter.propose_action(task, worktree_dir, history)
        act = str(proposal.get("action", "done")).lower()
        if act == "done":
            summary = str(proposal.get("summary", "Completed."))
            break
        if act == "write":
            raw_path = str(proposal.get("path", ""))
            # Confine target inside worktree
            target = _safe_worktree_path(worktree_dir, raw_path)
            allowed, reason = policy.authorize(
                registry.resolve("write_file"),
                {"filepath": str(target), "content": str(proposal.get("content", ""))},
                origin="job",
                grants=grants,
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
                grants=grants,
            )
            if not allowed:
                raise PermissionError(reason)
            _, out = _read_handler({"filepath": str(target)})
            history.append({"step": step, "action": "read", "output": out})

    test_output = ""
    if project.test_command:
        cmd_parts = shlex.split(project.test_command)
        proc = subprocess.run(
            cmd_parts,
            cwd=str(worktree_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        test_output = (proc.stdout + "\n" + proc.stderr).strip()

    diff_proc = subprocess.run(
        ["git", "-C", str(worktree_dir), "status", "--short"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "branch": branch_name,
        "worktree_path": str(worktree_dir),
        "diff_summary": diff_proc.stdout.strip(),
        "test_output": test_output,
        "summary": summary,
        "merged": False,
        "pushed": False,
    }
