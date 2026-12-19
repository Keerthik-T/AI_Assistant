import copy
import time

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def test_r2_5_daemon_indexes_knowledge_and_exposes_status_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    kb_dir = tmp_path / "knowledge"
    kb_dir.mkdir(parents=True)
    (kb_dir / "secret_lore.md").write_text(
        "The Fontaine Hydro Archon's favorite tea is Palais Mermonia jasmine.",
        encoding="utf-8",
    )

    server, host, state = start_fake_ollama_server()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    cfg["paths"]["knowledge_dir"] = str(kb_dir)

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        tok = daemon.create_user_token("default")

        # Wait briefly for background indexer to finish
        deadline = time.monotonic() + 10.0
        status_data = {}
        while time.monotonic() < deadline:
            rs = requests.get(
                f"{daemon.base_url}/status",
                headers={"Authorization": f"Bearer {tok}"},
                timeout=5.0,
            )
            assert rs.status_code == 200
            status_data = rs.json()
            comps = status_data.get("components", {})
            if comps.get("indexer", {}).get("state") in ("ok", "failed"):
                break
            time.sleep(0.1)

        comps = status_data["components"]
        for name in ("reminders", "indexer", "proactive", "job_service"):
            assert name in comps
            assert comps[name]["state"] == "ok", f"Component {name} failed: {comps[name]}"

        # Verify knowledge is retrievable through /chat recall
        state.next_reply = '{"tool": "recall", "args": {"query": "Palais Mermonia jasmine"}}'
        # On 2nd call return answer echoing tool result
        rc = requests.post(
            f"{daemon.base_url}/chat",
            headers={"Authorization": f"Bearer {tok}"},
            json={"prompt": "What tea is in the knowledge base?"},
            stream=True,
            timeout=10.0,
        )
        assert rc.status_code == 200
        # Also verify directly via runtime recall
        recalled = runtime.get_session("default").memory.recall("Palais Mermonia jasmine")
        assert any("Palais Mermonia jasmine" in doc for doc in recalled)
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()
