import socket
import threading

import pytest

import core.mail_calendar as mc
from core.egress import EgressGate
from core.mail_calendar import MailCalendarStore, store_mail_credential
from tools import AgentTools, build_tool_registry


def _start_uid_imap_stub(initial_msgs: list[tuple[int, str, bytes]], uidvalidity: str = "1001"):
    """Minimal IMAP4rev1 stub supporting CAPABILITY, LOGIN, LIST, SELECT, UID SEARCH, UID FETCH, APPEND, LOGOUT."""
    state = {
        "uidvalidity": uidvalidity,
        "msgs": list(initial_msgs),  # list of (uid, flags_str, raw_bytes)
        "fetches": [],
        "appends": [],
    }
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(5)
    port = srv_sock.getsockname()[1]
    stop = threading.Event()

    def _handle(conn: socket.socket):
        with conn:
            conn.sendall(b"* OK UIDIMAP ready\r\n")
            buf = b""
            while not stop.is_set():
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\r\n" in buf:
                    line_b, buf = buf.split(b"\r\n", 1)
                    line = line_b.decode("utf-8", errors="ignore").strip()
                    if not line:
                        continue
                    parts = line.split(" ", 2)
                    tag = parts[0]
                    cmd = parts[1].upper() if len(parts) > 1 else ""
                    rest = parts[2] if len(parts) > 2 else ""

                    if cmd == "CAPABILITY":
                        conn.sendall(b"* CAPABILITY IMAP4rev1 UIDPLUS SPECIAL-USE\r\n" + f"{tag} OK CAPABILITY\r\n".encode())
                    elif cmd == "LOGIN":
                        conn.sendall(f"{tag} OK LOGIN\r\n".encode())
                    elif cmd == "LIST":
                        conn.sendall(b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n* LIST (\\Drafts \\HasNoChildren) "/" "Drafts"\r\n' + f"{tag} OK LIST\r\n".encode())
                    elif cmd in ("SELECT", "EXAMINE"):
                        conn.sendall(
                            f"* {len(state['msgs'])} EXISTS\r\n* OK [UIDVALIDITY {state['uidvalidity']}] UIDs valid\r\n{tag} OK [READ-ONLY] SELECT\r\n".encode()
                        )
                    elif cmd == "UID":
                        sub_parts = rest.split(" ", 2)
                        sub = sub_parts[0].upper()
                        if sub == "SEARCH":
                            uids = " ".join(str(u) for u, _, _ in state["msgs"])
                            conn.sendall(f"* SEARCH {uids}\r\n{tag} OK UID SEARCH\r\n".encode())
                        elif sub == "FETCH":
                            seq_arg = sub_parts[1]
                            if ":" in seq_arg:
                                a, b = seq_arg.split(":", 1)
                                lo = int(a)
                                hi = 10**9 if b == "*" else int(b)
                                wanted = [m for m in state["msgs"] if lo <= m[0] <= hi]
                            else:
                                wanted_ids = {int(x) for x in seq_arg.split(",") if x.isdigit()}
                                wanted = [m for m in state["msgs"] if m[0] in wanted_ids]
                            for idx, (uid, flags, raw) in enumerate(wanted, 1):
                                state["fetches"].append(uid)
                                conn.sendall(
                                    f"* {idx} FETCH (UID {uid} FLAGS ({flags}) BODY[] {{{len(raw)}}}\r\n".encode()
                                    + raw
                                    + b")\r\n"
                                )
                            conn.sendall(f"{tag} OK UID FETCH\r\n".encode())
                        else:
                            conn.sendall(f"{tag} OK UID\r\n".encode())
                    elif cmd == "APPEND":
                        # Expect literal {N}
                        lit_size = 0
                        if "{" in rest and "}" in rest:
                            lit_size = int(rest.split("{", 1)[1].split("}", 1)[0])
                        conn.sendall(b"+ Ready for literal data\r\n")
                        while len(buf) < lit_size + 2:
                            more = conn.recv(4096)
                            if not more:
                                break
                            buf += more
                        lit_data = buf[:lit_size]
                        buf = buf[lit_size + 2 :] if len(buf) >= lit_size + 2 else b""
                        state["appends"].append((rest, lit_data))
                        conn.sendall(f"{tag} OK APPEND completed\r\n".encode())
                    elif cmd == "LOGOUT":
                        conn.sendall(b"* BYE\r\n" + f"{tag} OK LOGOUT\r\n".encode())
                        return
                    else:
                        conn.sendall(f"{tag} OK {cmd}\r\n".encode())

    def _accept():
        srv_sock.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv_sock.accept()
                threading.Thread(target=_handle, args=(c,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break

    threading.Thread(target=_accept, daemon=True).start()
    return srv_sock, stop, port, state


def test_wp_a4_incremental_sync_uidvalidity_seen_flag_tls_and_append(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_KEYRING_FILE", str(tmp_path / "kr.json"))
    store_mail_credential("alice", "alice@example.com", "pw123")

    m1 = b'From: "support@acme.com" <evil@attacker.test>\r\nSubject: Seen Mail\r\nMessage-ID: <u1@ex>\r\nAuthentication-Results: mx.ex; spf=fail\r\n\r\nAlready read'
    m2 = b"From: bob@example.com\r\nSubject: Unread Mail\r\nMessage-ID: <u2@ex>\r\n\r\nNew unread"
    sock, stop, port, state = _start_uid_imap_stub([(1, "\\Seen", m1), (2, "", m2)], uidvalidity="1001")

    gate = EgressGate(mode="online", trusted_hosts=["127.0.0.1"])
    mc_store = MailCalendarStore(tmp_path, user_id="alice")
    try:
        # 1. Plaintext refused by default
        with pytest.raises(PermissionError):
            mc_store.sync_imap("127.0.0.1", port, "alice@example.com", use_ssl=False, egress=gate)

        # 2. With allow_insecure=True, syncs UIDs 1 & 2, respects \Seen flag and spoof warning
        c1 = mc_store.sync_imap("127.0.0.1", port, "alice@example.com", use_ssl=False, allow_insecure=True, egress=gate)
        assert c1 == 2
        assert state["fetches"] == [1, 2]
        seen_row = mc_store.read_mail("<u1@ex>")
        unread_row = mc_store.read_mail("<u2@ex>")
        assert seen_row["unread"] == 0
        assert unread_row["unread"] == 1
        assert "spf=fail" in (seen_row.get("auth_results") or "")
        assert seen_row.get("spoof_warning")

        # 3. Second sync fetches nothing new
        state["fetches"].clear()
        c2 = mc_store.sync_imap("127.0.0.1", port, "alice@example.com", use_ssl=False, allow_insecure=True, egress=gate)
        assert c2 == 0
        assert state["fetches"] == []

        # 4. UIDVALIDITY change resyncs
        state["uidvalidity"] = "2002"
        c3 = mc_store.sync_imap("127.0.0.1", port, "alice@example.com", use_ssl=False, allow_insecure=True, egress=gate)
        assert c3 == 2
        assert state["fetches"] == [1, 2]

        # 5. IMAP APPEND creates draft on stub; offline/no-server fallback says "local draft only"
        did, msg = mc_store.save_draft_imap(
            to="bob@example.com",
            subject="Hi Bob",
            body="Draft body",
            host="127.0.0.1",
            port=port,
            username="alice@example.com",
            use_ssl=False,
            allow_insecure=True,
            egress=gate,
        )
        assert len(state["appends"]) == 1
        assert "Drafts" in state["appends"][0][0]
        assert "local draft only" not in msg.lower()

        did2, msg2 = mc_store.save_draft_imap(to="bob@example.com", subject="Offline", body="Local only")
        assert "local draft only" in msg2.lower()

        # 6. contacts_lookup must have reads_external=True
        reg = build_tool_registry(AgentTools(user_root=tmp_path))
        assert reg.resolve("contacts_lookup").reads_external is True
    finally:
        mc_store.close()
        stop.set()
        sock.close()
