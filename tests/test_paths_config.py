import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_paths_identical_from_different_cwd(tmp_path):
    code = (
        "import json, paths; from core.user_context import UserContext; "
        "ctx = UserContext('default'); "
        "print(json.dumps({"
        "'root': str(paths.project_root()), "
        "'data': str(paths.data_dir()), "
        "'mem': str(ctx.memory_dir), "
        "'rem': str(ctx.reminders_path)"
        "}))"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    p1 = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    p2 = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert p1.stdout.strip() == p2.stdout.strip()


def test_furinaos_home_override(tmp_path, monkeypatch):
    import paths
    from core.user_context import UserContext

    custom = tmp_path / "custom_home"
    monkeypatch.setenv("FURINAOS_HOME", str(custom))
    assert paths.data_dir() == custom.resolve()
    assert paths.models_dir() == (custom / "models").resolve()
    assert UserContext("default").settings_path == (custom / "users" / "default" / "settings.json").resolve()


def test_memory_db_migration_copies_and_keeps_original(tmp_path):
    import paths

    src = tmp_path / "repo_mem"
    src.mkdir()
    (src / "chroma.sqlite3").write_text("db-data", encoding="utf-8")
    (src / "reminders.json").write_text("[]", encoding="utf-8")
    dst = tmp_path / "data_home" / "memory_db"

    assert paths.migrate_memory_db_if_needed(src=src, dst=dst) is True
    assert (dst / "chroma.sqlite3").read_text(encoding="utf-8") == "db-data"
    assert (dst / "reminders.json").read_text(encoding="utf-8") == "[]"
    # Original must NOT be deleted
    assert (src / "chroma.sqlite3").exists()
    assert (src / "reminders.json").exists()
    # Second run is a no-op
    assert paths.migrate_memory_db_if_needed(src=src, dst=dst) is False


def test_invalid_config_raises_config_error(tmp_path):
    from config_loader import ConfigError, load_config

    bad_unknown = tmp_path / "bad_unknown.yaml"
    bad_unknown.write_text("unknown_top_key: 123\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Unknown config key"):
        load_config(str(bad_unknown))

    bad_type = tmp_path / "bad_type.yaml"
    bad_type.write_text("llm:\n  temperature: 'hot'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="must be float"):
        load_config(str(bad_type))


def test_missing_tts_files_raise_tts_unavailable(tmp_path, monkeypatch):
    import paths
    from tts_engine import TTSEngine, TTSUnavailable

    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path / "home"))
    cfg = {
        "tts": {
            "model_path": "nonexistent_model_xyz.onnx",
            "voices_path": "nonexistent_voices_xyz.bin",
            "voice": "af_heart",
            "speed": 1.0,
            "dynamic_expression": False,
        }
    }
    with pytest.raises(TTSUnavailable) as exc_info:
        TTSEngine(cfg=cfg)
    msg = str(exc_info.value)
    assert "nonexistent_model_xyz.onnx" in msg
    assert str(paths.models_dir()) in msg
