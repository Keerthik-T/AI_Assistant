import hashlib
import threading
import types

from guardrails import SecurityGuardrails
from llm_engine import LLMEngine
from llm_provider import ChatResult, LLMUnavailableError
from ollama_provider import OllamaProvider
from settings_store import SettingsStore
from tests.fake_ollama import start_fake_ollama_server


def _make_test_orchestrator(fake_llm, fake_tools=None):
    import tempfile
    from pathlib import Path
    from core.runtime import CoreRuntime
    from policy import PermissionPolicy
    from tool_registry import ToolRegistry, ToolSpec, coerce_arg

    tmp_dir = Path(tempfile.mkdtemp(prefix="furina_test_"))
    rt = CoreRuntime(data_root=tmp_dir)
    rt.max_agent_steps = 4
    sess = rt.get_session("default")
    if not hasattr(fake_llm, "current_model"):
        fake_llm.current_model = "fake"
    sess.llm = fake_llm
    sess.memory = type(
        "M",
        (),
        {
            "format_context_for_prompt": lambda s, q: "User likes tea.",
            "recall": lambda s, q, n_results=3: [],
        },
    )()
    if fake_tools is not None:
        sess.tools = fake_tools
    else:
        sess.tools.get_weather = lambda loc: f"Rainy in {loc}"
    sess.chat_history.clear()
    sess.chat_history.append(("Hi", "Hello!"))
    sess.policy = PermissionPolicy(confirm_callback=lambda t, m: False)

    reg = ToolRegistry(policy=sess.policy)
    reg.register(
        ToolSpec(
            name="weather",
            description="Get weather",
            params_schema={"location": "city"},
            risk="SAFE",
            handler=lambda args: (
                "weather",
                sess.tools.get_weather(coerce_arg(args, "location")),
            ),
        )
    )
    sess.tool_registry = reg

    class _CompatWrapper:
        def route_and_execute(self, prompt: str, origin: str = "user"):
            return rt.run_turn(prompt, user_id="default", origin=origin)

        @property
        def guardrails(self):
            return sess.guardrails

    return _CompatWrapper()


def test_identical_system_prompt_history_order_and_tool_loop():
    recorded_calls = []

    class RecordingLLM:
        def resolve_tool_mode(self):
            return "json"

        def chat(self, messages, tools=None, options=None):
            recorded_calls.append(messages)
            if len(recorded_calls) == 1:
                return ChatResult(
                    text='{"tool": "weather", "args": {"location": "Paris"}}',
                    model="fake",
                )
            return ChatResult(text='{"answer": "It is rainy in Paris!"}', model="fake")

    orch = _make_test_orchestrator(RecordingLLM())
    res = orch.route_and_execute("What is the weather?")
    assert res["route"] == "weather"
    assert "rainy in Paris" in res["text"]
    assert len(recorded_calls) == 2

    # First message of every call is the identical system message
    sys_hashes = [
        hashlib.sha256(call[0]["content"].encode("utf-8")).hexdigest()
        for call in recorded_calls
    ]
    assert recorded_calls[0][0]["role"] == "system"
    assert sys_hashes[0] == sys_hashes[1]

    # History order preserved as real user/assistant messages
    assert recorded_calls[0][1] == {"role": "user", "content": "Hi"}
    assert recorded_calls[0][2] == {"role": "assistant", "content": "Hello!"}
    assert "<retrieved_memory>" in recorded_calls[0][3]["content"]

    # Second call includes role: "tool" message
    assert any(m.get("role") == "tool" and m.get("name") == "weather" for m in recorded_calls[1])


def test_llm_unavailable_returns_error_route():
    class DownLLM:
        def resolve_tool_mode(self):
            return "json"

        def chat(self, messages, tools=None, options=None):
            raise LLMUnavailableError("Ollama is not reachable at http://localhost:11434.")

    orch = _make_test_orchestrator(DownLLM())
    res = orch.route_and_execute("Hello?")
    assert res["route"] == "error"
    assert "not reachable" in res["text"]


def test_malformed_json_retries_once():
    calls = []

    class MalformedOnceLLM:
        def resolve_tool_mode(self):
            return "json"

        def chat(self, messages, tools=None, options=None):
            calls.append(messages)
            if len(calls) == 1:
                return ChatResult(text="{not valid json", model="fake")
            return ChatResult(text='{"answer": "Recovered cleanly!"}', model="fake")

    orch = _make_test_orchestrator(MalformedOnceLLM())
    res = orch.route_and_execute("Test retry")
    assert len(calls) == 2
    assert res["text"] == "Recovered cleanly!"


def test_native_tool_calls_and_mode_switching(tmp_path):
    server, host, state = start_fake_ollama_server()
    try:
        cfg = {
            "llm": {
                "provider": "ollama",
                "model": "gemma4:e2b",
                "temperature": 0.7,
                "max_agent_steps": 5,
                "ollama": {
                    "host": host,
                    "connect_timeout": 2,
                    "read_timeout": 5,
                    "keep_alive": "10m",
                    "num_ctx": 4096,
                    "unload_previous_on_switch": False,
                },
                "model_profiles": {},
            }
        }
        engine = LLMEngine(cfg=cfg, settings=SettingsStore(tmp_path / "settings.json"))
        assert engine.resolve_tool_mode() == "native"

        # Switching to model without 'tools' capability flips to json
        engine.set_model("llama3.2:3b")
        assert engine.resolve_tool_mode() == "json"

        # Switch back to gemma4:e2b and verify native tool_calls with string arguments
        engine.set_model("gemma4:e2b")
        assert engine.resolve_tool_mode() == "native"

        state.next_reply = ""
        state.next_tool_calls = [
            {"function": {"name": "weather", "arguments": '{"location": "Tokyo"}'}}
        ]
        orch = _make_test_orchestrator(engine)

        # After first tool call, switch fake server to return final answer
        orig_chat = engine.chat
        call_count = 0

        def wrapped_chat(messages, tools=None, options=None):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                state.next_tool_calls = []
                state.next_reply = '{"answer": "Tokyo is rainy!"}'
            return orig_chat(messages, tools=tools, options=options)

        engine.chat = wrapped_chat
        res = orch.route_and_execute("Weather in Tokyo?")
        assert res["route"] == "weather"
        assert "Tokyo is rainy" in res["text"]
        # First request sent native tools schema
        assert state.chat_requests[0].get("tools")
    finally:
        server.shutdown()


def test_ollama_provider_handles_dict_and_string_tool_arguments():
    calls = OllamaProvider._normalize_tool_calls(
        [
            {"function": {"name": "a", "arguments": {"x": 1}}},
            {"function": {"name": "b", "arguments": '{"y": 2}'}},
        ]
    )
    assert calls == [
        {"name": "a", "arguments": {"x": 1}},
        {"name": "b", "arguments": {"y": 2}},
    ]
