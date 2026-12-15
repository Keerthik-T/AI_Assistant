import importlib
import subprocess
import sys
import threading
import types
from unittest.mock import patch

import pytest


def _import_ui_desktop_headless():
    """Import ui_desktop with lightweight fake PyQt5/audio/orchestrator modules."""
    fake_modules = {}

    # Fake PyQt5
    pyqt5 = types.ModuleType("PyQt5")
    qtcore = types.ModuleType("PyQt5.QtCore")
    qtgui = types.ModuleType("PyQt5.QtGui")
    qtwidgets = types.ModuleType("PyQt5.QtWidgets")

    class FakeBoundSignal:
        def __init__(self):
            self._slots = []

        def connect(self, slot):
            self._slots.append(slot)

        def emit(self, *args):
            for slot in list(self._slots):
                slot(*args)

    class FakeSignalDescriptor:
        def __init__(self, *types_):
            self._name = None

        def __set_name__(self, owner, name):
            self._name = f"_sig_{name}"

        def __get__(self, instance, owner):
            if instance is None:
                return self
            sig = instance.__dict__.get(self._name)
            if sig is None:
                sig = FakeBoundSignal()
                instance.__dict__[self._name] = sig
            return sig

    class FakeQThread:
        def __init__(self):
            pass

    qtcore.QPoint = object
    qtcore.QRectF = object
    qtcore.Qt = types.SimpleNamespace()
    qtcore.QThread = FakeQThread
    qtcore.QTimer = object
    qtcore.pyqtSignal = lambda *args: FakeSignalDescriptor(*args)

    for name in ("QBrush", "QColor", "QPainter", "QPen", "QRadialGradient"):
        setattr(qtgui, name, object)

    class FakeQWidget:
        pass

    class FakeQMainWindow(FakeQWidget):
        pass

    class FakeQMessageBox:
        Yes = 1
        No = 0
        Question = 1

    for name, val in (
        ("QApplication", object),
        ("QInputDialog", object),
        ("QMainWindow", FakeQMainWindow),
        ("QMenu", object),
        ("QMessageBox", FakeQMessageBox),
        ("QWidget", FakeQWidget),
    ):
        setattr(qtwidgets, name, val)

    fake_modules["PyQt5"] = pyqt5
    fake_modules["PyQt5.QtCore"] = qtcore
    fake_modules["PyQt5.QtGui"] = qtgui
    fake_modules["PyQt5.QtWidgets"] = qtwidgets

    # Fake speech_recognition
    sr_mod = types.ModuleType("speech_recognition")
    sr_mod.Recognizer = lambda: object()
    fake_modules["speech_recognition"] = sr_mod

    # Fake config_loader, orchestrator, run_terminal, stt_engine
    cfg_mod = types.ModuleType("config_loader")
    cfg_mod.load_config = lambda: {"ui": {"audio_reactive_orb": False}}
    cfg_mod.get_config = lambda: {"ui": {"audio_reactive_orb": False}}
    fake_modules["config_loader"] = cfg_mod

    orch_mod = types.ModuleType("orchestrator")
    orch_mod.FurinaOrchestrator = object
    fake_modules["orchestrator"] = orch_mod

    rt_mod = types.ModuleType("services")
    rt_mod.play_activation_sound = lambda *a, **kw: None
    rt_mod.proactive_daemon_loop = lambda *a, **kw: None
    fake_modules["services"] = rt_mod

    stt_mod = types.ModuleType("stt_engine")
    stt_mod.STTEngine = object
    fake_modules["stt_engine"] = stt_mod

    saved = {k: sys.modules.get(k) for k in fake_modules}
    sys.modules.update(fake_modules)
    sys.modules.pop("ui_desktop", None)
    try:
        return importlib.import_module("ui_desktop")
    finally:
        sys.modules.pop("ui_desktop", None)
        for k, prev in saved.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev


def test_broker_approve():
    from confirmation import ConfirmationBroker

    broker = None

    def on_request(req_id, title, message):
        assert title == "Delete"
        assert message == "Delete file?"
        threading.Thread(
            target=lambda: assert_answered(broker.answer(req_id, True)),
            daemon=True,
        ).start()

    def assert_answered(accepted):
        assert accepted is True

    broker = ConfirmationBroker(on_request=on_request)
    assert broker.request("Delete", "Delete file?", timeout=1.0) is True


def test_broker_deny():
    from confirmation import ConfirmationBroker

    broker = None

    def on_request(req_id, title, message):
        threading.Thread(
            target=lambda: broker.answer(req_id, False), daemon=True
        ).start()

    broker = ConfirmationBroker(on_request=on_request)
    assert broker.request("Run", "Execute?", timeout=1.0) is False


def test_broker_timeout_fails_closed_and_signals_timeout():
    from confirmation import ConfirmationBroker

    requested_ids = []
    timed_out_ids = []

    broker = ConfirmationBroker(
        on_request=lambda req_id, t, m: requested_ids.append(req_id),
        on_timeout=lambda req_id: timed_out_ids.append(req_id),
    )
    assert broker.request("Timeout", "No answer", timeout=0.02) is False
    assert len(requested_ids) == 1
    assert timed_out_ids == requested_ids


def test_broker_approve_then_timeout_returns_false():
    from confirmation import ConfirmationBroker

    broker = None

    def on_request(req_id, title, message):
        if title == "A":
            threading.Thread(
                target=lambda: broker.answer(req_id, True), daemon=True
            ).start()

    broker = ConfirmationBroker(on_request=on_request)
    assert broker.request("A", "Allow A?", timeout=1.0) is True
    assert broker.request("B", "Allow B?", timeout=0.02) is False


