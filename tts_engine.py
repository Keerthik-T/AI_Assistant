import asyncio
import os
import threading

import numpy as np
from kokoro_onnx import Kokoro

from config_loader import load_config


class TTSEngine:
    def __init__(self, model_path=None, voices_path=None):
        cfg = load_config()["tts"]
        self.model_path = model_path or cfg["model_path"]
        self.voices_path = voices_path or cfg["voices_path"]
        self.default_voice = cfg.get("voice", "af_heart:0.65,bf_emma:0.35")
        self.default_speed = float(cfg.get("speed", 1.08))
        self.dynamic_expression = bool(cfg.get("dynamic_expression", True))
        self.kokoro = None
        self._stop_event = threading.Event()
        self._voice_cache = {}

        if os.path.exists(self.model_path) and os.path.exists(self.voices_path):
            self.load_model()
        else:
            print(
                "TTS model files not found yet. Will load dynamically on first request."
            )

    def load_model(self):
        if self.kokoro is None:
            print(
                f"Initializing Kokoro TTS Engine with model={self.model_path} voices={self.voices_path}..."
            )
            self.kokoro = Kokoro(self.model_path, self.voices_path)
            print("TTS Engine initialized.")

    def _resolve_voice(self, voice_spec: str):
        """
        Resolves either a single voice name (e.g. 'af_heart') or a weighted blend
        (e.g. 'af_heart:0.65,bf_emma:0.35') into a Kokoro voice argument (cached).
        """
        if not isinstance(voice_spec, str) or "," not in voice_spec:
            return voice_spec

        if voice_spec in self._voice_cache:
            return self._voice_cache[voice_spec]

        parts = [p.strip() for p in voice_spec.split(",") if p.strip()]
        styles = []
        weights = []
        for part in parts:
            if ":" in part:
                name, weight_str = part.split(":", 1)
                try:
                    weight = float(weight_str)
                except ValueError:
                    weight = 1.0
            else:
                name, weight = part, 1.0
            try:
                styles.append(self.kokoro.get_voice_style(name.strip()))
                weights.append(max(weight, 0.0))
            except Exception:
                continue

        if not styles:
            return "af_bella"

        total = sum(weights) or 1.0
        blended = np.zeros_like(styles[0], dtype=np.float32)
        for style, weight in zip(styles, weights):
            blended += style * (weight / total)
        self._voice_cache[voice_spec] = blended
        return blended

    def stop(self):
        """Interrupts active speech synthesis/playback immediately."""
        self._stop_event.set()

    def synthesize(
        self,
        text: str,
        output_path: str = "",
        voice: str = None,
        speed: float = None,
        on_audio_level=None,
    ) -> bool:
        return self.synthesize_stream(
            text, voice=voice, speed=speed, on_audio_level=on_audio_level
        )

    def synthesize_stream(
        self, text: str, voice: str = None, speed: float = None, on_audio_level=None
    ) -> bool:
        """Streams a single text block to speakers."""
        voice_spec = voice or self.default_voice
        speed = speed if speed is not None else self.default_speed
        return self.speak_segments(
            [(text, voice_spec, speed)], on_audio_level=on_audio_level
        )

    def speak_segments(self, segments: list, on_audio_level=None) -> bool:
        """
        Streams a list of (text, voice_spec, speed) tuples continuously over a single
        audio stream, emitting normalized RMS audio levels (0.0 - 1.0) for reactive UI.
        """
        if not segments:
            return False
        self._stop_event.clear()

        try:
            self.load_model()
            if not self.kokoro:
                print("Cannot synthesize: Kokoro models are not loaded.")
                return False

            import sounddevice as sd

            async def _stream_all():
                stream = None
                try:
                    for text, voice_spec, speed in segments:
                        if self._stop_event.is_set():
                            break
                        if not text.strip():
                            continue
                        resolved_voice = self._resolve_voice(
                            voice_spec or self.default_voice
                        )
                        spd = speed if speed is not None else self.default_speed
                        async for samples, sample_rate in self.kokoro.create_stream(
                            text, voice=resolved_voice, speed=spd, lang="en-us"
                        ):
                            if self._stop_event.is_set():
                                break
                            samples_f32 = samples.astype("float32")
                            if stream is None:
                                stream = sd.OutputStream(
                                    samplerate=sample_rate, channels=1, dtype="float32"
                                )
                                stream.start()
                            if on_audio_level is not None:
                                rms = float(np.sqrt(np.mean(samples_f32**2)))
                                level = min(1.0, rms * 4.5)
                                on_audio_level(level)
                            stream.write(samples_f32)
                finally:
                    if on_audio_level is not None:
                        on_audio_level(0.0)
                    if stream is not None:
                        stream.stop()
                        stream.close()

            asyncio.run(_stream_all())
            return True

        except Exception as e:
            print(f"TTS streaming error: {e}")
            return False


if __name__ == "__main__":
    tts = TTSEngine()
    print("TTS Engine configured!")
