"""Append-only per-user audit log (audit.jsonl) and pre-mutation file undo store."""

import hashlib
import json
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Optional
import uuid

from guardrails import PIIRedactor


class AuditLogger:
    """Thread-safe append-only hash-chained JSONL audit logger at <user_root>/audit.jsonl."""

    GENESIS_HASH = "0" * 64

    def __init__(self, user_root: Path) -> None:
        self.user_root = Path(user_root)
        self.audit_path = self.user_root / "audit.jsonl"
        self._lock = threading.Lock()
        self._redactor = PIIRedactor()

    @staticmethod
    def _compute_record_hash(entry: dict[str, Any]) -> str:
        payload = {k: v for k, v in entry.items() if k != "record_hash"}
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _last_hash_locked(self) -> str:
        if not self.audit_path.exists():
            return self.GENESIS_HASH
        lines = [ln for ln in self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            return self.GENESIS_HASH
        try:
            last = json.loads(lines[-1])
            return str(last.get("record_hash") or self.GENESIS_HASH)
        except ValueError:
            return self.GENESIS_HASH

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
            prev_hash = self._last_hash_locked()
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
            entry["record_hash"] = self._compute_record_hash(entry)
            line = json.dumps(entry) + "\n"
            self.user_root.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8") as fh:
                fh.write(line)

    def verify(self) -> tuple[bool, str]:
        """Verify the hash chain in audit.jsonl from genesis to the latest record."""
        with self._lock:
            if not self.audit_path.exists():
                return True, "No audit log present (0 records)."
            lines = self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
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
            expected_prev = expected_hash
            count += 1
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
