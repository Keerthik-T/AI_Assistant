"""Subprocess sandbox with scrubbed env, process-tree kill, output cap, and net+fs confinement."""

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
VALID_SANDBOX_BACKENDS = frozenset({"native", "docker", "podman"})


class SandboxUnavailableError(PermissionError):
    """Raised when sandbox.mode=strict cannot enforce requested isolation on this OS."""


def probe_sandbox_capabilities(backend: str = "native") -> tuple[bool, bool]:
    """Return (net_enforced, fs_confined) for the selected sandbox backend on this host."""
    eff_backend = (backend or "native").strip().lower()
    if eff_backend in ("docker", "podman"):
        if not shutil.which(eff_backend):
            return False, False
        try:
            p = subprocess.run(
                [eff_backend, "info"],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            ok = p.returncode == 0
            return ok, ok
        except Exception:
            return False, False

    if sys.platform.startswith("linux"):
        if shutil.which("bwrap"):
            try:
                p = subprocess.run(
                    [
                        "bwrap",
                        "--ro-bind",
                        "/",
                        "/",
                        "--dev",
                        "/dev",
                        "--proc",
                        "/proc",
                        "--tmpfs",
                        "/tmp",
                        "--unshare-net",
                        "--unshare-pid",
                        "--unshare-ipc",
                        "--new-session",
                        "--die-with-parent",
                        "--",
                        "true",
                    ],
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                )
                if p.returncode == 0:
                    return True, True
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
                    return True, False
            except Exception:
                pass
        return False, False

    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        try:
            p = subprocess.run(
                ["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", "/usr/bin/true"],
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            ok = p.returncode == 0
            return ok, ok
        except Exception:
            return False, False

    return False, False


def can_enforce_net_none(backend: str = "native") -> bool:
    """Return True if network denial can be enforced."""
    net_ok, _ = probe_sandbox_capabilities(backend=backend)
    return net_ok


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


def _wrap_confined_cmd(
    cmd: list[str],
    cwd: Path,
    backend: str,
    net_enforced: bool,
    fs_confined: bool,
) -> list[str]:
    if backend in ("docker", "podman"):
        return [
            backend,
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "-v",
            f"{cwd}:{cwd}",
            "-w",
            str(cwd),
            "python:3.12-slim",
            *cmd,
        ]
    if sys.platform.startswith("linux"):
        if fs_confined and shutil.which("bwrap"):
            return [
                "bwrap",
                "--ro-bind",
                "/",
                "/",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/tmp",
                "--bind",
                str(cwd),
                str(cwd),
                "--tmpfs",
                str(Path.home()),
                "--unshare-net",
                "--unshare-pid",
                "--unshare-ipc",
                "--new-session",
                "--die-with-parent",
                "--",
                *cmd,
            ]
        if net_enforced and shutil.which("unshare"):
            return ["unshare", "-n", "--", *cmd]
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        extra_reads = sorted(
            {
                str(Path(p).resolve())
                for p in (sys.prefix, sys.exec_prefix, Path(sys.executable).resolve().parent.parent)
                if p
            }
        )
        extra_subpaths = "".join(f'(subpath "{p}")' for p in extra_reads)
        profile = (
            "(version 1)"
            "(deny default)"
            "(allow process*)"
            "(allow sysctl-read)"
            "(allow mach-lookup)"
            "(allow file-read-metadata)"
            f'(allow file-read* (subpath "/System")(subpath "/usr")(subpath "/Library")(subpath "/bin")(subpath "/sbin")(subpath "/opt")(subpath "/etc")(subpath "/private/etc")(subpath "/tmp")(subpath "/var")(subpath "/private/var")(subpath "/private/tmp")(subpath "/dev")(subpath "{cwd}"){extra_subpaths})'
            f'(allow file-write* (subpath "{cwd}")(subpath "/private/tmp")(subpath "/tmp")(subpath "/dev"))'
        )
        return ["sandbox-exec", "-p", profile, *cmd]
    return cmd


def run_sandboxed(
    cmd: list[str],
    cwd: Path | str,
    timeout: float = 60.0,
    env_allowlist: Optional[Iterable[str]] = None,
    net: str = "none",
    mode: str = "strict",
    backend: str = "native",
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    output_cap: int = 262144,
) -> dict[str, Any]:
    """Execute cmd in cwd with scrubbed env, timeout tree-kill, output cap, and net+fs confinement."""
    work_dir = Path(cwd).resolve()
    eff_mode = (mode or "strict").strip().lower()
    if eff_mode not in VALID_SANDBOX_MODES:
        eff_mode = "strict"
    eff_backend = (backend or "native").strip().lower()
    if eff_backend not in VALID_SANDBOX_BACKENDS:
        eff_backend = "native"

    net_enforced = False
    fs_confined = False
    actual_cmd = list(cmd)

    if eff_mode != "off":
        net_enforced, fs_confined = probe_sandbox_capabilities(backend=eff_backend)
        needs_net = net == "none"
        fully_confined = (not needs_net or net_enforced) and fs_confined
        if not fully_confined:
            missing = []
            if needs_net and not net_enforced:
                missing.append("net_enforced=False")
            if not fs_confined:
                missing.append("fs_confined=False")
            detail = ", ".join(missing)
            if eff_mode == "strict":
                raise SandboxUnavailableError(
                    f"Sandbox strict mode refused execution ({detail}) on {sys.platform}/{eff_backend}."
                )
            if eff_mode == "confirm":
                if confirm_callback is None or not confirm_callback(
                    "Confirm Partially Confined Execution",
                    f"Sandbox cannot enforce full isolation ({detail}; net_enforced={net_enforced}, fs_confined={fs_confined}). Run anyway?\nCommand: {' '.join(cmd)}",
                ):
                    raise SandboxUnavailableError(
                        f"User denied execution where sandbox could not enforce ({detail})."
                    )
        actual_cmd = _wrap_confined_cmd(
            actual_cmd,
            work_dir,
            backend=eff_backend,
            net_enforced=net_enforced,
            fs_confined=fs_confined,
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
        "fs_confined": fs_confined,
    }
