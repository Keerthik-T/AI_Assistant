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


def test_tts_missing_is_surfaced_without_crash_and_no_audio_stack(monkeypatch, tmp_path):
    real_import = builtins.__import__
    blocked = {"kokoro_onnx", "sounddevice", "faster_whisper"}

    def no_audio_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.split(".")[0] in blocked:
            raise ImportError(f"audio stack disabled: {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", no_audio_import)

    from clients.voice import VoiceClient
    from config_loader import DEFAULT_CONFIG
    from core.runtime import CoreRuntime
    from persona import PersonaPack

    class FakeLLM:
        current_model = "fake"

        def resolve_tool_mode(self):
            return "json"

        def chat(self, messages, tools=None, options=None):
            return ChatResult(text='{"answer": "Text-only reply works!"}', model="fake")

    rt = CoreRuntime(data_root=tmp_path)
    sess = rt.get_session("default")
    sess.llm = FakeLLM()
    res = rt.run_turn("Hi!", user_id="default")
    rt.shutdown()
    assert res["text"] == "Text-only reply works!"

    vc = VoiceClient(cfg=DEFAULT_CONFIG)
    assert vc.tts is None
    assert vc.tts_error
    status = vc.speak(res["text"], PersonaPack(id="test", display_name="Test", system_prompt="Hi"))
    assert status == "tts_unavailable"
