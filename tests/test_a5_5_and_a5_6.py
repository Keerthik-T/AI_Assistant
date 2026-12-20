import subprocess
from pathlib import Path

from core.audit import AuditLogger
from furinaos import main as cli_main


def test_a5_5_no_tracked_patch_files_or_large_files():
    repo = Path(__file__).resolve().parent.parent
    gi = (repo / ".gitignore").read_text(encoding="utf-8")
    assert "*.patch" in gi
    assert "*.orig" in gi

    out = subprocess.check_output(["git", "ls-files"], cwd=str(repo), text=True)
    for rel in out.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        assert not rel.endswith(".patch"), f"Tracked patch file in repo: {rel}"
        p = repo / rel
        if p.is_file():
            assert p.stat().st_size <= 1024 * 1024, f"Tracked file > 1 MB: {rel}"


def test_a5_6_audit_key_beside_log_warns_in_doctor_and_strict_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    monkeypatch.delenv("FURINAOS_KEYRING_FILE", raising=False)
    # Simulate keyring unavailable -> fallback creates <user_root>/audit.key
    import sys

    monkeypatch.setitem(sys.modules, "keyring", None)
    user_root = tmp_path / "users" / "alice"
    aud = AuditLogger(user_root)
    aud.record(turn_id="t1", origin="user", tool="m", args={}, tainted=False, decision="ALLOW", approver="alice", result_summary="ok")
    assert (user_root / "audit.key").exists()

    rc_strict = cli_main(["doctor", "--strict"])
    out = capsys.readouterr().out
    assert "audit key" in out.lower() or "tamper" in out.lower()
    assert rc_strict != 0

    # Custom audit.key_path works
    ext_key = tmp_path / "external_usb" / "audit.key"
    aud2 = AuditLogger(tmp_path / "users" / "bob", key_path=ext_key)
    aud2.record(turn_id="t2", origin="user", tool="m", args={}, tainted=False, decision="ALLOW", approver="bob", result_summary="ok")
    assert ext_key.exists()
    assert aud2.verify()[0] is True
