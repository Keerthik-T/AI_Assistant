# FurinaOS Capability Status

Status legend: `implemented` | `partially implemented` | `planned`

| Capability | Status | Notes |
| --- | --- | --- |
| Core daemon & per-user token auth (WP1) | implemented | Per-user hashed tokens in `tokens.json`, per-turn event routing, `GET /events`, atomic `DaemonLock`, 1 MB body cap, confirmation ownership, lock-held confirmation wait |
| Memory continuity & safe re-embedding (WP2) | implemented | Legacy `furina_user_memory` / `furina_long_term_memory` idempotent migration (`migrated_from`), `MemoryManager.open_for_reembed`, crash-safe `__new` swap, `embeddings.provider: auto` with offline fallback, `furinaos re-embed --user/--all-users`, `local_hash` recall@3 = 0.700 (21/30) on `tests/eval/recall_set.json` |
| Single unified runtime & streaming (WP3) | implemented | `orchestrator.py` reduced to deprecated `CoreRuntime` shim, daemon owns reminders/proactive/indexing, `ui_desktop.py` & `run_terminal.py` use `api_client` + `/events`, `paths.py` legacy helpers removed, real provider streaming + `SentenceStreamer` |
| Egress gate & data-class routing (WP4) | implemented | `EgressSession` / `build_egress_session` in `core/egress.py` + `providers/_http.py`, loopback allowed offline / non-loopback blocked, `routing.local_only` & `routing.allow_remote` enforced in `LLMEngine.chat`, AST import guard passing |
| Job runtime & scheduler (WP5) | implemented | `JobService` atomic `BEGIN IMMEDIATE` claiming, max concurrency, interval/cron scheduling, per-job log files (`stdout.log`/`stderr.log`), process-tree kill on timeout, `reminder`/`maintenance`/`coding`/`index_project`/`noop` workers, `/jobs` API + `furinaos job` CLI, `exec:` grant check, idempotent-only recovery |
| Coding agent & sandbox (WP6) | implemented | `core/sandbox.py` (`sandbox.mode: strict|confirm|off`, scrubbed env, psutil tree-kill, output cap, OS `net=none`), worktree-confined `run_coding_job` with commit + `diff.patch` + diff approval gate, sensitive-write confirmation (`conftest.py`, etc.), `list`/`search`/`apply_patch`/`run_tests`/`done`, `furinaos job cleanup --older-than 7d`, `pathspec` gitignore + secret denylist |
| `execute` path resolution (WP7) | implemented | `resolve_executable()` via `shutil.which` + normalized basename (`.exe` stripped, case-folded); shells/interpreters (`bash`, `sh`, `zsh`, `fish`, `cmd`, `powershell`, `pwsh`, `python`, `perl`, `ruby`, `node`, `env`) **DENY**ed on tainted turns & `job` origin, **ASK** with resolved path otherwise |
| End-to-end taint regression guard (WP8) | implemented | `tests/test_wp8_regression_guard.py` verifies `open_url`, `remember`, and `execute` are blocked after injected tool output through real `CoreRuntime.run_turn` |
| Stage 5: MCP client, read-only email sync, research digests | planned | Ready to begin (all WP1–WP8 gates passing) |
| Stage 6: Camera / export / persona v2 | planned | Not started |

## Test Counts & Known Gaps

- **Full Suite (`pytest -q`)**: `128 passed, 0 failed, 0 skipped` (Windows, Python 3.12).
- **`local_hash` Recall@3 Baseline**: `0.700` (`21/30` on `tests/eval/recall_set.json`).
- **Known Gaps**:
  - Windows has no reliable OS-level `net=none` enforcement for child subprocesses; under `sandbox.mode: strict`, `run_sandboxed(..., net="none")` refuses unsandboxed execution on Windows (use `sandbox.mode: confirm` or `off` when explicit user approval is desired).
  - `orchestrator.py` remains as a small deprecated compatibility shim delegating to `CoreRuntime` for legacy callers.
