"""WP-B1: Structured per-user relationship profile, episodic review queue, and forget/correct."""

from __future__ import annotations

import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable, Optional
import uuid

_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|api[_-]?key|password\s*[:=]|api\s+token|secret\s*[:=]|bearer\s+[A-Za-z0-9._-]+|-----BEGIN\s+)",
    re.IGNORECASE,
)

PROFILE_FIELDS = (
    "preferred_name",
    "address_style",
    "languages",
    "timezone",
    "work_hours",
    "communication_style",
    "routines",
    "projects",
    "important_people",
    "important_dates",
)


class UserProfileStore:
    """Thread-safe per-user structured profile + episodic memory review queue."""

    def __init__(self, user_root: Path | str) -> None:
        self.user_root = Path(user_root)
        self.path = self.user_root / "relationship_profile.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _load_locked(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"fields": {}, "episodic": [], "rejected_facts": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"fields": {}, "episodic": [], "rejected_facts": []}
            data.setdefault("fields", {})
            data.setdefault("episodic", [])
            data.setdefault("rejected_facts", [])
            return data
        except Exception:
            return {"fields": {}, "episodic": [], "rejected_facts": []}

    def _save_locked(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    @staticmethod
    def _norm_fact(text: str) -> str:
        return " ".join((text or "").strip().lower().split())

    def set_field(
        self,
        key: str,
        value: Any,
        *,
        source: str = "user_stated",
        confidence: float = 1.0,
    ) -> None:
        norm_source = "user_stated" if source == "user_stated" else "model_inferred"
        with self._lock:
            data = self._load_locked()
            data["fields"][str(key)] = {
                "value": value,
                "source": norm_source,
                "confidence": float(confidence),
                "updated_at": time.time(),
            }
            self._save_locked(data)

    def get_profile(self) -> dict[str, Any]:
        with self._lock:
            return self._load_locked()

    def list_pending_review(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load_locked()
            return [e for e in data["episodic"] if e.get("status") == "pending_review"]

    def list_confirmed_episodic(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load_locked()
            return [e for e in data["episodic"] if e.get("status") == "confirmed"]

    def consolidate_turns(
        self,
        turns: Iterable[dict[str, Any]],
        summarize_fn: Optional[Callable[[str], str]] = None,
    ) -> list[dict[str, Any]]:
        """Extract episodic memories from untainted, secret-free turns into pending_review."""
        added: list[dict[str, Any]] = []
        with self._lock:
            data = self._load_locked()
            rejected_set = {self._norm_fact(r) for r in data.get("rejected_facts", [])}
            existing_set = {self._norm_fact(e.get("fact", "")) for e in data.get("episodic", [])}

            for t in turns:
                if t.get("tainted"):
                    continue
                raw = str(t.get("user_text") or t.get("text") or "").strip()
                if not raw or len(raw) < 6:
                    continue
                if _SECRET_RE.search(raw):
                    continue

                fact = raw
                if summarize_fn is not None:
                    try:
                        cand = str(summarize_fn(f"Extract one short factual user memory or NONE:\n{raw}")).strip()
                        if cand and cand.upper() != "NONE" and not _SECRET_RE.search(cand):
                            fact = cand
                    except Exception:
                        pass

                norm = self._norm_fact(fact)
                if not norm or norm in rejected_set or norm in existing_set:
                    continue

                entry = {
                    "id": uuid.uuid4().hex[:10],
                    "fact": fact[:300],
                    "source": "model_inferred",
                    "status": "pending_review",
                    "confidence": 0.75,
                    "updated_at": time.time(),
                }
                data["episodic"].append(entry)
                existing_set.add(norm)
                added.append(entry)

            if added:
                self._save_locked(data)
        return added

    def review_item(self, item_id: str, action: str) -> Optional[dict[str, Any]]:
        act = (action or "").strip().lower()
        if act not in ("confirm", "reject"):
            raise ValueError("action must be 'confirm' or 'reject'")
        with self._lock:
            data = self._load_locked()
            for idx, item in enumerate(data["episodic"]):
                if item.get("id") == item_id:
                    if act == "confirm":
                        item["status"] = "confirmed"
                        item["updated_at"] = time.time()
                        self._save_locked(data)
                        return dict(item)
                    else:
                        removed = data["episodic"].pop(idx)
                        norm = self._norm_fact(removed.get("fact", ""))
                        if norm and norm not in data["rejected_facts"]:
                            data["rejected_facts"].append(norm)
                        self._save_locked(data)
                        return {"id": item_id, "status": "rejected"}
        return None

    def forget_item(self, query: str) -> int:
        """Remove matching profile fields, episodic memories, and UnifiedIndex entries."""
        q = (query or "").strip().lower()
        if not q:
            return 0
        removed = 0
        with self._lock:
            data = self._load_locked()
            for k in list(data["fields"].keys()):
                val_str = str(data["fields"][k].get("value", "")).lower()
                if q in k.lower() or q in val_str:
                    del data["fields"][k]
                    removed += 1
            kept = []
            for item in data["episodic"]:
                if q in str(item.get("fact", "")).lower():
                    removed += 1
                else:
                    kept.append(item)
            data["episodic"] = kept
            self._save_locked(data)

        # Also remove from UnifiedIndex
        try:
            from core.unified_index import UnifiedIndex

            idx = UnifiedIndex(self.user_root)
            try:
                hits = idx.search(query, limit=8)
                for h in hits:
                    if q in (h.get("title", "") + " " + h.get("snippet", "")).lower():
                        idx.delete(h["doc_id"])
                        removed += 1
            finally:
                idx.close()
        except Exception:
            pass
        return removed

    def correct_item(self, key: str, new_value: str) -> None:
        self.set_field(key.strip(), new_value.strip(), source="user_stated", confidence=1.0)

    def format_for_prompt(self) -> str:
        """Format only user_stated and confirmed items (never pending_review or rejected)."""
        with self._lock:
            data = self._load_locked()
        lines: list[str] = []
        for k, meta in data.get("fields", {}).items():
            if meta.get("source") == "user_stated":
                lines.append(f"- {k}: {meta.get('value')} [user_stated]")
        for item in data.get("episodic", []):
            if item.get("status") == "confirmed":
                lines.append(f"- {item.get('fact')} [confirmed:{item.get('source')}]")
        return "\n".join(lines)

    def format_summary(self) -> str:
        """Format full visible profile and confirmed episodic memories for 'what do you know about me'."""
        with self._lock:
            data = self._load_locked()
        lines = ["Profile:"]
        for k, meta in data.get("fields", {}).items():
            lines.append(f"- {k}: {meta.get('value')} (source={meta.get('source')})")
        confirmed = [e for e in data.get("episodic", []) if e.get("status") == "confirmed"]
        if confirmed:
            lines.append("Confirmed episodic memories:")
            for e in confirmed:
                lines.append(f"- [{e['id']}] {e['fact']} (source={e['source']})")
        pending = [e for e in data.get("episodic", []) if e.get("status") == "pending_review"]
        if pending:
            lines.append(f"Pending review: {len(pending)} item(s)")
        return "\n".join(lines)
