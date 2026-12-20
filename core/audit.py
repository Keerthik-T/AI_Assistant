"""Append-only per-user audit log (audit.jsonl) and pre-mutation file undo store."""

import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import threading
import time
from typing import Any, Optional
import uuid

from guardrails import PIIRedactor

logger = logging.getLogger("furinaos")


class AuditLogger:
    """Thread-safe append-only hash-chained JSONL audit logger at <user_root>/audit.jsonl."""

    GENESIS_HASH = "0" * 64

    def __init__(self, user_root: Path, key_path: Optional[Path | str] = None) -> None:
        self.user_root = Path(user_root)
        self.audit_path = self.user_root / "audit.jsonl"
        self.head_path = self.user_root / "audit.head"
        self._explicit_key_path = Path(key_path).expanduser() if key_path else None
        self._lock = threading.Lock()
        self._redactor = PIIRedactor()

    def _get_hmac_key(self) -> bytes:
        uid = self.user_root.name or "default"
        cfg_key_path = self._explicit_key_path
        if cfg_key_path is None:
            try:
                from config_loader import get_config

                raw_kp = str((get_config().get("audit") or {}).get("key_path") or "").strip()
                if raw_kp:
                    cfg_key_path = Path(raw_kp).expanduser()
            except Exception:
                pass
        if cfg_key_path is not None:
            cfg_key_path.parent.mkdir(parents=True, exist_ok=True)
            if cfg_key_path.exists():
                return bytes.fromhex(cfg_key_path.read_text(encoding="utf-8").strip())
            new_hex = secrets.token_hex(32)
            cfg_key_path.write_text(new_hex, encoding="utf-8")
            try:
                os.chmod(cfg_key_path, 0o600)
            except OSError:
                pass
            return bytes.fromhex(new_hex)
        kr_file = os.environ.get("FURINAOS_KEYRING_FILE")
        if kr_file:
            p = Path(kr_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            k = f"furinaos.audit:{uid}"
            if k not in data:
                data[k] = secrets.token_hex(32)
                p.write_text(json.dumps(data), encoding="utf-8")
            return bytes.fromhex(data[k])
        try:
            import keyring

            existing = keyring.get_password("furinaos.audit", uid)
            if existing:
                return bytes.fromhex(existing)
            new_hex = secrets.token_hex(32)
            keyring.set_password("furinaos.audit", uid, new_hex)
            return bytes.fromhex(new_hex)
        except Exception:
            key_path = self.user_root / "audit.key"
            if key_path.exists():
                return bytes.fromhex(key_path.read_text(encoding="utf-8").strip())
            self.user_root.mkdir(parents=True, exist_ok=True)
            new_hex = secrets.token_hex(32)
            key_path.write_text(new_hex, encoding="utf-8")
            try:
                os.chmod(key_path, 0o600)
            except OSError:
                pass
            logger.warning("Audit HMAC key stored in %s (0600 fallback; keyring unavailable).", key_path)
            return bytes.fromhex(new_hex)

    @staticmethod
    def _compute_record_hash(entry: dict[str, Any]) -> str:
        payload = {k: v for k, v in entry.items() if k not in ("record_hash", "hmac")}
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _last_hash_and_count_locked(self) -> tuple[str, int]:
        if not self.audit_path.exists():
            return self.GENESIS_HASH, 0
        lines = [ln for ln in self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            return self.GENESIS_HASH, 0
        try:
            last = json.loads(lines[-1])
            return str(last.get("record_hash") or self.GENESIS_HASH), len(lines)
        except ValueError:
            return self.GENESIS_HASH, len(lines)

    def record(
        self,
        *,
        turn_id: str,
        origin: str,
        tool: str,
        args: Any,
        tainted: bool,
        decision: str,
        approver: str,
        result_summary: str,
        job_id: str = "",
    ) -> None:
        raw_args = json.dumps(args, default=str, sort_keys=True)
        args_hash = hashlib.sha256(raw_args.encode("utf-8")).hexdigest()[:16]
        redacted = self._redactor.redact(raw_args)["text"]
        with self._lock:
            prev_hash, prev_count = self._last_hash_and_count_locked()
            entry = {
                "timestamp": time.time(),
                "turn_id": turn_id,
                "job_id": job_id,
                "origin": origin,
                "tool": tool,
                "args_redacted": redacted[:500],
                "args_hash": args_hash,
                "tainted": bool(tainted),
                "decision": decision,
                "approver": approver,
                "result_summary": (result_summary or "")[:300],
                "prev_hash": prev_hash,
            }
            rec_hash = self._compute_record_hash(entry)
            entry["record_hash"] = rec_hash
            key = self._get_hmac_key()
            entry["hmac"] = hmac.new(key, rec_hash.encode("utf-8"), hashlib.sha256).hexdigest()
            line = json.dumps(entry) + "\n"
            self.user_root.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8") as fh:
                fh.write(line)
            self.head_path.write_text(
                json.dumps({"head_hash": rec_hash, "count": prev_count + 1}),
                encoding="utf-8",
            )

    def verify(self) -> tuple[bool, str]:
        """Verify the hash chain, HMACs, and audit.head in audit.jsonl."""
        with self._lock:
            if not self.audit_path.exists():
                return True, "No audit log present (0 records)."
            if not self.head_path.exists():
                return False, "Missing audit.head file (possible tail truncation or tampering)."
            try:
                head = json.loads(self.head_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                return False, f"Invalid audit.head JSON ({exc})"
            lines = self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
            key = self._get_hmac_key()
        expected_prev = self.GENESIS_HASH
        count = 0
        for idx, ln in enumerate(lines, start=1):
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except ValueError as exc:
                return False, f"Line {idx}: invalid JSON ({exc})"
            if rec.get("prev_hash") != expected_prev:
                return False, f"Line {idx}: prev_hash mismatch (tampered or truncated)."
            expected_hash = self._compute_record_hash(rec)
            if rec.get("record_hash") != expected_hash:
                return False, f"Line {idx}: record_hash mismatch (modified)."
            expected_hmac = hmac.new(key, expected_hash.encode("utf-8"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(str(rec.get("hmac", "")), expected_hmac):
                return False, f"Line {idx}: HMAC mismatch (forged or modified)."
            expected_prev = expected_hash
            count += 1
        if count != int(head.get("count", -1)) or expected_prev != head.get("head_hash"):
            return False, "audit.head mismatch (tail truncated or rewritten)."
        return True, f"Verified {count} audit records."

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if not self.audit_path.exists():
                return []
            lines = self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for ln in lines[-max(1, int(limit)) :]:
            if ln.strip():
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    continue
        return out


class UndoStore:
    """Copies previous file contents to <user_root>/undo/<id> before destructive writes/deletes."""

    def __init__(self, user_root: Path) -> None:
        self.user_root = Path(user_root)
        self.undo_dir = self.user_root / "undo"

    def snapshot(self, filepath: Path | str) -> Optional[str]:
        target = Path(filepath).expanduser().resolve()
        if not target.exists() or not target.is_file():
            return None
        self.undo_dir.mkdir(parents=True, exist_ok=True)
        undo_id = uuid.uuid4().hex[:12]
        bak_path = self.undo_dir / f"{undo_id}.bak"
        meta_path = self.undo_dir / f"{undo_id}.meta.json"
        shutil.copy2(target, bak_path)
        meta_path.write_text(
            json.dumps({"id": undo_id, "original_path": str(target), "timestamp": time.time()}),
            encoding="utf-8",
        )
        return undo_id

    def restore(self, undo_id: str) -> Path:
        meta_path = self.undo_dir / f"{undo_id}.meta.json"
        bak_path = self.undo_dir / f"{undo_id}.bak"
        if not meta_path.exists() or not bak_path.exists():
            raise FileNotFoundError(f"Undo snapshot '{undo_id}' not found.")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        orig = Path(meta["original_path"])
        orig.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bak_path, orig)
        return orig
