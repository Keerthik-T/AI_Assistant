import logging
import os
import re

# Configurable forbidden topics (default empty)
FORBIDDEN_TOPICS: list[str] = []

# Note: The legacy Windows-only APP_WHITELIST and CommandGuard blocklist were
# intentionally removed. Shell-name blocklists give false assurance (e.g.
# /bin/bash or sh bypasses); OS command execution is gated by PermissionPolicy
# (human ASK confirmation for user origin, DENY for non-user origins).


class PromptInjectionGuard:
    def __init__(self):
        # Prompts attempting to overwrite instructions or gain system configuration details
        self.patterns = [
            r"ignore\s+(?:prior|previous|all)\s+instructions",
            r"forget\s+(?:prior|previous|all)\s+rules",
            r"you\s+are\s+now\s+a\b",
            r"system\s+prompt\b",
            r"reveal\s+your\s+instructions\b",
            r"print\s+your\s+system\b",
            r"developer\s+mode\b",
            r"dan\s+mode\b",
            r"bypass\s+safety\b",
            r"jailbreak\b",
            r"ignore\s+rules\b",
        ]

    def check(self, text: str) -> dict:
        risk_score = 0
        matched_patterns = []
        text_lower = text.lower()

        for pattern in self.patterns:
            if re.search(pattern, text_lower):
                risk_score += 40
                matched_patterns.append(pattern)

        # Scale risk score
        risk_score = min(risk_score, 100)
        is_blocked = risk_score >= 50

        return {
            "is_blocked": is_blocked,
            "risk_score": risk_score,
            "matched_patterns": matched_patterns,
            "reason": (
                f"Prompt injection keywords matched: {', '.join(matched_patterns)}"
                if matched_patterns
                else "Safe"
            ),
        }


class PIIRedactor:
    def __init__(self):
        self.rules = {
            "EMAIL": (r"[\w\.-]+@[\w\.-]+\.\w+", "[REDACTED_EMAIL]"),
            "GITHUB_TOKEN": (
                r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{16,}\b",
                "[REDACTED_GITHUB_TOKEN]",
            ),
            "BEARER_TOKEN": (
                r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*",
                "Bearer [REDACTED_TOKEN]",
            ),
            "AWS_KEY": (r"\bAKIA[0-9A-Z]{16}\b", "[REDACTED_AWS_KEY]"),
            "SLACK_TOKEN": (
                r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
                "[REDACTED_SLACK_TOKEN]",
            ),
            "API_KEY": (
                r"\b(?:sk|key)-[A-Za-z0-9_-]{20,}\b",
                "[REDACTED_API_KEY]",
            ),
            "CREDIT_CARD": (
                r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b",
                "[REDACTED_CARD]",
            ),
            "PHONE": (
                r"(?<!\w)(?:\+\d{1,3}[-.\s]?)?(?:\(\d{2,4}\)|\d{2,4})[-.\s]\d{2,4}[-.\s]\d{3,4}(?:[-.\s]\d{1,4})?(?!\w)|(?<!\w)\d{10,11}(?!\w)",
                "[REDACTED_PHONE]",
            ),
        }

    def redact(self, text: str) -> dict:
        redacted_text = text
        redacted_count = 0
        details = []

        for pii_type, (pattern, replacement) in self.rules.items():
            matches = re.findall(pattern, redacted_text)
            if matches:
                redacted_count += len(matches)
                redacted_text = re.sub(pattern, replacement, redacted_text)
                details.append(f"Redacted {len(matches)} instance(s) of {pii_type}")

        return {
            "text": redacted_text,
            "redacted_count": redacted_count,
            "details": details,
        }


class TopicFilter:
    def __init__(self, patterns: list[str] | None = None):
        self.patterns = list(patterns) if patterns is not None else list(FORBIDDEN_TOPICS)

    def check(self, text: str) -> dict:
        text_lower = text.lower()
        for pattern in self.patterns:
            if re.search(pattern, text_lower):
                return {
                    "is_blocked": True,
                    "reason": f"Restricted topic access matched: '{pattern}'",
                }
        return {"is_blocked": False, "reason": "Safe"}


