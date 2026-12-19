import pytest

from policy import PermissionPolicy
from tools import AgentTools, build_tool_registry


@pytest.mark.parametrize(
    "cmd",
    [
        "python -m pytest -q",
        "python3 -m pytest",
        "node --test",
        "npm test",
    ],
)
def test_r2_3_job_allows_exact_argv_grant_for_project_test_runners(cmd):
    policy = PermissionPolicy()
    spec = build_tool_registry(AgentTools(), policy=policy).resolve("execute")
    assert policy.decide(spec, {"command": cmd}, origin="job", grants=[f"exec:{cmd}"]) == "ALLOW"
    # Without grant -> DENY
    assert policy.decide(spec, {"command": cmd}, origin="job", grants=[]) == "DENY"
    # Partial prefix grant must NOT allow extra args
    assert policy.decide(spec, {"command": f"{cmd} --extra"}, origin="job", grants=[f"exec:{cmd}"]) == "DENY"


@pytest.mark.parametrize(
    "cmd",
    [
        "python -c 'print(1)'",
        "node -e 'console.log(1)'",
        "sh -c 'echo hi'",
        "/bin/bash -c 'echo hi'",
        "env bash",
        "cmd /c echo hi",
        "powershell -Command Get-Date",
    ],
)
def test_r2_3_job_denies_inline_code_and_shell_invocations_even_with_grant(cmd):
    policy = PermissionPolicy()
    spec = build_tool_registry(AgentTools(), policy=policy).resolve("execute")
    assert policy.decide(spec, {"command": cmd}, origin="job", grants=[f"exec:{cmd}"]) == "DENY"
    assert policy.decide(spec, {"command": cmd}, origin="user", tainted=True) == "DENY"
