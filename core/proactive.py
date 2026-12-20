"""WP-B2: Event-driven proactive engine, manners/budgets, and offline briefings."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable, Optional

from core.summarize import summarize_items

TRIGGER_TYPES = (
    "meeting_soon",
    "reminder_due",
    "project_job_done",
    "vip_mail",
    "research_updated",
)


def _in_quiet_window(hour: int, spec: str) -> bool:
    if "-" not in spec:
        return False
    start_s, end_s = spec.split("-", 1)
    try:
        sh = int(start_s.strip().split(":", 1)[0])
        eh = int(end_s.strip().split(":", 1)[0])
    except ValueError:
        return False
    if sh <= eh:
        return sh <= hour < eh
    return hour >= sh or hour < eh


class ProactiveEngine:
    """Manages per-user proactive triggers, quiet hours, budgets, feedback weights, and briefings."""

    def __init__(
        self,
        user_root: Path | str,
        *,
        daily_budget: int = 5,
        min_gap_seconds: float = 1800.0,
        quiet_hours: Optional[list[str]] = None,
    ) -> None:
        self.user_root = Path(user_root)
        self.state_path = self.user_root / "proactive_state.json"
        self.daily_budget = int(daily_budget)
        self.min_gap_seconds = float(min_gap_seconds)
        self.quiet_hours = list(quiet_hours or [])
        self._lock = threading.Lock()

    def _load_locked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {
                "dnd": False,
                "daily_date": "",
                "daily_count": 0,
                "last_nudge_ts": 0.0,
                "weights": {t: 1.0 for t in TRIGGER_TYPES},
                "history": [],
            }
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            data.setdefault("dnd", False)
            data.setdefault("daily_date", "")
            data.setdefault("daily_count", 0)
            data.setdefault("last_nudge_ts", 0.0)
            data.setdefault("weights", {t: 1.0 for t in TRIGGER_TYPES})
            data.setdefault("history", [])
            return data
        except Exception:
            return {
                "dnd": False,
                "daily_date": "",
                "daily_count": 0,
                "last_nudge_ts": 0.0,
                "weights": {t: 1.0 for t in TRIGGER_TYPES},
                "history": [],
            }

    def _save_locked(self, data: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def set_dnd(self, enabled: bool) -> None:
        with self._lock:
            data = self._load_locked()
            data["dnd"] = bool(enabled)
            self._save_locked(data)

    def get_trigger_weight(self, trigger_type: str) -> float:
        with self._lock:
            data = self._load_locked()
            return float(data["weights"].get(trigger_type, 1.0))

    def record_feedback(self, trigger_type: str, feedback: str) -> float:
        fb = (feedback or "").strip().lower()
        factor = 0.6 if "less" in fb else (0.85 if "not now" in fb else 1.0)
        with self._lock:
            data = self._load_locked()
            cur = float(data["weights"].get(trigger_type, 1.0))
            new_w = max(0.1, round(cur * factor, 3))
            data["weights"][trigger_type] = new_w
            self._save_locked(data)
            return new_w

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._load_locked()

    def evaluate_triggers(
        self,
        triggers: Iterable[dict[str, Any]],
        *,
        now_hour: Optional[int] = None,
        now_ts: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        ts = float(now_ts if now_ts is not None else time.time())
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        hour = int(now_hour if now_hour is not None else dt.hour)
        today_str = dt.strftime("%Y-%m-%d")

        if any(_in_quiet_window(hour, q) for q in self.quiet_hours):
            return []

        with self._lock:
            data = self._load_locked()
            if data.get("dnd"):
                return []
            if data.get("daily_date") != today_str:
                data["daily_date"] = today_str
                data["daily_count"] = 0
            remaining = max(0, self.daily_budget - int(data["daily_count"]))
            if remaining <= 0:
                return []
            if self.min_gap_seconds > 0 and (ts - float(data.get("last_nudge_ts", 0.0))) < self.min_gap_seconds:
                return []

            weights = data.get("weights", {})
            scored: list[tuple[float, dict[str, Any]]] = []
            for tr in triggers:
                ttype = str(tr.get("type", ""))
                base = float(tr.get("score", 0.5))
                w = float(weights.get(ttype, 1.0))
                scored.append((base * w, dict(tr)))
            scored.sort(key=lambda pair: pair[0], reverse=True)

            chosen = [item for _sc, item in scored[:remaining]]
            if chosen:
                data["daily_count"] = int(data["daily_count"]) + len(chosen)
                data["last_nudge_ts"] = ts
                data["history"].extend(
                    {"type": c.get("type"), "title": c.get("title"), "ts": ts} for c in chosen
                )
                data["history"] = data["history"][-50:]
                self._save_locked(data)
            return chosen

    def build_briefing(
        self,
        *,
        kind: str = "morning",
        summarize_fn: Optional[Callable[[str], str]] = None,
        ctx_len: int = 4096,
    ) -> str:
        """Assemble a <45s spoken briefing from local stores only, stating source ages."""
        items: list[dict[str, str]] = []
        now = time.time()

        # 1. Local calendar & mail titles
        try:
            from core.mail_calendar import MailCalendarStore

            mc = MailCalendarStore(self.user_root, user_id=self.user_root.name or "default")
            try:
                events = mc.upcoming_events(days=1)
                for ev in events[:3]:
                    items.append({"id": f"cal:{ev['uid']}", "text": f"Event: {ev['summary']} (age: local)"})
                mails = mc.summarize_inbox(days=1, unread_only=True, limit=5)
                for m in mails[:3]:
                    age_m = max(0, int((now - float(m.get("received_at", now))) // 60))
                    items.append({"id": f"mail:{m['message_id']}", "text": f"Mail title: {m['subject']} (age: {age_m}m)"})
            finally:
                mc.close()
        except Exception:
            pass

        # 2. Local research digests
        try:
            from core.research import ResearchStore

            rs = ResearchStore(self.user_root)
            try:
                dig = rs.get_digest()
                if dig and not dig.startswith("No stored"):
                    items.append({"id": "research:latest", "text": dig[:300]})
            finally:
                rs.close()
        except Exception:
            pass

        if not items:
            items.append({"id": "local:status", "text": f"{kind.title()} briefing: no pending local items (age: 0m)."})

        if summarize_fn is not None:
            summary = summarize_items(items, summarize_fn, ctx_len=ctx_len)
        else:
            summary = "; ".join(it["text"] for it in items[:4])

        # Enforce <45s spoken length (~100 words) and ensure source age is mentioned
        words = summary.split()
        if len(words) > 95:
            summary = " ".join(words[:95]) + "..."
        if "age" not in summary.lower():
            summary += " (source age: local cache)"
        return summary
