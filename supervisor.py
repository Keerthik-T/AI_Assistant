"""Shared stop-event supervisor for clean, idempotent service shutdown."""

import logging
import threading
from typing import Callable, Optional

logger = logging.getLogger("furinaos")


class Supervisor:
    """Owns one shared stop Event and coordinates idempotent shutdown of services."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._services: list[tuple[str, Optional[Callable[[], None]], Optional[threading.Thread]]] = []
        self._shutting_down = False

    def register(
        self,
        name: str,
        stop_fn: Optional[Callable[[], None]] = None,
        thread: Optional[threading.Thread] = None,
    ) -> None:
        with self._lock:
            self._services.append((name, stop_fn, thread))

    def start_background(
        self,
        name: str,
        target: Callable[..., None],
        args: tuple = (),
        stop_fn: Optional[Callable[[], None]] = None,
    ) -> threading.Thread:
        t = threading.Thread(target=target, args=args, name=name, daemon=True)
        self.register(name, stop_fn=stop_fn, thread=t)
        t.start()
        return t

    def shutdown(self, timeout: float = 5.0) -> None:
        """Signal stop_event, invoke service stop callbacks, and join threads (idempotent)."""
        with self._lock:
            if self._shutting_down:
                return
            self._shutting_down = True
            services = list(reversed(self._services))

        self.stop_event.set()

        for name, stop_fn, _ in services:
            if stop_fn is not None:
                try:
                    stop_fn()
                except Exception:
                    logger.exception("Error stopping service '%s'", name)

        for name, _, thread in services:
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=timeout)
                if thread.is_alive():
                    logger.warning("Service thread '%s' did not exit within %.1fs", name, timeout)
