import sys
import threading
import time

import numpy as np
import sounddevice as sd
import speech_recognition as sr

from config_loader import get_config
from orchestrator import FurinaOrchestrator
from services import play_activation_sound, proactive_daemon_loop
from stt_engine import STTEngine
from supervisor import Supervisor

# Reconfigure stdout and stderr to use utf-8 to print emojis and unicode characters on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Enable ANSI escape sequences on Windows consoles natively
if sys.platform == "win32":
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)


class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"
    PURPLE = "\033[35m"


BANNER = f"""
{Colors.CYAN}{Colors.BOLD}*******************************************************************************
*             🎭  FurinaOS: Native Theatrical AI Agent Core v2.5  🎭           *
*             Local Voice, RAG Memory, ReAct Tools & Proactive Daemon         *
*******************************************************************************{Colors.ENDC}
"""


def print_guardrail_logs(logs):
    if not logs:
        return
    print(f"\n{Colors.PURPLE}{Colors.BOLD}[Security Guardrail logs]{Colors.ENDC}")
    for log in logs:
        status = log.get("status", "")
        if status == "PASS":
            status_str = f"{Colors.GREEN}PASS{Colors.ENDC}"
        elif status in ["BLOCKED", "HALTED"]:
            status_str = f"{Colors.FAIL}!!! {status} !!!{Colors.ENDC}"
        elif status in ("ALERT", "SANITIZED"):
            status_str = f"{Colors.WARNING}{status}{Colors.ENDC}"
        else:
            status_str = f"{Colors.BLUE}{status}{Colors.ENDC}"

        print(
            f"  {Colors.BOLD}• [{log.get('event_type')}]{Colors.ENDC} {status_str} : {log.get('details')}"
        )
    print()


