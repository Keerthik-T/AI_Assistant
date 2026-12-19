import os
import sys

from core.egress import EgressGate
from paths import models_dir, resolve_model_file

MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

MODEL_FILE = "kokoro-v1.0.onnx"
VOICES_FILE = "voices-v1.0.bin"


def download_file(url, filename):
    if os.path.exists(filename):
        print(f"File '{filename}' already exists, skipping download.")
        return

    print(f"Downloading {filename} from {url}...")

    def progress_callback(downloaded, total_size):
        if total_size > 0:
            percent = (downloaded * 100) / total_size
            sys.stdout.write(
                f"\rProgress: {percent:.1f}% ({downloaded / 1024 / 1024:.2f} MB / {total_size / 1024 / 1024:.2f} MB)"
            )
        else:
            sys.stdout.write(f"\rProgress: {downloaded / 1024 / 1024:.2f} MB")
        sys.stdout.flush()

    try:
        EgressGate().download_file(url, filename, chunk_callback=progress_callback)
        print(f"\nSuccessfully downloaded {filename}!")
    except Exception as e:
        print(f"\nError downloading {filename}: {e}")
        if os.path.exists(filename):
            os.remove(filename)


if __name__ == "__main__":
    print("Starting Kokoro Model Downloader...")
    target_dir = models_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    for url, fname in ((MODEL_URL, MODEL_FILE), (VOICES_URL, VOICES_FILE)):
        existing, _ = resolve_model_file(fname)
        if existing is not None:
            print(f"File '{existing}' already exists, skipping download.")
        else:
            download_file(url, str(target_dir / fname))
    print("Done!")
