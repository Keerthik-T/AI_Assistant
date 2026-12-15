"""Central tool specification and dispatch registry."""

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

VALID_RISKS = frozenset({"SAFE", "SENSITIVE", "WRITE", "DESTRUCTIVE"})


def coerce_arg(args: Any, key: str, index: int = 0, default: str = "") -> str:
    """Coerce a tool argument from dict, list, or pipe-delimited string forms."""
    if isinstance(args, dict):
        if key in args:
            return str(args[key])
        if index == 0 and len(args) == 1:
            return str(next(iter(args.values())))
        return default
    if isinstance(args, list):
        return str(args[index]) if index < len(args) else default
    if isinstance(args, str):
        parts = [p.strip() for p in args.split("|")]
        return parts[index] if index < len(parts) else default
    return default


@dataclass
class ToolSpec:
    """Declarative specification for a single registered tool."""

    name: str
    aliases: tuple[str, ...] = ()
    description: str = ""
    params_schema: dict[str, Any] = field(default_factory=dict)
    risk: str = "SAFE"
    handler: Optional[Callable[[Any], tuple[str, str]]] = None
    prompt_hint: Optional[str] = None

    def __post_init__(self) -> None:
        if self.risk not in VALID_RISKS:
            raise ValueError(
                f"Invalid risk level {self.risk!r} for tool {self.name!r}; "
                f"expected one of {sorted(VALID_RISKS)}"
            )

    def to_ollama_schema(self) -> dict[str, Any]:
        """Export this ToolSpec to Ollama's JSON-schema function tool format."""
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param_name, param_desc in self.params_schema.items():
            prop_type = "number" if isinstance(param_desc, (int, float)) else "string"
            properties[param_name] = {
                "type": prop_type,
                "description": str(param_desc),
            }
            required.append(param_name)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description or self.name,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }


class ToolRegistry:
    """Registers tools by canonical name and aliases, dispatches calls, and builds menus."""

    def __init__(self, policy: Any = None) -> None:
        self._specs: list[ToolSpec] = []
        self._by_name: dict[str, ToolSpec] = {}
        self.policy = policy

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
    ) -> tuple[str, str]:
        spec = self.resolve(tool_name)
        if spec is None or spec.handler is None:
            return "chat", f"Error: Unknown tool '{tool_name}'."
        active_policy = policy if policy is not None else self.policy
        if active_policy is not None:
            allowed, reason = active_policy.authorize(spec, args, origin=origin)
            if not allowed:
                return spec.name, reason
        return spec.handler(args)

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
