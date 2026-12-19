"""Deprecated shim delegating to core.runtime.CoreRuntime.

All agent loop, memory, policy, and conversation logic now lives in core/runtime.py.
"""

from typing import Any, Callable, Optional
import warnings

from core.runtime import CoreRuntime


class FurinaOrchestrator:
    """Deprecated compatibility wrapper around CoreRuntime (default user)."""

    def __init__(
        self,
        cfg: Optional[dict] = None,
        confirm_callback: Optional[Callable[[str, str], bool]] = None,
        user_id: str = "default",
    ) -> None:
        warnings.warn(
            "FurinaOrchestrator is deprecated; use core.runtime.CoreRuntime directly.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.runtime = CoreRuntime(cfg=cfg, confirm_callback=confirm_callback)
        self.user_id = user_id
        self.is_sleeping = False

    @property
    def _session(self):
        return self.runtime.get_session(self.user_id)

    @property
    def cfg(self) -> dict:
        return self.runtime.cfg

    @property
    def pipeline_lock(self):
        return self._session.turn_lock

    @property
    def last_user_activity_ts(self) -> float:
        return self._session.last_user_activity_ts

    @property
    def llm(self):
        return self._session.llm

    @llm.setter
    def llm(self, value) -> None:
        self._session.llm = value

    @property
    def persona_manager(self):
        return self._session.persona_manager

    @property
    def persona(self):
        return self._session.persona_manager.load_active()

    @property
    def memory(self):
        return self._session.memory

    @property
    def reminders(self):
        return self._session.reminders

    @property
    def conversation_store(self):
        return self._session.conversation_store

    @property
    def guardrails(self):
        return self._session.guardrails

    @property
    def tools(self):
        return self._session.tools

    @property
    def policy(self):
        return self._session.policy

    @property
    def tool_registry(self):
        return self._session.tool_registry

    @tool_registry.setter
    def tool_registry(self, value) -> None:
        self._session.tool_registry = value

    @property
    def chat_history(self):
        return self._session.chat_history

    def set_confirm_callback(self, callback: Optional[Callable[[str, str], bool]]) -> None:
        self.runtime.set_confirm_callback(callback)

    def set_persona(self, persona_id: str):
        return self.runtime.set_persona(persona_id, user_id=self.user_id)

    def reindex_knowledge(self) -> int:
        return self.runtime.reindex_knowledge(user_id=self.user_id)

    def clear_conversation_history(self) -> None:
        self._session.chat_history.clear()

    def route_and_execute(
        self, prompt: str, origin: str = "user", **_kwargs: Any
    ) -> dict[str, Any]:
        return self.runtime.run_turn(prompt, user_id=self.user_id, origin=origin)

    def shutdown(self) -> None:
        self.runtime.shutdown()