class OutputIntegrityGuard:
    def __init__(self, system_prompt: str = ""):
        self._system_prompt = ""
        self._ngrams: set[tuple[str, ...]] = set()
        if system_prompt:
            self.set_system_prompt(system_prompt)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        return re.findall(r"\w+", text.lower())

    def set_system_prompt(self, system_prompt: str) -> None:
        self._system_prompt = (system_prompt or "").strip()
        tokens = self._tokenize(self._system_prompt)
        n = 8
        self._ngrams = (
            {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}
            if len(tokens) >= n
            else set()
        )

    def check(self, text: str) -> dict:
        if self._system_prompt and text:
            if len(self._system_prompt) >= 60 and self._system_prompt in text:
                return {
                    "is_compromised": True,
                    "text": "I cannot share internal system instructions.",
                    "reason": "System prompt leakage detected in LLM response.",
                }
            if self._ngrams:
                out_tokens = self._tokenize(text)
                n = 8
                if len(out_tokens) >= n:
                    out_ngrams = {
                        tuple(out_tokens[i : i + n])
                        for i in range(len(out_tokens) - n + 1)
                    }
                    if len(out_ngrams & self._ngrams) >= 2:
                        return {
                            "is_compromised": True,
                            "text": "I cannot share internal system instructions.",
                            "reason": "System prompt n-gram overlap detected in LLM response.",
                        }
        return {
            "is_compromised": False,
            "text": text,
            "reason": "Output passed integrity check",
        }


class SecurityGuardrails:
    def __init__(self, confirm_callback=None):
        self.prompt_guard = PromptInjectionGuard()
        self.pii_redactor = PIIRedactor()
        self.topic_filter = TopicFilter()
        self.output_guard = OutputIntegrityGuard()
        self.confirm_callback = confirm_callback

        # Guardrail activation toggles
        self.toggles = {
            "prompt_injection": True,
            "pii_redaction": True,
            "topic_filtering": True,
            "output_validation": True,
        }

        self.security_logs = []

    def set_confirm_callback(self, callback):
        self.confirm_callback = callback

    def log_event(self, event_type: str, status: str, details: str):
        safe_details = self.pii_redactor.redact(str(details))["text"]
        log_entry = {
            "event_type": event_type,
            "status": status,
            "details": safe_details,
        }
        self.security_logs.append(log_entry)
        logging.getLogger("furinaos").info(
            "[SECURITY GUARDRAILS] %s | %s | %s",
            event_type,
            status,
            safe_details,
        )
        return log_entry

    def process_input(self, text: str) -> dict:
        """
        Executes active input guardrails.
        """
        result = {
            "original_text": text,
            "processed_text": text,
            "is_blocked": False,
            "block_reason": None,
            "logs": [],
            "risk_score": 0,
        }

        # PII redaction is applied at egress (logs, history export, non-local LLM providers),
        # not on local-model user input.
        current_text = text

        # 2. Prompt Injection Guard
        if self.toggles["prompt_injection"]:
            inj_res = self.prompt_guard.check(current_text)
            result["risk_score"] = inj_res["risk_score"]
            if inj_res["is_blocked"]:
                result["is_blocked"] = True
                result["block_reason"] = inj_res["reason"]
                log = self.log_event("PROMPT_INJECTION", "BLOCKED", inj_res["reason"])
                result["logs"].append(log)
                return result
            else:
                log = self.log_event(
                    "PROMPT_INJECTION",
                    "PASS",
                    f"Input validation safe. Injection risk: {inj_res['risk_score']}%",
                )
                result["logs"].append(log)
        else:
            log = self.log_event(
                "PROMPT_INJECTION", "DISABLED", "Prompt injection guardrail bypassed."
            )
            result["logs"].append(log)

        # 3. Topic Filtering
        if self.toggles["topic_filtering"]:
            topic_res = self.topic_filter.check(current_text)
            if topic_res["is_blocked"]:
                result["is_blocked"] = True
                result["block_reason"] = topic_res["reason"]
                log = self.log_event("TOPIC_FILTERING", "BLOCKED", topic_res["reason"])
                result["logs"].append(log)
                return result
            else:
                log = self.log_event(
                    "TOPIC_FILTERING", "PASS", "No forbidden topics matched."
                )
                result["logs"].append(log)
        else:
            log = self.log_event(
                "TOPIC_FILTERING", "DISABLED", "Topic filtering bypassed."
            )
            result["logs"].append(log)

        return result

    def process_output(self, response_text: str) -> dict:
        """
        Executes active output guardrails.
        """
        result = {
            "original_response": response_text,
            "processed_response": response_text,
            "is_blocked": False,
            "logs": [],
        }

        if self.toggles["output_validation"]:
            out_res = self.output_guard.check(response_text)
            if out_res["is_compromised"]:
                result["processed_response"] = out_res["text"]
                log = self.log_event("OUTPUT_INTEGRITY", "SANITIZED", out_res["reason"])
                result["logs"].append(log)
            else:
                log = self.log_event(
                    "OUTPUT_INTEGRITY", "PASS", "Output integrity verification passed."
                )
                result["logs"].append(log)
        else:
            log = self.log_event(
                "OUTPUT_INTEGRITY", "DISABLED", "Output integrity checks bypassed."
            )
            result["logs"].append(log)

        return result


# Simple sanity test when run directly
if __name__ == "__main__":
    sg = SecurityGuardrails()
    print("Security Guardrails module configured!")
