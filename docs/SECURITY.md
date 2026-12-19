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

## API

- **Per-User Bearer Tokens**: Tokens are generated with `secrets.token_urlsafe(32)`, stored only as SHA-256 hashes in `<data_dir>/tokens.json`, and verified with `secrets.compare_digest`. Create a user token with `furinaos user add <id>` (printed once; pass `--admin` for an optional admin token).
- **Identity Derivation**: For standard user tokens (`role="user"`), the acting `user_id` is derived strictly from the token; `X-Furina-User` headers and `user_id` query/body parameters are ignored. Only `role="admin"` tokens may act on behalf of another `user_id`.
- **Event Isolation**: `POST /chat` streams only the caller's turn events via the per-call `event_callback` (including `confirmation_request` and `confirmation_timeout`). `GET /events` streams only `reminder_due` and `job_update` events filtered to the authenticated user.
- **Confirmation Ownership**: `POST /confirmations/<id>` verifies the answering token belongs to the user who initiated the confirmation request (or an admin token), returning `403 Forbidden` otherwise.
- **Endpoint Hardening**:
  - `POST /chat` forces `origin="user"` regardless of client input.
  - `POST /history/export` ignores client-supplied paths and writes only to `<user_root>/exports/<timestamp>.json`.
  - Request bodies are capped at 1 MB (`413 Payload Too Large` above limit), and unhandled errors return generic messages to clients while logging details server-side.
  - `DaemonLock` acquires `<data_dir>/daemon.lock` atomically with `os.open(..., os.O_CREAT | os.O_EXCL)` and validates `psutil.Process(pid).create_time()` to handle PID reuse.
  - On Windows, file permissions (`0600`) are not enforced by `os.chmod`; a warning is logged and `keyring` storage is preferred when available.

## Egress, Sandbox & Executable Resolution

- **Centralized Egress Gate**: All outbound HTTP, search, transcript, and model download calls route through `core/egress.py` (`EgressSession` / `build_egress_session`) and `providers/_http.py`. Loopback hosts and explicit `network.trusted_hosts` (hostnames/CIDRs) are allowed offline and treated as `is_local=True`; all other hosts raise `EgressBlockedError` under `network.mode=offline`.
- **Data-Class Routing**: `routing.local_only` (`[email, project, memory]`) blocks non-local providers when the turn context includes a local-only class unless explicitly listed in `routing.allow_remote`.
- **Sandbox (`core/sandbox.py`)**: Subprocess test/maintenance runs scrub environment variables (allowlist only, `HOME`/`TEMP` inside worktree), enforce output caps and `psutil` process-tree kills, and report `(net_enforced, fs_confined)`. `sandbox.backend` supports `native` (`bwrap` on Linux, `sandbox-exec` on macOS) or `docker`/`podman` (recommended on Windows). `sandbox.mode=strict` refuses execution unless both `net_enforced` and `fs_confined` are true.
- **`execute` Resolution**: Replaces name-based blocklists with `shutil.which` + normalized basename resolution (`strip .exe`, case-fold). Shells are **DENY**ed on tainted turns and `job` origin; interpreters are **DENY**ed on tainted turns and on `job` origin when invoked with inline-code flags (`-c`, `-e`, `--eval`, `-p`, `-Command`, `/c`, `/k`), `env <shell/interp>`, or without an exact full-argv `exec:` grant; untainted user turns **ASK** with the resolved path shown.
- **Audit Log & Undo**: Every tool `ALLOW`/`ASK`/`DENY` decision is appended to per-user `<user_root>/audit.jsonl` (with redacted args + SHA-256 hash, turn ID, origin, taint state, and approver), exposed via `GET /audit` and `furinaos audit tail`. Pre-mutation snapshots are saved to `<user_root>/undo/<id>` before `write_file`, `delete_item`, and coding-agent writes (`furinaos undo <id>`).
