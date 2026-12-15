"""OS-aware path resolution and one-time data migration (stdlib only)."""

import logging
import os
from pathlib import Path
import shutil
import sys
from typing import Optional

logger = logging.getLogger("furinaos")


def project_root() -> Path:
    """Return the repository/application root directory."""
    return Path(__file__).resolve().parent


def data_dir() -> Path:
    """Return the user-writable FurinaOS data directory."""
    override = os.environ.get("FURINAOS_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()

    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA")
        if base:
            return (Path(base) / "FurinaOS").resolve()
        return (Path.home() / "AppData" / "Roaming" / "FurinaOS").resolve()

    if sys.platform == "darwin":
        return (
            Path.home() / "Library" / "Application Support" / "FurinaOS"
        ).resolve()

    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "furinaos").resolve()
    return (Path.home() / ".local" / "share" / "furinaos").resolve()


def models_dir() -> Path:
    """Return the models directory inside data_dir."""
    return data_dir() / "models"


def settings_path() -> Path:
    """Return the mutable user settings JSON path inside data_dir."""
    return data_dir() / "settings.json"


def knowledge_dir(cfg: Optional[dict] = None) -> Path:
    """Return the knowledge base directory."""
    rel = (cfg or {}).get("paths", {}).get("knowledge_dir", "knowledge")
    p = Path(rel).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (project_root() / p).resolve()


def migrate_memory_db_if_needed(
    src: Optional[Path] = None, dst: Optional[Path] = None
) -> bool:
    """Copy legacy project_root/memory_db into data_dir/memory_db once without deleting source."""
    source = (src or (project_root() / "memory_db")).resolve()
    target = (dst or (data_dir() / "memory_db")).resolve()

    if source == target or not source.exists() or not source.is_dir():
        return False

    try:
        has_source_files = any(source.iterdir())
    except OSError:
        return False
    if not has_source_files:
        return False

    if target.exists() and any(target.iterdir()):
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, dirs_exist_ok=True)
    logger.info("Migrated memory_db by copying from %s to %s", source, target)
    return True


def memory_db_dir(cfg: Optional[dict] = None) -> Path:
    """Return the ChromaDB directory, preferring data_dir unless an absolute path is configured."""
    configured = (cfg or {}).get("paths", {}).get("memory_db", "memory_db")
    p = Path(configured).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (data_dir() / p).resolve()


def reminders_path(cfg: Optional[dict] = None) -> Path:
    """Return the reminders JSON file path."""
    configured = (cfg or {}).get("paths", {}).get(
        "reminders_file", "memory_db/reminders.json"
    )
    p = Path(configured).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (data_dir() / p).resolve()


def resolve_model_file(filename_or_path: str) -> tuple[Optional[Path], list[Path]]:
    """Search data_dir/models then project_root for a model file."""
    p = Path(filename_or_path).expanduser()
    if p.is_absolute():
        return (p if p.exists() else None), [p]

    candidates = [
        (models_dir() / p).resolve(),
        (project_root() / p).resolve(),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate, candidates
    return None, candidates
