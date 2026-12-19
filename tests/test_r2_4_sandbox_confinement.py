from pathlib import Path
import sys

import pytest

from core.sandbox import SandboxUnavailableError, probe_sandbox_capabilities, run_sandboxed


def test_r2_4_sandbox_returns_fs_confined_and_strict_blocks_home_read(tmp_path):
    net_ok, fs_ok = probe_sandbox_capabilities(backend="native")
    home_secret = Path.home() / ".furina_test_secret_probe"
    cmd = [sys.executable, "-c", f"print(open(r'{home_secret}').read())"]

    if not (net_ok and fs_ok):
        with pytest.raises(SandboxUnavailableError, match="strict"):
            run_sandboxed(cmd, cwd=tmp_path, net="none", mode="strict")
    else:
        res = run_sandboxed(cmd, cwd=tmp_path, net="none", mode="strict")
        assert res["net_enforced"] is True
        assert res["fs_confined"] is True
        assert res["returncode"] != 0

    # Confirm mode must state exactly what is not enforced when fs_confined or net_enforced is False
    if not (net_ok and fs_ok):
        seen_msgs = []
        with pytest.raises(SandboxUnavailableError):
            run_sandboxed(
                [sys.executable, "-c", "print('hi')"],
                cwd=tmp_path,
                net="none",
                mode="confirm",
                confirm_callback=lambda t, m: seen_msgs.append(m) and False,
            )
        assert len(seen_msgs) == 1
        assert "fs_confined" in seen_msgs[0]
        assert "net_enforced" in seen_msgs[0]


def test_r2_4_unshare_only_reports_fs_confined_false(tmp_path, monkeypatch):
    # Simulate Linux where only unshare exists (no bwrap)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/unshare" if name == "unshare" else None)

    class _OkProc:
        returncode = 0

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _OkProc())
    net_ok, fs_ok = probe_sandbox_capabilities(backend="native")
    assert net_ok is True
    assert fs_ok is False

    # Under strict, unshare-only must refuse because fs_confined=False
    with pytest.raises(SandboxUnavailableError, match="fs_confined"):
        run_sandboxed([sys.executable, "-c", "print('hi')"], cwd=tmp_path, net="none", mode="strict")
