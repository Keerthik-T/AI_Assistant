import copy
import json
import subprocess
import sys
import threading
import time

import requests
import yaml

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def _init_repo(repo_dir):
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def test_r2_2_coding_job_waiting_approval_and_owner_approve_runs_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    repo = tmp_path / "toy_repo"
    _init_repo(repo)
    marker = tmp_path / "approved_test.marker"

    server, host, state = start_fake_ollama_server()
    state.next_reply = '{"action": "write", "path": "feature.py", "content": "def ok():\\n    return 1\\n"}'

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    cfg["sandbox"]["mode"] = "off"  # allow sandboxed test execution on Windows CI too
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("FURINAOS_CONFIG", str(cfg_path))

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        bob_tok = daemon.create_user_token("bob")

        from pathlib import Path
        pytest_bin = str(Path(sys.executable).with_name("pytest.exe" if sys.platform == "win32" else "pytest"))
        (repo / "test_ok.py").write_text(
            f"from pathlib import Path\ndef test_ok():\n    Path(r'{marker}').write_text('ok')\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "test_ok.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add test"], check=True, capture_output=True)

        # Listen to /events for alice's job_update with diffstat + patch_preview
        events = []
        ev_ready = threading.Event()
        waiting_ev = threading.Event()
        stop_ev = threading.Event()

        def read_events():
            with requests.get(
                f"{daemon.base_url}/events",
                headers={"Authorization": f"Bearer {alice_tok}"},
                stream=True,
                timeout=15.0,
            ) as resp:
                ev_ready.set()
                for line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                    if stop_ev.is_set():
                        break
                    if line:
                        ev_obj = json.loads(line)
                        events.append(ev_obj)
                        if (
                            ev_obj.get("event") == "job_update"
                            and ev_obj.get("data", {}).get("state") == "waiting_approval"
                        ):
                            waiting_ev.set()

        t = threading.Thread(target=read_events, daemon=True)
        t.start()
        assert ev_ready.wait(timeout=3.0)

        r = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {alice_tok}"},
            json={
                "kind": "coding",
                "params": {
                    "project_name": "toy_repo",
                    "project_path": str(repo),
                    "task": "Add feature.py",
                    "test_command": f'"{pytest_bin}" -q',
                },
                "grants": [f'exec:"{pytest_bin}" -q'],
            },
            timeout=5.0,
        )
        assert r.status_code == 200
        job_id = r.json()["id"]

        # Switch FakeOllama to done once first request arrives, and wait for the job_update event
        deadline = time.monotonic() + 15.0
        while not waiting_ev.is_set() and time.monotonic() < deadline:
            if len(state.chat_requests) >= 1:
                state.next_reply = '{"action": "done", "summary": "Added feature.py"}'
            waiting_ev.wait(timeout=0.1)

        assert waiting_ev.is_set(), f"Timed out waiting for waiting_approval event; events={events}"
        rg = requests.get(
            f"{daemon.base_url}/jobs/{job_id}",
            headers={"Authorization": f"Bearer {alice_tok}"},
            timeout=5.0,
        )
        job = rg.json()
        assert job["state"] == "waiting_approval", f"Expected waiting_approval, got {job['state']}: {job['log']}"
        assert not marker.exists()

        # job_update event must carry diffstat and patch_preview
        assert any(
            e.get("event") == "job_update"
            and e.get("data", {}).get("state") == "waiting_approval"
            and "diffstat" in e.get("data", {})
            and "patch_preview" in e.get("data", {})
            for e in events
        )

        # Bob cannot approve Alice's job
        r_bob = requests.post(
            f"{daemon.base_url}/jobs/{job_id}/approve",
            headers={"Authorization": f"Bearer {bob_tok}"},
            timeout=5.0,
        )
        assert r_bob.status_code in (403, 404)
        assert not marker.exists()

        # Alice approves -> tests run through sandbox -> succeeded
        r_app = requests.post(
            f"{daemon.base_url}/jobs/{job_id}/approve",
            headers={"Authorization": f"Bearer {alice_tok}"},
            timeout=15.0,
        )
        assert r_app.status_code == 200
        assert r_app.json()["state"] == "succeeded"
        assert marker.exists()
        stop_ev.set()
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()
