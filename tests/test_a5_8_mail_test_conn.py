from core.mail_calendar import store_mail_credential
from furinaos import main as cli_main
from tests.test_wp_a4_mail_sync import _start_uid_imap_stub


def test_a5_8_mail_test_connection_against_imap_stub_prints_counts_only_and_no_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    monkeypatch.setenv("FURINAOS_KEYRING_FILE", str(tmp_path / "kr.json"))
    secret_pw = "super-secret-app-pw-XYZ"
    store_mail_credential("default", "alice@example.com", secret_pw)

    m1 = b"From: bob@example.com\r\nSubject: Hello Header\r\nMessage-ID: <h1@ex>\r\n\r\nBody text"
    sock, stop, port, state = _start_uid_imap_stub([(1, "", m1)], uidvalidity="7777")
    try:
        rc = cli_main(
            [
                "mail",
                "test-connection",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--user",
                "alice@example.com",
                "--allow-insecure",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "UIDVALIDITY" in out and "7777" in out
        assert "INBOX" in out and "Drafts" in out
        assert "would_sync" in out.lower() or "count" in out.lower()
        assert secret_pw not in out
        # Must NOT create mail_calendar.db (stores nothing)
        assert not (tmp_path / "users" / "default" / "mail_calendar.db").exists()
    finally:
        stop.set()
        sock.close()
