import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

from config_loader import get_config
from paths import reminders_path


class ReminderManager:
    """
    Persistent JSON-backed reminder & timer scheduler with background notifications.
    """

    def __init__(self, reminders_file: str | None = None, cfg: dict | None = None):
        if reminders_file is None:
            active_cfg = cfg or get_config()
            reminders_file = str(reminders_path(active_cfg))
        elif not os.path.isabs(reminders_file):
            reminders_file = os.path.abspath(reminders_file)
        self.reminders_file = reminders_file
        os.makedirs(os.path.dirname(self.reminders_file), exist_ok=True)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._callback = None
        self.reminders = self._load()

    def _load(self) -> list:
        if not os.path.exists(self.reminders_file):
            return []
        try:
            with open(self.reminders_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.reminders_file), exist_ok=True)
            tmp_path = f"{self.reminders_file}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.reminders, f, indent=2)
            os.replace(tmp_path, self.reminders_file)
        except Exception as e:
            print(f"[ReminderManager] Failed to save reminders: {e}")

    def set_reminder(self, message: str, delay_minutes: float = 5.0) -> str:
        """Schedules a reminder delay_minutes from now."""
        try:
            delay = float(delay_minutes)
        except (TypeError, ValueError):
            return "Invalid delay_minutes. Please provide a number of minutes."
        if delay <= 0:
            return "Reminder delay must be greater than 0 minutes."

        due_ts = time.time() + (delay * 60.0)
        due_str = datetime.fromtimestamp(due_ts).strftime("%Y-%m-%d %H:%M:%S")
        rem_id = uuid.uuid4().hex[:6]

        entry = {
            "id": rem_id,
            "message": message.strip(),
            "due_ts": due_ts,
            "due_str": due_str,
            "triggered": False,
        }

        with self._lock:
            self.reminders.append(entry)
            self._save()

        return f"Reminder [{rem_id}] set for {due_str} ({delay:g} min): '{entry['message']}'"

    def list_reminders(self) -> str:
        with self._lock:
            active = [r for r in self.reminders if not r.get("triggered")]
        if not active:
            return "No active reminders."
        lines = [
            f"[{r['id']}] At {r['due_str']}: {r['message']}"
            for r in sorted(active, key=lambda x: x["due_ts"])
        ]
        return "Active Reminders:\n" + "\n".join(lines)

    def cancel_reminder(self, reminder_id: str) -> str:
        reminder_id = reminder_id.strip()
        with self._lock:
            before = len(self.reminders)
            self.reminders = [r for r in self.reminders if r.get("id") != reminder_id]
            if len(self.reminders) < before:
                self._save()
                return f"Cancelled reminder [{reminder_id}]."
        return f"No reminder found with ID '{reminder_id}'."

    def start_scheduler(self, on_due_callback, stop_event: threading.Event | None = None):
        """Starts the background daemon thread that triggers due reminders."""
        self._callback = on_due_callback
        if stop_event is not None:
            self._stop_event = stop_event
        else:
            self._stop_event.clear()
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name="reminder-scheduler", daemon=True
        )
        self._thread.start()

    def stop_scheduler(self):
        self._stop_event.set()

    def _process_due_once(self, startup: bool = False) -> None:
        now = time.time()
        with self._lock:
            due = [
                r
                for r in self.reminders
                if not r.get("triggered") and r.get("due_ts", 0) <= now
            ]

        if not due or not self._callback:
            return

        if startup and len(due) > 1:
            combined = "; ".join(r["message"] for r in due)
            summary = f"You missed {len(due)} reminders: {combined}"
            try:
                self._callback(summary)
            except Exception as e:
                print(f"[ReminderManager] Startup callback error: {e}")
                return
            with self._lock:
                due_ids = {r["id"] for r in due}
                for r in self.reminders:
                    if r.get("id") in due_ids:
                        r["triggered"] = True
                self._save()
            return

        for item in due:
            try:
                self._callback(item["message"])
            except Exception as e:
                print(f"[ReminderManager] Callback error: {e}")
                continue
            with self._lock:
                for r in self.reminders:
                    if r.get("id") == item["id"]:
                        r["triggered"] = True
                        break
                self._save()

    def _loop(self):
        self._process_due_once(startup=True)
        while not self._stop_event.is_set():
            if self._stop_event.wait(1.0):
                break
            self._process_due_once(startup=False)
