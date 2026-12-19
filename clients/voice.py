"""Client-side wake/sleep phrase handling, TTS segmentation, and console output."""

import logging
import re
from typing import Any, Optional

from persona import PersonaPack
from tts_engine import TTSEngine, TTSUnavailable

logger = logging.getLogger("furinaos")


def compile_phrase_regex(phrases: list[str], fallback: list[str]) -> str:
    items = [p.strip() for p in (phrases or fallback) if p and p.strip()]
    if not items:
        items = fallback
    parts = [
        r"\b" + r"[,\s]+".join(re.escape(w) for w in p.lower().split()) + r"\b"
        for p in items
    ]
    return "(" + "|".join(parts) + ")"


class VoiceClient:
    """Handles TTS playback, wake/sleep state, and optional console presentation for clients."""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.tts_error: Optional[str] = None
        try:
            self.tts: Optional[TTSEngine] = TTSEngine(cfg=self.cfg)
        except TTSUnavailable as e:
            self.tts_error = str(e)
            logger.warning("voice unavailable: %s", e)
            print(f"[AUDIO] voice unavailable: {e}")
            self.tts = None
        self.is_sleeping = False

    def process_wake_sleep(
        self, prompt: str, persona: PersonaPack
    ) -> tuple[str, str, Optional[str]]:
        """Evaluate wake/sleep state. Returns (action, cleaned_prompt, canned_reply)."""
        prompt_lower = prompt.lower().strip()
        wake_pattern = compile_phrase_regex(
            persona.wake_phrases, ["hey furina", "wake up"]
        )
        wake_match = re.search(wake_pattern, prompt_lower)

        if self.is_sleeping:
            if wake_match:
                self.is_sleeping = False
                cleaned = re.sub(wake_pattern, "", prompt, flags=re.IGNORECASE).strip()
                cleaned = re.sub(r"^[,\s:\-\?!]+", "", cleaned).strip()
                return "wake", (cleaned or "Hello!"), None
            return "ignored", prompt, None

        sleep_pattern = compile_phrase_regex(
            persona.sleep_phrases, ["go to sleep", "sleep mode"]
        )
        if re.search(sleep_pattern, prompt_lower):
            self.is_sleeping = True
            return "sleep", prompt, persona.canned_lines.get("sleep", "Entering sleep mode.")

        return "pass", prompt, None

    def _clean_text_for_tts(self, text: str) -> str:
        clean = re.sub(r"\*[^*]+\*", "", text)
        clean = re.sub(
            r"[\U00010000-\U0010ffff\u2600-\u26FF\u2700-\u27BF]+", "", clean
        )
        return " ".join(clean.split()).strip()

    def _segment_for_tts(
        self, text: str, persona: PersonaPack, default_voice: str, default_speed: float
    ) -> list[tuple[str, str, float]]:
        dynamic = bool(self.cfg.get("tts", {}).get("dynamic_expression", True))
        cue_map = persona.voice.get("cue_map", {}) or {}
        if not dynamic:
            clean = self._clean_text_for_tts(text)
            return [(clean, default_voice, default_speed)] if clean else []

        segments = []
        current_voice = default_voice
        current_speed = default_speed
        tokens = re.split(r"(\*[^*]+\*)", text)
        for token in tokens:
            if not token:
                continue
            if token.startswith("*") and token.endswith("*"):
                cue = token.strip("*").strip().lower()
                for keyword, preset in cue_map.items():
                    if keyword in cue:
                        current_voice = preset.get("voice", default_voice)
                        current_speed = float(preset.get("speed", default_speed))
                        break
            else:
                clean = self._clean_text_for_tts(token)
                if clean:
                    segments.append((clean, current_voice, current_speed))
                    current_voice = default_voice
                    current_speed = default_speed
        return segments

    def speak(
        self,
        text: str,
        persona: PersonaPack,
        on_speak_callback=None,
        on_audio_level=None,
    ) -> str:
        if on_speak_callback:
            on_speak_callback()
        if not self.tts:
            return "tts_unavailable"
        default_voice = persona.voice.get(
            "blend", self.cfg["tts"].get("voice", "af_heart:0.65,bf_emma:0.35")
        )
        default_speed = float(
            persona.voice.get("speed", self.cfg["tts"].get("speed", 1.08))
        )
        segments = self._segment_for_tts(text, persona, default_voice, default_speed)
        if not segments:
            return "ok"
        try:
            self.tts.speak_segments(segments, on_audio_level=on_audio_level)
            return "ok"
        except Exception as e:
            logger.error("TTS playback error: %s", e)
            return "error"

    def stop(self) -> None:
        if self.tts:
            self.tts.stop()


class SentenceStreamer:
    """Buffers incremental token chunks and invokes speak() as soon as a sentence completes."""

    _SENTENCE_END = re.compile(r"([.!?]+(?:\s+|$))")

    def __init__(self, voice_client: VoiceClient, persona: PersonaPack) -> None:
        self.voice_client = voice_client
        self.persona = persona
        self._buf = ""

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        self._buf += chunk
        spoken: list[str] = []
        while True:
            m = self._SENTENCE_END.search(self._buf)
            if not m:
                break
            end_idx = m.end()
            sentence = self._buf[:end_idx].strip()
            self._buf = self._buf[end_idx:]
            if sentence:
                spoken.append(sentence)
                self.voice_client.speak(sentence, self.persona)
        return spoken

    def flush(self) -> Optional[str]:
        rem = self._buf.strip()
        self._buf = ""
        if rem:
            self.voice_client.speak(rem, self.persona)
            return rem
        return None
