# FurinaOS Security Model

## Core Principles

1. **Outside-the-LLM Policy**: `PermissionPolicy` evaluates `ALLOW`, `ASK`, or `DENY` using declarative `ToolSpec` metadata (`risk`, `reads_external`, `egress`, `requires_confirm`, `non_user_allowed`, `tainted_deny`, `tainted_behavior`, `arg_validator`) rather than trusting model output.
2. **Per-Turn Taint Tracking**: Any tool with `reads_external=True` returns `TrustLevel.UNTRUSTED` and marks the current `route_and_execute` turn **tainted**. Once a turn is tainted:
   - High-risk exfiltration/execution primitives (`open_url`, `push_github`, `execute`) are **DENY**ed outright.
   - Model-initiated `remember` (`source != "user_stated"`) is **DENY**ed outright.
   - Every remaining non-read tool (`risk != "SAFE"` or `egress != "none"`) is escalated to **ASK** with a warning that *"this action follows untrusted content"*.
3. **Schema Validation**: Every tool call is validated against its JSON Schema before dispatch. Pipe-delimited string arguments and wrong types are rejected.
4. **Egress-Only PII Redaction**: User prompts are passed unredacted to local providers (`is_local=True`). PII redaction is applied at egress: logs, stored history, and any provider flagged `is_local=False`.

## Tool Security Matrix

| Tool | Risk | Reads External | Egress | Untainted (user) | Tainted Turn (user) | Non-User Origin |
| --- | --- | --- | --- | --- | --- | --- |
| `web_search` | `SAFE` | Yes | `network` | `ALLOW` | `ASK` (network egress) | `ALLOW` |
| `get_system_metrics` | `SAFE` | No | `none` | `ALLOW` | `ALLOW` | `ALLOW` |
| `weather` | `SAFE` | Yes | `network` | `ALLOW` | `ASK` (network egress) | `ALLOW` |
| `read_file` | `SENSITIVE` | Yes | `none` | `ALLOW` in `allowed_dirs`, else `ASK` | `ALLOW` in `allowed_dirs`, else `ASK` | `DENY` |
| `write_file` | `WRITE` | No | `none` | `ASK` (shows content preview) | `ASK` (tainted warning + preview) | `DENY` |
| `execute` | `DESTRUCTIVE` | No | `none` | `ASK` (shows command) | `DENY` | `DENY` |
| `open_url` | `WRITE` | No | `browser` | `ALLOW` | `DENY` | `DENY` |
| `clipboard_read` | `SENSITIVE` | Yes | `none` | `ASK` | `ASK` (tainted warning) | `DENY` |
| `clipboard_write` | `WRITE` | No | `clipboard` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `remember` | `WRITE` | No | `none` | `ALLOW` (`source=model_inferred`) | `DENY` unless `source=user_stated` | `DENY` |
| `recall` | `SAFE` | No | `none` | `ALLOW` | `ALLOW` | `ALLOW` |
| `set_reminder` | `WRITE` | No | `none` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `list_reminders` | `SAFE` | No | `none` | `ALLOW` | `ALLOW` | `ALLOW` |
| `cancel_reminder` | `WRITE` | No | `none` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `media_control` | `WRITE` | No | `none` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `take_screenshot` | `SENSITIVE` | No | `none` | `ASK` | `ASK` (tainted warning) | `DENY` |
| `network_scan` | `SENSITIVE` | No | `none` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `manage_processes` | `DESTRUCTIVE` | No | `none` | `list` -> `ALLOW`; `kill` -> `ASK` | `list` -> `ASK`; `kill` -> `ASK` | `DENY` |
| `system_power` | `DESTRUCTIVE` | No | `none` | `ASK` | `ASK` (tainted warning) | `DENY` |
| `create_folder` | `WRITE` | No | `none` | `ASK` | `ASK` (tainted warning) | `DENY` |
| `delete_item` | `DESTRUCTIVE` | No | `none` | `ASK` | `ASK` (tainted warning) | `DENY` |
| `spotify_play` | `WRITE` | No | `none` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `post_linkedin` | `WRITE` | No | `browser` | `ALLOW` | `ASK` (tainted warning) | `DENY` |
| `watch_youtube` | `SAFE` | Yes | `network` | `ALLOW` | `ASK` (network egress) | `DENY` |
| `push_github` | `DESTRUCTIVE` | No | `network` | `ASK` (shows content preview) | `DENY` | `DENY` |
