import math
import sys
import threading
import time

# Import ML/Torch modules FIRST to avoid Windows DLL load order conflicts with PyQt5
from config_loader import load_config  # isort: skip
from orchestrator import FurinaOrchestrator  # isort: skip
from run_terminal import play_activation_sound, proactive_daemon_loop  # isort: skip
from stt_engine import STTEngine  # isort: skip

import speech_recognition as sr  # isort: skip
from PyQt5.QtCore import QPoint, QRectF, Qt, QThread, QTimer, pyqtSignal  # isort: skip
from PyQt5.QtGui import QBrush, QColor, QPainter, QPen, QRadialGradient  # isort: skip
from PyQt5.QtWidgets import (  # isort: skip
    QApplication,
    QInputDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
    QWidget,
)


class FurinaWorker(QThread):
    state_changed = pyqtSignal(str)  # idle, listening, thinking, speaking, sleeping
    audio_level_changed = pyqtSignal(float)
    confirmation_requested = pyqtSignal(str, str)

    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.audio_reactive = bool(
            self.cfg.get("ui", {}).get("audio_reactive_orb", True)
        )
        self.orchestrator = None
        self.r = sr.Recognizer()
        self.mic = None
        self.stt = None

        self._confirm_event = threading.Event()
        self._confirm_result = False
        self._manual_text_queue = []
        self._queue_lock = threading.Lock()
        self._listen_now_requested = False
        self._stop_requested = False

    def request_confirmation_from_gui(self, title: str, message: str) -> bool:
        self._confirm_event.clear()
        self.confirmation_requested.emit(title, message)
        self._confirm_event.wait(timeout=60)
        return self._confirm_result

    def set_confirmation_result(self, allowed: bool):
        self._confirm_result = allowed
        self._confirm_event.set()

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

        def on_speak():
            self.state_changed.emit("speaking")

        audio_cb = (
            (lambda lvl: self.audio_level_changed.emit(lvl))
            if self.audio_reactive
            else None
        )

        self.orchestrator.route_and_execute(
            prompt, on_speak_callback=on_speak, on_audio_level=audio_cb
        )
        self.audio_level_changed.emit(0.0)
        self.state_changed.emit("sleeping" if self.orchestrator.is_sleeping else "idle")

    def run(self):
        self.orchestrator = FurinaOrchestrator(
            confirm_callback=self.request_confirmation_from_gui
        )
        self.stt = STTEngine()

        def on_reminder_due(msg: str):
            self._run_prompt(
                f"Announce this due reminder to the user theatrically: '{msg}'"
            )

        self.orchestrator.reminders.start_scheduler(on_reminder_due)

        if self.cfg["assistant"].get("enable_proactive_daemon", True):
            daemon_thread = threading.Thread(
                target=proactive_daemon_loop,
                args=(self.orchestrator, self.cfg),
                daemon=True,
            )
            daemon_thread.start()

        mic_ready = False
        try:
            self.mic = sr.Microphone()
            with self.mic as source:
                self.r.adjust_for_ambient_noise(source, duration=2)
                self.r.energy_threshold = max(self.r.energy_threshold, 300)
                self.r.dynamic_energy_threshold = False
                print(
                    f"[Desktop Orb] Mic calibrated (energy_threshold={self.r.energy_threshold})."
                )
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
                    inline_cmd = ""
                else:
                    matched, inline_cmd = self.stt.listen_for_wake_word(
                        self.r, self.mic
                    )
                    if not matched:
                        continue

                if inline_cmd:
                    print(f'[Inline Command]: "{inline_cmd}"')
                    self._run_prompt(inline_cmd)
                    continue

                self.state_changed.emit("listening")
                play_activation_sound()
                print("[Desktop Orb] Wake-word heard! Listening for command...")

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
        fps = max(15, min(60, int(load_config().get("ui", {}).get("fps", 25))))
        self.timer.start(int(1000 / fps))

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

        self.worker = FurinaWorker()
        self.worker.state_changed.connect(self._on_state_changed)
        self.worker.audio_level_changed.connect(self.orb.set_audio_level)
        self.worker.confirmation_requested.connect(self._handle_confirmation)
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

    def _handle_confirmation(self, title: str, message: str):
        reply = QMessageBox.question(
            self,
            title,
            message,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        self.worker.set_confirmation_result(reply == QMessageBox.Yes)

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
        elif chosen == exit_action:
            QApplication.quit()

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
