"""Outside-the-LLM permission policy for tool execution."""

from pathlib import Path
import sys
from typing import Any, Callable, Iterable, Optional

from tool_registry import ToolSpec, coerce_arg

VALID_ORIGINS = frozenset({"user", "reminder", "proactive", "system"})

# Non-user origins may only execute SAFE read-only tools.
SAFE_READ_TOOLS_FOR_NON_USER = frozenset(
    {
        "weather",
        "web_search",
        "get_system_metrics",
        "recall",
        "list_reminders",
    }
)

ALWAYS_ASK_DESTRUCTIVE = frozenset(
    {
        "delete_item",
        "system_power",
        "execute",
        "push_github",
    }
)

OUTSIDE_ALLOWLIST_TOOLS = frozenset(
    {
        "read_file",
        "clipboard_read",
        "take_screenshot",
    }
)


class PermissionPolicy:
    """Evaluates ALLOW / ASK / DENY for tool calls outside the LLM."""

    def __init__(
        self,
        allowed_dirs: Optional[Iterable[str]] = None,
        confirm_callback: Optional[Callable[[str, str], bool]] = None,
        is_interactive: Optional[bool] = None,
    ) -> None:
        self.allowed_dirs: list[Path] = [
            Path(p).expanduser().resolve() for p in (allowed_dirs or []) if p
        ]
        self.confirm_callback = confirm_callback
        self._is_interactive = is_interactive

    def _terminal_interactive(self) -> bool:
        if self._is_interactive is not None:
            return bool(self._is_interactive)
        try:
            return bool(sys.stdin and sys.stdin.isatty())
        except Exception:
            return False

    def _is_path_allowed(self, filepath: str) -> bool:
        if not filepath or not self.allowed_dirs:
            return False
        try:
            resolved = Path(filepath).expanduser().resolve()
        except Exception:
            return False
        for allowed in self.allowed_dirs:
            if resolved == allowed or allowed in resolved.parents:
                return True
        return False

    def decide(self, spec: ToolSpec, args: Any, origin: str = "user") -> str:
        """Return ALLOW, ASK, or DENY for the given tool spec, args, and origin."""
        if origin not in VALID_ORIGINS:
            return "DENY"

        if origin != "user":
            if spec.risk == "SAFE" and spec.name in SAFE_READ_TOOLS_FOR_NON_USER:
                return "ALLOW"
            return "DENY"

        # User origin rules:
        if spec.name in ALWAYS_ASK_DESTRUCTIVE:
            return "ASK"

        if spec.name == "manage_processes":
            action = coerce_arg(args, "action", 0, "list").strip().lower()
            if action == "kill":
                return "ASK"
            return "ALLOW"

        if spec.name in ("write_file", "create_folder"):
            return "ASK"

        if spec.name == "read_file":
            filepath = coerce_arg(args, "filepath", 0, "")
            return "ALLOW" if self._is_path_allowed(filepath) else "ASK"

        if spec.name in ("clipboard_read", "take_screenshot"):
            # Clipboard and screenshots capture data outside any directory allowlist.
            return "ASK"

        if spec.risk == "SAFE":
            return "ALLOW"

        if spec.risk in ("SENSITIVE", "WRITE"):
            return "ALLOW"

        return "ASK"

    def _format_prompt(self, spec: ToolSpec, args: Any) -> tuple[str, str]:
        if spec.name == "manage_processes":
            proc_name = coerce_arg(args, "name", 1, "").strip()
            matches = self._matching_processes(proc_name)
            match_text = ", ".join(matches) if matches else "(none)"
            return (
                "Confirm Process Kill",
                f"Allow killing exact process '{proc_name}'?\nMatching processes: {match_text}",
            )
        if spec.name == "delete_item":
            path = coerce_arg(args, "path", 0, "")
            return (
                "Confirm Delete",
                f"Allow moving to trash:\n{path}",
            )
        if spec.name == "execute":
            cmd = coerce_arg(args, "command", 0, "")
            return (
                "Confirm Command Execution",
                f"Allow executing command:\n{cmd}",
            )
        if spec.name == "system_power":
            action = coerce_arg(args, "action", 0, "")
            return (
                "Confirm System Power Action",
                f"Allow system power action: {action}",
            )
        if spec.name == "write_file":
            filepath = coerce_arg(args, "filepath", 0, "")
            return (
                "Confirm File Write",
                f"Allow writing to file:\n{filepath}",
            )
        if spec.name == "create_folder":
            path = coerce_arg(args, "path", 0, "")
            return (
                "Confirm Folder Creation",
                f"Allow creating folder:\n{path}",
            )
        if spec.name == "push_github":
            repo = coerce_arg(args, "repo", 0, "")
            filepath = coerce_arg(args, "filepath", 1, "")
            return (
                "Confirm GitHub Push",
                f"Allow pushing '{filepath}' to repository '{repo}'?",
            )
        return (
            f"Confirm {spec.name}",
            f"Allow running tool '{spec.name}' with args: {args}",
        )

    @staticmethod
    def _matching_processes(exact_name: str) -> list[str]:
        if not exact_name:
            return []
        try:
            import psutil

            target = exact_name.lower()
            matches = []
            for p in psutil.process_iter(["name"]):
                name = p.info.get("name")
                if name and name.lower() == target:
                    matches.append(name)
            return matches
        except Exception:
            return []

    def authorize(
        self, spec: ToolSpec, args: Any, origin: str = "user"
    ) -> tuple[bool, str]:
        """Evaluate policy and, if ASK, obtain explicit confirmation (fail-closed)."""
        decision = self.decide(spec, args, origin=origin)
        if decision == "ALLOW":
            return True, "Allowed"
        if decision == "DENY":
            return False, f"Tool '{spec.name}' is denied for origin '{origin}'."

        if spec.name == "manage_processes":
            action = coerce_arg(args, "action", 0, "list").strip().lower()
            proc_name = coerce_arg(args, "name", 1, "").strip()
            if action == "kill" and not proc_name:
                return False, "Denied: manage_processes kill requires an exact process name."

        title, message = self._format_prompt(spec, args)
        if self.confirm_callback is not None:
            try:
                allowed = self.confirm_callback(title, message) is True
            except Exception:
                return False, f"Denied: confirmation failed for '{spec.name}'."
            if allowed:
                return True, "Approved by user"
            return False, f"Denied by user or confirmation timeout for '{spec.name}'."

        if not self._terminal_interactive():
            return (
                False,
                f"Denied: non-interactive terminal cannot confirm '{spec.name}'.",
            )

        print(f"\n[SECURITY ALERT] {title}: {message}")
        try:
            response = input("Allow? [Y/N]: ").strip().lower()
        except EOFError:
            response = "n"
        if response in ("y", "yes"):
            return True, "Approved by terminal user"
        return False, f"Denied by user for '{spec.name}'."
