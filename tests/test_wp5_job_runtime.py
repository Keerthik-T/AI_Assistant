import copy
import time

import pytest
import requests

from config_loader import DEFAULT_CONFIG
from core.jobs import JobRunner, JobStore
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def _fake_cfg(host: str) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    return cfg


def test_wp5_daemon_job_api_submit_run_list_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, _ = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
    daemon = DaemonServer(
        runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path
    ).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        bob_tok = daemon.create_user_token("bob")

        # Submit a noop job via POST /jobs
        r_create = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {alice_tok}"},
            json={"kind": "noop", "params": {}, "grants": []},
            timeout=5.0,
        )
        assert r_create.status_code == 200
        job_id = r_create.json()["id"]

        # Wait for JobService to dispatch and complete it
        deadline = time.monotonic() + 10.0
        state = ""
        while time.monotonic() < deadline:
            r_get = requests.get(
                f"{daemon.base_url}/jobs/{job_id}",
                headers={"Authorization": f"Bearer {alice_tok}"},
                timeout=5.0,
            )
            assert r_get.status_code == 200
            state = r_get.json()["state"]
            if state in ("succeeded", "failed"):
                break
            time.sleep(0.15)
        assert state == "succeeded"

        # GET /jobs returns real jobs for alice, not bob
        r_list_alice = requests.get(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {alice_tok}"},
            timeout=5.0,
        )
        assert r_list_alice.status_code == 200
        assert any(j["id"] == job_id for j in r_list_alice.json()["jobs"])

        r_list_bob = requests.get(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {bob_tok}"},
            timeout=5.0,
        )
        assert r_list_bob.status_code == 200
        assert r_list_bob.json()["jobs"] == []

        # Bob cannot view or cancel Alice's job
        assert (
            requests.get(
                f"{daemon.base_url}/jobs/{job_id}",
                headers={"Authorization": f"Bearer {bob_tok}"},
                timeout=5.0,
            ).status_code
            == 404
        )

        # Cancel a future-scheduled job
        r_sched = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {alice_tok}"},
            json={"kind": "noop", "params": {}, "next_run_at": time.time() + 3600},
            timeout=5.0,
        )
        assert r_sched.status_code == 200
        sched_id = r_sched.json()["id"]
        r_cancel = requests.post(
            f"{daemon.base_url}/jobs/{sched_id}/cancel",
            headers={"Authorization": f"Bearer {alice_tok}"},
            timeout=5.0,
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["state"] == "cancelled"
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()


def test_wp5_recovery_idempotent_vs_non_idempotent(tmp_path):
    store = JobStore(db_path=tmp_path / "jobs.db")
    j_idem = store.create_job(kind="noop", idempotent=True, user_id="alice")
    j_non = store.create_job(kind="coding", idempotent=False, user_id="alice")
    store.update_state(j_idem, "running", pid=999998)
    store.update_state(j_non, "running", pid=999999)

    store.recover_interrupted_jobs(requeue=True)
    assert store.get_job(j_idem)["state"] == "queued"
    non_job = store.get_job(j_non)
    assert non_job["state"] == "failed"
    assert "non-idempotent" in non_job["log"].lower()
    store.close()


def test_wp5_maintenance_without_exec_grant_denied_and_1mb_output_no_deadlock(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    marker = tmp_path / "ran_marker.txt"

    store = JobStore(db_path=tmp_path / "jobs.db")
    # Maintenance job with test_command but NO exec: grant -> denied
    jid = store.create_job(
        kind="maintenance",
        params={
            "project_name": "proj",
            "project_path": str(proj),
            "test_command": f"python -c \"open(r'{marker}', 'w').write('x')\"",
            "digest_dir": str(tmp_path / "digests"),
        },
        grants=[],
        user_id="alice",
    )
    runner = JobRunner(store, data_root=tmp_path)
    rc = runner.run_and_wait(jid, timeout=15.0)
    assert rc != 0
    assert store.get_job(jid)["state"] == "failed"
    assert not marker.exists()

    # 1 MB stdout/stderr test: must not deadlock and must write to per-job log dir
    jid_big = store.create_job(
        kind="noop",
        params={"emit_bytes": 1024 * 1024},
        user_id="alice",
    )
    rc_big = runner.run_and_wait(jid_big, timeout=15.0)
    assert rc_big == 0
    log_file = tmp_path / "users" / "alice" / "jobs" / jid_big / "stdout.log"
    assert log_file.exists()
    assert log_file.stat().st_size >= 1024 * 1024
    store.close()


def test_wp5_cli_job_add_list_show_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    from furinaos import main as cli_main

    assert cli_main(["job", "add", "--kind", "noop", "--user", "alice"]) == 0
    assert cli_main(["job", "list", "--user", "alice"]) == 0
    store = JobStore(db_path=tmp_path / "jobs.db")
    jobs = store.list_jobs(user_id="alice")
    assert len(jobs) == 1
    jid = jobs[0]["id"]
    store.close()

    assert cli_main(["job", "show", jid, "--user", "alice"]) == 0
    assert cli_main(["job", "cancel", jid, "--user", "alice"]) == 0
