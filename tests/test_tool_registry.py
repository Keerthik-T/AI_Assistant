from tool_registry import coerce_arg
from tools import build_tool_registry


OLD_TOOL_NAMES_AND_ALIASES = {
    "web_search",
    "metrics",
    "get_system_metrics",
    "weather",
    "read_file",
    "write_file",
    "push_github",
    "media",
    "media_control",
    "screenshot",
    "take_screenshot",
    "network",
    "network_scan",
    "process",
    "manage_processes",
    "power",
    "system_power",
    "create_folder",
    "delete_item",
    "spotify",
    "spotify_play",
    "linkedin",
    "post_linkedin",
    "youtube",
    "watch_youtube",
    "clipboard_read",
    "clipboard_write",
    "open_url",
    "remember",
    "recall",
    "set_reminder",
    "list_reminders",
    "cancel_reminder",
    "execute",
}


class FakeTools:
    def __getattr__(self, name):
        return lambda *args, **kwargs: f"called:{name}:{args}"


def test_registry_preserves_every_old_name_and_alias():
    registry = build_tool_registry(FakeTools())
    assert OLD_TOOL_NAMES_AND_ALIASES.issubset(registry.all_names_and_aliases())
    for name in OLD_TOOL_NAMES_AND_ALIASES:
        assert registry.resolve(name) is not None


def test_registry_unknown_tool_returns_error():
    registry = build_tool_registry(FakeTools())
    route, output = registry.dispatch("nonexistent_tool", {})
    assert route == "chat"
    assert "Unknown tool" in output


def test_registry_prompt_menu_lists_all_registered_tools():
    registry = build_tool_registry(FakeTools())
    menu = registry.prompt_menu()
    menu_names = [
        line.split(":", 1)[0].removeprefix("- ").strip()
        for line in menu.splitlines()
        if line.startswith("- ")
    ]
    assert menu_names == [spec.name for spec in registry.all_specs()]


def test_coerce_arg_dict_list_and_pipe_string():
    assert coerce_arg({"filepath": "a.txt", "content": "hi"}, "filepath", 0) == "a.txt"
    assert coerce_arg({"filepath": "a.txt", "content": "hi"}, "content", 1) == "hi"
    assert coerce_arg({"only": "val"}, "query", 0) == "val"
    assert coerce_arg(["first", "second"], "filepath", 0) == "first"
    assert coerce_arg(["first", "second"], "content", 1) == "second"
    assert coerce_arg("first | second", "filepath", 0) == "first"
    assert coerce_arg("first | second", "content", 1) == "second"
    assert coerce_arg("only_one", "missing", 1, "fallback") == "fallback"
