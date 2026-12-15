"""Thread-safe, fail-closed confirmation broker (stdlib only)."""

from dataclasses import dataclass, field
import itertools
import logging
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)


@dataclass
class _ConfirmationSlot:
    """Single in-flight confirmation request state."""

    request_id: str
    event: threading.Event = field(default_factory=threading.Event)
    allowed: bool = False
    done: bool = False


class ConfirmationBroker:
    """Routes confirmation requests by unique ID and fails closed on timeout or error."""

    def __init__(
        self,
        on_request: Optional[Callable[[str, str, str], None]] = None,
        on_timeout: Optional[Callable[[str], None]] = None,
        default_timeout: float = 60.0,
    ) -> None:
        self._on_request = on_request
        self._on_timeout = on_timeout
        self._default_timeout = float(default_timeout)
        self._lock = threading.Lock()
        self._id_counter = itertools.count(1)
        self._pending: dict[str, _ConfirmationSlot] = {}
        self._closed = False

    def request(
        self, title: str, message: str, timeout: Optional[float] = None
    ) -> bool:
        """Issue a confirmation request and block until answered, timed out, or cancelled."""
        effective_timeout = (
            self._default_timeout if timeout is None else float(timeout)
        )
        with self._lock:
            if self._closed:
                return False
            req_id = f"confirm-{next(self._id_counter)}"
            slot = _ConfirmationSlot(request_id=req_id)
            self._pending[req_id] = slot

        if self._on_request is not None:
            try:
                self._on_request(req_id, title, message)
            except Exception:
                logger.exception(
                    "Confirmation request callback failed for %s; failing closed.",
                    req_id,
                )
                with self._lock:
                    self._pending.pop(req_id, None)
                    slot.done = True
                    slot.allowed = False
                    slot.event.set()
                return False

        try:
            slot.event.wait(timeout=max(0.0, effective_timeout))
        except Exception:
            logger.exception(
                "Confirmation wait failed for %s; failing closed.", req_id
            )
            with self._lock:
                self._pending.pop(req_id, None)
                slot.done = True
                slot.allowed = False
            return False

        timed_out = False
        with self._lock:
            self._pending.pop(req_id, None)
            if slot.done:
                result = bool(slot.allowed)
            else:
                slot.done = True
                slot.allowed = False
                result = False
                timed_out = True

        if timed_out and self._on_timeout is not None:
            try:
                self._on_timeout(req_id)
            except Exception:
                logger.exception(
                    "Confirmation timeout callback failed for %s.", req_id
                )

        return result

    def answer(self, request_id: str, allowed: bool) -> bool:
        """Resolve a pending request by ID. Late or unknown answers are ignored."""
        with self._lock:
            slot = self._pending.get(request_id)
            if slot is None or slot.done:
                return False
            slot.allowed = allowed is True
            slot.done = True
            self._pending.pop(request_id, None)
            slot.event.set()
            return True

    def _cancel_pending_locked(self) -> None:
        for slot in self._pending.values():
            if not slot.done:
                slot.allowed = False
                slot.done = True
                slot.event.set()
        self._pending.clear()

    def cancel_all(self) -> None:
        """Cancel all pending confirmation requests so every waiter returns False."""
        with self._lock:
            self._cancel_pending_locked()

    def close(self) -> None:
        """Cancel all pending requests and reject all future requests."""
        with self._lock:
            self._closed = True
            self._cancel_pending_locked()
