import json
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime

from config_loader import get_config
from conversation_store import ConversationStore
from guardrails import SecurityGuardrails
from knowledge_indexer import KnowledgeIndexer
from llm_engine import LLMEngine
from llm_provider import LLMError
from memory_manager import MemoryManager
from paths import knowledge_dir
from persona import PersonaManager, PersonaPack, load_user_profile
from policy import PermissionPolicy
from prompt_builder import (
    build_messages,
    build_system_prompt,
    parse_decision,
    wrap_tool_result,
)
from reminder_manager import ReminderManager
from tools import AgentTools, build_tool_registry
from tts_engine import TTSEngine, TTSUnavailable


class FurinaOrchestrator:
    def __init__(self, tts_model_ready=False, confirm_callback=None, cfg=None):
        self.cfg = cfg or get_config()
        self.max_agent_steps = int(self.cfg["llm"].get("max_agent_steps", 5))
        self.default_location = self.cfg["assistant"].get(
            "location", ""
        )
        self.persona_manager = PersonaManager()
        self.persona = self.persona_manager.load_active()
        self.tts_voice = self.persona.voice.get(
            "blend", self.cfg["tts"].get("voice", "af_heart:0.65,bf_emma:0.35")
        )
        self.tts_speed = float(
            self.persona.voice.get("speed", self.cfg["tts"].get("speed", 1.08))
        )

        self.memory = MemoryManager(cfg=self.cfg)
        self.reminders = ReminderManager(cfg=self.cfg)
        self.guardrails = SecurityGuardrails(confirm_callback=confirm_callback)
        self.tools = AgentTools(
            confirm_callback=confirm_callback,
            memory_manager=self.memory,
            reminder_manager=self.reminders,
        )
        allowed_dirs = self.cfg.get("paths", {}).get("allowed_dirs", [])
        self.policy = PermissionPolicy(
            allowed_dirs=allowed_dirs,
            confirm_callback=confirm_callback,
        )
        self.tool_registry = build_tool_registry(
            self.tools,
            guardrails=self.guardrails,
            default_location=self.default_location,
            policy=self.policy,
        )
        self.llm = LLMEngine(cfg=self.cfg)
        self.tts_error: str | None = None
        try:
            self.tts = TTSEngine(cfg=self.cfg)
        except TTSUnavailable as e:
            self.tts_error = str(e)
            logging.getLogger("furinaos").warning("voice unavailable: %s", e)
            print(f"[AUDIO] voice unavailable: {e}")
            self.tts = None
        self.is_sleeping = False
        self.last_user_activity_ts = 0.0
        self.pipeline_lock = threading.Lock()
        retain_days = int(self.cfg.get("history", {}).get("retain_days", 0))
        self.conversation_store = ConversationStore(retain_days=retain_days)
        self.chat_history = deque(
            self.conversation_store.load_recent_user_turns(limit=6),
            maxlen=6,
        )

    def set_confirm_callback(self, callback):
        self.guardrails.set_confirm_callback(callback)
        self.tools.set_confirm_callback(callback)
        if hasattr(self, "policy") and self.policy is not None:
            self.policy.confirm_callback = callback

    def clear_conversation_history(self) -> int:
        self.chat_history.clear()
        if hasattr(self, "conversation_store") and self.conversation_store is not None:
            return self.conversation_store.clear()
        return 0

    def announce_reminder(
        self, message: str, on_speak_callback=None, on_audio_level=None
    ) -> dict:
        """Announce a due reminder via fixed persona template with no tool access."""
        with self.pipeline_lock:
            persona = self._active_persona()
            template = persona.canned_lines.get(
                "reminder_due", "Reminder due: {message}"
            )
            text = template.format(message=message)
            self.guardrails.log_event(
                "REMINDER", "DUE", f"Announcing reminder (len={len(message)})"
            )
            if hasattr(self, "conversation_store") and self.conversation_store is not None:
                self.conversation_store.append_turn(
                    user_text=f"[REMINDER] {message}",
                    assistant_text=text,
                    origin="reminder",
                    model=getattr(self.llm, "current_model", ""),
                    persona=persona.id,
                )
            print(f"\n\033[96m🎭 {persona.display_name}: {text}\033[0m\n")
            if on_speak_callback:
                on_speak_callback()
            voice_status = self._synthesize_clean(
                text, speed=self.tts_speed, on_audio_level=on_audio_level
            )
            return {
                "route": "reminder",
                "text": text,
                "voice_status": voice_status,
                "logs": self.guardrails.security_logs,
                "risk_score": 0,
            }

    def set_persona(self, persona_id: str) -> PersonaPack:
        pack = self.persona_manager.set_persona(persona_id)
        self.persona = pack
        self.tts_voice = pack.voice.get("blend", self.tts_voice)
        self.tts_speed = float(pack.voice.get("speed", self.tts_speed))
        return pack

    def reindex_knowledge(self) -> dict[str, int]:
        """Incrementally sync knowledge_dir into ChromaDB."""
        if not hasattr(self, "memory") or self.memory is None:
            return {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}
        indexer = KnowledgeIndexer(
            collection=self.memory.kb_collection,
            kb_dir=knowledge_dir(getattr(self, "cfg", None) or get_config()),
        )
        return indexer.sync()

    def shutdown(self) -> None:
        """Stop TTS, reminders, and close conversation store."""
        try:
            self.stop_speaking()
        except Exception:
            pass
        if hasattr(self, "reminders") and self.reminders is not None:
            try:
                self.reminders.stop_scheduler()
            except Exception:
                pass
        if hasattr(self, "conversation_store") and self.conversation_store is not None:
            try:
                self.conversation_store.close()
            except Exception:
                pass

    def stop_speaking(self):
        """Interrupts active TTS playback."""
        if self.tts is not None:
            self.tts.stop()

    def _get_time_context(self) -> str:
        now = datetime.now()
        hour = now.hour
        if 5 <= hour < 12:
            period = "morning"
        elif 12 <= hour < 17:
            period = "afternoon"
        elif 17 <= hour < 22:
            period = "evening"
        else:
            period = "late night"
        return f"Current local time: {now.strftime('%A, %I:%M %p')} ({period})."

    def _clean_sentence_text(self, text: str) -> str:
        clean_text = re.sub(r"\*.*?\*", "", text, flags=re.DOTALL)
        clean_text = re.sub(r"\(.*?\)", "", clean_text, flags=re.DOTALL)
        clean_text = re.sub(r"\[.*?\]", "", clean_text, flags=re.DOTALL)

        url_pattern = (
            r"(https?://\S+|www\.\S+|\b[a-zA-Z0-9.-]+\.[a-zA-Z]{2,6}(?:/[^\s'\"()]*)*)"
        )
        clean_text = re.sub(url_pattern, "", clean_text)

        clean_text = re.sub(r"['\"`]+", "", clean_text)
        clean_text = re.sub(r"\s*/+\s*", " ", clean_text)
        clean_text = re.sub(r"\s*;\s*", ", ", clean_text)
        clean_text = re.sub(r"\s*:\s*", ", ", clean_text)
        clean_text = re.sub(r"\s+", " ", clean_text).strip()
        clean_text = re.sub(r"\s*([.,?!])", r"\1", clean_text)
        clean_text = re.sub(r"([.,?!])\1+", r"\1", clean_text)

        clean_text = clean_text.strip().strip(", ")
        if clean_text and clean_text[-1] not in ".!?":
            clean_text += "."
        return clean_text

    def _build_expressive_segments(self, raw_text: str, base_speed: float) -> list:
        """
        Splits text into sentences and modulates voice blend & speed per sentence
        using stage-direction cues (*gasps*, *laughs*, *sighs*) and punctuation (!, ?).
        """
        if not self.tts.dynamic_expression:
            cleaned = self._clean_sentence_text(raw_text)
            if not cleaned:
                cleaned = "I have fetched the information for you!"
            return [(cleaned, self.tts_voice, base_speed)]

        # Split while keeping sentence-ending punctuation
        raw_parts = re.split(r"(?<=[.!?])\s+", raw_text.strip())
        persona_obj = getattr(self, "persona", None)
        cue_map = (persona_obj.voice.get("cue_map", {}) if persona_obj else {}) or {}
        excited_cfg = cue_map.get("excited", {})
        gentle_cfg = cue_map.get("gentle", {})
        question_mult = float(cue_map.get("question_speed_mult", 1.02))

        segments = []
        for part in raw_parts:
            part_lower = part.lower()
            cleaned = self._clean_sentence_text(part)
            if not cleaned or cleaned in (".", "!", "?"):
                continue

            speed = base_speed
            voice = self.tts_voice

            excited_cues = excited_cfg.get("cues", ())
            gentle_cues = gentle_cfg.get("cues", ())
            if (excited_cues and any(cue in part_lower for cue in excited_cues)) or (
                excited_cfg and cleaned.endswith("!")
            ):
                speed = round(base_speed * float(excited_cfg.get("speed_mult", 1.07)), 3)
                voice = excited_cfg.get("voice", voice)
            elif gentle_cues and any(cue in part_lower for cue in gentle_cues):
                speed = round(base_speed * float(gentle_cfg.get("speed_mult", 0.93)), 3)
                voice = gentle_cfg.get("voice", voice)
            elif cleaned.endswith("?"):
                speed = round(base_speed * question_mult, 3)

            segments.append((cleaned, voice, speed))

        if not segments:
            segments.append(
                ("I have fetched the information for you!", self.tts_voice, base_speed)
            )
        return segments

    def _synthesize_clean(
        self, text: str, speed: float = None, on_audio_level=None
    ) -> str:
        """
        Builds expressive vocal segments and streams them via Kokoro TTS.
        Returns "ok" or "voice unavailable: <reason>".
        """
        if self.tts is None:
            reason = getattr(self, "tts_error", None) or "TTS engine not initialized"
            msg = f"voice unavailable: {reason}"
            self.guardrails.log_event("TTS_ENGINE", "UNAVAILABLE", msg)
            return msg
        base_speed = speed if speed is not None else self.tts_speed
        segments = self._build_expressive_segments(text, base_speed)
        spoken_preview = " ".join(seg[0] for seg in segments)

        self.guardrails.log_event(
            "TTS_ENGINE",
            "SYNTHESIS_START",
            f"Synthesizing clean vocal response: '{spoken_preview}' using voice: {self.tts_voice}",
        )
        try:
            ok = self.tts.speak_segments(segments, on_audio_level=on_audio_level)
        except Exception as e:
            msg = f"voice unavailable: {e}"
            self.guardrails.log_event("TTS_ENGINE", "ERROR", msg)
            print(f"[AUDIO] {msg}")
            return msg
        if not ok:
            msg = "voice unavailable: synthesis returned no audio"
            self.guardrails.log_event("TTS_ENGINE", "UNAVAILABLE", msg)
            return msg
        return "ok"

    def _get_tool_registry(self):
        if not hasattr(self, "policy") or self.policy is None:
            allowed_dirs = getattr(self, "cfg", {}).get("paths", {}).get("allowed_dirs", [])
            self.policy = PermissionPolicy(allowed_dirs=allowed_dirs)
        if not hasattr(self, "tool_registry") or self.tool_registry is None:
            self.tool_registry = build_tool_registry(
                self.tools,
                guardrails=self.guardrails,
                default_location=getattr(self, "default_location", "UTC"),
                policy=self.policy,
            )
        return self.tool_registry

    def _dispatch_tool(
        self, tool_name: str, args, origin: str = "user", tainted: bool = False
    ) -> tuple[str, str]:
        registry = self._get_tool_registry()
        try:
            return registry.dispatch(tool_name, args, origin=origin, tainted=tainted)
        except TypeError:
            return registry.dispatch(tool_name, args, origin=origin)

    def _active_persona(self) -> PersonaPack:
        if hasattr(self, "persona") and self.persona is not None:
            return self.persona
        self.persona_manager = PersonaManager()
        self.persona = self.persona_manager.load_active()
        return self.persona

    @staticmethod
    def _compile_phrase_regex(phrases: list[str], fallback: list[str]) -> str:
        items = [p.strip() for p in (phrases or fallback) if p and p.strip()]
        if not items:
            items = fallback
        parts = [
            r"\b" + r"[,\s]+".join(re.escape(w) for w in p.lower().split()) + r"\b"
            for p in items
        ]
        return "(" + "|".join(parts) + ")"

    def route_and_execute(
        self,
        prompt: str,
        on_speak_callback=None,
        on_audio_level=None,
        origin: str = "user",
    ) -> dict:
        with self.pipeline_lock:
            if origin == "user":
                self.last_user_activity_ts = time.time()
            self.guardrails.security_logs = []
            self.guardrails.log_event(
                "PIPELINE", "START", f"Processing user query (len={len(prompt)})"
            )

            persona = self._active_persona()
            prompt_lower = prompt.lower().strip()
            wake_pattern = self._compile_phrase_regex(
                persona.wake_phrases, ["hey furina", "wake up"]
            )
            wake_match = re.search(wake_pattern, prompt_lower)

            if self.is_sleeping:
                if wake_match:
                    self.is_sleeping = False
                    self.guardrails.log_event(
                        "PIPELINE", "UPDATE", "Wake word detected. Furina has awakened!"
                    )
                    prompt = re.sub(
                        wake_pattern, "", prompt, flags=re.IGNORECASE
                    ).strip()
                    prompt = re.sub(r"^[,\s:\-\?!]+", "", prompt).strip()
                    if not prompt:
                        prompt = "Hello!"
                else:
                    self.guardrails.log_event(
                        "PIPELINE",
                        "BLOCKED",
                        "Input ignored. Assistant is currently sleeping.",
                    )
                    canned_response = self._active_persona().canned_lines.get(
                        "wake", "Currently sleeping."
                    )
                    if on_speak_callback:
                        on_speak_callback()
                    voice_status = self._synthesize_clean(
                        canned_response, on_audio_level=on_audio_level
                    )
                    return {
                        "route": "sleeping",
                        "text": canned_response,
                        "voice_status": voice_status,
                        "logs": self.guardrails.security_logs,
                        "risk_score": 0,
                    }
            else:
                sleep_pattern = self._compile_phrase_regex(
                    persona.sleep_phrases, ["go to sleep", "sleep now", "good night"]
                )
                if re.search(sleep_pattern, prompt_lower):
                    self.is_sleeping = True
                    canned_response = self._active_persona().canned_lines.get(
                        "sleep", "Going to sleep."
                    )
                    if on_speak_callback:
                        on_speak_callback()
                    voice_status = self._synthesize_clean(
                        canned_response, on_audio_level=on_audio_level
                    )
                    return {
                        "route": "sleeping",
                        "text": canned_response,
                        "voice_status": voice_status,
                        "logs": self.guardrails.security_logs,
                        "risk_score": 0,
                    }

            # Exact-name user text command for model switching (never callable by LLM)
            if origin == "user":
                switch_match = re.match(
                    r"^switch\s+model\s+to\s+(.+)$", prompt.strip(), flags=re.IGNORECASE
                )
                if switch_match:
                    target_model = switch_match.group(1).strip()
                    try:
                        switched = self.llm.set_model(target_model)
                        msg = f"Switched active model to '{switched}'."
                        route = "model_switch"
                    except Exception as e:
                        msg = f"Failed to switch model: {e}"
                        route = "error"
                    display = self._active_persona().display_name
                    print(f"\n\033[96m🎭 {display}: {msg}\033[0m\n")
                    return {
                        "route": route,
                        "text": msg,
                        "logs": self.guardrails.security_logs,
                        "risk_score": 0,
                    }

            if origin == "user" and prompt.strip().startswith("/remember "):
                fact = prompt.strip()[len("/remember ") :].strip()
                msg = self.memory.remember(fact, source="user_stated")
                return {
                    "route": "memory",
                    "text": msg,
                    "voice_status": False,
                    "logs": self.guardrails.security_logs,
                    "risk_score": 0,
                }

            # 1. Input Guardrails
            input_result = self.guardrails.process_input(prompt)
            processed_prompt = input_result["processed_text"]
            risk_score = input_result["risk_score"]

            if input_result["is_blocked"]:
                canned_response = self._active_persona().canned_lines.get(
                    "blocked", "Access denied."
                )
                if on_speak_callback:
                    on_speak_callback()
                voice_status = self._synthesize_clean(canned_response, on_audio_level=on_audio_level)
                return {
                    "route": "blocked",
                    "text": canned_response,
                    "voice_status": voice_status,
                    "logs": self.guardrails.security_logs,
                    "risk_score": risk_score,
                }

            # 2. Retrieve Long-Term RAG Context
            memory_context = self.memory.format_context_for_prompt(processed_prompt)
            if memory_context:
                self.guardrails.log_event(
                    "MEMORY", "RETRIEVED", "Injected relevant long-term memory context."
                )

            # 3. Multi-Step ReAct Agent Loop
            route = "chat"
            tool_messages = []
            final_response = ""
            turn_tainted = False
            registry = self._get_tool_registry()
            use_native = (
                hasattr(self.llm, "resolve_tool_mode")
                and self.llm.resolve_tool_mode() == "native"
            )
            ollama_tools = registry.to_ollama_tools() if use_native else None
            persona = self._active_persona()
            persona_block = persona.system_prompt
            if persona.style_rules:
                persona_block += "\nStyle rules:\n" + "\n".join(
                    f"- {r}" for r in persona.style_rules
                )
            system_prompt = build_system_prompt(
                persona_prompt=persona_block,
                user_profile=load_user_profile(),
                tool_menu=registry.prompt_menu(),
                time_context=self._get_time_context(),
                use_native_tools=use_native,
            )
            self.guardrails.output_guard.set_system_prompt(system_prompt)

            try:
                for step in range(self.max_agent_steps):
                    messages = build_messages(
                        system_prompt=system_prompt,
                        history=list(self.chat_history),
                        user_prompt=processed_prompt,
                        memory_context=memory_context,
                        tool_messages=tool_messages,
                    )
                    result = self.llm.chat(messages, tools=ollama_tools)
                    decision = parse_decision(result)

                    if decision.kind == "malformed":
                        self.guardrails.log_event(
                            "AGENT_LOOP",
                            "MALFORMED",
                            f"Step {step + 1}: malformed model output; retrying once.",
                        )
                        retry_messages = messages + [
                            {"role": "assistant", "content": result.text},
                            {
                                "role": "user",
                                "content": 'Your previous response was invalid. Respond ONLY with {"tool": "name", "args": {...}} or {"answer": "..."}.',
                            },
                        ]
                        result = self.llm.chat(retry_messages, tools=ollama_tools)
                        decision = parse_decision(result)
                        if decision.kind == "malformed":
                            self.guardrails.log_event(
                                "AGENT_LOOP",
                                "MALFORMED_FALLBACK",
                                "Corrective retry still malformed; treating as plain answer.",
                            )
                            output_result = self.guardrails.process_output(result.text)
                            final_response = output_result["processed_response"]
                            break

                    if decision.kind == "tool":
                        calls = decision.tool_calls or [
                            {"name": decision.tool, "args": decision.args}
                        ]
                        assistant_msg: dict = {"role": "assistant", "content": result.text}
                        if result.tool_calls:
                            assistant_msg["tool_calls"] = [
                                {
                                    "function": {
                                        "name": c["name"],
                                        "arguments": c["args"]
                                        if isinstance(c["args"], dict)
                                        else {"value": c["args"]},
                                    }
                                }
                                for c in calls
                            ]
                        tool_messages.append(assistant_msg)

                        for call in calls:
                            tool_name = call["name"]
                            tool_args = call["args"]
                            if isinstance(tool_args, dict):
                                arg_count = len(tool_args)
                                arg_lengths = {
                                    k: len(str(v)) for k, v in tool_args.items()
                                }
                            elif isinstance(tool_args, (list, tuple)):
                                arg_count = len(tool_args)
                                arg_lengths = [len(str(v)) for v in tool_args]
                            elif tool_args in (None, ""):
                                arg_count = 0
                                arg_lengths = []
                            else:
                                arg_count = 1
                                arg_lengths = [len(str(tool_args))]
                            self.guardrails.log_event(
                                "AGENT_LOOP",
                                "TOOL_CALL",
                                f"Step {step + 1}: {tool_name} (arg_count={arg_count}, arg_lengths={arg_lengths})",
                            )
                            sec_logger = logging.getLogger("furinaos")
                            if sec_logger.isEnabledFor(logging.DEBUG):
                                redacted_args = self.guardrails.pii_redactor.redact(
                                    repr(tool_args)
                                )["text"]
                                sec_logger.debug(
                                    "Step %s tool=%s redacted_args=%s",
                                    step + 1,
                                    tool_name,
                                    redacted_args,
                                )
                            spec = registry.resolve(tool_name)
                            route, tool_output = self._dispatch_tool(
                                tool_name, tool_args, origin=origin, tainted=turn_tainted
                            )
                            trust_level = (
                                spec.trust_level if spec is not None else "untrusted"
                            )
                            if spec is not None and spec.reads_external and not turn_tainted:
                                turn_tainted = True
                                self.guardrails.log_event(
                                    "TRUST",
                                    "TAINTED",
                                    f"Turn marked tainted after external tool '{spec.name}'.",
                                )
                            truncated_obs = (
                                tool_output[:2000] + "... [TRUNCATED]"
                                if len(tool_output) > 2000
                                else tool_output
                            )
                            tool_messages.append(
                                {
                                    "role": "tool",
                                    "name": tool_name,
                                    "content": wrap_tool_result(
                                        tool_name,
                                        truncated_obs,
                                        trust_level=trust_level,
                                    ),
                                }
                            )
                        continue

                    if decision.kind == "answer":
                        output_result = self.guardrails.process_output(decision.text)
                        final_response = output_result["processed_response"]
                        break

                if not final_response:
                    summary_messages = build_messages(
                        system_prompt=system_prompt,
                        history=list(self.chat_history),
                        user_prompt=processed_prompt,
                        memory_context=memory_context,
                        tool_messages=tool_messages
                        + [
                            {
                                "role": "user",
                                "content": "Present the final answer concisely based on the tool results above.",
                            }
                        ],
                    )
                    summary_res = self.llm.chat(summary_messages, tools=None)
                    output_result = self.guardrails.process_output(summary_res.text)
                    final_response = output_result["processed_response"]
            except LLMError as e:
                self.guardrails.log_event("LLM", "ERROR", str(e))
                err_msg = f"LLM error: {e}"
                display = self._active_persona().display_name
                print(f"\n\033[91m🎭 {display}: {err_msg}\033[0m\n")
                if on_speak_callback:
                    on_speak_callback()
                voice_status = self._synthesize_clean(
                    err_msg, speed=self.tts_speed, on_audio_level=on_audio_level
                )
                return {
                    "route": "error",
                    "text": err_msg,
                    "voice_status": voice_status,
                    "logs": self.guardrails.security_logs,
                    "risk_score": risk_score,
                }

            # Save turn to short-term conversation memory (user-origin only) and persistent store
            if origin == "user":
                self.chat_history.append((processed_prompt, final_response))
            if hasattr(self, "conversation_store") and self.conversation_store is not None:
                self.conversation_store.append_turn(
                    user_text=processed_prompt,
                    assistant_text=final_response,
                    origin=origin,
                    model=getattr(self.llm, "current_model", ""),
                    persona=self._active_persona().id,
                )

            display = self._active_persona().display_name
            print(f"\n\033[96m🎭 {display}: {final_response}\033[0m\n")

            if on_speak_callback:
                on_speak_callback()
            voice_status = self._synthesize_clean(
                final_response,
                speed=self.tts_speed,
                on_audio_level=on_audio_level,
            )

            self.guardrails.log_event(
                "PIPELINE", "COMPLETE", "Transaction completed successfully."
            )
            return {
                "route": route,
                "text": final_response,
                "voice_status": voice_status,
                "logs": self.guardrails.security_logs,
                "risk_score": risk_score,
            }
