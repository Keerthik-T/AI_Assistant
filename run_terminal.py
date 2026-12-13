import sys
import threading
import time

import numpy as np
import sounddevice as sd
import speech_recognition as sr

from config_loader import load_config
from orchestrator import FurinaOrchestrator
from stt_engine import STTEngine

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


def play_activation_sound():
    """Play a short chime sound using sounddevice and numpy."""
    try:
        sample_rate = 16000
        duration = 0.2
        frequency = 1000
        t = np.linspace(0, duration, int(sample_rate * duration), False)
        envelope = np.sin(np.linspace(0, np.pi, len(t)))
        wave = np.sin(frequency * t * 2 * np.pi) * 0.2 * envelope
        sd.play(wave, sample_rate)
        sd.wait()
    except Exception as e:
        print(f"\n{Colors.WARNING}*Chime failed: {e}*{Colors.ENDC}\n")


def proactive_daemon_loop(orchestrator: FurinaOrchestrator, cfg: dict):
    """
    Background thread that wakes up periodically to check weather/news
    and proactively announce updates (thread-safe via orchestrator.pipeline_lock).
    """
    interval = int(cfg["assistant"].get("proactive_interval_seconds", 300))
    location = cfg["assistant"].get("location", "Salem, Tamil Nadu")
    check_weather = True
    while True:
        time.sleep(interval)
        print(
            f"\n{Colors.PURPLE}[Daemon] Waking up to perform proactive checks...{Colors.ENDC}"
        )
        try:
            if check_weather:
                prompt = (
                    f"Proactively check the live weather for {location} and announce it to me "
                    f"theatrically. Say 'Pardon the interruption, but I have a weather update!'"
                )
            else:
                prompt = (
                    "Proactively perform a web search for the latest breaking news in technology "
                    "and announce it to me theatrically. Say 'Pardon the interruption, but I have a news update!'"
                )
            check_weather = not check_weather
            result = orchestrator.route_and_execute(prompt)
            print_guardrail_logs(result.get("logs", []))
        except Exception as e:
            print(f"{Colors.FAIL}[Daemon] Error in background task: {e}{Colors.ENDC}")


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
    cfg = load_config()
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

    # Start Reminder Scheduler
    def on_reminder_due(msg: str):
        print(f"\n{Colors.WARNING}[REMINDER DUE]: {msg}{Colors.ENDC}")
        orchestrator.route_and_execute(
            f"Announce this due reminder to the user theatrically: '{msg}'"
        )

    orchestrator.reminders.start_scheduler(on_reminder_due)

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
        daemon_thread = threading.Thread(
            target=proactive_daemon_loop, args=(orchestrator, cfg), daemon=True
        )
        daemon_thread.start()
        print(
            f"{Colors.PURPLE}Proactive Background Thread started successfully.{Colors.ENDC}\n"
        )

    while True:
        try:
            if mic_available:
                print(f"{Colors.BLUE}Listening for wake-word...{Colors.ENDC}")
                # Passive wake-word listening loop
                matched, inline_cmd = stt.listen_for_wake_word(r, mic)
                if not matched:
                    continue

                if inline_cmd:
                    prompt = inline_cmd
                else:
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

            if prompt.lower() in ["exit", "quit", "bye"]:
                print(
                    f'\n{Colors.CYAN}🎭 Lady Furina: "*waves elegantly* Farewell, my dear audience! Until our next grand performance!"{Colors.ENDC}'
                )
                break

            result = orchestrator.route_and_execute(prompt)
            print_guardrail_logs(result.get("logs", []))

        except KeyboardInterrupt:
            print(
                f"\n\n{Colors.WARNING}KeyboardInterrupt detected. Continuing daemon loop...{Colors.ENDC}\n"
            )
        except Exception as e:
            print(
                f"{Colors.FAIL}An error occurred during execution: {e}{Colors.ENDC}\n"
            )
            time.sleep(1)


if __name__ == "__main__":
    main()
