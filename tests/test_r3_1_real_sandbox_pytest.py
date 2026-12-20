import os
from pathlib import Path
import shutil
import sys

import pytest

from core.sandbox import probe_sandbox_capabilities, run_sandboxed


def _create_toy_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "test_toy.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )


def test_r3_1_linux_bwrap_runs_real_pytest_and_blocks_secrets_and_network(tmp_path, monkeypatch):
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux bwrap test skipped on non-Linux platform")
    net_ok, fs_ok = probe_sandbox_capabilities(backend="native")
    if not (net_ok and fs_ok and shutil.which("bwrap")):
        if os.environ.get("FURINAOS_REQUIRE_SANDBOX") == "bwrap":
            pytest.fail("FURINAOS_REQUIRE_SANDBOX=bwrap set, but bwrap is unavailable")
        pytest.skip("bubblewrap (bwrap) not available or unprivileged userns disabled")

    monkeypatch.setenv("FURINAOS_GITHUB_TOKEN", "ghp_secret_in_env")
    repo = tmp_path / "toy_repo"
    _create_toy_repo(repo)

    # 1. Real python -m pytest -q passes under strict
    res = run_sandboxed(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=repo,
        timeout=30.0,
        net="none",
        mode="strict",
        backend="native",
    )
    assert res["net_enforced"] is True
    assert res["fs_confined"] is True
    assert res["returncode"] == 0, f"stderr={res['stderr']}"
    assert "1 passed" in res["stdout"]

    # 2. Secret-read in real $HOME fails, delete in $HOME fails, env scrubbed, network blocked
    home_secret = Path.home() / ".furina_r3_secret"
    home_secret.write_text("TOP_SECRET", encoding="utf-8")
    try:
        probe_code = "\n".join(
            [
                "import os, socket",
                "assert os.environ.get('FURINAOS_GITHUB_TOKEN') is None",
                "try:",
                f"    open(r'{home_secret}').read()",
                "    raise AssertionError('read succeeded')",
                "except OSError:",
                "    pass",
                "s = socket.socket()",
                "try:",
                "    s.connect(('1.1.1.1', 80))",
                "    raise AssertionError('net succeeded')",
                "except OSError:",
                "    pass",
                "print('ALL_CONFINED')",
            ]
        )
        res2 = run_sandboxed(
            [sys.executable, "-c", probe_code],
            cwd=repo,
            timeout=15.0,
            net="none",
            mode="strict",
            backend="native",
        )
        assert res2["returncode"] == 0, f"stderr={res2['stderr']}"
        assert "ALL_CONFINED" in res2["stdout"]
    finally:
        home_secret.unlink(missing_ok=True)


def test_r3_1_macos_sandbox_exec_runs_real_pytest(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("macOS sandbox-exec test skipped on non-macOS platform")
    net_ok, fs_ok = probe_sandbox_capabilities(backend="native")
    if not (net_ok and fs_ok):
        if os.environ.get("FURINAOS_REQUIRE_SANDBOX") == "sandbox-exec":
            pytest.fail("FURINAOS_REQUIRE_SANDBOX=sandbox-exec set, but sandbox-exec is unavailable")
        pytest.skip("macOS sandbox-exec unavailable")

    repo = tmp_path / "toy_repo"
    _create_toy_repo(repo)
    res = run_sandboxed(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=repo,
        timeout=30.0,
        net="none",
        mode="strict",
        backend="native",
    )
    assert res["net_enforced"] is True
    assert res["fs_confined"] is True
    assert res["returncode"] == 0, f"stderr={res['stderr']}"
    assert "1 passed" in res["stdout"]


def test_r3_1_docker_backend_runs_real_pytest(tmp_path):
    net_ok, fs_ok = probe_sandbox_capabilities(backend="docker")
    if not (net_ok and fs_ok):
        if os.environ.get("FURINAOS_REQUIRE_SANDBOX") == "docker":
            pytest.fail("FURINAOS_REQUIRE_SANDBOX=docker set, but Docker daemon is unavailable")
        pytest.skip("Docker daemon unavailable")

    repo = tmp_path / "toy_repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "test_toy.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
        encoding="utf-8",
    )
    res = run_sandboxed(
        ["python", "-B", "-m", "unittest", "test_toy.py"],
        cwd=repo,
        timeout=60.0,
        net="none",
        mode="strict",
        backend="docker",
    )
    assert res["net_enforced"] is True
    assert res["fs_confined"] is True
    assert res["returncode"] == 0, f"stderr={res['stderr']}"


def test_r3_5_tree_kill_timeout_under_sandbox(tmp_path):
    """Verify timeout tree-kill terminates process + children (including bwrap --unshare-pid on Linux)."""
    repo = tmp_path / "tree_repo"
    repo.mkdir(parents=True, exist_ok=True)
    code = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "time.sleep(30)"
    )
    use_strict = sys.platform.startswith("linux") and bool(shutil.which("bwrap"))
    mode = "strict" if use_strict else "off"
    res = run_sandboxed(
        [sys.executable, "-c", code],
        cwd=repo,
        timeout=0.5,
        net="none",
        mode=mode,
        backend="native",
    )
    assert res["timed_out"] is True
    assert res["returncode"] == -1
