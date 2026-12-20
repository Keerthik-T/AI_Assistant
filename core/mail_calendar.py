"""Stage 5D: Read-only email (IMAP) & calendar (ICS) local store with OS keyring credentials."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import email
from email import policy as email_policy
from email.utils import parseaddr, parsedate_to_datetime
import imaplib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Optional

from core.egress import EgressGate
from core.web_reader import extract_readable_text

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
                    folder TEXT NOT NULL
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

    def ingest_raw_email(self, raw_bytes: bytes, folder: str = "INBOX", unread: bool = True) -> dict[str, Any]:
        msg = email.message_from_bytes(raw_bytes, policy=email_policy.default)
        mid = str(msg.get("Message-ID") or f"<local-{int(time.time() * 1000)}>").strip()
        thread_id = str(msg.get("In-Reply-To") or msg.get("References") or mid).strip().split()[0]
        sender = str(msg.get("From") or "").strip()
        recipient = str(msg.get("To") or "").strip()
        subject = str(msg.get("Subject") or "(no subject)").strip()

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
            body_text = "\n".join(plain_parts).strip()
        elif html_parts:
            _, body_text = extract_readable_text("\n".join(html_parts), content_type="text/html")
        else:
            body_text = ""

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO mail_messages (
                    message_id, thread_id, sender, recipient, subject, body_text,
                    attachments_json, received_at, unread, data_class, folder
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'local_only', ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    subject=excluded.subject,
                    body_text=excluded.body_text,
                    attachments_json=excluded.attachments_json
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
        }

    def sync_imap(
        self,
        host: str,
        port: int,
        username: str,
        *,
        use_ssl: bool = True,
        folder: str = "INBOX",
        egress: Optional[EgressGate] = None,
        unified_index: Any = None,
        limit: int = 50,
    ) -> int:
        gate = egress or EgressGate()
        gate.check(purpose="imap_sync", url=f"imap://{host}:{port}")
        secret = get_mail_credential(self.user_id, username)
        if not secret:
            raise ValueError(f"No keyring credential stored for {self.user_id}:{username}")

        client = imaplib.IMAP4_SSL(host, port) if use_ssl else imaplib.IMAP4(host, port)
        synced = 0
        try:
            client.login(username, secret)
            client.select(folder, readonly=True)
            typ, data = client.search(None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return 0
            msg_nums = data[0].split()[-limit:]
            for num in msg_nums:
                ftyp, fdata = client.fetch(num, "(RFC822)")
                if ftyp != "OK" or not fdata:
                    continue
                for item in fdata:
                    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                        rec = self.ingest_raw_email(bytes(item[1]), folder=folder, unread=True)
                        synced += 1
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
        finally:
            try:
                client.logout()
            except Exception:
                pass
        return synced

    def sync_ics(self, ics_url: str, *, egress: Optional[EgressGate] = None) -> int:
        gate = egress or EgressGate()
        resp = gate.get(ics_url, purpose="calendar_sync", timeout=10.0)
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

    def summarize_inbox(self, days: int = 7, unread_only: bool = True) -> list[dict[str, Any]]:
        cutoff = time.time() - max(1, int(days)) * 86400.0
        sql = "SELECT * FROM mail_messages WHERE folder != 'Drafts' AND received_at >= ? "
        params: list[Any] = [cutoff]
        if unread_only:
            sql += "AND unread = 1 "
        sql += "ORDER BY received_at DESC LIMIT 50"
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
