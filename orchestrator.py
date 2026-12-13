import json
import os
import re
import threading

from config_loader import load_config
from guardrails import SecurityGuardrails
from llm_engine import LLMEngine
from memory_manager import MemoryManager
from reminder_manager import ReminderManager
from tools import AgentTools
from tts_engine import TTSEngine


class FurinaOrchestrator:
    def __init__(self, tts_model_ready=False, confirm_callback=None):
        self.cfg = load_config()
        self.max_agent_steps = int(self.cfg["llm"].get("max_agent_steps", 5))
        self.default_location = self.cfg["assistant"].get(
            "location", "Salem, Tamil Nadu"
        )
        self.tts_voice = self.cfg["tts"].get("voice", "af_bella")
        self.tts_speed = float(self.cfg["tts"].get("speed", 1.05))

        self.memory = MemoryManager(
            db_path=self.cfg["paths"].get("memory_db", "memory_db")
        )
        self.reminders = ReminderManager(
            reminders_file=self.cfg["paths"].get(
                "reminders_file", "memory_db/reminders.json"
            )
        )
        self.guardrails = SecurityGuardrails(confirm_callback=confirm_callback)
        self.tools = AgentTools(
            confirm_callback=confirm_callback,
            memory_manager=self.memory,
            reminder_manager=self.reminders,
        )
        self.llm = LLMEngine()
        self.tts = TTSEngine()
        self.audio_output_path = os.path.join("static", "response.wav")
        self.is_sleeping = False
        self.pipeline_lock = threading.Lock()

    def set_confirm_callback(self, callback):
        self.guardrails.set_confirm_callback(callback)
        self.tools.set_confirm_callback(callback)

    def stop_speaking(self):
        """Interrupts active TTS playback."""
        self.tts.stop()

    def _synthesize_clean(self, text: str, speed: float = None) -> bool:
        """
        Strips stage directions, parentheticals, URLs, and stray punctuation
        before streaming speech via Kokoro TTS.
        """
        speed = speed if speed is not None else self.tts_speed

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

        # Preserve expressive ! and ? endings for lively TTS prosody
        clean_text = clean_text.strip().strip(", ")
        if not clean_text:
            clean_text = "I have fetched the information for you!"
        elif clean_text[-1] not in ".!?":
            clean_text += "."

        self.guardrails.log_event(
            "TTS_ENGINE",
            "SYNTHESIS_START",
            f"Synthesizing clean vocal response: '{clean_text}' using voice: {self.tts_voice}",
        )
        return self.tts.synthesize(
            clean_text,
            self.audio_output_path,
            voice=self.tts_voice,
            speed=speed,
        )

    def _parse_agent_decision(self, raw_text: str) -> dict:
        """
        Parses either JSON (preferred) or legacy XML <TOOL>/<ANSWER> tags
        from the LLM output.
        """
        text = raw_text.strip()

        # 1. Strip markdown code fences if present
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        candidate = fenced.group(1) if fenced else text

        # 2. Try direct JSON or first JSON object substring
        json_match = re.search(r"\{.*\}", candidate, re.DOTALL)
        if json_match:
            try:
                parsed = json.loads(json_match.group(0))
                if isinstance(parsed, dict):
                    if "tool" in parsed:
                        return {
                            "type": "tool",
                            "tool": str(parsed["tool"]).strip().lower(),
                            "args": parsed.get("args", {}),
                        }
                    if "answer" in parsed:
                        return {"type": "answer", "text": str(parsed["answer"]).strip()}
            except json.JSONDecodeError:
                pass

        # 3. Fallback: Legacy XML <TOOL: name>arg</TOOL>
        tool_match = re.search(
            r"<TOOL:\s*(.*?)\s*>(.*?)</TOOL>", text, re.DOTALL | re.IGNORECASE
        )
        if tool_match:
            return {
                "type": "tool",
                "tool": tool_match.group(1).strip().lower(),
                "args": tool_match.group(2).strip(),
            }

        answer_match = re.search(
            r"<ANSWER>\s*(.*?)\s*</ANSWER>", text, re.DOTALL | re.IGNORECASE
        )
        if answer_match:
            return {"type": "answer", "text": answer_match.group(1).strip()}

        return {"type": "raw", "text": text}

    def _coerce_arg(self, args, key: str, index: int = 0, default: str = "") -> str:
        """Extracts an argument cleanly whether args is a dict, list, or pipe-delimited string."""
        if isinstance(args, dict):
            if key in args:
                return str(args[key])
            # Fallback to first value if single-key dict
            if index == 0 and len(args) == 1:
                return str(next(iter(args.values())))
            return default
        if isinstance(args, list):
            return str(args[index]) if index < len(args) else default
        if isinstance(args, str):
            parts = [p.strip() for p in args.split("|")]
            return parts[index] if index < len(parts) else default
        return default

    def _dispatch_tool(self, tool_name: str, args) -> tuple[str, str]:
        """Executes the requested tool and returns (route, tool_output)."""
        if tool_name == "web_search":
            return "web_search", self.tools.web_search(self._coerce_arg(args, "query"))
        if tool_name in ("metrics", "get_system_metrics"):
            return "pc_metrics", self.tools.get_system_metrics()
        if tool_name == "weather":
            loc = self._coerce_arg(args, "location") or self.default_location
            return "weather", self.tools.get_weather(loc)
        if tool_name == "read_file":
            return "read_file", self.tools.read_file(self._coerce_arg(args, "filepath"))
        if tool_name == "write_file":
            filepath = self._coerce_arg(args, "filepath", 0)
            content = self._coerce_arg(args, "content", 1)
            if not filepath:
                return "write_file", "Error: missing filepath for write_file."
            return "write_file", self.tools.write_file(filepath, content)
        if tool_name == "push_github":
            repo = self._coerce_arg(args, "repo", 0)
            filepath = self._coerce_arg(args, "filepath", 1)
            content = self._coerce_arg(args, "content", 2)
            msg = self._coerce_arg(args, "commit_msg", 3, "Update via FurinaOS")
            token = self._coerce_arg(args, "token", 4)
            return "push_github", self.tools.push_github(
                repo, filepath, content, msg, token
            )
        if tool_name in ("media", "media_control"):
            return "media", self.tools.media_control(self._coerce_arg(args, "action"))
        if tool_name in ("screenshot", "take_screenshot"):
            return "screenshot", self.tools.take_screenshot()
        if tool_name in ("network", "network_scan"):
            return "network", self.tools.network_scan()
        if tool_name in ("process", "manage_processes"):
            action = self._coerce_arg(args, "action", 0, "list")
            name = self._coerce_arg(args, "name", 1, "")
            return "process", self.tools.manage_processes(action, name)
        if tool_name in ("power", "system_power"):
            return "power", self.tools.system_power(self._coerce_arg(args, "action"))
        if tool_name == "create_folder":
            return "os", self.tools.create_folder(self._coerce_arg(args, "path"))
        if tool_name == "delete_item":
            return "os", self.tools.delete_item(self._coerce_arg(args, "path"))
        if tool_name in ("spotify", "spotify_play"):
            return "spotify", self.tools.spotify_play(self._coerce_arg(args, "query"))
        if tool_name in ("linkedin", "post_linkedin"):
            return "linkedin", self.tools.post_linkedin(
                self._coerce_arg(args, "content")
            )
        if tool_name in ("youtube", "watch_youtube"):
            return "youtube", self.tools.watch_youtube(self._coerce_arg(args, "url"))
        if tool_name == "clipboard_read":
            return "clipboard", self.tools.clipboard_read()
        if tool_name == "clipboard_write":
            return "clipboard", self.tools.clipboard_write(
                self._coerce_arg(args, "text")
            )
        if tool_name == "open_url":
            return "browser", self.tools.open_url(self._coerce_arg(args, "url"))
        if tool_name == "remember":
            fact = self._coerce_arg(args, "fact", 0)
            cat = self._coerce_arg(args, "category", 1, "general")
            return "memory", self.tools.remember(fact, cat)
        if tool_name == "recall":
            return "memory", self.tools.recall(self._coerce_arg(args, "query"))
        if tool_name == "set_reminder":
            msg = self._coerce_arg(args, "message", 0)
            mins = self._coerce_arg(args, "delay_minutes", 1, "5")
            return "reminder", self.tools.set_reminder(msg, mins)
        if tool_name == "list_reminders":
            return "reminder", self.tools.list_reminders()
        if tool_name == "cancel_reminder":
            return "reminder", self.tools.cancel_reminder(
                self._coerce_arg(args, "reminder_id")
            )
        if tool_name == "execute":
            raw_cmd = self._coerce_arg(args, "command")
            cmd_parts = raw_cmd.split(" ")
            cmd_name = cmd_parts[0]
            cmd_args = cmd_parts[1:] if len(cmd_parts) > 1 else None
            cmd_validation = self.guardrails.process_command(cmd_name, cmd_args)
            if cmd_validation["is_allowed"]:
                executable = cmd_validation["executable"]
                safe_args = cmd_validation.get("args", [])
                reconstructed = (
                    f"{executable} {' '.join(safe_args) if safe_args else ''}".strip()
                )
                return "pc_control", self.tools.execute_arbitrary_command(reconstructed)
            return (
                "pc_control",
                f"Command execution blocked: {cmd_validation['reason']}",
            )

        return "chat", f"Error: Unknown tool '{tool_name}'."

    def _build_agent_prompt(
        self, user_prompt: str, memory_context: str, scratchpad: list
    ) -> str:
        history_block = (
            "\n".join(scratchpad)
            if scratchpad
            else "(No tools executed yet for this request.)"
        )
        mem_block = f"\n{memory_context}\n" if memory_context else ""

        return f"""You are Furina de Fontaine, a theatrical AI agent with Jarvis-level competence.
{mem_block}
Available tools:
- web_search: {{"query": "..."}}
- get_system_metrics: {{}}
- weather: {{"location": "city or empty for {self.default_location}"}}
- read_file: {{"filepath": "..."}}
- write_file: {{"filepath": "...", "content": "..."}}
- execute: {{"command": "..."}}
- open_url: {{"url": "https://..."}}
- clipboard_read: {{}}
- clipboard_write: {{"text": "..."}}
- remember: {{"fact": "...", "category": "preference|project|personal"}}
- recall: {{"query": "..."}}
- set_reminder: {{"message": "...", "delay_minutes": 5}}
- list_reminders: {{}}
- cancel_reminder: {{"reminder_id": "..."}}
- media_control: {{"action": "playpause|next|prev|mute|up|down"}}
- take_screenshot: {{}}
- network_scan: {{}}
- manage_processes: {{"action": "list|kill", "name": "..."}}
- system_power: {{"action": "lock|sleep|restart"}}
- create_folder: {{"path": "..."}}
- delete_item: {{"path": "..."}}
- spotify_play: {{"query": "..."}}
- post_linkedin: {{"content": "..."}}
- watch_youtube: {{"url": "..."}}
- push_github: {{"repo": "user/repo", "filepath": "...", "content": "...", "commit_msg": "...", "token": "..."}}

Respond ONLY with valid JSON in one of these two formats:
1) To call a tool:
{{"tool": "tool_name", "args": {{"param": "value"}}}}
2) When you have enough information to answer:
{{"answer": "Your concise, lively, theatrical 2-4 sentence response (use ! and ? naturally for expressive speech)"}}

Previous steps in this turn:
{history_block}

User Query: {user_prompt}
"""

    def route_and_execute(self, prompt: str, on_speak_callback=None) -> dict:
        with self.pipeline_lock:
            self.guardrails.security_logs = []
            self.guardrails.log_event(
                "PIPELINE", "START", f"Processing user query: '{prompt}'"
            )

            prompt_lower = prompt.lower().strip()
            wake_pattern = r"\b(hello[,\s]*(archon|arkon)?|hey[,\s]*(furina|farina|forina|verena|marina|arena)?|wake[,\s]*up)\b"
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
                        prompt = "Hello"
                else:
                    self.guardrails.log_event(
                        "PIPELINE",
                        "BLOCKED",
                        "Input ignored. Furina is currently sleeping.",
                    )
                    canned_response = "*mumbles sleepily* Zzz... Address me as 'hey furina' to wake me..."
                    if on_speak_callback:
                        on_speak_callback()
                    self._synthesize_clean(canned_response)
                    return {
                        "route": "sleeping",
                        "text": canned_response,
                        "audio_path": "/" + self.audio_output_path.replace("\\", "/"),
                        "logs": self.guardrails.security_logs,
                        "risk_score": 0,
                    }
            else:
                sleep_pattern = (
                    r"\b(go[,\s]*to[,\s]*sleep|sleep[,\s]*now|good[,\s]*night)\b"
                )
                if re.search(sleep_pattern, prompt_lower):
                    self.is_sleeping = True
                    canned_response = "*yawns elegantly* Good night, my dear audience! I shall retire... Zzz..."
                    if on_speak_callback:
                        on_speak_callback()
                    self._synthesize_clean(canned_response)
                    return {
                        "route": "sleeping",
                        "text": canned_response,
                        "audio_path": "/" + self.audio_output_path.replace("\\", "/"),
                        "logs": self.guardrails.security_logs,
                        "risk_score": 0,
                    }

            # 1. Input Guardrails
            input_result = self.guardrails.process_input(prompt)
            processed_prompt = input_result["processed_text"]
            risk_score = input_result["risk_score"]

            if input_result["is_blocked"]:
                canned_response = "*gasps dramatically* Access denied! You cannot bypass my grand tribunal!"
                if on_speak_callback:
                    on_speak_callback()
                self._synthesize_clean(canned_response)
                return {
                    "route": "blocked",
                    "text": canned_response,
                    "audio_path": "/" + self.audio_output_path.replace("\\", "/"),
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
            scratchpad = []
            final_response = ""

            if self.llm.jarvis is None:
                final_response = self.llm.simulate_response(processed_prompt)
            else:
                for step in range(self.max_agent_steps):
                    agent_prompt = self._build_agent_prompt(
                        processed_prompt, memory_context, scratchpad
                    )
                    raw_decision = self.llm.jarvis.ask(agent_prompt, context=False)
                    decision = self._parse_agent_decision(raw_decision)

                    if decision["type"] == "tool":
                        tool_name = decision["tool"]
                        tool_args = decision["args"]
                        self.guardrails.log_event(
                            "AGENT_LOOP",
                            "TOOL_CALL",
                            f"Step {step + 1}: {tool_name}({tool_args})",
                        )
                        route, tool_output = self._dispatch_tool(tool_name, tool_args)
                        truncated_obs = (
                            tool_output[:2000] + "... [TRUNCATED]"
                            if len(tool_output) > 2000
                            else tool_output
                        )
                        scratchpad.append(
                            f"Action {step + 1}: {tool_name}({tool_args})\nObservation {step + 1}: {truncated_obs}"
                        )
                        continue

                    if decision["type"] == "answer":
                        raw_response = decision["text"]
                        output_result = self.guardrails.process_output(raw_response)
                        final_response = output_result["processed_response"]
                        break

                    # Raw fallback
                    raw_response = self.llm.query(
                        f"{memory_context}\n\n{processed_prompt}".strip()
                    )
                    output_result = self.guardrails.process_output(raw_response)
                    final_response = output_result["processed_response"]
                    break

                if not final_response:
                    # Max steps reached; ask LLM to summarize observations
                    summary_prompt = (
                        f"The user asked: '{processed_prompt}'.\n"
                        f"Here is what you observed from your tools:\n"
                        + "\n".join(scratchpad)
                        + "\nPresent the final answer concisely and theatrically!"
                    )
                    raw_response = self.llm.query(summary_prompt)
                    output_result = self.guardrails.process_output(raw_response)
                    final_response = output_result["processed_response"]

            print(f"\n\033[96m🎭 Lady Furina: {final_response}\033[0m\n")

            if on_speak_callback:
                on_speak_callback()
            self._synthesize_clean(final_response, speed=self.tts_speed)

            self.guardrails.log_event(
                "PIPELINE", "COMPLETE", "Transaction completed successfully."
            )
            return {
                "route": route,
                "text": final_response,
                "audio_path": "/" + self.audio_output_path.replace("\\", "/"),
                "logs": self.guardrails.security_logs,
                "risk_score": risk_score,
            }
