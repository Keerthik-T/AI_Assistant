import threading
import time

from knowledge_indexer import KnowledgeIndexer
from reminder_manager import ReminderManager
from services import proactive_daemon_loop
from supervisor import Supervisor


def test_supervisor_stops_fake_services_within_1s_and_is_idempotent():
    baseline_threads = threading.active_count()
    sup = Supervisor()
    stopped_flag = []

    def fake_worker():
        while not sup.stop_event.is_set():
            sup.stop_event.wait(0.2)

    sup.start_background("fake-worker-1", fake_worker, stop_fn=lambda: stopped_flag.append(1))
    sup.start_background("fake-worker-2", fake_worker, stop_fn=lambda: stopped_flag.append(2))

    t0 = time.monotonic()
    sup.shutdown(timeout=1.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0
    assert sorted(stopped_flag) == [1, 2]
    assert threading.active_count() <= baseline_threads

    # Idempotent second shutdown does not re-run stop callbacks
    sup.shutdown(timeout=1.0)
    assert sorted(stopped_flag) == [1, 2]


def test_reminder_callback_exception_retries_and_missed_collapse(tmp_path):
    rm = ReminderManager(reminders_file=str(tmp_path / "reminders.json"))
    rm.reminders = [
        {"id": "r1", "message": "Take pills", "due_ts": time.time() - 10, "due_str": "past", "triggered": False},
    ]
    rm._save()

    attempts = []

    def flaky_callback(msg):
        attempts.append(msg)
        if len(attempts) == 1:
            raise RuntimeError("transient error")

    rm._callback = flaky_callback
    rm._process_due_once(startup=False)
    assert rm.reminders[0]["triggered"] is False  # NOT lost on exception

    rm._process_due_once(startup=False)
    assert rm.reminders[0]["triggered"] is True  # Succeeded on retry

    # Missed reminders at startup collapse into one message
    rm2 = ReminderManager(reminders_file=str(tmp_path / "reminders2.json"))
    rm2.reminders = [
        {"id": "m1", "message": "First", "due_ts": time.time() - 20, "due_str": "past", "triggered": False},
        {"id": "m2", "message": "Second", "due_ts": time.time() - 10, "due_str": "past", "triggered": False},
    ]
    rm2._save()
    startup_msgs = []
    rm2._callback = lambda m: startup_msgs.append(m)
    rm2._process_due_once(startup=True)
    assert len(startup_msgs) == 1
    assert "First" in startup_msgs[0] and "Second" in startup_msgs[0]
    assert all(r["triggered"] for r in rm2.reminders)


def test_proactive_daemon_skips_while_pipeline_lock_held(monkeypatch):
    sup = Supervisor()
    calls = []

    class FakeOrch:
        def __init__(self):
            self.pipeline_lock = threading.Lock()
            self.last_user_activity_ts = 0.0

        def route_and_execute(self, prompt, origin="user"):
            calls.append((prompt, origin))
            return {}

    orch = FakeOrch()
    orch.pipeline_lock.acquire()  # Hold lock!

    # Patch wait so it triggers once then stops
    ticks = 0
    real_wait = threading.Event.wait

    def fast_wait(self, timeout=None):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            return False
        sup.stop_event.set()
        return True

    monkeypatch.setattr(threading.Event, "wait", fast_wait)
    proactive_daemon_loop(
        orch,
        {"assistant": {"proactive_interval_seconds": 60, "location": "NYC", "quiet_hours": []}},
        stop_event=sup.stop_event,
    )
    assert calls == []


def test_knowledge_indexer_add_edit_delete_and_idempotent(tmp_path):
    class FakeChromaCollection:
        def __init__(self):
            self.data = {}

        def get(self):
            ids = list(self.data.keys())
            return {
                "ids": ids,
                "documents": [self.data[i][0] for i in ids],
                "metadatas": [self.data[i][1] for i in ids],
            }

        def upsert(self, documents, metadatas, ids):
            for doc, meta, doc_id in zip(documents, metadatas, ids):
                self.data[doc_id] = (doc, meta)

        def delete(self, ids):
            for doc_id in ids:
                self.data.pop(doc_id, None)

    kb_dir = tmp_path / "knowledge"
    kb_dir.mkdir()
    col = FakeChromaCollection()
    indexer = KnowledgeIndexer(collection=col, kb_dir=kb_dir)

    # Add file
    f1 = kb_dir / "notes.md"
    f1.write_text("Paragraph one.\n\nParagraph two.", encoding="utf-8")
    s1 = indexer.sync()
    assert s1 == {"added": 1, "updated": 0, "deleted": 0, "unchanged": 0}
    assert len(col.data) == 2

    # Second sync is a no-op
    s2 = indexer.sync()
    assert s2 == {"added": 0, "updated": 0, "deleted": 0, "unchanged": 1}

    # Edit file
    f1.write_text("Paragraph one updated.", encoding="utf-8")
    s3 = indexer.sync()
    assert s3 == {"added": 0, "updated": 1, "deleted": 0, "unchanged": 0}
    assert len(col.data) == 1

    # Delete file
    f1.unlink()
    s4 = indexer.sync()
    assert s4 == {"added": 0, "updated": 0, "deleted": 1, "unchanged": 0}
    assert len(col.data) == 0


def test_startup_background_indexer_does_not_block():
    sup = Supervisor()
    started = threading.Event()
    release = threading.Event()

    def slow_indexer():
        started.set()
        release.wait(timeout=2.0)

    t0 = time.monotonic()
    sup.start_background("slow-kb", slow_indexer)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert started.wait(timeout=1.0)
    release.set()
    sup.shutdown(timeout=1.0)
