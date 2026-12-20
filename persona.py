"""Persona pack loader, validator, and manager."""

from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Any, Optional

import yaml

from paths import data_dir, project_root
from settings_store import SettingsStore

logger = logging.getLogger("furinaos")

FORBIDDEN_PERSONA_KEYS = frozenset(
    {
        "permissions",
        "permission",
        "allowed_dirs",
        "tools",
        "tool",
        "tool_policy",
        "confirm",
        "execute",
        "policy",
    }
)


class PersonaError(ValueError):
    """Raised when a persona pack fails schema or security validation."""


@dataclass
class PersonaPack:
    """Validated persona configuration decoupled from core logic."""

    id: str
    display_name: str
    system_prompt: str
    style_rules: list[str] = field(default_factory=list)
    voice: dict[str, Any] = field(default_factory=dict)
    wake_phrases: list[str] = field(default_factory=list)
    sleep_phrases: list[str] = field(default_factory=list)
    canned_lines: dict[str, str] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)
    schema_version: int = 1
    address_style: str = ""
    tone: str = ""
    humor_level: str = ""
    verbosity: str = ""
    formality: str = ""
    proactivity_level: str = ""
    example_lines: list[str] = field(default_factory=list)


def _check_forbidden_keys(obj: Any, path: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).strip().lower()
            full = f"{path}.{k}" if path else str(k)
            if key_lower in FORBIDDEN_PERSONA_KEYS:
                raise PersonaError(
                    f"Persona contains forbidden permission/tool key: '{full}'"
                )
            _check_forbidden_keys(v, full)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_forbidden_keys(item, f"{path}[{idx}]")


def load_persona(persona_dir: Path) -> PersonaPack:
    """Load and validate a persona pack from a directory containing persona.yaml."""
    yaml_path = Path(persona_dir) / "persona.yaml"
    if not yaml_path.exists():
        raise PersonaError(f"Missing persona.yaml in {persona_dir}")

    try:
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise PersonaError(f"Failed to parse {yaml_path}: {e}") from e

    if not isinstance(raw, dict):
        raise PersonaError(f"{yaml_path} must contain a YAML mapping.")

    _check_forbidden_keys(raw)

    for req in ("id", "display_name", "voice", "wake_phrases", "sleep_phrases", "canned_lines", "ui"):
        if req not in raw:
            raise PersonaError(f"Persona {yaml_path} missing required field '{req}'.")

    prompt_text = str(raw.get("system_prompt") or "").strip()
    prompt_file = raw.get("prompt_file")
    if prompt_file:
        base_dir = Path(persona_dir).resolve()
        raw_prompt_path = Path(str(prompt_file))
        if raw_prompt_path.is_absolute():
            raise PersonaError(f"Persona prompt_file must be a relative path: {prompt_file}")
        p_path = (base_dir / raw_prompt_path).resolve()
        if not p_path.is_relative_to(base_dir):
            raise PersonaError(f"Persona prompt_file escapes persona directory: {prompt_file}")
        if not p_path.exists() or not p_path.is_file():
            raise PersonaError(f"Persona prompt_file not found: {p_path}")
        prompt_text = p_path.read_text(encoding="utf-8").strip()

    if not prompt_text:
        raise PersonaError(f"Persona {yaml_path} must provide system_prompt or prompt_file.")

    canned = raw["canned_lines"]
    if not isinstance(canned, dict):
        raise PersonaError("canned_lines must be a mapping.")
    for key in ("sleep", "wake", "blocked", "error", "reminder_due"):
        if key not in canned:
            raise PersonaError(f"canned_lines missing required key '{key}'.")

    return PersonaPack(
        id=str(raw["id"]),
        display_name=str(raw["display_name"]),
        system_prompt=prompt_text,
        style_rules=[str(x) for x in (raw.get("style_rules") or [])],
        voice=dict(raw["voice"]),
        wake_phrases=[str(x) for x in raw["wake_phrases"]],
        sleep_phrases=[str(x) for x in raw["sleep_phrases"]],
        canned_lines={str(k): str(v) for k, v in canned.items()},
        ui=dict(raw["ui"]),
        schema_version=int(raw.get("schema_version", 1) or 1),
        address_style=str(raw.get("address_style") or ""),
        tone=str(raw.get("tone") or ""),
        humor_level=str(raw.get("humor_level") or ""),
        verbosity=str(raw.get("verbosity") or ""),
        formality=str(raw.get("formality") or ""),
        proactivity_level=str(raw.get("proactivity_level") or ""),
        example_lines=[str(x) for x in (raw.get("example_lines") or [])],
    )


class PersonaManager:
    """Discovers, validates, persists, and switches persona packs."""

    def __init__(
        self,
        personas_dirs: Optional[list[Path]] = None,
        settings: Optional[SettingsStore] = None,
    ) -> None:
        self._dirs = personas_dirs or [
            project_root() / "personas",
            data_dir() / "personas",
        ]
        self._settings = settings or SettingsStore()

    def _find_dir(self, persona_id: str) -> Optional[Path]:
        for base in self._dirs:
            candidate = Path(base) / persona_id
            if (candidate / "persona.yaml").exists():
                return candidate
        return None

    def list_personas(self) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        for base in self._dirs:
            b = Path(base)
            if not b.exists():
                continue
            for entry in sorted(b.iterdir()):
                if entry.is_dir() and (entry / "persona.yaml").exists():
                    if entry.name not in seen:
                        seen.add(entry.name)
                        found.append(entry.name)
        return found

    def load_active(self, persona_id: Optional[str] = None) -> PersonaPack:
        target = (
            persona_id
            or self._settings.get("persona")
            or "furina"
        )
        p_dir = self._find_dir(target)
        if p_dir is not None:
            try:
                return load_persona(p_dir)
            except PersonaError as e:
                logger.error(
                    "Invalid persona '%s' (%s); falling back to bundled 'furina'.",
                    target,
                    e,
                )
        else:
            if target != "furina":
                logger.error(
                    "Persona '%s' not found; falling back to bundled 'furina'.",
                    target,
                )

        fallback_dir = self._find_dir("furina")
        if fallback_dir is None:
            raise PersonaError("Bundled fallback persona 'furina' is missing.")
        return load_persona(fallback_dir)

    def set_persona(self, persona_id: str) -> PersonaPack:
        p_dir = self._find_dir(persona_id)
        if p_dir is None:
            raise PersonaError(f"Persona '{persona_id}' not found.")
        pack = load_persona(p_dir)
        self._settings.set("persona", pack.id)
        logger.info("Switched active persona to '%s'", pack.id)
        return pack


def load_user_profile(profile_path: Optional[Path] = None) -> str:
    """Load optional personal profile from <data_dir>/profile.yaml."""
    path = Path(profile_path) if profile_path is not None else (data_dir() / "profile.yaml")
    if not path.exists():
        return ""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Failed to read user profile %s: %s", path, e)
        return ""
    if not data:
        return ""
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        lines = []
        for k, v in data.items():
            lines.append(f"- {k}: {v}")
        return "\n".join(lines)
    return str(data)
