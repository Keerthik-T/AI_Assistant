import os
import time

import numpy as np
import speech_recognition as sr
from faster_whisper import WhisperModel

from config_loader import load_config


class STTEngine:
    def __init__(
        self, model_size=None, device=None, compute_type=None, cpu_threads=None
    ):
        cfg = load_config()["stt"]
        model_size = model_size or cfg["model"]
        device = device or cfg["device"]
        compute_type = compute_type or cfg["compute_type"]
        cpu_threads = int(cpu_threads or cfg.get("cpu_threads", 4))

        print(
            f"Initializing STT Engine with model '{model_size}' on '{device}' (threads={cpu_threads})..."
        )
        # Under 8GB DDR4 / Ryzen 5 5600G, int8 quantization + capped cpu_threads saves RAM & avoids starving Ollama
        self.model = WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads,
        )
        self.sample_rate = 16000
        self.wake_words = [w.lower() for w in cfg.get("wake_words", ["hello"])]
        self.pause_threshold = float(cfg.get("pause_threshold", 0.8))
        self.phrase_time_limit = float(cfg.get("phrase_time_limit", 15.0))
        self.wake_word_timeout = float(cfg.get("wake_word_timeout", 5.0))

    def transcribe_audio_array(self, audio_data: np.ndarray) -> str:
        """
        Transcribe raw float32 mono 16kHz audio data.
        """
        segments, _ = self.model.transcribe(audio_data, beam_size=1, vad_filter=True)
        return "".join([segment.text for segment in segments]).strip()

    def transcribe_sr_audio(self, audio: sr.AudioData) -> str:
        """
        Transcribe a SpeechRecognition AudioData object directly using the loaded model.
        """
        raw_pcm = audio.get_raw_data(convert_rate=self.sample_rate, convert_width=2)
        audio_np = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
        return self.transcribe_audio_array(audio_np)

    def transcribe_file(self, file_path: str) -> str:
        """
        Transcribe an audio file.
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Audio file {file_path} not found.")
        segments, _ = self.model.transcribe(file_path, beam_size=1, vad_filter=True)
        return "".join([segment.text for segment in segments]).strip()

    def listen_for_wake_word(
        self, recognizer: sr.Recognizer, microphone: sr.Microphone
    ) -> tuple[bool, str]:
        """
        Continuously listens for any configured wake-word using the single loaded model.
        Returns (matched, inline_command) so users can say either 'hello' OR
        'hello what is the weather' in one breath.
        """
        import re

        try:
            with microphone as source:
                audio = recognizer.listen(
                    source,
                    timeout=self.wake_word_timeout,
                    phrase_time_limit=6.0,
                )
            text = self.transcribe_sr_audio(audio).strip()
            if text:
                print(f'[Speech Heard]: "{text}"')
            text_lower = text.lower()
            words = [w.strip(".,!?") for w in text_lower.split()]
            matched_wake = next((w for w in self.wake_words if w in words), None)
            if not matched_wake:
                return False, ""

            # Extract any inline command spoken after the wake-word
            pattern = rf"^.*?\b{re.escape(matched_wake)}\b[\s,.:;!?-]*"
            remainder = re.sub(pattern, "", text, count=1, flags=re.IGNORECASE).strip()
            return True, remainder
        except sr.WaitTimeoutError:
            return False, ""
        except Exception as e:
            print(f"[STTEngine Wake-Word] Error: {e}")
            time.sleep(0.5)
            return False, ""

    def listen_and_transcribe(
        self, recognizer: sr.Recognizer, microphone: sr.Microphone
    ) -> str:
        """
        Dynamically records a command using VAD pause_threshold (stops when user finishes speaking).
        """
        prev_pause = recognizer.pause_threshold
        recognizer.pause_threshold = self.pause_threshold
        try:
            with microphone as source:
                audio = recognizer.listen(
                    source,
                    timeout=6.0,
                    phrase_time_limit=self.phrase_time_limit,
                )
            text = self.transcribe_sr_audio(audio).strip()
            if text:
                print(f'[Command Heard]: "{text}"')
            else:
                print("[Command Heard]: (empty)")
            return text
        except sr.WaitTimeoutError:
            print("[Audio] Timeout: no speech detected after wake-word.")
            return ""
        except Exception as e:
            print(f"Failed to listen/transcribe: {e}")
            return ""
        finally:
            recognizer.pause_threshold = prev_pause

    def record_microphone(self, duration: float = 5.0) -> np.ndarray:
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

    def record_and_transcribe(self, duration: float = 5.0) -> str:
        try:
            audio_data = self.record_microphone(duration)
            return self.transcribe_audio_array(audio_data)
        except Exception as e:
            print(f"Failed to record/transcribe: {e}")
            return ""


if __name__ == "__main__":
    stt = STTEngine()
    print("STT Engine initialized successfully!")
