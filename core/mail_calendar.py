"""Stage 5D: Read-only email (IMAP) & calendar (ICS) local store with OS keyring credentials."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import email
from email import policy as email_policy
from email.utils import parseaddr, parsedate_to_datetime
import imaplib
import json
import logging
from pathlib import Path
import re
import sqlite3
import ssl
import threading
import time
from typing import Any, Iterable, Optional

from core.egress import EgressGate
from core.sanitize import sanitize_text
from core.web_reader import extract_readable_text, extract_readable_with_meta

logger = logging.getLogger("furinaos")
_DOMAIN_IN_NAME_RE = re.compile(r"([A-Za-z0-9-]+\.[A-Za-z]{2,})")

_KEYRING_SERVICE = "furinaos.mail"


def _keyring_set(service: str, account: str, secret: str) -> None:
    import os

    kr_file = os.environ.get("FURINAOS_KEYRING_FILE")
    if kr_file:
        p = Path(kr_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        data[f"{service}:{account}"] = secret
        p.write_text(json.dumps(data), encoding="utf-8")
        return
    import keyring

    keyring.set_password(service, account, secret)


def _keyring_get(service: str, account: str) -> Optional[str]:
    import os

    kr_file = os.environ.get("FURINAOS_KEYRING_FILE")
    if kr_file:
        p = Path(kr_file)
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get(f"{service}:{account}")
    import keyring

    return keyring.get_password(service, account)


def store_mail_credential(user_id: str, username: str, secret: str) -> None:
    """Store mail password/token in OS keyring; never persisted in config or job params."""
    _keyring_set(_KEYRING_SERVICE, f"{user_id}:{username}", secret)


def get_mail_credential(user_id: str, username: str) -> Optional[str]:
    """Retrieve mail password/token from OS keyring."""
    return _keyring_get(_KEYRING_SERVICE, f"{user_id}:{username}")


def _parse_ics_dt(raw: str) -> float:
    val = (raw or "").strip()
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S", "%Y%m%d"):
        try:
            dt = datetime.strptime(val, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return time.time()


class MailCalendarStore:
    """Per-user local read-only store for synced emails, Drafts, calendar events, and contacts."""

    def __init__(self, user_root: Path | str, user_id: str = "default") -> None:
        self.user_root = Path(user_root)
        self.user_id = user_id
        self.db_path = self.user_root / "mail_calendar.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mail_messages (
                    message_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body_text TEXT NOT NULL,
                    attachments_json TEXT NOT NULL,
                    received_at REAL NOT NULL,
                    unread INTEGER NOT NULL,
                    data_class TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    auth_results TEXT NOT NULL DEFAULT '',
                    spoof_warning TEXT NOT NULL DEFAULT ''
                )
                """
            )
            for col in ("auth_results", "spoof_warning"):
                try:
                    self._conn.execute(f"ALTER TABLE mail_messages ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    pass
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS imap_sync_state (
                    folder TEXT PRIMARY KEY,
                    uidvalidity TEXT NOT NULL,
                    last_uid INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calendar_events (
                    uid TEXT PRIMARY KEY,
                    summary TEXT NOT NULL,
                    start_ts REAL NOT NULL,
                    end_ts REAL NOT NULL,
                    location TEXT NOT NULL,
                    description TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contacts (
                    email TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    last_seen REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def _upsert_contact(self, raw_addr: str, ts: float) -> None:
        name, addr = parseaddr(raw_addr or "")
        addr = (addr or "").strip().lower()
        if not addr or "@" not in addr:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO contacts (email, name, last_seen)
                VALUES (?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    name=CASE WHEN excluded.name != '' THEN excluded.name ELSE contacts.name END,
                    last_seen=MAX(contacts.last_seen, excluded.last_seen)
                """,
                (addr, (name or addr.split("@")[0]).strip(), ts),
            )
            self._conn.commit()

    @staticmethod
    def _check_spoof(raw_from: str) -> str:
        name, addr = parseaddr(raw_from or "")
        addr_domain = addr.split("@", 1)[1].lower() if "@" in addr else ""
        if not name or not addr_domain:
            return ""
        for m in _DOMAIN_IN_NAME_RE.findall(name):
            dom = m.lower()
            if dom != addr_domain and not addr_domain.endswith("." + dom):
                return f"Display-name domain '{dom}' differs from sender domain '{addr_domain}'"
        return ""

    def ingest_raw_email(self, raw_bytes: bytes, folder: str = "INBOX", unread: bool = True) -> dict[str, Any]:
        msg = email.message_from_bytes(raw_bytes, policy=email_policy.default)
        mid = str(msg.get("Message-ID") or f"<local-{int(time.time() * 1000)}>").strip()
        thread_id = str(msg.get("In-Reply-To") or msg.get("References") or mid).strip().split()[0]
        sender = str(msg.get("From") or "").strip()
        recipient = str(msg.get("To") or "").strip()
        subject = str(msg.get("Subject") or "(no subject)").strip()
        auth_results = str(msg.get("Authentication-Results") or "").strip()
        spoof_warning = self._check_spoof(sender)

        date_hdr = msg.get("Date")
        received_at = time.time()
        if date_hdr:
            try:
                received_at = parsedate_to_datetime(str(date_hdr)).timestamp()
            except Exception:
                pass

        plain_parts: list[str] = []
        html_parts: list[str] = []
        attachments: list[dict[str, Any]] = []

        if msg.is_multipart():
            for part in msg.walk():
                disp = str(part.get_content_disposition() or "").lower()
                ctype = str(part.get_content_type() or "").lower()
                fname = part.get_filename()
                if disp == "attachment" or fname:
                    payload = part.get_payload(decode=True) or b""
                    attachments.append(
                        {"filename": str(fname or "attachment"), "content_type": ctype, "size": len(payload)}
                    )
                    continue
                if ctype == "text/plain":
                    plain_parts.append(str(part.get_content() or ""))
                elif ctype == "text/html":
                    html_parts.append(str(part.get_content() or ""))
        else:
            ctype = str(msg.get_content_type() or "text/plain").lower()
            content = str(msg.get_content() or "")
            if ctype == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)

        if plain_parts:
            body_text = sanitize_text("\n".join(plain_parts)).strip()
        elif html_parts:
            _, body_text, removed_hidden = extract_readable_with_meta("\n".join(html_parts), content_type="text/html")
            if removed_hidden > 0:
                body_text = f"[{removed_hidden} hidden elements removed]\n" + body_text
        else:
            body_text = ""

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO mail_messages (
                    message_id, thread_id, sender, recipient, subject, body_text,
                    attachments_json, received_at, unread, data_class, folder,
                    auth_results, spoof_warning
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'local_only', ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    subject=excluded.subject,
                    body_text=excluded.body_text,
                    attachments_json=excluded.attachments_json,
                    unread=excluded.unread,
                    auth_results=excluded.auth_results,
                    spoof_warning=excluded.spoof_warning
                """,
                (
                    mid,
                    thread_id,
                    sender,
                    recipient,
                    subject,
                    body_text,
                    json.dumps(attachments),
                    received_at,
                    1 if unread else 0,
                    folder,
                    auth_results,
                    spoof_warning,
                ),
            )
            self._conn.commit()
        self._upsert_contact(sender, received_at)
        self._upsert_contact(recipient, received_at)
        return {
            "message_id": mid,
            "thread_id": thread_id,
            "sender": sender,
            "subject": subject,
            "body_text": body_text,
            "received_at": received_at,
            "unread": 1 if unread else 0,
            "auth_results": auth_results,
            "spoof_warning": spoof_warning,
        }

    def _connect_imap(
        self,
        host: str,
        port: int,
        *,
        use_ssl: bool = True,
        starttls: bool = False,
        allow_insecure: bool = False,
    ) -> imaplib.IMAP4:
        if not use_ssl and not starttls and not allow_insecure:
            raise PermissionError(
                "Plaintext IMAP connection refused by default; use SSL/STARTTLS or set allow_insecure=True."
            )
        if use_ssl:
            ctx = ssl.create_default_context()
            return imaplib.IMAP4_SSL(host, port, ssl_context=ctx)
        client = imaplib.IMAP4(host, port)
        if starttls:
            ctx = ssl.create_default_context()
            client.starttls(ssl_context=ctx)
        elif allow_insecure:
            logger.warning("Insecure plaintext IMAP enabled for %s:%s", host, port)
            try:
                from core.audit import AuditLogger

                AuditLogger(self.user_root).record(
                    turn_id="",
                    origin="job",
                    tool="imap_sync_insecure",
                    args={"host": host, "port": port},
                    tainted=False,
                    decision="ALLOW",
                    approver="config",
                    result_summary="Plaintext IMAP allowed via allow_insecure=True",
                )
            except Exception:
                pass
        return client

    def sync_imap(
        self,
        host: str,
        port: int,
        username: str,
        *,
        use_ssl: bool = True,
        starttls: bool = False,
        allow_insecure: bool = False,
        folder: str = "INBOX",
        folder_allowlist: Optional[Iterable[str]] = None,
        batch_size: int = 20,
        batch_delay: float = 0.0,
        max_messages_per_run: int = 50,
        egress: Optional[EgressGate] = None,
        unified_index: Any = None,
        limit: Optional[int] = None,
    ) -> int:
        allowed_folders = list(folder_allowlist) if folder_allowlist is not None else ["INBOX"]
        if folder not in allowed_folders:
            raise PermissionError(f"IMAP folder '{folder}' not in folder_allowlist {allowed_folders}.")
        gate = egress or EgressGate()
        gate.check(purpose="imap_sync", url=f"imap://{host}:{port}")
        secret = get_mail_credential(self.user_id, username)
        if not secret:
            raise ValueError(f"No keyring credential stored for {self.user_id}:{username}")

        cap = int(limit if limit is not None else max_messages_per_run)
        client = self._connect_imap(
            host,
            port,
            use_ssl=use_ssl,
            starttls=starttls,
            allow_insecure=allow_insecure,
        )
        synced = 0
        try:
            client.login(username, secret)
            client.select(folder, readonly=True)
            uv_typ, uv_data = client.response("UIDVALIDITY")
            uidvalidity = str(uv_data[0].decode() if uv_data and isinstance(uv_data[0], bytes) else (uv_data[0] if uv_data else ""))

            with self._lock:
                st_row = self._conn.execute(
                    "SELECT uidvalidity, last_uid FROM imap_sync_state WHERE folder = ?",
                    (folder,),
                ).fetchone()
            prev_uv = st_row["uidvalidity"] if st_row is not None else ""
            last_uid = int(st_row["last_uid"]) if (st_row is not None and prev_uv == uidvalidity) else 0

            typ, data = client.uid("SEARCH", None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return 0
            all_uids = [int(u) for u in data[0].split() if u.isdigit()]
            new_uids = [u for u in all_uids if u > last_uid][-cap:]
            if not new_uids:
                return 0

            max_seen_uid = last_uid
            bsize = max(1, int(batch_size))
            for i in range(0, len(new_uids), bsize):
                batch = new_uids[i : i + bsize]
                for uid in batch:
                    ftyp, fdata = client.uid("FETCH", str(uid), "(FLAGS BODY.PEEK[])")
                    if ftyp != "OK" or not fdata:
                        continue
                    for item in fdata:
                        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                            meta_str = item[0].decode("utf-8", errors="ignore") if isinstance(item[0], bytes) else str(item[0])
                            unread = "\\seen" not in meta_str.lower()
                            rec = self.ingest_raw_email(bytes(item[1]), folder=folder, unread=unread)
                            synced += 1
                            max_seen_uid = max(max_seen_uid, uid)
                            if unified_index is not None:
                                unified_index.upsert(
                                    f"mail:{rec['message_id']}",
                                    source="mail",
                                    uri=f"mail://{rec['message_id']}",
                                    title=rec["subject"],
                                    body=f"From: {rec['sender']}\n{rec['body_text']}",
                                    fetched_at=rec["received_at"],
                                    trust="untrusted",
                                )
                if batch_delay > 0 and i + bsize < len(new_uids):
                    time.sleep(float(batch_delay))

            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO imap_sync_state (folder, uidvalidity, last_uid)
                    VALUES (?, ?, ?)
                    ON CONFLICT(folder) DO UPDATE SET
                        uidvalidity=excluded.uidvalidity,
                        last_uid=excluded.last_uid
                    """,
                    (folder, uidvalidity, max_seen_uid),
                )
                self._conn.commit()
        finally:
            try:
                client.logout()
            except Exception:
                pass
        return synced

    def save_draft_imap(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        host: str = "",
        port: int = 993,
        username: str = "",
        use_ssl: bool = True,
        starttls: bool = False,
        allow_insecure: bool = False,
        drafts_folder: str = "Drafts",
        egress: Optional[EgressGate] = None,
    ) -> tuple[str, str]:
        did = self.save_draft(to, subject, body)
        if not host or not username:
            return did, f"Saved draft {did} (local draft only; not sent)."
        try:
            gate = egress or EgressGate()
            gate.check(purpose="imap_draft", url=f"imap://{host}:{port}")
            secret = get_mail_credential(self.user_id, username)
            if not secret:
                return did, f"Saved draft {did} (local draft only; missing keyring credential)."
            client = self._connect_imap(
                host,
                port,
                use_ssl=use_ssl,
                starttls=starttls,
                allow_insecure=allow_insecure,
            )
            try:
                client.login(username, secret)
                target_folder = drafts_folder
                ltyp, ldata = client.list("", "*")
                if ltyp == "OK" and ldata:
                    for raw_box in ldata:
                        line = raw_box.decode("utf-8", errors="ignore") if isinstance(raw_box, bytes) else str(raw_box)
                        if "\\drafts" in line.lower():
                            parts = line.split('"')
                            if len(parts) >= 2:
                                target_folder = parts[-2]
                                break
                raw_msg = (
                    f"From: {username}\r\nTo: {to}\r\nSubject: {subject}\r\n"
                    f"Message-ID: {did}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}"
                ).encode("utf-8")
                atyp, _ = client.append(target_folder, "\\Draft", None, raw_msg)
                if atyp != "OK":
                    return did, f"Saved draft {did} (local draft only; server rejected APPEND)."
                return did, f"Saved draft {did} to IMAP folder '{target_folder}' (not sent)."
            finally:
                try:
                    client.logout()
                except Exception:
                    pass
        except Exception:
            return did, f"Saved draft {did} (local draft only; not sent)."

    def sync_ics(self, ics_url: str, *, egress: Optional[EgressGate] = None) -> int:
        gate = egress or EgressGate()
        resp = gate.safe_get(ics_url, purpose="calendar_sync", timeout=10.0)
        resp.raise_for_status()
        return self.ingest_ics_text(resp.text)

    def ingest_ics_text(self, text: str) -> int:
        events: list[dict[str, str]] = []
        current: Optional[dict[str, str]] = None
        for raw_line in (text or "").splitlines():
            line = raw_line.strip()
            if line == "BEGIN:VEVENT":
                current = {}
            elif line == "END:VEVENT" and current is not None:
                events.append(current)
                current = None
            elif current is not None and ":" in line:
                k, v = line.split(":", 1)
                k = k.split(";", 1)[0].upper()
                current[k] = v

        count = 0
        with self._lock:
            for ev in events:
                uid = ev.get("UID") or f"evt-{count}-{int(time.time())}"
                self._conn.execute(
                    """
                    INSERT INTO calendar_events (uid, summary, start_ts, end_ts, location, description)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(uid) DO UPDATE SET
                        summary=excluded.summary,
                        start_ts=excluded.start_ts,
                        end_ts=excluded.end_ts,
                        location=excluded.location,
                        description=excluded.description
                    """,
                    (
                        uid,
                        ev.get("SUMMARY", "(untitled)"),
                        _parse_ics_dt(ev.get("DTSTART", "")),
                        _parse_ics_dt(ev.get("DTEND", "")),
                        ev.get("LOCATION", ""),
                        ev.get("DESCRIPTION", ""),
                    ),
                )
                count += 1
            self._conn.commit()
        return count

    def search_mail(self, query: str, unread_only: bool = False, limit: int = 10) -> list[dict[str, Any]]:
        like = f"%{(query or '').strip()}%"
        sql = (
            "SELECT message_id, thread_id, sender, recipient, subject, body_text, attachments_json, "
            "received_at, unread, data_class, folder FROM mail_messages "
            "WHERE (subject LIKE ? OR body_text LIKE ? OR sender LIKE ?) "
        )
        params: list[Any] = [like, like, like]
        if unread_only:
            sql += "AND unread = 1 "
        sql += "ORDER BY received_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def read_mail(self, message_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mail_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def read_thread(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM mail_messages WHERE thread_id = ? ORDER BY received_at ASC",
                (thread_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def summarize_inbox(self, days: int = 7, unread_only: bool = True, limit: int = 200) -> list[dict[str, Any]]:
        cutoff = time.time() - max(1, int(days)) * 86400.0
        sql = "SELECT * FROM mail_messages WHERE folder != 'Drafts' AND received_at >= ? "
        params: list[Any] = [cutoff]
        if unread_only:
            sql += "AND unread = 1 "
        sql += "ORDER BY received_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def save_draft(self, to: str, subject: str, body: str) -> str:
        did = f"<draft-{int(time.time() * 1000)}@local>"
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO mail_messages (
                    message_id, thread_id, sender, recipient, subject, body_text,
                    attachments_json, received_at, unread, data_class, folder
                ) VALUES (?, ?, ?, ?, ?, ?, '[]', ?, 0, 'local_only', 'Drafts')
                """,
                (did, did, self.user_id, to, subject, body, now),
            )
            self._conn.commit()
        return did

    def upcoming_events(self, days: int = 7) -> list[dict[str, Any]]:
        now = time.time() - 3600.0
        end = time.time() + max(1, int(days)) * 86400.0
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM calendar_events WHERE start_ts >= ? AND start_ts <= ? ORDER BY start_ts ASC",
                (now, end),
            ).fetchall()
        return [dict(r) for r in rows]

    def lookup_contacts(self, query: str) -> list[dict[str, Any]]:
        like = f"%{(query or '').strip()}%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT email, name, last_seen FROM contacts WHERE email LIKE ? OR name LIKE ? ORDER BY last_seen DESC LIMIT 20",
                (like, like),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def test_imap_connection(
    host: str,
    port: int,
    username: str,
    *,
    user_id: str = "default",
    use_ssl: bool = True,
    starttls: bool = False,
    allow_insecure: bool = False,
) -> dict[str, Any]:
    """Test IMAP login, LIST folders/special-use, UIDVALIDITY, and 1 header fetch without storing anything."""
    if not use_ssl and not starttls and not allow_insecure:
        raise PermissionError(
            "Plaintext IMAP connection refused by default; use SSL/STARTTLS or set allow_insecure=True."
        )
    secret = get_mail_credential(user_id, username)
    if not secret:
        raise ValueError(f"No keyring credential stored for {user_id}:{username}")

    if use_ssl:
        client: imaplib.IMAP4 = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context())
    else:
        client = imaplib.IMAP4(host, port)
        if starttls:
            client.starttls(ssl_context=ssl.create_default_context())

    folders: list[str] = []
    uidvalidity = ""
    total_messages = 0
    sample_header_ok = False
    try:
        client.login(username, secret)
        ltyp, ldata = client.list("", "*")
        if ltyp == "OK" and ldata:
            for item in ldata:
                folders.append(item.decode("utf-8", errors="ignore") if isinstance(item, bytes) else str(item))

        client.select("INBOX", readonly=True)
        _, uv_data = client.response("UIDVALIDITY")
        if uv_data:
            uidvalidity = str(uv_data[0].decode() if isinstance(uv_data[0], bytes) else uv_data[0])

        styp, sdata = client.uid("SEARCH", None, "ALL")
        if styp == "OK" and sdata and sdata[0]:
            uids = [int(u) for u in sdata[0].split() if u.isdigit()]
            total_messages = len(uids)
            if uids:
                ftyp, _ = client.uid("FETCH", str(uids[-1]), "(BODY.PEEK[HEADER])")
                sample_header_ok = ftyp == "OK"
    finally:
        try:
            client.logout()
        except Exception:
            pass

    return {
        "folders": folders,
        "uidvalidity": uidvalidity,
        "total_messages": total_messages,
        "would_sync": min(total_messages, 50),
        "sample_header_ok": sample_header_ok,
    }
