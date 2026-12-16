import math
import sys
import threading
import time

# Import ML/Torch modules FIRST to avoid DLL load order conflicts with PyQt5 on Windows
from config_loader import get_config
from confirmation import ConfirmationBroker
from orchestrator import FurinaOrchestrator
from services import play_activation_sound, proactive_daemon_loop
from stt_engine import STTEngine
from supervisor import Supervisor

try:
    from PyQt5.QtCore import QPoint, QRectF, Qt, QThread, QTimer, pyqtSignal
    from PyQt5.QtGui import QBrush, QColor, QPainter, QPen, QRadialGradient
    from PyQt5.QtWidgets import (
        QApplication,
        QInputDialog,
        QMainWindow,
        QMenu,
        QMessageBox,
        QWidget,
    )
    _PYQT5_AVAILABLE = True
    _PYQT5_ERROR: ImportError | None = None
except ImportError as _exc:
    _PYQT5_AVAILABLE = False
    _PYQT5_ERROR = _exc

    class _MissingQtBase:
        def __init__(self, *args, **kwargs):
            raise RuntimeError(
                "Desktop GUI dependencies are not installed (missing 'PyQt5'). "
                "Install optional GUI dependencies via: pip install -r requirements-gui.txt"
            ) from _PYQT5_ERROR

    QThread = _MissingQtBase
    QWidget = _MissingQtBase
    QMainWindow = _MissingQtBase
    QPoint = QRectF = Qt = QTimer = object
    QBrush = QColor = QPainter = QPen = QRadialGradient = object
    QApplication = QInputDialog = QMenu = QMessageBox = object

    def pyqtSignal(*args, **kwargs):
        return None


