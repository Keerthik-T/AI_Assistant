import copy

from config_loader import DEFAULT_CONFIG
from orchestrator import FurinaOrchestrator
from tests.fake_ollama import start_fake_ollama_server


def test_real_orchestrator_constructs_and_runs_one_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    try:
        state.next_reply = '{"answer": "Hello from fake Ollama!"}'
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["llm"]["ollama"]["host"] = host
        cfg["llm"]["model"] = "gemma4:e2b"
        cfg["tts"]["model_path"] = str(tmp_path / "missing_kokoro.onnx")
        cfg["tts"]["voices_path"] = str(tmp_path / "missing_voices.bin")

        orch = FurinaOrchestrator(cfg=cfg)
        result = orch.route_and_execute("Hello, who are you?")

        assert result["text"] == "Hello from fake Ollama!"
        assert len(state.chat_requests) == 1
        assert (tmp_path / "users" / "default" / "conversations.db").exists()
        assert len(orch.chat_history) == 1
    finally:
        server.shutdown()
        server.server_close()
