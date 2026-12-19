"""Central tool specification and dispatch registry."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

VALID_RISKS = frozenset({"SAFE", "SENSITIVE", "WRITE", "DESTRUCTIVE"})
VALID_EGRESS = frozenset({"none", "network", "clipboard", "browser"})


class TrustLevel(str, Enum):
    """Trust classification for tool outputs."""

    TRUSTED = "trusted"
    UNTRUSTED = "untrusted"


def coerce_arg(args: Any, key: str, index: int = 0, default: str = "") -> str:
    """Coerce a tool argument from dict, list, or pipe-delimited string forms."""
    if isinstance(args, dict):
        if key in args and args[key] is not None:
            return str(args[key])
        if index == 0 and len(args) == 1:
            val = next(iter(args.values()))
            return default if val is None else str(val)
        return default
    if isinstance(args, list):
        return str(args[index]) if index < len(args) else default
    if isinstance(args, str):
        parts = [p.strip() for p in args.split("|")]
        return parts[index] if index < len(parts) else default
    return default


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    return True


@dataclass
class ToolSpec:
    """Declarative specification for a single registered tool."""

    name: str
    aliases: tuple[str, ...] = ()
    description: str = ""
    params_schema: dict[str, Any] = field(default_factory=dict)
    risk: str = "SAFE"
    reads_external: bool = False
    egress: str = "none"
    requires_confirm: bool = False
    non_user_allowed: bool = False
    mutates_files: bool = False
    tainted_deny: bool = False
    tainted_behavior: Optional[str] = None
    arg_validator: Optional[Callable[[Any, Any], tuple[Optional[str], str]]] = None
    handler: Optional[Callable[[Any], tuple[str, str]]] = None
    prompt_hint: Optional[str] = None

    def __post_init__(self) -> None:
        if self.risk not in VALID_RISKS:
            raise ValueError(
                f"Invalid risk level {self.risk!r} for tool {self.name!r}; "
                f"expected one of {sorted(VALID_RISKS)}"
            )
        if self.egress not in VALID_EGRESS:
            raise ValueError(
                f"Invalid egress {self.egress!r} for tool {self.name!r}; "
                f"expected one of {sorted(VALID_EGRESS)}"
            )

    @property
    def trust_level(self) -> TrustLevel:
        return TrustLevel.UNTRUSTED if self.reads_external else TrustLevel.TRUSTED

    def json_schema(self) -> dict[str, Any]:
        """Return a normalized JSON Schema object for this tool's parameters."""
        if (
            isinstance(self.params_schema, dict)
            and self.params_schema.get("type") == "object"
            and "properties" in self.params_schema
        ):
            return {
                "type": "object",
                "properties": dict(self.params_schema.get("properties") or {}),
                "required": list(self.params_schema.get("required") or []),
            }

        properties: dict[str, Any] = {}
        required: list[str] = []
        for param_name, param_def in self.params_schema.items():
            if isinstance(param_def, dict) and "type" in param_def:
                prop_type = str(param_def["type"])
                properties[param_name] = {
                    "type": prop_type,
                    "description": str(param_def.get("description", "")),
                }
                if param_def.get("required", True):
                    required.append(param_name)
            else:
                prop_type = "number" if isinstance(param_def, (int, float)) else "string"
                properties[param_name] = {
                    "type": prop_type,
                    "description": str(param_def),
                }
                required.append(param_name)
        return {
            "type": "object",
            "properties": properties,
            "required": required,
        }

    def validate_args(self, args: Any) -> tuple[bool, str]:
        """Validate tool arguments against the JSON schema before dispatch."""
        if isinstance(args, str):
            return (
                False,
                f"Invalid arguments for '{self.name}': expected a JSON object, got string (pipe-delimited strings are not allowed).",
            )
        if args is None:
            args_dict: dict[str, Any] = {}
        elif isinstance(args, dict):
            args_dict = args
        else:
            return (
                False,
                f"Invalid arguments for '{self.name}': expected a JSON object, got {type(args).__name__}.",
            )

        schema = self.json_schema()
        properties = schema.get("properties", {})
        required = schema.get("required", [])

        for req_key in required:
            if req_key not in args_dict or args_dict[req_key] is None:
                return (
                    False,
                    f"Invalid arguments for '{self.name}': missing required parameter '{req_key}'.",
                )

        for key, val in args_dict.items():
            if key not in properties or val is None:
                continue
            expected_type = properties[key].get("type")
            if expected_type and not _matches_json_type(val, expected_type):
                return (
                    False,
                    f"Invalid arguments for '{self.name}': parameter '{key}' must be {expected_type}, got {type(val).__name__}.",
                )

        return True, ""

    def to_ollama_schema(self) -> dict[str, Any]:
        """Export this ToolSpec to Ollama's JSON-schema function tool format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description or self.name,
                "parameters": self.json_schema(),
            },
        }


class ToolRegistry:
    """Registers tools by canonical name and aliases, dispatches calls, and builds menus."""

    def __init__(
        self,
        policy: Any = None,
        audit_logger: Any = None,
        undo_store: Any = None,
    ) -> None:
        self._specs: list[ToolSpec] = []
        self._by_name: dict[str, ToolSpec] = {}
        self.policy = policy
        self.audit_logger = audit_logger
        self.undo_store = undo_store

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._by_name:
            raise ValueError(f"Duplicate tool name: {spec.name!r}")
        for alias in spec.aliases:
            if alias in self._by_name:
                raise ValueError(f"Duplicate tool alias: {alias!r}")
        self._specs.append(spec)
        self._by_name[spec.name] = spec
        for alias in spec.aliases:
            self._by_name[alias] = spec

    def resolve(self, name: str) -> Optional[ToolSpec]:
        return self._by_name.get(name)

    def all_specs(self) -> list[ToolSpec]:
        return list(self._specs)

    def all_names_and_aliases(self) -> set[str]:
        return set(self._by_name.keys())

    def dispatch(
        self,
        tool_name: str,
        args: Any,
        origin: str = "user",
        policy: Any = None,
        tainted: bool = False,
        grants: Any = None,
        turn_id: str = "",
        job_id: str = "",
        approver_user: str = "user",
    ) -> tuple[str, str]:
        spec = self.resolve(tool_name)
        if spec is None or spec.handler is None:
            return "chat", f"Error: Unknown tool '{tool_name}'."
        valid, err = spec.validate_args(args)
        if not valid:
            return spec.name, err
        active_policy = policy if policy is not None else self.policy
        decision_label = "ALLOW"
        if active_policy is not None:
            if hasattr(active_policy, "decide"):
                try:
                    decision_label = active_policy.decide(
                        spec, args, origin=origin, tainted=tainted, grants=grants
                    )
                except TypeError:
                    try:
                        decision_label = active_policy.decide(
                            spec, args, origin=origin, tainted=tainted
                        )
                    except TypeError:
                        decision_label = active_policy.decide(spec, args, origin=origin)
            try:
                allowed, reason = active_policy.authorize(
                    spec, args, origin=origin, tainted=tainted, grants=grants
                )
            except TypeError:
                try:
                    allowed, reason = active_policy.authorize(
                        spec, args, origin=origin, tainted=tainted
                    )
                except TypeError:
                    # Backward-compatible fallback for custom/fake policies without tainted kwarg.
                    allowed, reason = active_policy.authorize(spec, args, origin=origin)
            if not allowed:
                if self.audit_logger is not None:
                    self.audit_logger.record(
                        turn_id=turn_id,
                        origin=origin,
                        tool=spec.name,
                        args=args,
                        tainted=tainted,
                        decision="DENY",
                        approver=approver_user,
                        result_summary=reason,
                        job_id=job_id,
                    )
                return spec.name, reason
        if spec.mutates_files and self.undo_store is not None:
            target_path = (
                (args.get("filepath") or args.get("path") or args.get("file"))
                if isinstance(args, dict)
                else coerce_arg(args, "filepath", 0)
            )
            if target_path:
                self.undo_store.snapshot(str(target_path))
        route, result = spec.handler(args)
        if self.audit_logger is not None:
            self.audit_logger.record(
                turn_id=turn_id,
                origin=origin,
                tool=spec.name,
                args=args,
                tainted=tainted,
                decision=decision_label,
                approver=approver_user,
                result_summary=result,
                job_id=job_id,
            )
        return route, result

    def prompt_menu(self) -> str:
        lines = []
        for spec in self._specs:
            if spec.prompt_hint is not None:
                lines.append(f"- {spec.name}: {spec.prompt_hint}")
            else:
                import json

                lines.append(f"- {spec.name}: {json.dumps(spec.params_schema)}")
        return "\n".join(lines)

    def to_ollama_tools(self) -> list[dict[str, Any]]:
        """Export all registered tools to Ollama native tool definitions."""
        return [spec.to_ollama_schema() for spec in self._specs]
