"""Hardware capability probe cached in <data_dir>/hardware_profile.json."""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Optional

import psutil

from paths import data_dir


@dataclass
class HardwareProfile:
    """Detected host hardware capabilities for model sizing and optional features."""

    cpu_count: int
    ram_gb: float
    has_gpu: bool
    gpu_name: str
    audio_in: bool
    audio_out: bool
    camera_present: bool

    def voice_supported(self) -> bool:
        return self.audio_in and self.audio_out

    def suggest_model_size(self) -> str:
        if self.has_gpu or self.ram_gb >= 16.0:
            return "medium (7b-14b)"
        if self.ram_gb >= 8.0:
            return "small (2b-4b)"
        return "tiny (1b-2b)"


def _probe_gpu() -> tuple[bool, str]:
    nvsmi = shutil.which("nvidia-smi")
    if nvsmi:
        try:
            proc = subprocess.run(
                [nvsmi, "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            name = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and name:
                return True, name[0].strip()
        except Exception:
            pass
    return False, ""


def _probe_audio() -> tuple[bool, bool]:
    try:
        import sounddevice as sd

        devs = sd.query_devices()
        has_in = any(d.get("max_input_channels", 0) > 0 for d in devs)
        has_out = any(d.get("max_output_channels", 0) > 0 for d in devs)
        return has_in, has_out
    except Exception:
        return False, False


def _probe_camera() -> bool:
    try:
        import cv2  # noqa: F401

        return True
    except Exception:
        return False


def probe_hardware(
    cache_path: Optional[Path] = None,
    force_refresh: bool = False,
) -> HardwareProfile:
    """Probe hardware capabilities and cache in <data_dir>/hardware_profile.json."""
    target = Path(cache_path) if cache_path is not None else (data_dir() / "hardware_profile.json")
    if not force_refresh and target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            return HardwareProfile(**raw)
        except Exception:
            pass

    cpu_count = os.cpu_count() or 1
    ram_gb = round(psutil.virtual_memory().total / (1024**3), 2)
    has_gpu, gpu_name = _probe_gpu()
    audio_in, audio_out = _probe_audio()
    camera_present = _probe_camera()

    profile = HardwareProfile(
        cpu_count=cpu_count,
        ram_gb=ram_gb,
        has_gpu=has_gpu,
        gpu_name=gpu_name,
        audio_in=audio_in,
        audio_out=audio_out,
        camera_present=camera_present,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(profile), indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return profile
