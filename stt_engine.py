import os
import re
import time
from typing import TYPE_CHECKING, Any

from config_loader import get_config

if TYPE_CHECKING:
    import numpy as np
    import speech_recognition as sr


class STTUnavailable(RuntimeError):
    """Raised when required STT voice dependencies are not installed."""


def match_wake_phrase(text: str, wake_phrases: list[str]) -> bool:
    """Match configured wake words/phrases at word boundaries (case-insensitive)."""
    normalized = " ".join(re.findall(r"\w+", (text or "").lower()))
    if not normalized:
        return False
    for phrase in wake_phrases:
        p_norm = " ".join(re.findall(r"\w+", (phrase or "").lower()))
        if not p_norm:
            continue
        if re.search(rf"(?:^|\s){re.escape(p_norm)}(?:\s|$)", normalized):
            return True
    return False


class STTEngine:
    def __init__(self, model_size=None, device=None, compute_type=None, cfg=None):
        stt_cfg = (cfg or get_config())["stt"]
        model_size = model_size or stt_cfg["model"]
        device = device or stt_cfg["device"]
        compute_type = compute_type or stt_cfg["compute_type"]

        print(f"Initializing STT Engine with model '{model_size}' on '{device}'...")
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise STTUnavailable(
                "Voice STT dependencies are not installed (missing 'faster-whisper'). "
                "Install optional voice dependencies via: pip install -r requirements-voice.txt"
            ) from exc
        # Under low resource (Ryzen 5 5600G CPU), using CPU with int8 quantization
        self.model = WhisperModel(model_size, device=device, compute_type=compute_type)
        self.sample_rate = 16000
        self.language = str(stt_cfg.get("language", "en"))
        self.wake_words = [
            w.lower()
            for w in stt_cfg.get("wake_words", ["hey furina", "furina", "jarvis"])
        ]
        self.pause_threshold = float(stt_cfg.get("pause_threshold", 0.8))
        self.phrase_time_limit = float(stt_cfg.get("phrase_time_limit", 15.0))
        self.wake_word_timeout = float(stt_cfg.get("wake_word_timeout", 5.0))

    def transcribe_audio_array(self, audio_data: "np.ndarray") -> str:
        """
        Transcribe raw float32 mono 16kHz audio data.
        """
        kwargs = {"beam_size": 1, "vad_filter": True}
        if self.language:
            kwargs["language"] = self.language
        segments, _ = self.model.transcribe(audio_data, **kwargs)
        return "".join([segment.text for segment in segments]).strip()

    def transcribe_sr_audio(self, audio: "sr.AudioData") -> str:
        """
        Transcribe a SpeechRecognition AudioData object directly using the loaded model.
        """
        try:
            import numpy as np
        except ImportError as exc:
            raise STTUnavailable(
                "Voice STT dependencies are not installed (missing 'numpy'). "
                "Install optional voice dependencies via: pip install -r requirements-voice.txt"
            ) from exc
        raw_pcm = audio.get_raw_data(convert_rate=self.sample_rate, convert_width=2)
        audio_np = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
        return self.transcribe_audio_array(audio_np)

    def listen_for_wake_word(
        self, recognizer: "sr.Recognizer", microphone: "sr.Microphone"
    ) -> bool:
        """
        Continuously listens for any configured wake-word using the single loaded model.
        """
        try:
            import speech_recognition as sr
        except ImportError as exc:
            raise STTUnavailable(
                "Voice STT dependencies are not installed (missing 'speech_recognition'). "
                "Install optional voice dependencies via: pip install -r requirements-voice.txt"
            ) from exc
        try:
            with microphone as source:
                audio = recognizer.listen(
                    source,
                    timeout=self.wake_word_timeout,
                    phrase_time_limit=4.0,
                )
            text = self.transcribe_sr_audio(audio).lower()
            if text:
                print(f'[Speech Heard]: "{text}"')
            return match_wake_phrase(text, self.wake_words)
        except sr.WaitTimeoutError:
            return False
        except Exception as e:
            print(f"[STTEngine Wake-Word] Error: {e}")
            time.sleep(0.5)
            return False

    def listen_and_transcribe(
        self, recognizer: "sr.Recognizer", microphone: "sr.Microphone"
    ) -> str:
        """
        Dynamically records a command using VAD pause_threshold (stops when user finishes speaking).
        """
        try:
            import speech_recognition as sr
        except ImportError as exc:
            raise STTUnavailable(
                "Voice STT dependencies are not installed (missing 'speech_recognition'). "
                "Install optional voice dependencies via: pip install -r requirements-voice.txt"
            ) from exc
        prev_pause = recognizer.pause_threshold
        recognizer.pause_threshold = self.pause_threshold
        try:
            with microphone as source:
                audio = recognizer.listen(
                    source,
                    timeout=5.0,
                    phrase_time_limit=self.phrase_time_limit,
                )
            return self.transcribe_sr_audio(audio)
        except sr.WaitTimeoutError:
            return ""
        except Exception as e:
            print(f"Failed to listen/transcribe: {e}")
            return ""
        finally:
            recognizer.pause_threshold = prev_pause

    def record_microphone(self, duration: float = 5.0) -> Any:
        """
        Legacy fixed-duration recorder kept for fallback/testing.
        """
        import sounddevice as sd

        print(f"Recording microphone for {duration} seconds...")
        recording = sd.rec(
            int(duration * self.sample_rate),
            samplerate=self.sample_rate,
            channels=1,
            dtype="float32",
        )
        sd.wait()
        print("Recording finished.")
        return recording.flatten()


if __name__ == "__main__":
    stt = STTEngine()
    print("STT Engine initialized successfully!")
