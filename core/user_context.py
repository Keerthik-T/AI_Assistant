"""Per-user identity context and non-destructive legacy data migration."""

from dataclasses import dataclass
import logging
from pathlib import Path
import re
import shutil
from typing import Optional

from paths import data_dir

logger = logging.getLogger("furinaos")

_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def normalize_user_id(user_id: Optional[str]) -> str:
    """Validate and normalize a user identifier (defaults to 'default')."""
    raw = (user_id or "default").strip()
    if not raw:
        return "default"
    if ".." in raw or not _USER_ID_RE.fullmatch(raw):
        raise ValueError(
            f"Invalid user_id {user_id!r}; expected 1-64 chars of [A-Za-z0-9_.-] without '..'."
        )
    return raw


@dataclass(frozen=True)
class UserContext:
    """Per-user storage paths under <data_dir>/users/<user_id>/."""

    user_id: str = "default"
    base_dir: Optional[Path] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_id", normalize_user_id(self.user_id))

    @property
    def data_root(self) -> Path:
        return Path(self.base_dir).resolve() if self.base_dir is not None else data_dir()

    @property
    def root(self) -> Path:
        return self.data_root / "users" / self.user_id

    @property
    def settings_path(self) -> Path:
        return self.root / "settings.json"

    @property
    def profile_path(self) -> Path:
        return self.root / "profile.yaml"

    @property
    def conversations_db_path(self) -> Path:
        return self.root / "conversations.db"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"

    @property
    def reminders_path(self) -> Path:
        return self.root / "reminders.json"

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.memory_dir.mkdir(parents=True, exist_ok=True)


def migrate_legacy_user_data(base_dir: Optional[Path] = None) -> bool:
    """
    Non-destructively copy legacy single-user files from <data_dir> into
    <data_dir>/users/default/ on first startup with UserContext.
    Returns True if any files or directories were copied.
    """
    ctx = UserContext(user_id="default", base_dir=base_dir)
    root = ctx.data_root
    target = ctx.root
    copied = False

    legacy_files = [
        (root / "settings.json", ctx.settings_path),
        (root / "profile.yaml", ctx.profile_path),
        (root / "conversations.db", ctx.conversations_db_path),
        (root / "reminders.json", ctx.reminders_path),
        (root / "memory_db" / "reminders.json", ctx.reminders_path),
    ]
    for src, dst in legacy_files:
        if src.exists() and src.is_file() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied = True

    legacy_mem = root / "memory_db"
    if legacy_mem.exists() and legacy_mem.is_dir():
        try:
            has_items = any(legacy_mem.iterdir())
        except OSError:
            has_items = False
        if has_items and not (ctx.memory_dir.exists() and any(ctx.memory_dir.iterdir())):
            ctx.memory_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(legacy_mem, ctx.memory_dir, dirs_exist_ok=True)
            copied = True

    if copied:
        logger.info("Non-destructively migrated legacy data_dir %s -> %s", root, target)
    return copied
