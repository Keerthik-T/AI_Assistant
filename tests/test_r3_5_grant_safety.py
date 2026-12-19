import copy
import json

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from policy import PermissionPolicy, SAFE_PYTHON_MODULES, check_arbitrary_code_grants
from tool_registry import ToolRegistry, ToolSpec
from tools import AgentTools, build_tool_registry


def test_r3_5_arbitrary_code_grant_warnings_and_policy_unsafe_gate():
    # Safe allowlisted modules produce no warnings
    assert check_arbitrary_code_grants(["exec:python -m pytest -q", "exec:python -m ruff check ."]) == []

    # Arbitrary-code grants produce explicit warnings
    warnings = check_arbitrary_code_grants(
        [
            "exec:python evil.py",
            "exec:python -m http.server 8000",
            "exec:node script.js",
            "exec:npm run build",
        ]
    )
    assert len(warnings) == 4
    joined = "\n".join(warnings)
    assert "evil.py" in joined
    assert "http.server" in joined
    assert "script.js" in joined
    assert "npm run" in joined

    # Policy: allowlisted -m module works with exec: grant, non-allowlisted requires exec.unsafe:
    policy = PermissionPolicy()
    reg = build_tool_registry(AgentTools(), policy=policy)
    spec = reg.resolve("execute")

    assert (
        policy.decide(
            spec,
            {"command": "python -m pytest -q"},
            origin="job",
            grants=["exec:python -m pytest -q"],
        )
        == "ALLOW"
    )
    assert (
        policy.decide(
            spec,
            {"command": "python -m http.server 8000"},
            origin="job",
            grants=["exec:python -m http.server 8000"],
        )
        == "DENY"
    )
    assert (
        policy.decide(
            spec,
            {"command": "python -m http.server 8000"},
            origin="job",
            grants=["exec.unsafe:python -m http.server 8000"],
        )
        == "ALLOW"
    )


def test_r3_5_post_jobs_and_cli_job_add_warn_and_model_job_requires_ask(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    cfg = copy.deepcopy(DEFAULT_CONFIG)

    asked_prompts = []
    allow_flag = [True]

    def confirm(title, msg):
        asked_prompts.append((title, msg))
        return allow_flag[0]

    runtime = CoreRuntime(cfg=cfg, confirm_callback=confirm, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        tok = daemon.create_user_token("alice")
        r = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "kind": "coding",
                "params": {"repo": str(tmp_path), "task": "run script"},
                "grants": ["exec:python helper.py", "fs.write:" + str(tmp_path)],
            },
            timeout=5.0,
        )
        assert r.status_code == 200
        data = r.json()
        assert data.get("warnings")
        assert any("helper.py" in w for w in data["warnings"])

        # Model-requested job creation (from_model=True) must trigger ASK showing every grant
        r_model = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "kind": "coding",
                "params": {"repo": str(tmp_path), "task": "fix bug"},
                "grants": ["fs.read:" + str(tmp_path), "exec:python -m pytest -q"],
                "from_model": True,
            },
            timeout=5.0,
        )
        assert r_model.status_code == 200
        assert len(asked_prompts) >= 1
        title, msg = asked_prompts[-1]
        assert "fs.read:" in msg
        assert "exec:python -m pytest -q" in msg

        # Denied model-requested job returns 403
        allow_flag[0] = False
        r_denied = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "kind": "coding",
                "params": {"repo": str(tmp_path), "task": "fix bug"},
                "grants": ["exec:python -m pytest -q"],
                "from_model": True,
            },
            timeout=5.0,
        )
        assert r_denied.status_code == 403
    finally:
        daemon.stop()

    # CLI `furinaos job add` prints warning to stderr for arbitrary-code grants
    from furinaos import main as cli_main

    rc = cli_main(
        [
            "job",
            "add",
            "--user",
            "alice",
            "--kind",
            "coding",
            "--params",
            json.dumps({"repo": str(tmp_path), "task": "run"}),
            "--grant",
            "exec:node app.js",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "app.js" in captured.err
