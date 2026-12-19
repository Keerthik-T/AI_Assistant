"""Background services shared between terminal and desktop UI (no run_terminal import)."""

from datetime import datetime
import logging
import threading
import time
from typing import Optional

logger = logging.getLogger("furinaos")


def play_activation_sound() -> None:
    """Play a brief chime to confirm wake-word detection."""
    try:
        import numpy as np
        import sounddevice as sd

        sample_rate = 16000
        duration = 0.2
        frequency = 1000
        t = np.linspace(0, duration, int(sample_rate * duration), False)
        envelope = np.sin(np.linspace(0, np.pi, len(t)))
        wave = np.sin(frequency * t * 2 * np.pi) * 0.2 * envelope
        sd.play(wave, sample_rate)
        sd.wait()
    except Exception as e:
        logger.debug("Activation chime skipped: %s", e)


def _in_quiet_hours(quiet_hours: list[int], now_hour: Optional[int] = None) -> bool:
    if not quiet_hours or len(quiet_hours) != 2:
        return False
    start_h, end_h = int(quiet_hours[0]), int(quiet_hours[1])
    hour = datetime.now().hour if now_hour is None else now_hour
    if start_h <= end_h:
        return start_h <= hour < end_h
    return hour >= start_h or hour < end_h


def proactive_daemon_loop(
    runtime,
    cfg: dict,
    stop_event: Optional[threading.Event] = None,
    recent_user_cooldown: float = 60.0,
) -> None:
    """
    Background loop for proactive weather/news updates.
    Uses stop_event.wait(interval), enforces >=60s interval, respects quiet_hours,
    and skips if turn_lock is held or user interacted recently.
    """
    stop = stop_event or threading.Event()
    assistant_cfg = cfg.get("assistant", {})
    interval = max(60, int(assistant_cfg.get("proactive_interval_seconds", 300)))
    location = assistant_cfg.get("location", "UTC")
    quiet_hours = assistant_cfg.get("quiet_hours", [])
    check_weather = True

    while not stop.is_set():
        if stop.wait(interval):
            break

        from core.egress import EgressGate

        if not EgressGate.from_config(cfg).is_online_allowed(purpose="proactive_daemon"):
            continue

        if _in_quiet_hours(quiet_hours):
            continue

        sess = runtime.get_session("default") if hasattr(runtime, "get_session") else None
        last_ts = getattr(sess, "last_user_activity_ts", getattr(runtime, "last_user_activity_ts", 0.0))
        if last_ts and (time.time() - last_ts) < recent_user_cooldown:
            continue

        lock = getattr(sess, "turn_lock", getattr(runtime, "pipeline_lock", None))
        if lock is not None and lock.locked():
            continue

        if check_weather:
            prompt = (
                f"Proactively check the live weather for {location} and announce it concisely."
            )
        else:
            prompt = (
                "Proactively perform a web search for the latest breaking tech news and announce it concisely."
            )
        check_weather = not check_weather

        try:
            if hasattr(runtime, "run_turn"):
                runtime.run_turn(prompt, user_id="default", origin="proactive")
            else:
                runtime.route_and_execute(prompt, origin="proactive")
        except Exception as e:
            logger.error("Proactive daemon error: %s", e)
