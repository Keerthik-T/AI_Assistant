import socket

from furinaos import main as cli_main
from policy import PermissionPolicy
from tools import AgentTools, build_tool_registry


def test_wp_b2_proactive_triggers_quiet_hours_budget_feedback_and_offline_briefing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    from core.proactive import ProactiveEngine

    user_root = tmp_path / "users" / "alice"
    eng = ProactiveEngine(user_root, daily_budget=2, min_gap_seconds=0, quiet_hours=["22:00-07:00"])

    # 1. Quiet hours -> nothing fires
    assert eng.evaluate_triggers(
        [{"type": "reminder_due", "title": "Take meds", "score": 0.9}],
        now_hour=23,
    ) == []

    # 2. Outside quiet hours -> daily budget enforced (max 2)
    fired = eng.evaluate_triggers(
        [
            {"type": "meeting_soon", "title": "Standup in 10m", "score": 0.95},
            {"type": "reminder_due", "title": "Water plants", "score": 0.8},
            {"type": "vip_mail", "title": "From CEO: Q4", "score": 0.85},
            {"type": "project_job_done", "title": "myproj tests passed", "score": 0.7},
            {"type": "research_updated", "title": "local-llm digest ready", "score": 0.6},
        ],
        now_hour=10,
    )
    assert len(fired) == 2

    # 3. Feedback "less of this" lowers trigger weight & is visible in `furinaos proactive status`
    w_before = eng.get_trigger_weight("research_updated")
    eng.record_feedback("research_updated", "less of this")
    w_after = eng.get_trigger_weight("research_updated")
    assert w_after < w_before

    rc = cli_main(["proactive", "status", "--user", "alice"])
    assert rc == 0
    assert "research_updated" in capsys.readouterr().out

    # 4. Proactive origin cannot call any non-read tool
    policy = PermissionPolicy()
    reg = build_tool_registry(AgentTools(user_root=user_root), policy=policy)
    assert policy.decide(reg.resolve("write_file"), {"filepath": "a.txt", "content": "x"}, origin="proactive") == "DENY"
    assert policy.decide(reg.resolve("execute"), {"command": "ls"}, origin="proactive") == "DENY"

    # 5. Offline briefing works with sockets blocked and uses core/summarize.py
    def no_net(*a, **kw):
        raise AssertionError("Network must not be called for offline briefing!")

    monkeypatch.setattr(socket.socket, "connect", no_net)
    brief = eng.build_briefing(
        kind="morning",
        summarize_fn=lambda p: "Morning briefing: Standup soon; 1 unread VIP mail.",
        ctx_len=1024,
    )
    assert "Morning briefing" in brief
    assert len(brief.split()) <= 110
    assert "age" in brief.lower()