def test_broker_late_answer_to_a_does_not_affect_b():
    from confirmation import ConfirmationBroker

    ids_by_title = {}
    b_started = threading.Event()
    b_result = []

    def on_request(req_id, title, message):
        ids_by_title[title] = req_id
        if title == "B":
            b_started.set()

    broker = ConfirmationBroker(on_request=on_request)

    # Request A times out
    assert broker.request("A", "Allow A?", timeout=0.02) is False
    req_a = ids_by_title["A"]

    # Start Request B in a thread
    t_b = threading.Thread(
        target=lambda: b_result.append(broker.request("B", "Allow B?", timeout=1.0)),
        daemon=True,
    )
    t_b.start()
    assert b_started.wait(timeout=1.0)

    # Late answer to A must be ignored and must not resolve B
    assert broker.answer(req_a, True) is False
    assert b_result == []

    # Explicitly deny B
    assert broker.answer(ids_by_title["B"], False) is True
    t_b.join(timeout=1.0)
    assert b_result == [False]


def test_broker_cancel_all_returns_false():
    from confirmation import ConfirmationBroker

    seen = []
    both_pending = threading.Event()

    def on_request(req_id, title, message):
        seen.append(req_id)
        if len(seen) == 2:
            both_pending.set()

    broker = ConfirmationBroker(on_request=on_request)
    results = []

    t1 = threading.Thread(
        target=lambda: results.append(broker.request("R1", "M1", timeout=5.0)),
        daemon=True,
    )
    t2 = threading.Thread(
        target=lambda: results.append(broker.request("R2", "M2", timeout=5.0)),
        daemon=True,
    )
    t1.start()
    t2.start()
    assert both_pending.wait(timeout=1.0)

    broker.cancel_all()
    t1.join(timeout=1.0)
    t2.join(timeout=1.0)
    assert results == [False, False]


def test_broker_concurrent_requests_never_cross_results():
    from confirmation import ConfirmationBroker

    ids_by_title = {}
    both_pending = threading.Event()

    def on_request(req_id, title, message):
        ids_by_title[title] = req_id
        if len(ids_by_title) == 2:
            both_pending.set()

    broker = ConfirmationBroker(on_request=on_request)
    results = {}

    def run_req(name):
        results[name] = broker.request(name, f"Msg {name}", timeout=2.0)

    t_allow = threading.Thread(target=run_req, args=("ALLOW_ME",), daemon=True)
    t_deny = threading.Thread(target=run_req, args=("DENY_ME",), daemon=True)
    t_allow.start()
    t_deny.start()
    assert both_pending.wait(timeout=1.0)

    # Answer in reverse order: deny first, allow second
    assert broker.answer(ids_by_title["DENY_ME"], False) is True
    assert broker.answer(ids_by_title["ALLOW_ME"], True) is True

    t_allow.join(timeout=1.0)
    t_deny.join(timeout=1.0)
    assert results == {"ALLOW_ME": True, "DENY_ME": False}


def test_broker_close_cancels_and_rejects_future_requests():
    from confirmation import ConfirmationBroker

    broker = ConfirmationBroker()
    broker.close()

    called = False

    def on_request(req_id, title, message):
        nonlocal called
        called = True

    broker._on_request = on_request
    assert broker.request("After close", "Should fail immediately", timeout=5.0) is False
    assert called is False


def test_broker_on_request_exception_returns_false():
    from confirmation import ConfirmationBroker

    def broken_present(req_id, title, message):
        raise RuntimeError("dialog failed to open")

    broker = ConfirmationBroker(on_request=broken_present)
    assert broker.request("Broken", "Should fail closed", timeout=5.0) is False


def test_broker_only_bool_true_approves():
    from confirmation import ConfirmationBroker

    for bad_value in ("yes", 1):
        broker = None

        def on_request(req_id, title, message, val=bad_value):
            threading.Thread(
                target=lambda: broker.answer(req_id, val), daemon=True
            ).start()

        broker = ConfirmationBroker(on_request=on_request)
        assert broker.request("Check", "Strict bool?", timeout=1.0) is False


def test_confirmation_module_does_not_import_pyqt5():
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import confirmation, sys; assert 'PyQt5' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_worker_stale_approval_does_not_authorize_timed_out_request():
    """Request A approved then Request B times out -> B MUST return False."""
    pytest.importorskip("PyQt5")
    ui_desktop = _import_ui_desktop_headless()
    worker = ui_desktop.FurinaWorker()

    seen = []

    def on_request(*args):
        seen.append(args)
        # Approve only Request A; ignore Request B so it times out.
        if len(args) == 2:
            title, _ = args
            if title == "Request A":
                worker.set_confirmation_result(True)
        elif len(args) == 3:
            req_id, title, _ = args
            if title == "Request A":
                worker.set_confirmation_result(req_id, True)

    worker.confirmation_requested.connect(on_request)

    # Request A is approved
    assert worker.request_confirmation_from_gui("Request A", "Allow A?") is True

    # Request B times out (patch Event.wait to simulate immediate 60s timeout)
    real_wait = threading.Event.wait

    def fast_timeout_wait(self, timeout=None):
        return real_wait(self, timeout=0.02 if timeout and timeout > 1 else timeout)

    with patch.object(threading.Event, "wait", fast_timeout_wait):
        result_b = worker.request_confirmation_from_gui("Request B", "Allow B?")

    assert result_b is False
    assert len(seen) == 2
