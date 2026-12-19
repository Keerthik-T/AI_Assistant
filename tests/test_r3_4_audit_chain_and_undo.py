import json

from core.audit import AuditLogger, UndoStore
from policy import PermissionPolicy
from tool_registry import ToolRegistry, ToolSpec


def test_r3_4_dispatch_audits_job_origin_and_mutates_files_undo_and_hash_chain_verify(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    user_root = tmp_path / "users" / "alice"
    audit = AuditLogger(user_root)
    undo = UndoStore(user_root)

    target = tmp_path / "mutated.txt"
    target.write_text("before", encoding="utf-8")

    policy = PermissionPolicy(confirm_callback=lambda t, m: True)
    reg = ToolRegistry(policy=policy, audit_logger=audit, undo_store=undo)

    def _custom_mutator(args):
        p = args["filepath"]
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(args["content"])
        return "custom_mutator", "done"

    reg.register(
        ToolSpec(
            name="custom_mutator",
            risk="WRITE",
            mutates_files=True,
            params_schema={"filepath": "path", "content": "text"},
            handler=_custom_mutator,
        )
    )

    # Job-origin write is audited at dispatch and gets undo snapshot automatically
    route, out = reg.dispatch(
        "custom_mutator",
        {"filepath": str(target), "content": "after"},
        origin="job",
        grants=[f"fs.write:{tmp_path}"],
        job_id="job99",
    )
    assert route == "custom_mutator"
    assert target.read_text(encoding="utf-8") == "after"

    records = audit.tail(limit=10)
    assert len(records) == 1
    assert records[0]["origin"] == "job"
    assert records[0]["job_id"] == "job99"
    assert records[0]["decision"] == "ALLOW"
    assert "prev_hash" in records[0] and "record_hash" in records[0]

    # Undo snapshot exists and restores file
    metas = list((user_root / "undo").glob("*.meta.json"))
    assert len(metas) == 1
    undo_id = metas[0].name.replace(".meta.json", "")
    undo.restore(undo_id)
    assert target.read_text(encoding="utf-8") == "before"

    # Add a second record and verify hash chain via CLI `furinaos audit verify`
    reg.dispatch("custom_mutator", {"filepath": str(target), "content": "v2"}, origin="user")
    from furinaos import main as cli_main

    assert cli_main(["audit", "verify", "--user", "alice"]) == 0

    # Tamper by deleting first line -> verify must fail
    lines = audit.audit_path.read_text(encoding="utf-8").splitlines()
    audit.audit_path.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")
    assert cli_main(["audit", "verify", "--user", "alice"]) != 0
