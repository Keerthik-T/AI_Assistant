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
        self.kokoro = None
        self._stop_event = threading.Event()

        # Lazy-load the model to prevent crash if running before models download finishes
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
        (e.g. 'af_heart:0.65,bf_emma:0.35') into a Kokoro voice argument.
        """
        if not isinstance(voice_spec, str) or "," not in voice_spec:
            return voice_spec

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
        return blended

    def stop(self):
        """Interrupts active speech synthesis/playback immediately."""
        self._stop_event.set()

    def synthesize(
        self, text: str, output_path: str = "", voice: str = None, speed: float = None
    ) -> bool:
        return self.synthesize_stream(text, voice=voice, speed=speed)

    def synthesize_stream(
        self, text: str, voice: str = None, speed: float = None
    ) -> bool:
        """
        Synthesize text into speech and stream it live to the speakers.
        Supports interruption via stop() and voice blending.
        """
        voice_spec = voice or self.default_voice
        speed = speed if speed is not None else self.default_speed
        self._stop_event.clear()

        try:
            self.load_model()
            if not self.kokoro:
                print("Cannot synthesize: Kokoro models are not loaded.")
                return False

            resolved_voice = self._resolve_voice(voice_spec)
            print(f"Streaming text: '{text}' using voice profile '{voice_spec}'...")

            import sounddevice as sd

            async def _stream():
                stream = None
                try:
                    async for samples, sample_rate in self.kokoro.create_stream(
                        text, voice=resolved_voice, speed=speed, lang="en-us"
                    ):
                        if self._stop_event.is_set():
                            break
                        if stream is None:
                            stream = sd.OutputStream(
                                samplerate=sample_rate, channels=1, dtype="float32"
                            )
                            stream.start()
                        stream.write(samples.astype("float32"))
                finally:
                    if stream is not None:
                        stream.stop()
                        stream.close()

            asyncio.run(_stream())
            return True

        except Exception as e:
            print(f"TTS streaming error: {e}")
            return False


if __name__ == "__main__":
    tts = TTSEngine()
    print("TTS Engine configured!")
