"""Subprocess sandbox with scrubbed env, process-tree kill, output cap, and OS net=none."""

import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable, Iterable, Optional

import psutil

logger = logging.getLogger("furinaos")

VALID_SANDBOX_MODES = frozenset({"strict", "confirm", "off"})


class SandboxUnavailableError(PermissionError):
    """Raised when sandbox.mode=strict cannot enforce requested isolation on this OS."""


def can_enforce_net_none() -> bool:
    """Return True if this OS has a working mechanism to deny network access for a child process."""
    if sys.platform.startswith("linux"):
        if shutil.which("bwrap"):
            try:
                p = subprocess.run(
                    ["bwrap", "--unshare-net", "--ro-bind", "/", "/", "true"],
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                )
                if p.returncode == 0:
                    return True
            except Exception:
                pass
        if shutil.which("unshare"):
            try:
                p = subprocess.run(
                    ["unshare", "-n", "--", "true"],
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                )
                if p.returncode == 0:
                    return True
            except Exception:
                pass
        return False
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        try:
            p = subprocess.run(
                ["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", "/usr/bin/true"],
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            return p.returncode == 0
        except Exception:
            return False
    return False


def _kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    try:
        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            try:
                child.kill()
            except Exception:
                pass
        try:
            parent.kill()
        except Exception:
            pass
    except Exception:
        pass


def _build_scrubbed_env(
    cwd: Path, env_allowlist: Optional[Iterable[str]] = None
) -> dict[str, str]:
    sandbox_tmp = cwd / ".furina_sandbox_tmp"
    sandbox_tmp.mkdir(parents=True, exist_ok=True)
    allowed = {"PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT"}
    if env_allowlist:
        allowed.update(str(k) for k in env_allowlist)

    env: dict[str, str] = {}
    for k in allowed:
        if k in os.environ:
            env[k] = os.environ[k]
    env["HOME"] = str(sandbox_tmp)
    env["USERPROFILE"] = str(sandbox_tmp)
    env["TMP"] = str(sandbox_tmp)
    env["TEMP"] = str(sandbox_tmp)
    env["TMPDIR"] = str(sandbox_tmp)
    return env


def _wrap_net_none_cmd(cmd: list[str], cwd: Path) -> list[str]:
    if sys.platform.startswith("linux"):
        if shutil.which("bwrap"):
            return [
                "bwrap",
                "--unshare-net",
                "--bind",
                str(cwd),
                str(cwd),
                "--ro-bind",
                "/usr",
                "/usr",
                "--ro-bind-try",
                "/bin",
                "/bin",
                "--ro-bind-try",
                "/lib",
                "/lib",
                "--ro-bind-try",
                "/lib64",
                "/lib64",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--",
                *cmd,
            ]
        if shutil.which("unshare"):
            return ["unshare", "-n", "--", *cmd]
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return [
            "sandbox-exec",
            "-p",
            "(version 1)(allow default)(deny network*)",
            *cmd,
        ]
    return cmd


def run_sandboxed(
    cmd: list[str],
    cwd: Path | str,
    timeout: float = 60.0,
    env_allowlist: Optional[Iterable[str]] = None,
    net: str = "none",
    mode: str = "strict",
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    output_cap: int = 262144,
) -> dict[str, Any]:
    """Execute cmd in cwd with scrubbed env, timeout tree-kill, output cap, and OS net=none."""
    work_dir = Path(cwd).resolve()
    eff_mode = (mode or "strict").strip().lower()
    if eff_mode not in VALID_SANDBOX_MODES:
        eff_mode = "strict"

    net_enforced = False
    actual_cmd = list(cmd)
    if net == "none" and eff_mode != "off":
        if can_enforce_net_none():
            actual_cmd = _wrap_net_none_cmd(actual_cmd, work_dir)
            net_enforced = True
        else:
            if eff_mode == "strict":
                raise SandboxUnavailableError(
                    "Sandbox network denial (net=none) cannot be enforced on this OS under sandbox.mode=strict; refusing unsandboxed execution."
                )
            if eff_mode == "confirm":
                if confirm_callback is None or not confirm_callback(
                    "Confirm Unsandboxed Execution",
                    f"Network denial cannot be enforced on this OS ({sys.platform}). Run unsandboxed?\nCommand: {' '.join(cmd)}",
                ):
                    raise SandboxUnavailableError(
                        "User denied unsandboxed execution where net=none cannot be enforced."
                    )

    env = _build_scrubbed_env(work_dir, env_allowlist=env_allowlist)
    proc = subprocess.Popen(
        actual_cmd,
        cwd=str(work_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=float(timeout))
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc.pid)
        try:
            stdout, stderr = proc.communicate(timeout=2.0)
        except Exception:
            stdout, stderr = "", ""
        rc = -1

    return {
        "returncode": rc,
        "stdout": (stdout or "")[:output_cap],
        "stderr": (stderr or "")[:output_cap],
        "timed_out": timed_out,
        "net_enforced": net_enforced,
    }
