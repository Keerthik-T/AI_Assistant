import builtins
import sys
import threading

import pytest

from config_loader import DEFAULT_CONFIG
from guardrails import SecurityGuardrails
from llm_provider import ChatResult
from stt_engine import match_wake_phrase


@pytest.mark.parametrize(
    "transcript,wake_words,expected",
    [
        ("hello there", DEFAULT_CONFIG["stt"]["wake_words"], False),
        ("hey furina, what time is it?", DEFAULT_CONFIG["stt"]["wake_words"], True),
        ("Furina please check weather", DEFAULT_CONFIG["stt"]["wake_words"], True),
        ("jarvis status", DEFAULT_CONFIG["stt"]["wake_words"], True),
        ("furinaos is cool", DEFAULT_CONFIG["stt"]["wake_words"], False),
        ("", DEFAULT_CONFIG["stt"]["wake_words"], False),
    ],
)
def test_wake_phrase_matching_table(transcript, wake_words, expected):
    assert match_wake_phrase(transcript, wake_words) is expected


def test_tts_missing_is_surfaced_without_crash_and_no_audio_stack(monkeypatch):
    real_import = builtins.__import__
    blocked = {"kokoro_onnx", "sounddevice", "faster_whisper"}

    def no_audio_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.split(".")[0] in blocked:
            raise ImportError(f"audio stack disabled: {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", no_audio_import)

    from orchestrator import FurinaOrchestrator
    from policy import PermissionPolicy
    from tool_registry import ToolRegistry

    class FakeLLM:
        def resolve_tool_mode(self):
            return "json"

        def chat(self, messages, tools=None, options=None):
            return ChatResult(text='{"answer": "Text-only reply works!"}', model="fake")

    orch = FurinaOrchestrator.__new__(FurinaOrchestrator)
    orch.cfg = {}
    orch.pipeline_lock = threading.Lock()
    orch.guardrails = SecurityGuardrails()
    orch.llm = FakeLLM()
    orch.memory = type(
        "M", (), {"format_context_for_prompt": lambda s, q: "", "recall": lambda s, q, n_results=3: []}
    )()
    orch.reminders = type("R", (), {"start": lambda s: None})()
    orch.tools = type("T", (), {"set_confirm_callback": lambda s, cb: None})()
    orch.tts = None
    orch.tts_error = "missing kokoro-v1.0.onnx"
    orch.tts_speed = 1.0
    orch.tts_voice = "af_bella"
    orch.is_sleeping = False
    orch.max_agent_steps = 3
    orch.chat_history = []
    orch.default_location = "UTC"
    orch.policy = PermissionPolicy(confirm_callback=lambda t, m: False)
    orch.tool_registry = ToolRegistry(policy=orch.policy)

    res = orch.route_and_execute("Hi!")
    assert res["text"] == "Text-only reply works!"
    assert res["voice_status"].startswith("voice unavailable:")
    assert "audio_path" not in res
