import json

from core.audit import AuditLogger
from furinaos import main as cli_main


def test_wp_a8_audit_hmac_and_head_detects_truncation_and_missing_head(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    monkeypatch.setenv("FURINAOS_KEYRING_FILE", str(tmp_path / "kr.json"))
    user_root = tmp_path / "users" / "alice"
    aud = AuditLogger(user_root)
    aud.record(turn_id="t1", origin="user", tool="metrics", args={}, tainted=False, decision="ALLOW", approver="alice", result_summary="ok")
    aud.record(turn_id="t2", origin="user", tool="metrics", args={}, tainted=False, decision="ALLOW", approver="alice", result_summary="ok2")

    head_path = user_root / "audit.head"
    assert head_path.exists()
    head = json.loads(head_path.read_text(encoding="utf-8"))
    assert head["count"] == 2
    assert "hmac" in aud.tail(limit=1)[0]
    assert cli_main(["audit", "verify", "--user", "alice"]) == 0

    # 1. Tail truncation (delete last line) -> verify must fail
    lines = aud.audit_path.read_text(encoding="utf-8").splitlines()
    aud.audit_path.write_text(lines[0] + "\n", encoding="utf-8")
    assert cli_main(["audit", "verify", "--user", "alice"]) != 0

    # 2. Restore lines, delete audit.head -> verify must fail
    aud.audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    head_path.unlink()
    assert cli_main(["audit", "verify", "--user", "alice"]) != 0


def test_wp_a8_furinaos_doctor_runs_and_reports_capabilities(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    rc = cli_main(["doctor"])
    out = capsys.readouterr().out
    assert "sandbox" in out.lower()
    assert "network" in out.lower()
    assert "num_ctx" in out.lower()
    assert isinstance(rc, int)
