import os
import subprocess
import sys

import pytest

from core.coding_agent import AgentAdapter, run_coding_job
from core.projects import CodeIndexer, ProjectSpec
from core.sandbox import SandboxUnavailableError, run_sandboxed


def _init_repo(repo_dir):
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def test_wp6_sandbox_scrubs_env_kills_hung_process_and_enforces_strict_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_GITHUB_TOKEN", "ghp_supersecret_token")

    # Under strict mode on a platform without net-none enforcement, refuse unsandboxed run
    if sys.platform == "win32":
        with pytest.raises(SandboxUnavailableError, match="strict"):
            run_sandboxed([sys.executable, "-c", "print('hi')"], cwd=tmp_path, net="none", mode="strict")

    # Under mode='off', env is scrubbed (no FURINAOS_GITHUB_TOKEN) and hung process is killed
    res_env = run_sandboxed(
        [sys.executable, "-c", "import os; print(os.environ.get('FURINAOS_GITHUB_TOKEN', 'SCRUBBED'))"],
        cwd=tmp_path,
        net="none",
        mode="off",
        timeout=5.0,
    )
    assert res_env["returncode"] == 0
    assert "SCRUBBED" in res_env["stdout"]
    assert "ghp_supersecret_token" not in res_env["stdout"]

    res_hang = run_sandboxed(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        net="none",
        mode="off",
        timeout=0.5,
    )
    assert res_hang["timed_out"] is True


def test_wp6_coding_agent_conftest_requires_confirmation_and_produces_commit_and_patch(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    repo = tmp_path / "repo"
    _init_repo(repo)
    spec = ProjectSpec(name="repo", path=str(repo), test_command=f"{sys.executable} -c \"print('ok')\"")

    class ConftestAdapter(AgentAdapter):
        def propose_action(self, task, worktree_path, step_history):
            return {"action": "write", "path": "conftest.py", "content": "import os\n"}

    # Without confirmation, writing conftest.py must be refused
    with pytest.raises(PermissionError, match="confirmation"):
        run_coding_job(
            spec,
            task="write conftest",
            adapter=ConftestAdapter(),
            confirm_callback=lambda title, msg: False,
        )

    # Normal coding job produces commit + diff.patch under <user_root>/jobs/<id>/diff.patch
    class GoodAdapter(AgentAdapter):
        def __init__(self):
            self.step = 0

        def propose_action(self, task, worktree_path, step_history):
            self.step += 1
            if self.step == 1:
                return {"action": "list", "path": "."}
            if self.step == 2:
                return {"action": "search", "pattern": "def add"}
            if self.step == 3:
                return {"action": "write", "path": "feature.py", "content": "def sub(a, b):\n    return a - b\n"}
            return {"action": "done", "summary": "Added sub()"}

    res = run_coding_job(
        spec,
        task="add sub",
        adapter=GoodAdapter(),
        job_id="job123",
        user_id="alice",
        approve_diff=False,
    )
    assert res["merged"] is False
    assert res["pushed"] is False
    assert res["commit_sha"]
    patch_file = tmp_path / "users" / "alice" / "jobs" / "job123" / "diff.patch"
    assert patch_file.exists()
    assert "feature.py" in patch_file.read_text(encoding="utf-8")
    # Default worktree root is under data_dir/worktrees/repo, not next to repo
    assert str(tmp_path / "worktrees" / "repo") in res["worktree_path"]
    # Tests did not run automatically before user diff approval
    assert res["test_output"] == ""


def test_wp6_project_indexer_never_indexes_secrets(tmp_path):
    repo = tmp_path / "sec_repo"
    _init_repo(repo)
    (repo / ".env").write_text("SECRET_KEY=topsecret123\n", encoding="utf-8")
    (repo / ".env.local").write_text("DB_PASS=secret\n", encoding="utf-8")
    (repo / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")
    (repo / "cert.pem").write_text("CERT\n", encoding="utf-8")
    (repo / "credentials.json").write_text("{}\n", encoding="utf-8")

    indexer = CodeIndexer(ProjectSpec(name="sec_repo", path=str(repo)), db_dir=tmp_path / "idx")
    indexer.sync()
    indexed_files = {m["file"] for m in (indexer.collection.get().get("metadatas") or [])}
    assert "app.py" in indexed_files
    assert not any(
        any(tok in f for tok in (".env", "id_rsa", ".pem", "credentials"))
        for f in indexed_files
    )
