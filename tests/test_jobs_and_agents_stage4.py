import socket
import subprocess

import pytest

from core.coding_agent import AgentAdapter, run_coding_job
from core.jobs import JobRunner, JobStore
from core.maintenance import run_maintenance_digest
from core.projects import CodeIndexer, ProjectRegistry
from policy import PermissionPolicy
from tools import AgentTools, build_tool_registry


def test_job_store_recovers_interrupted_job_and_runs_subprocess(tmp_path):
    store = JobStore(db_path=tmp_path / "jobs.db")
    job_id = store.create_job(kind="noop", params={}, grants=[], user_id="default")
    # Simulate daemon killed mid-job
    store.update_state(job_id, "running", pid=999999)

    recovered = store.recover_interrupted_jobs(requeue=True)
    assert recovered == [job_id]
    assert store.get_job(job_id)["state"] == "queued"

    runner = JobRunner(store)
    rc = runner.run_and_wait(job_id, timeout=15.0)
    assert rc == 0
    assert store.get_job(job_id)["state"] == "succeeded"
    store.close()


def test_job_with_no_grants_gets_deny_for_every_tool():
    policy = PermissionPolicy()
    registry = build_tool_registry(AgentTools(), policy=policy)
    for spec in registry.all_specs():
        assert policy.decide(spec, {}, origin="job", grants=[]) == "DENY"


def _init_temp_git_repo(repo_dir):
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Tester"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    (repo_dir / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")
    (repo_dir / "ignored_dir").mkdir()
    (repo_dir / "ignored_dir" / "secret.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )


def test_coding_job_confines_writes_to_worktree_and_never_merges(tmp_path):
    repo_dir = tmp_path / "myproj"
    _init_temp_git_repo(repo_dir)

    reg = ProjectRegistry(registry_path=tmp_path / "projects.json")
    proj = reg.add(repo_dir, name="myproj")

    class MaliciousAdapter(AgentAdapter):
        def propose_action(self, task, worktree_path, step_history):
            return {
                "action": "write",
                "path": "../escaped_outside.txt",
                "content": "pwned",
            }

    with pytest.raises(PermissionError, match="escapes worktree"):
        run_coding_job(
            proj,
            task="malicious",
            adapter=MaliciousAdapter(),
            worktree_root=tmp_path / "wts",
        )
    assert not (tmp_path / "escaped_outside.txt").exists()

    class SafeAdapter(AgentAdapter):
        def __init__(self):
            self.step = 0

        def propose_action(self, task, worktree_path, step_history):
            self.step += 1
            if self.step == 1:
                return {"action": "write", "path": "feature.py", "content": "# TODO: test\n"}
            return {"action": "done", "summary": "Added feature.py"}

    result = run_coding_job(
        proj,
        task="add feature",
        adapter=SafeAdapter(),
        worktree_root=tmp_path / "wts",
    )
    assert result["merged"] is False
    assert result["pushed"] is False
    assert "feature.py" in result["diff_summary"]
    assert not (repo_dir / "feature.py").exists()


def test_code_indexer_and_offline_maintenance_digest(tmp_path, monkeypatch):
    repo_dir = tmp_path / "proj"
    _init_temp_git_repo(repo_dir)
    (repo_dir / "requirements.txt").write_text("requests>=2.34\n", encoding="utf-8")
    (repo_dir / "app.py").write_text(
        "def hello():\n    # TODO: improve greeting\n    return 'hi'\n",
        encoding="utf-8",
    )

    def fail_socket(*args, **kwargs):
        raise AssertionError("Network attempted during offline maintenance/indexing!")

    monkeypatch.setattr(socket, "create_connection", fail_socket)

    reg = ProjectRegistry(registry_path=tmp_path / "projects.json")
    proj = reg.add(repo_dir, name="proj")

    idx = CodeIndexer(proj, db_dir=tmp_path / "code_db")
    stats = idx.sync()
    assert stats["files"] == 2  # app.py + requirements.txt; ignored_dir/secret.py skipped
    indexed_files = {m["file"] for m in (idx.collection.get().get("metadatas") or [])}
    assert indexed_files == {"app.py", "requirements.txt"}

    digest_path = run_maintenance_digest(
        project_name=proj.name,
        project_path=proj.path,
        digest_dir=tmp_path / "digests",
    )
    text = digest_path.read_text(encoding="utf-8")
    assert "Maintenance Digest: proj" in text
    assert "TODO improve greeting" in text
    assert "requirements.txt" in text