def main():
    cfg = get_config()
    print(BANNER)
    print(f"{Colors.BLUE}Initializing FurinaOS Core Orchestrator...{Colors.ENDC}")

    try:
        orchestrator = FurinaOrchestrator()
        print(
            f"{Colors.GREEN}Successfully loaded FurinaOS! Stage is set.{Colors.ENDC}\n"
        )
    except Exception as e:
        print(f"{Colors.FAIL}Failed to initialize orchestrator: {e}{Colors.ENDC}")
        sys.exit(1)

    supervisor = Supervisor()
    supervisor.register("orchestrator", stop_fn=orchestrator.shutdown)

    def _run_kb_sync():
        try:
            orchestrator.reindex_knowledge()
        except Exception as e:
            print(f"{Colors.FAIL}Knowledge base sync failed: {e}{Colors.ENDC}")

    supervisor.start_background("knowledge-indexer", _run_kb_sync)

    # Start Reminder Scheduler
    def on_reminder_due(msg: str):
        print(f"\n{Colors.WARNING}[REMINDER DUE]: {msg}{Colors.ENDC}")
        orchestrator.announce_reminder(msg)

    orchestrator.reminders.start_scheduler(
        on_reminder_due, stop_event=supervisor.stop_event
    )
    supervisor.register("reminders", stop_fn=orchestrator.reminders.stop_scheduler)

    # Instantiate single STT Engine for both wake-word and command listening
    print(f"{Colors.BLUE}Initializing Wake-Word & STT Engines...{Colors.ENDC}")
    mic_available = False
    r = None
    mic = None
    stt = None
    try:
        r = sr.Recognizer()
        mic = sr.Microphone()
        stt = STTEngine()
        mic_available = True
        print(
            f"{Colors.GREEN}Engines successfully initialized for Voice Mode!{Colors.ENDC}\n"
        )
    except Exception as e:
        print(
            f"{Colors.WARNING}Microphone not found or audio engine failed: {e}{Colors.ENDC}"
        )
        print(f"{Colors.GREEN}Falling back to Text-Only Mode.{Colors.ENDC}\n")

    if mic_available:
        try:
            with mic as source:
                print(
                    f"\n{Colors.BLUE}[Audio Pipeline]: Calibrating microphone for ambient room noise... Please remain quiet.{Colors.ENDC}"
                )
                r.adjust_for_ambient_noise(source, duration=2)
                r.energy_threshold = max(r.energy_threshold, 300)
                print(
                    f"{Colors.GREEN}[Audio Pipeline]: Calibration complete. Threshold locked at: {r.energy_threshold}{Colors.ENDC}\n"
                )
        except Exception as e:
            print(
                f"{Colors.WARNING}Calibration failed: {e}. Using default settings.{Colors.ENDC}\n"
            )

    if cfg["assistant"].get("enable_morning_briefing", True):
        from datetime import datetime

        hour = datetime.now().hour
        greeting = (
            "Good Morning"
            if 5 <= hour < 12
            else ("Good Afternoon" if 12 <= hour < 17 else "Good Evening")
        )
        print(f"{Colors.CYAN}🎭 Lady Furina (Startup Briefing):{Colors.ENDC}")
        briefing_prompt = (
            f"Search the web for the latest cybersecurity and tech news for today. "
            f"Give me a lively, theatrical '{greeting}' greeting, tell me systems are online, "
            f"and suggest 3 new tech topics I should learn today based on the news."
        )
        try:
            result = orchestrator.route_and_execute(briefing_prompt)
            print_guardrail_logs(result.get("logs", []))
        except Exception as e:
            print(
                f"{Colors.FAIL}Failed during startup morning briefing: {e}{Colors.ENDC}\n"
            )

    if mic_available:
        wake_list = ", ".join(f"'{w}'" for w in stt.wake_words)
        print(
            f"{Colors.GREEN}FurinaOS Daemon active in VOICE mode. Say {wake_list} to interact.{Colors.ENDC}\n"
        )
    else:
        print(
            f"{Colors.GREEN}FurinaOS Daemon active in TEXT mode. Type your commands below.{Colors.ENDC}\n"
        )

    if cfg["assistant"].get("enable_proactive_daemon", True):
        supervisor.start_background(
            "proactive-daemon",
            proactive_daemon_loop,
            args=(orchestrator, cfg, supervisor.stop_event),
        )
        print(
            f"{Colors.PURPLE}Proactive Background Thread started successfully.{Colors.ENDC}\n"
        )

    while True:
        try:
            if mic_available:
                print(f"{Colors.BLUE}Listening for wake-word...{Colors.ENDC}")
                if not stt.listen_for_wake_word(r, mic):
                    continue

                play_activation_sound()
                print(
                    f"{Colors.GREEN}{Colors.BOLD}*Speak now! Lady Furina is listening...*{Colors.ENDC}"
                )

                prompt = stt.listen_and_transcribe(r, mic).strip()
                if not prompt:
                    print(
                        f"{Colors.WARNING}No command detected or transcription was empty.{Colors.ENDC}\n"
                    )
                    continue

                print(
                    f"{Colors.WARNING}{Colors.BOLD}Dear Audience > {Colors.ENDC}{prompt}\n"
                )
            else:
                prompt = input(
                    f"{Colors.WARNING}{Colors.BOLD}Dear Audience > {Colors.ENDC}"
                ).strip()
                if not prompt:
                    continue

            if prompt.strip() == "/reindex":
                try:
                    stats = orchestrator.reindex_knowledge()
                    print(f"{Colors.GREEN}Knowledge base reindexed: {stats}{Colors.ENDC}")
                except Exception as e:
                    print(f"{Colors.FAIL}Reindex failed: {e}{Colors.ENDC}")
                continue

            if prompt.lower() in ["exit", "quit", "bye"]:
                print(
                    f'\n{Colors.CYAN}🎭 {orchestrator.persona.display_name}: "Farewell! Until next time!"{Colors.ENDC}'
                )
                supervisor.shutdown(timeout=5.0)
                break

            if prompt.strip() == "/models":
                try:
                    models = orchestrator.llm.list_models()
                    current = orchestrator.llm.current_model
                    print("Installed models:")
                    for m in models:
                        marker = "*" if m == current else " "
                        print(f"  {marker} {m}")
                except Exception as e:
                    print(f"{Colors.FAIL}Failed to list models: {e}{Colors.ENDC}")
                continue

            if prompt.strip().startswith("/model "):
                target_model = prompt.strip()[len("/model "):].strip()
                try:
                    switched = orchestrator.llm.set_model(target_model)
                    print(f"{Colors.GREEN}Switched model to '{switched}'.{Colors.ENDC}")
                except Exception as e:
                    print(f"{Colors.FAIL}Failed to switch model: {e}{Colors.ENDC}")
                continue

            if prompt.strip() == "/persona":
                personas = orchestrator.persona_manager.list_personas()
                current_p = orchestrator.persona.id
                print("Available personas:")
                for p_id in personas:
                    marker = "*" if p_id == current_p else " "
                    print(f"  {marker} {p_id}")
                continue

            if prompt.strip().startswith("/persona "):
                target_p = prompt.strip()[len("/persona "):].strip()
                try:
                    pack = orchestrator.set_persona(target_p)
                    print(
                        f"{Colors.GREEN}Switched persona to '{pack.display_name}' ({pack.id}).{Colors.ENDC}"
                    )
                except Exception as e:
                    print(f"{Colors.FAIL}Failed to switch persona: {e}{Colors.ENDC}")
                continue

            if prompt.strip() == "/clear":
                removed = orchestrator.clear_conversation_history()
                print(f"{Colors.GREEN}Cleared {removed} stored messages.{Colors.ENDC}")
                continue

            if prompt.strip() == "/history" or prompt.strip().startswith("/history "):
                parts = prompt.strip().split(maxsplit=1)
                n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10
                rows = orchestrator.conversation_store.history(limit=n)
                for row in rows:
                    print(f"[{row['origin']}] {row['role']}: {row['content']}")
                continue

            if prompt.strip() == "/export" or prompt.strip().startswith("/export "):
                parts = prompt.strip().split(maxsplit=1)
                out_path = parts[1].strip() if len(parts) > 1 else "conversation_export.json"
                orchestrator.conversation_store.export_json(out_path)
                print(f"{Colors.GREEN}Exported conversation history to {out_path}.{Colors.ENDC}")
                continue

            if prompt.strip() == "/memories":
                mems = orchestrator.memory.list_memories()
                if not mems:
                    print("No stored user memories.")
                for m in mems:
                    src = (m.get("metadata") or {}).get("source", "unknown")
                    print(f"  {m['id']} [{src}]: {m['text']}")
                continue

            if prompt.strip().startswith("/memories delete "):
                doc_id = prompt.strip()[len("/memories delete "):].strip()
                if orchestrator.memory.delete_memory(doc_id):
                    print(f"{Colors.GREEN}Deleted memory {doc_id}.{Colors.ENDC}")
                else:
                    print(f"{Colors.FAIL}Failed to delete memory {doc_id}.{Colors.ENDC}")
                continue

            result = orchestrator.route_and_execute(prompt)
            print_guardrail_logs(result.get("logs", []))

        except KeyboardInterrupt:
            print(
                f"\n\n{Colors.WARNING}KeyboardInterrupt detected. Shutting down cleanly...{Colors.ENDC}\n"
            )
            supervisor.shutdown(timeout=5.0)
            break
        except Exception as e:
            print(
                f"{Colors.FAIL}An error occurred during execution: {e}{Colors.ENDC}\n"
            )
            time.sleep(1)


if __name__ == "__main__":
    main()
