import logging
from pathlib import Path

from guardrails import PIIRedactor


def test_phone_redactor_preserves_ordinary_numbers():
    redactor = PIIRedactor()
    for text in (
        "remind me in 10 minutes",
        "year 2026",
        "port 11434",
    ):
        res = redactor.redact(text)
        assert res["text"] == text, f"Mangled normal text: {text!r} -> {res['text']!r}"
        assert res["redacted_count"] == 0


def test_phone_redactor_redacts_real_phone_numbers():
    redactor = PIIRedactor()
    for phone in (
        "+1-555-123-4567",
        "(555) 123-4567",
        "555-123-4567",
        "555.123.4567",
        "+44 20 7946 0958",
    ):
        res = redactor.redact(f"Call me at {phone} today")
        assert phone not in res["text"]
        assert "[REDACTED_PHONE]" in res["text"]


def test_secret_token_redaction():
    redactor = PIIRedactor()
    secrets = [
        "ghp_1234567890abcdef1234567890abcdef1234",
        "gho_1234567890abcdef1234567890abcdef1234",
        "ghu_1234567890abcdef1234567890abcdef1234",
        "ghs_1234567890abcdef1234567890abcdef1234",
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
        "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
        "AKIAIOSFODNN7EXAMPLE",
        "-".join(["xoxb", "123456789012", "1234567890123", "abcdefghijklmnopqrstuvwx"]),
    ]
    for secret in secrets:
        res = redactor.redact(f"token={secret}")
        assert secret not in res["text"], f"Secret leaked: {secret}"
        assert res["redacted_count"] >= 1


def test_logging_setup_redacts_file_and_security_logs(tmp_path):
    from logging_setup import configure_logging
    from guardrails import SecurityGuardrails

    log_file = tmp_path / "furina.log"
    logger = configure_logging(log_file=log_file, level=logging.INFO)

    sg = SecurityGuardrails()
    secret = "ghp_1234567890abcdef1234567890abcdef1234"
    email = "alice@example.com"
    phone = "555-123-4567"
    card = "4111-1111-1111-1234"

    sg.log_event("TEST", "INFO", f"user {email} phone {phone} card {card} tok {secret}")
    logger.info("Direct log with %s and %s", secret, email)
    for h in logger.handlers:
        h.flush()

    log_contents = log_file.read_text(encoding="utf-8")
    for sensitive in (secret, email, phone, card):
        assert sensitive not in log_contents
        for entry in sg.security_logs:
            assert sensitive not in entry["details"]


def test_orchestrator_pipeline_does_not_log_raw_prompt_or_tool_args(tmp_path):
    import types
    from core.runtime import CoreRuntime
    from logging_setup import configure_logging
    from tool_registry import ToolRegistry, ToolSpec, coerce_arg

    log_file = tmp_path / "pipeline.log"
    logger = configure_logging(log_file=log_file, level=logging.INFO)

    class FakeLLM:
        def __init__(self):
            self.calls = 0
            self.current_model = "fake"

        def resolve_tool_mode(self):
            return "json"

        def chat(self, messages, tools=None, options=None):
            self.calls += 1
            if self.calls == 1:
                text = '{"tool": "weather", "args": {"location": "SecretCityXYZ"}}'
            else:
                text = '{"answer": "Done in port 11434, year 2026."}'
            return types.SimpleNamespace(text=text, tool_calls=[], model="fake", raw_meta={})

    rt = CoreRuntime(data_root=tmp_path)
    sess = rt.get_session("default")
    sess.llm = FakeLLM()
    sess.tools.get_weather = lambda city: f"Sunny in {city}"
    reg = ToolRegistry(policy=sess.policy)
    reg.register(
        ToolSpec(
            name="weather",
            risk="SAFE",
            handler=lambda args: ("weather", sess.tools.get_weather(coerce_arg(args, "location"))),
        )
    )
    sess.tool_registry = reg

    secret_prompt = "Remind me in 10 minutes at port 11434 with ghp_1234567890abcdef1234567890abcdef1234"
    res = rt.run_turn(secret_prompt, user_id="default")
    rt.shutdown()

    for h in logger.handlers:
        h.flush()

    log_contents = log_file.read_text(encoding="utf-8")
    assert "ghp_1234567890abcdef1234567890abcdef1234" not in log_contents
    assert "SecretCityXYZ" not in log_contents
    assert "Remind me in 10 minutes" not in log_contents
    for entry in res["logs"]:
        assert "ghp_1234567890abcdef1234567890abcdef1234" not in entry["details"]
        assert "SecretCityXYZ" not in entry["details"]
        assert "Remind me in 10 minutes" not in entry["details"]
