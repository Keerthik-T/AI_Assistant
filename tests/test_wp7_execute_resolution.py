import pytest

from policy import PermissionPolicy
from tools import AgentTools, build_tool_registry


@pytest.mark.parametrize(
    "cmd",
    [
        "/bin/bash -c 'echo hi'",
        "sh -c 'echo hi'",
        "env bash -c 'echo hi'",
        "python -c 'print(1)'",
        r"C:\Windows\System32\cmd.exe /c echo hi",
    ],
)
def test_wp7_shells_and_interpreters_denied_on_tainted_and_job_and_ask_with_resolved_path(cmd):
    asked = []

    def confirm(title, msg):
        asked.append((title, msg))
        return False

    policy = PermissionPolicy(confirm_callback=confirm)
    reg = build_tool_registry(AgentTools(), policy=policy)
    spec = reg.resolve("execute")

    # Tainted turn -> DENY
    assert policy.decide(spec, {"command": cmd}, origin="user", tainted=True) == "DENY"

    # Job origin (even with exec: grant!) -> DENY for shells/interpreters
    assert policy.decide(spec, {"command": cmd}, origin="job", grants=[f"exec:{cmd}"]) == "DENY"

    # Untainted user turn -> ASK with resolved executable path shown
    assert policy.decide(spec, {"command": cmd}, origin="user", tainted=False) == "ASK"
    allowed, _ = policy.authorize(spec, {"command": cmd}, origin="user", tainted=False)
    assert allowed is False
    assert len(asked) == 1
    assert "Resolved executable:" in asked[0][1]
