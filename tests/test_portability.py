import builtins
import fnmatch
import importlib
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent


def test_tools_imports_and_degrades_without_gui_or_clipboard_libs(monkeypatch):
    blocked = {"pyautogui", "PIL", "PIL.ImageGrab", "pyperclip", "send2trash"}
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name in blocked or name.split(".")[0] in {"pyautogui", "PIL", "pyperclip", "send2trash"}:
            raise ImportError(f"stubbed missing {name}")
        return real_import(name, globals, locals, fromlist, level)

    for mod in list(sys.modules):
        if mod in blocked or mod.split(".")[0] in {"pyautogui", "PIL", "pyperclip", "send2trash"}:
            monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.delitem(sys.modules, "tools", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    tools_mod = importlib.import_module("tools")
    agent_tools = tools_mod.AgentTools()

    assert agent_tools.media_control("playpause").startswith("unavailable on this system:")
    assert agent_tools.take_screenshot().startswith("unavailable on this system:")
    assert agent_tools.clipboard_read().startswith("unavailable on this system:")
    assert agent_tools.clipboard_write("x").startswith("unavailable on this system:")
    assert agent_tools.delete_item("some_file.txt").startswith("unavailable on this system:")


def test_build_power_command_all_platforms():
    from tools import build_power_command

    assert build_power_command("lock", "win32") == [
        "rundll32.exe",
        "user32.dll,LockWorkStation",
    ]
    assert build_power_command("sleep", "linux") == ["systemctl", "suspend"]
    assert build_power_command("restart", "darwin")[0] == "osascript"
    assert build_power_command("restart", "freebsd") is None
    assert build_power_command("unknown", "win32") is None


def test_dockerignore_does_not_exclude_knowledge_markdown():
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "*.md" not in lines
    sample = "knowledge/guide.md"
    assert not any(
        fnmatch.fnmatch(sample, pat) or fnmatch.fnmatch("guide.md", pat)
        for pat in lines
    )


def test_no_hardcoded_admin_or_c_drive_paths():
    targets = (
        list(ROOT.glob("*.py"))
        + list(ROOT.glob("*.bat"))
        + list(ROOT.glob("*.vbs"))
        + [
            ROOT / "Dockerfile",
            ROOT / ".dockerignore",
            ROOT / "docker-compose.yml",
            ROOT / "config.yaml",
        ]
    )
    for path in targets:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        assert "ADMIN" not in text, f"Found ADMIN in {path.name}"
        assert "C:\\Users" not in text and "c:\\Users" not in text, f"Found C:\\Users in {path.name}"
        assert 'disk_usage("C:' not in text, f"Found hardcoded C: disk_usage in {path.name}"


def test_core_and_voice_modules_import_without_optional_deps_and_fail_friendly(monkeypatch):
    blocked_prefixes = {
        "numpy",
        "speech_recognition",
        "faster_whisper",
        "kokoro_onnx",
        "sounddevice",
        "soundfile",
        "PyQt5",
        "pyaudio",
    }
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.split(".")[0] in blocked_prefixes:
            raise ImportError(f"stubbed missing {name}")
        return real_import(name, globals, locals, fromlist, level)

    for mod in list(sys.modules):
        if mod.split(".")[0] in blocked_prefixes:
            monkeypatch.delitem(sys.modules, mod, raising=False)
    for target_mod in ("stt_engine", "tts_engine", "orchestrator", "ui_desktop"):
        monkeypatch.delitem(sys.modules, target_mod, raising=False)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    stt_mod = importlib.import_module("stt_engine")
    importlib.import_module("tts_engine")
    importlib.import_module("orchestrator")
    ui_mod = importlib.import_module("ui_desktop")

    assert stt_mod.match_wake_phrase("hey furina, what time is it", ["hey furina"])

    import pytest

    with pytest.raises(stt_mod.STTUnavailable, match="requirements-voice.txt"):
        stt_mod.STTEngine()

    with pytest.raises(RuntimeError, match="requirements-gui.txt"):
        ui_mod.FurinaWorker()
