"""Outside-the-LLM permission policy for tool execution."""

from pathlib import Path, PurePosixPath, PureWindowsPath
import os
import shlex
import shutil
import sys
from typing import Any, Callable, Iterable, Optional

from tool_registry import ToolSpec, coerce_arg

VALID_ORIGINS = frozenset({"user", "reminder", "proactive", "system", "job"})
_CONTENT_PREVIEW_LIMIT = 400

SHELLS_AND_INTERPRETERS = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "fish",
        "cmd",
        "powershell",
        "pwsh",
        "python",
        "python3",
        "perl",
        "ruby",
        "node",
        "env",
    }
)


SHELLS_ONLY = frozenset({"bash", "sh", "zsh", "fish", "cmd", "powershell", "pwsh"})
INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "-p", "-command", "/c", "/k"})
SAFE_PYTHON_MODULES = frozenset({"pytest", "unittest", "mypy", "ruff", "black", "flake8"})


def check_arbitrary_code_grants(grants: Optional[Iterable[str]]) -> list[str]:
    """Return human-readable warnings for grants that execute arbitrary scripts/modules."""
    warnings: list[str] = []
    for raw_grant in grants or []:
        grant = str(raw_grant or "").strip()
        if not (grant.startswith("exec:") or grant.startswith("exec.unsafe:")):
            continue
        cmd = grant.split(":", 1)[1].strip()
        argv = _split_cmd_argv(cmd)
        if not argv:
            continue
        _, norm, _ = resolve_executable(cmd)
        if norm in ("python", "python3") or norm.startswith("python3"):
            if len(argv) >= 3 and argv[1] == "-m":
                mod = argv[2].strip()
                if mod not in SAFE_PYTHON_MODULES:
                    warnings.append(
                        f"Warning: grant '{grant}' executes arbitrary Python module '{mod}' "
                        f"(not in {sorted(SAFE_PYTHON_MODULES)})."
                    )
            elif len(argv) >= 2 and not argv[1].startswith("-"):
                warnings.append(
                    f"Warning: grant '{grant}' executes arbitrary Python script '{argv[1]}'."
                )
        elif norm == "node":
            if len(argv) >= 2 and not argv[1].startswith("-"):
                warnings.append(
                    f"Warning: grant '{grant}' executes arbitrary Node.js script '{argv[1]}'."
                )
        elif norm == "npm":
            if len(argv) >= 3 and argv[1].casefold() == "run":
                warnings.append(
                    f"Warning: grant '{grant}' executes arbitrary npm run script '{argv[2]}'."
                )
    return warnings


def _split_cmd_argv(cmd_string: str) -> list[str]:
    raw = (cmd_string or "").strip()
    if not raw:
        return []
    try:
        use_posix = os.name != "nt" and ":\\" not in raw
        return shlex.split(raw, posix=use_posix)
    except ValueError:
        return raw.split()


def resolve_executable(cmd_string: str) -> tuple[str, str, bool]:
    """Resolve first token via shutil.which, normalize basename, and flag shells/interpreters."""
    tokens = _split_cmd_argv(cmd_string)
    if not tokens:
        return "", "", False
    first = tokens[0].strip("\"'")
    resolved = shutil.which(first) or first
    # Handle both Windows and POSIX separators regardless of host OS
    if "\\" in resolved or (len(resolved) >= 2 and resolved[1] == ":"):
        base = PureWindowsPath(resolved).name
    else:
        base = PurePosixPath(resolved).name
    norm = base.casefold()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if norm.endswith(ext):
            norm = norm[: -len(ext)]
            break
    is_shell = norm in SHELLS_AND_INTERPRETERS or norm.startswith("python3")
    return resolved, norm, is_shell


def is_denied_job_interpreter(cmd_string: str) -> bool:
    """Return True if cmd_string is a shell, env-wrapped shell, or interpreter with inline-code flags."""
    argv = _split_cmd_argv(cmd_string)
    if not argv:
        return True
    _, norm, is_shell_or_interp = resolve_executable(cmd_string)
    if norm in SHELLS_ONLY:
        return True
    if is_shell_or_interp:
        for arg in argv[1:]:
            low = arg.casefold()
            if low in INLINE_CODE_FLAGS or low.startswith("--eval="):
                return True
        if norm == "env":
            for arg in argv[1:]:
                if not arg.startswith("-"):
                    _, sub_norm, sub_is_interp = resolve_executable(arg)
                    if sub_is_interp or sub_norm in SHELLS_ONLY:
                        return True
    return False


