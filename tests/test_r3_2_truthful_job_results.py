import copy
import sys

import yaml

from config_loader import DEFAULT_CONFIG
from core.jobs import JobRunner, JobStore


def test_r3_2_maintenance_failing_test_missing_exe_and_sandbox_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "test_fail.py").write_text("def test_boom():\n    assert False\n", encoding="utf-8")
    digest_dir = tmp_path / "digests"

    # 1. Sandbox refusal (sandbox.mode=strict on Windows or forced strict refusal)
    cfg_strict = copy.deepcopy(DEFAULT_CONFIG)
    cfg_strict["sandbox"]["mode"] = "strict"
    cfg_path = tmp_path / "cfg_strict.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_strict), encoding="utf-8")
    monkeypatch.setenv("FURINAOS_CONFIG", str(cfg_path))

    store = JobStore(db_path=tmp_path / "jobs.db")
    runner = JobRunner(store, data_root=tmp_path)

    if sys.platform == "win32":
        j_refused = store.create_job(
            kind="maintenance",
            params={
                "project_name": "proj",
                "project_path": str(proj),
                "test_command": f'"{sys.executable}" -m pytest -q',
                "digest_dir": str(digest_dir),
            },
            grants=[f'exec:"{sys.executable}" -m pytest -q'],
            user_id="alice",
        )
        rc = runner.run_and_wait(j_refused, timeout=15.0)
        assert rc != 0
        job_ref = store.get_job(j_refused)
        assert job_ref["state"] == "failed"
        assert job_ref["params"].get("tests_started") is False
        assert job_ref["params"].get("tests_passed") is False
        assert "TESTS FAILED" in (digest_dir / "proj_digest.md").read_text(encoding="utf-8")

    # 2. Missing executable under sandbox.mode=off -> failed + tests_started=False + TESTS FAILED
    cfg_off = copy.deepcopy(DEFAULT_CONFIG)
    cfg_off["sandbox"]["mode"] = "off"
    cfg_off_path = tmp_path / "cfg_off.yaml"
    cfg_off_path.write_text(yaml.safe_dump(cfg_off), encoding="utf-8")
    monkeypatch.setenv("FURINAOS_CONFIG", str(cfg_off_path))

    j_missing = store.create_job(
        kind="maintenance",
        params={
            "project_name": "proj",
            "project_path": str(proj),
            "test_command": "nonexistent_test_runner_xyz --flag",
            "digest_dir": str(digest_dir),
        },
        grants=["exec:nonexistent_test_runner_xyz --flag"],
        user_id="alice",
    )
    rc_m = runner.run_and_wait(j_missing, timeout=15.0)
    assert rc_m != 0
    job_m = store.get_job(j_missing)
    assert job_m["state"] == "failed"
    assert job_m["params"].get("tests_started") is False
    assert job_m["params"].get("tests_passed") is False
    assert "TESTS FAILED" in (digest_dir / "proj_digest.md").read_text(encoding="utf-8")

    # 3. Failing test -> failed + tests_started=True, tests_passed=False, exit_code!=0, TESTS FAILED
    j_fail = store.create_job(
        kind="maintenance",
        params={
            "project_name": "proj",
            "project_path": str(proj),
            "test_command": f'"{sys.executable}" -m pytest -q',
            "digest_dir": str(digest_dir),
        },
        grants=[f'exec:"{sys.executable}" -m pytest -q'],
        user_id="alice",
    )
    rc_f = runner.run_and_wait(j_fail, timeout=15.0)
    assert rc_f != 0
    job_f = store.get_job(j_fail)
    assert job_f["state"] == "failed"
    assert job_f["params"].get("tests_started") is True
    assert job_f["params"].get("tests_passed") is False
    assert job_f["params"].get("exit_code") != 0
    assert "TESTS FAILED" in (digest_dir / "proj_digest.md").read_text(encoding="utf-8")
    store.close()
