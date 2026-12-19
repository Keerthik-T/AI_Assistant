import copy
import logging
import subprocess
import sys
import time

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def test_r2_6_daemon_boot_smoke_no_error_or_skipped_logs(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    kb_dir = tmp_path / "knowledge"
    kb_dir.mkdir(parents=True)
    (kb_dir / "boot.md").write_text("Smoke test knowledge entry.", encoding="utf-8")

    # Verify furinaos --help works
    help_proc = subprocess.run(
        [sys.executable, "furinaos.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0

    server, host, state = start_fake_ollama_server()
    state.next_reply = '{"answer": "Smoke ok"}'
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    cfg["paths"]["knowledge_dir"] = str(kb_dir)

    with caplog.at_level(logging.INFO, logger="furinaos"):
        runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
        daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
        try:
            tok = daemon.create_user_token("default")
            rh = requests.get(f"{daemon.base_url}/health", timeout=5.0)
            assert rh.status_code == 200 and rh.json()["ok"] is True

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                rs = requests.get(
                    f"{daemon.base_url}/status",
                    headers={"Authorization": f"Bearer {tok}"},
                    timeout=5.0,
                )
                assert rs.status_code == 200
                if rs.json()["components"]["indexer"]["state"] != "pending":
                    break
                time.sleep(0.1)

            assert rs.json()["status"] == "ok"

            rc = requests.post(
                f"{daemon.base_url}/chat",
                headers={"Authorization": f"Bearer {tok}"},
                json={"prompt": "ping"},
                stream=True,
                timeout=10.0,
            )
            assert rc.status_code == 200
            assert "Smoke ok" in rc.text
        finally:
            daemon.stop()
            server.shutdown()
            server.server_close()

    for rec in caplog.records:
        assert rec.levelno < logging.ERROR, f"Unexpected ERROR log: {rec.getMessage()}"
        assert "skipped" not in rec.getMessage().lower(), f"Unexpected skipped log: {rec.getMessage()}"