def _truncate_preview(text: Any, limit: int = _CONTENT_PREVIEW_LIMIT) -> str:
    raw = str(text or "")
    if len(raw) <= limit:
        return raw
    return raw[:limit] + f"... [truncated {len(raw) - limit} chars]"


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
        self._user_texts: list[str] = []
        self._known_contacts: set[str] = set()

    def set_turn_context(
        self,
        user_texts: Optional[Iterable[str]] = None,
        known_contacts: Optional[Iterable[str]] = None,
    ) -> None:
        self._user_texts = [str(t) for t in (user_texts or []) if t]
        self._known_contacts = {str(c).strip().lower() for c in (known_contacts or []) if c}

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

    @staticmethod
    def _path_within(filepath: str, base_dir: str) -> bool:
        if not filepath or not base_dir:
            return False
        try:
            target = Path(filepath).expanduser().resolve()
            base = Path(base_dir).expanduser().resolve()
            return target == base or base in target.parents
        except Exception:
            return False

    def _job_has_grant(self, spec: ToolSpec, args: Any, grants: Optional[Iterable[str]]) -> bool:
        grant_list = [str(g).strip() for g in (grants or []) if str(g).strip()]
        if not grant_list:
            return False

        if spec.egress in ("network", "browser"):
            if "net:none" in grant_list:
                return False
            if "net:allow" not in grant_list and f"tool:{spec.name}" not in grant_list:
                return False

        if f"tool:{spec.name}" in grant_list:
            return True

        if spec.name == "read_file":
            fp = coerce_arg(args, "filepath", 0, "")
            return any(
                self._path_within(fp, g[len("fs.read:") :])
                for g in grant_list
                if g.startswith("fs.read:")
            ) or any(
                self._path_within(fp, g[len("fs.write:") :])
                for g in grant_list
                if g.startswith("fs.write:")
            )

        if spec.mutates_files or spec.name in ("write_file", "create_folder", "delete_item"):
            key = "path" if spec.name in ("create_folder", "delete_item") else "filepath"
            fp = coerce_arg(args, key, 0, "") or coerce_arg(args, "path", 0, "")
            return any(
                self._path_within(fp, g[len("fs.write:") :])
                for g in grant_list
                if g.startswith("fs.write:")
            )

        if spec.name == "execute":
            cmd = coerce_arg(args, "command", 0, "").strip()
            cmd_argv = _split_cmd_argv(cmd)
            if not cmd_argv:
                return False
            if any(
                cmd_argv == _split_cmd_argv(g[len("exec.unsafe:") :])
                for g in grant_list
                if g.startswith("exec.unsafe:")
            ):
                return True
            if any(
                cmd_argv == _split_cmd_argv(g[len("exec:") :])
                for g in grant_list
                if g.startswith("exec:")
            ):
                _, norm, _ = resolve_executable(cmd)
                if (
                    (norm in ("python", "python3") or norm.startswith("python3"))
                    and len(cmd_argv) >= 3
                    and cmd_argv[1] == "-m"
                ):
                    mod = cmd_argv[2].strip()
                    if mod not in SAFE_PYTHON_MODULES:
                        return False
                return True
            return False

        if spec.risk == "SAFE" and "risk:safe" in grant_list:
            return True

        return False

    def decide(
        self,
        spec: ToolSpec,
        args: Any,
        origin: str = "user",
        tainted: bool = False,
        grants: Optional[Iterable[str]] = None,
    ) -> str:
        """Return ALLOW, ASK, or DENY for the given tool spec, args, origin, and taint state."""
        if origin not in VALID_ORIGINS:
            return "DENY"

        if origin == "job":
            if spec.name == "execute":
                cmd_str = coerce_arg(args, "command", 0, "")
                if is_denied_job_interpreter(cmd_str):
                    return "DENY"
            return "ALLOW" if self._job_has_grant(spec, args, grants) else "DENY"

        if origin != "user":
            if spec.risk == "SAFE" and spec.non_user_allowed:
                return "ALLOW"
            return "DENY"

        # Tainted-turn rules (after external/untrusted content was observed in this turn).
        if tainted:
            if spec.name == "execute":
                cmd_str = coerce_arg(args, "command", 0, "")
                _, _, is_shell = resolve_executable(cmd_str)
                if is_shell or spec.tainted_deny:
                    return "DENY"
            if spec.tainted_deny:
                return "DENY"
            if spec.tainted_behavior == "deny_unless_user_stated":
                source = args.get("source") if isinstance(args, dict) else None
                if source != "user_stated":
                    return "DENY"
            if spec.egress == "network":
                target_val = (
                    coerce_arg(args, "url", 0, "")
                    or coerce_arg(args, "query", 0, "")
                ).strip()
                if not target_val or not any(target_val in ut for ut in self._user_texts):
                    return "DENY"

        if spec.arg_validator is not None:
            override, _reason = spec.arg_validator(args, self)
            if override in ("ALLOW", "ASK", "DENY"):
                if tainted and override == "ALLOW" and spec.risk != "SAFE" and not spec.reads_external:
                    return "ASK"
                return override

        if spec.requires_confirm or spec.risk == "DESTRUCTIVE":
            return "ASK"

        if tainted and (spec.risk != "SAFE" or spec.egress != "none"):
            return "ASK"

        if spec.risk in ("SAFE", "SENSITIVE", "WRITE"):
            return "ALLOW"

        return "ASK"

    def _format_prompt(
        self, spec: ToolSpec, args: Any, tainted: bool = False
    ) -> tuple[str, str]:
        if spec.name == "manage_processes":
            proc_name = coerce_arg(args, "name", 1, "").strip()
            matches = self._matching_processes(proc_name)
            match_text = ", ".join(matches) if matches else "(none)"
            title = "Confirm Process Kill"
            msg = f"Allow killing exact process '{proc_name}'?\nMatching processes: {match_text}"
        elif spec.name == "delete_item":
            path = coerce_arg(args, "path", 0, "")
            title = "Confirm Delete"
            msg = f"Allow moving to trash:\n{path}"
        elif spec.name == "mail_draft":
            to = coerce_arg(args, "to", 0, "")
            subject = coerce_arg(args, "subject", 1, "")
            body = coerce_arg(args, "body", 2, "")
            flags = []
            for recip in [r.strip() for r in to.split(",") if r.strip()]:
                if tainted and recip.lower() not in self._known_contacts:
                    flags.append(f"{recip} [UNVERIFIED RECIPIENT - not in contacts/thread]")
                else:
                    flags.append(recip)
            recip_line = ", ".join(flags) if flags else to
            title = "Confirm Save Email Draft"
            msg = f"Save draft to Drafts folder (will NOT send)?\nTo: {recip_line}\nSubject: {subject}\n\n{body}"
        elif spec.name == "fetch_page":
            url = coerce_arg(args, "url", 0, "")
            title = "Confirm Fetch Page"
            msg = f"Allow fetching full URL?\n{url}"
        elif spec.name == "web_search":
            q = coerce_arg(args, "query", 0, "")
            title = "Confirm Web Search"
            msg = f"Allow web search?\nQuery: {q}"
        elif spec.name == "research_add_topic":
            topic = coerce_arg(args, "topic", 0, "")
            sources = args.get("sources", []) if isinstance(args, dict) else coerce_arg(args, "sources", 1, "")
            schedule = coerce_arg(args, "schedule", 2, "")
            title = "Confirm Add Research Topic"
            msg = f"Add research topic '{topic}'?\nSources: {sources}\nSchedule: {schedule or 'manual'}"
        elif spec.name == "execute":
            raw_cmd = coerce_arg(args, "command", 0, "")
            resolved_exe, _, _ = resolve_executable(raw_cmd)
            cmd = _truncate_preview(raw_cmd)
            title = "Confirm Command Execution"
            msg = f"Allow executing command:\n{cmd}\nResolved executable: {resolved_exe}"
        elif spec.name == "system_power":
            action = coerce_arg(args, "action", 0, "")
            title = "Confirm System Power Action"
            msg = f"Allow system power action: {action}"
        elif spec.name == "write_file":
            filepath = coerce_arg(args, "filepath", 0, "")
            content = _truncate_preview(coerce_arg(args, "content", 1, ""))
            title = "Confirm File Write"
            msg = f"Allow writing to file:\n{filepath}\n\nContent preview:\n{content}"
        elif spec.name == "create_folder":
            path = coerce_arg(args, "path", 0, "")
            title = "Confirm Folder Creation"
            msg = f"Allow creating folder:\n{path}"
        elif spec.name == "push_github":
            repo = coerce_arg(args, "repo", 0, "")
            filepath = coerce_arg(args, "filepath", 1, "")
            content = _truncate_preview(coerce_arg(args, "content", 2, ""))
            title = "Confirm GitHub Push"
            msg = (
                f"Allow pushing '{filepath}' to repository '{repo}'?\n\n"
                f"Content preview:\n{content}"
            )
        else:
            title = f"Confirm {spec.name}"
            msg = f"Allow running tool '{spec.name}' with args: {args}"

        if tainted:
            msg = f"Warning: this action follows untrusted content.\n\n{msg}"
        return title, msg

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
        self,
        spec: ToolSpec,
        args: Any,
        origin: str = "user",
        tainted: bool = False,
        grants: Optional[Iterable[str]] = None,
    ) -> tuple[bool, str]:
        """Evaluate policy and, if ASK, obtain explicit confirmation (fail-closed)."""
        decision = self.decide(spec, args, origin=origin, tainted=tainted, grants=grants)
        if decision == "ALLOW":
            return True, "Allowed"
        if decision == "DENY":
            suffix = " (tainted turn)" if tainted else ""
            return False, f"Tool '{spec.name}' is denied for origin '{origin}'{suffix}."

        if spec.arg_validator is not None:
            override, reason = spec.arg_validator(args, self)
            if override == "DENY":
                return False, reason

        title, message = self._format_prompt(spec, args, tainted=tainted)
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
