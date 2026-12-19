import ast
import copy
import pathlib
import threading
import time

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from tests.fake_ollama import start_fake_ollama_server


ROOT = pathlib.Path(__file__).resolve().parent.parent
FORBIDDEN_OUTSIDE_CORE = {
    "memory_manager",
    "conversation_store",
    "tools",
    "reminder_manager",
}


def _iter_runtime_py_files():
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT)
        parts = rel.parts
        if any(
            part in (".venv", "venv", "__pycache__", ".git", "tests")
            for part in parts
        ):
            continue
        if parts[0] == "core":
            continue
        # Standalone offline KB build script is not part of daemon/client runtime
        if rel.as_posix() == "build_knowledge_base.py":
            continue
        yield p, rel


def test_wp3_no_module_outside_core_imports_backend_internals():
    violations = []
    for p, rel in _iter_runtime_py_files():
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(rel))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in FORBIDDEN_OUTSIDE_CORE:
                        violations.append(f"{rel}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in FORBIDDEN_OUTSIDE_CORE:
                    violations.append(f"{rel}: from {node.module} import ...")
    assert violations == [], f"Forbidden imports outside core/: {violations}"


def test_wp3_agent_loop_exists_in_exactly_one_file():
    loop_files = []
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT)
        if any(
            part in (".venv", "venv", "__pycache__", ".git", "tests")
            for part in rel.parts
        ):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if "for step in range(" in text and "parse_decision(" in text:
            loop_files.append(rel.as_posix())
    assert loop_files == ["core/runtime.py"]


def test_wp3_paths_does_not_expose_legacy_single_user_paths():
    import paths

    for attr in ("settings_path", "memory_db_dir", "reminders_path"):
        assert not hasattr(paths, attr), f"paths.py still exposes {attr}"


def test_wp3_streaming_emits_first_token_before_provider_finishes(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    try:
        state.stream_response = True
        state.stream_chunks = ["First sentence. ", "Second sentence."]
        state.stream_chunk_delay = 0.25

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["llm"]["ollama"]["host"] = host
        cfg["llm"]["model"] = "gemma4:e2b"

        runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
        token_times = []
        tokens = []

        def on_ev(ev, data):
            if ev == "token":
                token_times.append(time.monotonic())
                tokens.append(data.get("text", ""))

        t0 = time.monotonic()
        res = runtime.run_turn("Tell me two sentences", user_id="default", event_callback=on_ev)
        t_end = time.monotonic()
        runtime.shutdown()

        assert len(tokens) >= 2
        assert "".join(tokens) == res["text"]
        assert "First sentence." in res["text"]
        assert "Second sentence." in res["text"]
        # First token must arrive noticeably before the provider finishes the final chunk
        assert (t_end - token_times[0]) >= 0.15
    finally:
        server.shutdown()
        server.server_close()
