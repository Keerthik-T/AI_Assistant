import copy
import subprocess
import sys
import time

import requests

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


def test_r2_1_coding_job_through_real_daemon_produces_commit_and_patch(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    repo = tmp_path / "toy_repo"
    _init_repo(repo)
    marker = tmp_path / "tests_ran.marker"

    server, host, state = start_fake_ollama_server()
    state.stream_chunks = []
    # FakeOllama returns a write action first, then done
    state.next_reply = '{"action": "write", "path": "feature.py", "content": "def greet():\\n    return \\"hi\\"\\n"}'

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    # Point config.yaml env or pass via FURINAOS_CONFIG so subprocess worker uses fake ollama
    cfg_path = tmp_path / "config.yaml"
    import yaml

    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("FURINAOS_CONFIG", str(cfg_path))

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        r = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {alice_tok}"},
            json={
                "kind": "coding",
                "params": {
                    "project_name": "toy_repo",
                    "project_path": str(repo),
                    "task": "Add greet function",
                    "test_command": f"{sys.executable} -c \"open(r'{marker}', 'w').write('ran')\"",
                },
                "grants": [],
            },
            timeout=5.0,
        )
        assert r.status_code == 200
        job_id = r.json()["id"]

        deadline = time.monotonic() + 15.0
        job = {}
        while time.monotonic() < deadline:
            # Once FakeOllama receives 1st request, switch reply to done
            if len(state.chat_requests) >= 1:
                state.next_reply = '{"action": "done", "summary": "Added greet()"}'
            rg = requests.get(
                f"{daemon.base_url}/jobs/{job_id}",
                headers={"Authorization": f"Bearer {alice_tok}"},
                timeout=5.0,
            )
            assert rg.status_code == 200
            job = rg.json()
            if job["state"] in ("succeeded", "failed", "waiting_approval"):
                break
            time.sleep(0.15)

        assert job["state"] in ("succeeded", "waiting_approval"), f"Expected succeeded/waiting_approval, got {job['state']}: {job['log']}"
        patch_file = tmp_path / "users" / "alice" / "jobs" / job_id / "diff.patch"
        assert patch_file.exists()
        assert "feature.py" in patch_file.read_text(encoding="utf-8")
        assert not marker.exists()
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()