class FurinaWorker(QThread):
    state_changed = pyqtSignal(str)  # idle, listening, thinking, speaking, sleeping
    audio_level_changed = pyqtSignal(float)
    status_message_changed = pyqtSignal(str)
    confirmation_requested = pyqtSignal(str, str, str)
    confirmation_timed_out = pyqtSignal(str)

    def __init__(self):
        if not _PYQT5_AVAILABLE:
            raise RuntimeError(
                "Desktop GUI dependencies are not installed (missing 'PyQt5'). "
                "Install optional GUI dependencies via: pip install -r requirements-gui.txt"
            ) from _PYQT5_ERROR
        super().__init__()
        self.cfg = get_config()
        self.audio_reactive = bool(
            self.cfg.get("ui", {}).get("audio_reactive_orb", True)
        )
        self.orchestrator = None
        self.api_client = None
        self._owned_server = None
        try:
            import speech_recognition as sr
        except ImportError as exc:
            raise RuntimeError(
                "Voice dependencies are not installed (missing 'speech_recognition'). "
                "Install optional voice dependencies via: pip install -r requirements-voice.txt"
            ) from exc
        self.r = sr.Recognizer()
        self.mic = None
        self.stt = None

        self._confirm_broker = ConfirmationBroker(
            on_request=lambda req_id, title, msg: self.confirmation_requested.emit(
                req_id, title, msg
            ),
            on_timeout=lambda req_id: self.confirmation_timed_out.emit(req_id),
            default_timeout=60.0,
        )
        self._manual_text_queue = []
        self._queue_lock = threading.Lock()
        self._listen_now_requested = False
        self._stop_requested = False
        self.supervisor = Supervisor()

    def request_confirmation_from_gui(self, title: str, message: str) -> bool:
        return self._confirm_broker.request(title, message, timeout=60.0)

    def set_confirmation_result(self, request_id: str, allowed: bool):
        self._confirm_broker.answer(request_id, allowed)

    def cancel_confirmations(self):
        self._confirm_broker.cancel_all()

    def shutdown(self):
        self._stop_requested = True
        self._confirm_broker.close()
        if self._owned_server is not None:
            self._owned_server.stop()
        elif self.orchestrator is not None:
            self.orchestrator.shutdown()
        self.supervisor.shutdown(timeout=5.0)

    def submit_text_query(self, prompt: str):
        with self._queue_lock:
            self._manual_text_queue.append(prompt)

    def trigger_listen_now(self):
        self._listen_now_requested = True

    def interrupt_speech(self):
        if self.orchestrator:
            self.orchestrator.stop_speaking()

    def toggle_sleep(self):
        if self.orchestrator:
            self.orchestrator.is_sleeping = not self.orchestrator.is_sleeping
            self.state_changed.emit(
                "sleeping" if self.orchestrator.is_sleeping else "idle"
            )

    def _run_prompt(self, prompt: str):
        self.state_changed.emit("thinking")

        if self.api_client is not None:
            self.api_client.chat(
                prompt,
                on_confirm=self.request_confirmation_from_gui,
            )
            self.audio_level_changed.emit(0.0)
            self.state_changed.emit("idle")
            return

        def on_speak():
            self.state_changed.emit("speaking")

        audio_cb = (
            (lambda lvl: self.audio_level_changed.emit(lvl))
            if self.audio_reactive
            else None
        )

        res = self.orchestrator.route_and_execute(
            prompt, on_speak_callback=on_speak, on_audio_level=audio_cb
        )
        voice_status = res.get("voice_status", "")
        if voice_status and voice_status != "ok":
            self.status_message_changed.emit(voice_status)
        self.audio_level_changed.emit(0.0)
        self.state_changed.emit("sleeping" if self.orchestrator.is_sleeping else "idle")

    def run(self):
        from clients.api_client import connect_or_start_daemon

        self.api_client, self._owned_server = connect_or_start_daemon()
        try:
            self.mic = sr.Microphone()
            self.stt = STTEngine(cfg=self.cfg)
        except Exception as e:
            self.mic = None
            self.stt = None
            self.status_message_changed.emit(f"microphone unavailable: {e}")

        def on_reminder_due(msg: str):
            self.state_changed.emit("speaking")
            self.orchestrator.announce_reminder(
                msg,
                on_speak_callback=lambda: self.state_changed.emit("speaking"),
                on_audio_level=lambda lvl: self.audio_level_changed.emit(lvl),
            )
            self.audio_level_changed.emit(0.0)
            self.state_changed.emit("sleeping" if self.orchestrator.is_sleeping else "idle")

        self.orchestrator.reminders.start_scheduler(
            on_reminder_due, stop_event=self.supervisor.stop_event
        )
        self.supervisor.register("orchestrator", stop_fn=self.orchestrator.shutdown)
        self.supervisor.register(
            "reminders", stop_fn=self.orchestrator.reminders.stop_scheduler
        )
        self.supervisor.start_background(
            "knowledge-indexer",
            lambda: self.orchestrator.reindex_knowledge(),
        )

        if self.cfg["assistant"].get("enable_proactive_daemon", True):
            self.supervisor.start_background(
                "proactive-daemon",
                proactive_daemon_loop,
                args=(self.orchestrator, self.cfg, self.supervisor.stop_event),
            )

        mic_ready = False
        try:
            self.mic = sr.Microphone()
            with self.mic as source:
                self.r.adjust_for_ambient_noise(source, duration=2)
                self.r.energy_threshold = max(self.r.energy_threshold, 300)
            mic_ready = True
        except Exception as e:
            print(
                f"[Desktop Orb] Microphone unavailable ({e}). Use right-click -> Ask Furina."
            )

        self.state_changed.emit("idle")

        while not self._stop_requested:
            try:
                queued_prompt = None
                with self._queue_lock:
                    if self._manual_text_queue:
                        queued_prompt = self._manual_text_queue.pop(0)

                if queued_prompt:
                    self._run_prompt(queued_prompt)
                    continue

                if not mic_ready:
                    time.sleep(0.25)
                    continue

                if self._listen_now_requested:
                    self._listen_now_requested = False
                elif not self.stt.listen_for_wake_word(self.r, self.mic):
                    continue

                self.state_changed.emit("listening")
                play_activation_sound()

                prompt = self.stt.listen_and_transcribe(self.r, self.mic).strip()
                if not prompt:
                    self.state_changed.emit(
                        "sleeping" if self.orchestrator.is_sleeping else "idle"
                    )
                    continue

                self._run_prompt(prompt)

            except Exception as e:
                print(f"Error in Furina loop: {e}")
                self.state_changed.emit("idle")
                time.sleep(1)


class OrbWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.phase = 0.0
        self.orbit_angle = 0.0
        self.audio_level = 0.0
        self.smoothed_audio = 0.0
        self.state = "idle"

        # Colors: Hydro Blue (idle), Emerald (listening), Amethyst (thinking), Cyan (speaking), Indigo (sleeping)
        self.current_color = QColor(0, 130, 255, 210)
        self.target_color = self.current_color

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.animate)
        self.timer.start(25)  # ~40 FPS for fluid ring + audio reaction

    def set_audio_level(self, level: float):
        self.audio_level = max(0.0, min(1.0, float(level)))

    def set_state(self, state):
        self.state = state
        if state == "idle":
            self.target_color = QColor(0, 130, 255, 210)
        elif state == "listening":
            self.target_color = QColor(50, 255, 130, 255)
        elif state == "thinking":
            self.target_color = QColor(185, 70, 255, 240)
        elif state == "speaking":
            self.target_color = QColor(0, 245, 255, 255)
        elif state == "sleeping":
            self.target_color = QColor(65, 80, 145, 140)

    def animate(self):
        # Smooth audio envelope
        self.smoothed_audio += (self.audio_level - self.smoothed_audio) * 0.35

        if self.state == "idle":
            self.phase += 0.06
            self.orbit_angle = (self.orbit_angle + 1.2) % 360
        elif self.state == "listening":
            self.phase += 0.16
            self.orbit_angle = (self.orbit_angle + 3.5) % 360
        elif self.state == "thinking":
            self.phase += 0.12
            self.orbit_angle = (self.orbit_angle + 6.5) % 360
        elif self.state == "speaking":
            self.phase += 0.18
            self.orbit_angle = (
                self.orbit_angle + 3.0 + self.smoothed_audio * 8.0
            ) % 360
        else:  # sleeping
            self.phase += 0.025
            self.orbit_angle = (self.orbit_angle + 0.3) % 360

        r = (
            self.current_color.red()
            + (self.target_color.red() - self.current_color.red()) * 0.12
        )
        g = (
            self.current_color.green()
            + (self.target_color.green() - self.current_color.green()) * 0.12
        )
        b = (
            self.current_color.blue()
            + (self.target_color.blue() - self.current_color.blue()) * 0.12
        )
        a = (
            self.current_color.alpha()
            + (self.target_color.alpha() - self.current_color.alpha()) * 0.12
        )
        self.current_color = QColor(int(r), int(g), int(b), int(a))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        center = self.rect().center()
        breath = math.sin(self.phase) * (5.0 if self.state != "sleeping" else 2.5)
        voice_boost = self.smoothed_audio * 16.0 if self.state == "speaking" else 0.0
        outer_radius = max(35.0, min(70.0, 50.0 + breath + voice_boost))

        # Outer radial glow
        gradient = QRadialGradient(center, outer_radius)
        gradient.setColorAt(0, self.current_color)
        gradient.setColorAt(
            0.75,
            QColor(
                self.current_color.red(),
                self.current_color.green(),
                self.current_color.blue(),
                65,
            ),
        )
        gradient.setColorAt(1, QColor(0, 0, 0, 0))

        painter.setBrush(QBrush(gradient))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(center, int(outer_radius), int(outer_radius))

        # Orbiting Hydro energy arcs
        ring_radius = outer_radius * 0.84
        arc_rect = QRectF(
            center.x() - ring_radius,
            center.y() - ring_radius,
            ring_radius * 2,
            ring_radius * 2,
        )
        ring_color = QColor(
            min(255, self.current_color.red() + 60),
            min(255, self.current_color.green() + 60),
            min(255, self.current_color.blue() + 60),
            210 if self.state != "sleeping" else 90,
        )
        pen = QPen(ring_color, 2.2)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawArc(arc_rect, int(self.orbit_angle * 16), 95 * 16)
        painter.drawArc(arc_rect, int(((self.orbit_angle + 180) % 360) * 16), 95 * 16)

        # Inner luminous core
        core_radius = outer_radius * (0.52 + self.smoothed_audio * 0.14)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(self.current_color))
        painter.drawEllipse(center, int(core_radius), int(core_radius))


class FurinaDesktopApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(160, 160)

        screen = QApplication.primaryScreen().geometry()
        self.move(screen.width() - 210, screen.height() - 210)

        self.orb = OrbWidget(self)
        self.setCentralWidget(self.orb)
        self.setToolTip("FurinaOS — Idle")
        self.old_pos = self.pos()
        self._dragged = False

        self._active_confirm_dialogs = {}

        self.worker = FurinaWorker()
        self.worker.state_changed.connect(self._on_state_changed)
        self.worker.audio_level_changed.connect(self.orb.set_audio_level)
        self.worker.status_message_changed.connect(self._on_status_message)
        self.worker.confirmation_requested.connect(self._handle_confirmation)
        self.worker.confirmation_timed_out.connect(self._handle_confirmation_timeout)
        self.worker.start()

    def _on_state_changed(self, state: str):
        self.orb.set_state(state)
        labels = {
            "idle": "FurinaOS — Idle (Say 'hello' or right-click)",
            "listening": "FurinaOS — Listening...",
            "thinking": "FurinaOS — Thinking...",
            "speaking": "FurinaOS — Speaking (Click to interrupt)",
            "sleeping": "FurinaOS — Sleeping Zzz...",
        }
        self.setToolTip(labels.get(state, "FurinaOS"))

    def _on_status_message(self, msg: str):
        self.setToolTip(f"FurinaOS — {msg}")

    def _handle_confirmation(self, request_id: str, title: str, message: str):
        box = QMessageBox(
            QMessageBox.Question,
            title,
            message,
            QMessageBox.Yes | QMessageBox.No,
            self,
        )
        box.setDefaultButton(QMessageBox.No)
        self._active_confirm_dialogs[request_id] = box
        try:
            reply = box.exec_()
        finally:
            self._active_confirm_dialogs.pop(request_id, None)
        self.worker.set_confirmation_result(request_id, reply == QMessageBox.Yes)

    def _handle_confirmation_timeout(self, request_id: str):
        box = self._active_confirm_dialogs.pop(request_id, None)
        if box is not None:
            box.reject()

    def _open_text_prompt(self):
        text, ok = QInputDialog.getText(
            self, "Ask Lady Furina", "Enter your command or question:"
        )
        if ok and text.strip():
            self.worker.submit_text_query(text.strip())

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        listen_action = menu.addAction("Listen Now (Voice)")
        ask_action = menu.addAction("Ask Furina (Text)...")
        stop_action = menu.addAction("Stop Speaking")
        sleep_action = menu.addAction("Toggle Sleep / Wake")
        model_menu = menu.addMenu("Model")
        model_actions = {}
        refresh_models_action = None
        if self.worker.orchestrator is not None:
            try:
                installed_models = self.worker.orchestrator.llm.list_models()
                current_model = self.worker.orchestrator.llm.current_model
                for m_name in installed_models:
                    act = model_menu.addAction(m_name)
                    act.setCheckable(True)
                    act.setChecked(m_name == current_model)
                    model_actions[act] = m_name
            except Exception as e:
                err_act = model_menu.addAction(f"Unavailable: {e}")
                err_act.setEnabled(False)
            model_menu.addSeparator()
            refresh_models_action = model_menu.addAction("Refresh")
        persona_menu = menu.addMenu("Persona")
        persona_actions = {}
        if self.worker.orchestrator is not None:
            try:
                available_personas = (
                    self.worker.orchestrator.persona_manager.list_personas()
                )
                current_persona = self.worker.orchestrator.persona.id
                for p_id in available_personas:
                    act = persona_menu.addAction(p_id)
                    act.setCheckable(True)
                    act.setChecked(p_id == current_persona)
                    persona_actions[act] = p_id
            except Exception as e:
                err_act = persona_menu.addAction(f"Unavailable: {e}")
                err_act.setEnabled(False)
        menu.addSeparator()
        clear_history_action = menu.addAction("Clear History")
        export_history_action = menu.addAction("Export History...")
        menu.addSeparator()
        exit_action = menu.addAction("Exit FurinaOS")

        chosen = menu.exec_(event.globalPos())
        if chosen == listen_action:
            self.worker.trigger_listen_now()
        elif chosen == ask_action:
            self._open_text_prompt()
        elif chosen == stop_action:
            self.worker.interrupt_speech()
        elif chosen == sleep_action:
            self.worker.toggle_sleep()
        elif chosen in model_actions and self.worker.orchestrator is not None:
            try:
                self.worker.orchestrator.llm.set_model(model_actions[chosen])
            except Exception as e:
                QMessageBox.warning(self, "Model Switch Failed", str(e))
        elif chosen in persona_actions and self.worker.orchestrator is not None:
            try:
                self.worker.orchestrator.set_persona(persona_actions[chosen])
            except Exception as e:
                QMessageBox.warning(self, "Persona Switch Failed", str(e))
        elif chosen == clear_history_action and self.worker.orchestrator is not None:
            self.worker.orchestrator.clear_conversation_history()
        elif chosen == export_history_action and self.worker.orchestrator is not None:
            from paths import data_dir

            out = data_dir() / "conversation_export.json"
            self.worker.orchestrator.conversation_store.export_json(out)
            QMessageBox.information(self, "History Exported", f"Saved to {out}")
        elif refresh_models_action is not None and chosen == refresh_models_action:
            pass
        elif chosen == exit_action:
            self._shutdown_and_quit()

    def _shutdown_and_quit(self):
        self.worker.shutdown()
        self.worker.wait(5000)
        QApplication.quit()

    def closeEvent(self, event):
        self.worker.shutdown()
        self.worker.wait(5000)
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.old_pos = event.globalPos()
            self._dragged = False

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton:
            delta = QPoint(event.globalPos() - self.old_pos)
            if delta.manhattanLength() > 3:
                self._dragged = True
            self.move(self.x() + delta.x(), self.y() + delta.y())
            self.old_pos = event.globalPos()

    def mouseReleaseEvent(self, event):
        if (
            event.button() == Qt.LeftButton
            and not self._dragged
            and self.orb.state == "speaking"
        ):
            self.worker.interrupt_speech()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._open_text_prompt()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = FurinaDesktopApp()
    window.show()
    sys.exit(app.exec_())
