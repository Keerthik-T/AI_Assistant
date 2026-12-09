import sys
import threading
import time

import speech_recognition as sr
from PyQt5.QtCore import QPoint, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QPainter, QRadialGradient
from PyQt5.QtWidgets import (
    QApplication,
    QInputDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
    QWidget,
)

# Import ML/Torch modules FIRST to avoid DLL load order conflicts with PyQt5 on Windows
from config_loader import load_config
from orchestrator import FurinaOrchestrator
from run_terminal import play_activation_sound, proactive_daemon_loop
from stt_engine import STTEngine


class FurinaWorker(QThread):
    state_changed = pyqtSignal(str)  # idle, listening, thinking, speaking
    confirmation_requested = pyqtSignal(str, str)

    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.orchestrator = None
        self.r = sr.Recognizer()
        self.mic = None
        self.stt = None

        self._confirm_event = threading.Event()
        self._confirm_result = False
        self._manual_text_queue = []
        self._queue_lock = threading.Lock()
        self._stop_requested = False

    def request_confirmation_from_gui(self, title: str, message: str) -> bool:
        """Called from worker thread; blocks until GUI thread answers QMessageBox."""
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

    def interrupt_speech(self):
        if self.orchestrator:
            self.orchestrator.stop_speaking()

    def toggle_sleep(self):
        if self.orchestrator:
            self.orchestrator.is_sleeping = not self.orchestrator.is_sleeping

    def _run_prompt(self, prompt: str):
        self.state_changed.emit("thinking")

        def on_speak():
            self.state_changed.emit("speaking")

        self.orchestrator.route_and_execute(prompt, on_speak_callback=on_speak)
        self.state_changed.emit("idle")

    def run(self):
        self.orchestrator = FurinaOrchestrator(
            confirm_callback=self.request_confirmation_from_gui
        )
        self.stt = STTEngine()

        # Start Reminder Scheduler
        def on_reminder_due(msg: str):
            self._run_prompt(
                f"Announce this due reminder to the user theatrically: '{msg}'"
            )

        self.orchestrator.reminders.start_scheduler(on_reminder_due)

        # Start Proactive Daemon if enabled
        if self.cfg["assistant"].get("enable_proactive_daemon", True):
            daemon_thread = threading.Thread(
                target=proactive_daemon_loop,
                args=(self.orchestrator, self.cfg),
                daemon=True,
            )
            daemon_thread.start()

        # Initialize microphone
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
                # 1. Process manual text queries submitted via the Orb menu first
                queued_prompt = None
                with self._queue_lock:
                    if self._manual_text_queue:
                        queued_prompt = self._manual_text_queue.pop(0)

                if queued_prompt:
                    self._run_prompt(queued_prompt)
                    continue

                if not mic_ready:
                    time.sleep(0.3)
                    continue

                # 2. Wait for wake word
                if not self.stt.listen_for_wake_word(self.r, self.mic):
                    continue

                # 3. Listen dynamically using VAD
                self.state_changed.emit("listening")
                play_activation_sound()

                prompt = self.stt.listen_and_transcribe(self.r, self.mic).strip()
                if not prompt:
                    self.state_changed.emit("idle")
                    continue

                self._run_prompt(prompt)

            except Exception as e:
                print(f"Error in Furina loop: {e}")
                self.state_changed.emit("idle")
                time.sleep(1)


class OrbWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.pulse_radius = 50
        self.max_radius = 60
        self.min_radius = 45
        self.pulse_dir = 1
        self.state = "idle"

        # Colors: Blue (idle), Green (listening), Purple (thinking), Cyan (speaking)
        self.current_color = QColor(0, 100, 255, 200)
        self.target_color = self.current_color

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.animate)
        self.pulse_speed = 1
        self.timer.start(30)

    def set_state(self, state):
        self.state = state
        if state == "idle":
            self.target_color = QColor(0, 100, 255, 200)
            self.pulse_speed = 0.5
        elif state == "listening":
            self.target_color = QColor(50, 255, 100, 255)
            self.pulse_speed = 3
        elif state == "thinking":
            self.target_color = QColor(180, 50, 255, 230)
            self.pulse_speed = 1.5
        elif state == "speaking":
            self.target_color = QColor(0, 255, 255, 255)
            self.pulse_speed = 5

    def animate(self):
        self.pulse_radius += self.pulse_dir * self.pulse_speed
        if self.pulse_radius >= self.max_radius:
            self.pulse_dir = -1
        elif self.pulse_radius <= self.min_radius:
            self.pulse_dir = 1

        r = (
            self.current_color.red()
            + (self.target_color.red() - self.current_color.red()) * 0.1
        )
        g = (
            self.current_color.green()
            + (self.target_color.green() - self.current_color.green()) * 0.1
        )
        b = (
            self.current_color.blue()
            + (self.target_color.blue() - self.current_color.blue()) * 0.1
        )
        a = (
            self.current_color.alpha()
            + (self.target_color.alpha() - self.current_color.alpha()) * 0.1
        )
        self.current_color = QColor(int(r), int(g), int(b), int(a))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        center = self.rect().center()

        gradient = QRadialGradient(center, self.pulse_radius)
        gradient.setColorAt(0, self.current_color)
        gradient.setColorAt(
            0.8,
            QColor(
                self.current_color.red(),
                self.current_color.green(),
                self.current_color.blue(),
                50,
            ),
        )
        gradient.setColorAt(1, QColor(0, 0, 0, 0))

        painter.setBrush(QBrush(gradient))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(center, int(self.pulse_radius), int(self.pulse_radius))

        core_radius = self.pulse_radius * 0.6
        painter.setBrush(QBrush(self.current_color))
        painter.drawEllipse(center, int(core_radius), int(core_radius))


class FurinaDesktopApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(150, 150)

        screen = QApplication.primaryScreen().geometry()
        self.move(screen.width() - 200, screen.height() - 200)

        self.orb = OrbWidget(self)
        self.setCentralWidget(self.orb)
        self.old_pos = self.pos()
        self._dragged = False

        self.worker = FurinaWorker()
        self.worker.state_changed.connect(self.orb.set_state)
        self.worker.confirmation_requested.connect(self._handle_confirmation)
        self.worker.start()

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
        ask_action = menu.addAction("Ask Furina (Text)...")
        stop_action = menu.addAction("Stop Speaking")
        sleep_action = menu.addAction("Toggle Sleep / Wake")
        menu.addSeparator()
        exit_action = menu.addAction("Exit FurinaOS")

        chosen = menu.exec_(event.globalPos())
        if chosen == ask_action:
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
