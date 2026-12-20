# FurinaOS Capability Status

Status legend: `implemented` | `partially implemented` | `planned`

| Capability | Status | Verification Scope | Notes |
| --- | --- | --- | --- |
| Core daemon & per-user token auth (WP1) | implemented | Real daemon HTTP/NDJSON | Per-user hashed tokens in `tokens.json`, per-turn event routing, `GET /events`, atomic `DaemonLock`, 1 MB body cap, confirmation ownership, lock-held confirmation wait |
| Memory continuity & safe re-embedding (WP2) | implemented | Real ChromaDB + CLI | Legacy `furina_user_memory` / `furina_long_term_memory` idempotent migration (`migrated_from`), `open_for_reembed`, crash-safe `__new` swap, `embeddings.provider: auto`, `local_hash` recall@3 = `0.700` (`21/30` on `tests/eval/recall_set.json`) |
| Single unified runtime & streaming (WP3, R2-5) | implemented | Real daemon + `/status` + `/chat` | `orchestrator.py` reduced to deprecated `CoreRuntime` shim, `KnowledgeIndexer(collection=..., kb_dir=...)` fixed, `GET /status` + `system_warning` events, real provider streaming + `SentenceStreamer` |
| Egress gate, data-class routing & trusted LAN (WP4, R2-8) | implemented | Socket-spy + provider tests | `EgressSession`, loopback + `network.trusted_hosts` (hostnames/CIDRs) allowed offline and `is_local=True`, `routing.local_only` / `allow_remote`, AST import guard |
| Job runtime & diff approval flow (WP5, R2-1, R2-2, R3-2, R3-3) | implemented | Real daemon + subprocess worker | `JobService` (`BEGIN IMMEDIATE` claim, concurrency limit, cron/interval, idempotent-only recovery), `LocalCodingAdapter` in worker, `job_update` emitted before `waiting_approval` DB transition, `POST /jobs/<id>/approve\|reject`, truthful `tests_started`/`tests_passed`/`exit_code`/`test_output` |
| Coding agent & sandbox confinement (WP6, R2-4, R3-1) | implemented | Real sandbox + CI runners | `(net_enforced, fs_confined)` reporting; Linux `bwrap`, macOS `sandbox-exec`, and Docker (`python:3.12-slim`) verified in CI; Podman untested in CI; Windows `native` has no OS confinement (`strict` refuses) |
| `execute` path & exec policy rework (WP7, R2-3, R3-5) | implemented | `PermissionPolicy` + daemon + CLI | Exact full-argv `exec:` grant; shells/inline-code flags `DENY`ed on `job` & tainted turns; `exec.unsafe:` required for non-allowlisted `python -m` modules; `POST /jobs` & `furinaos job add` warn on arbitrary-code grants; `from_model=True` requires `ASK` |
| Audit log & pre-mutation undo (R2-7, R3-4, WP-A8) | implemented | `ToolRegistry.dispatch` + CLI | Centralized at `ToolRegistry.dispatch` (`mutates_files`), SHA-256 hash chain + per-user HMAC + `audit.head` (`AuditLogger.verify()`, `furinaos audit verify`), pre-mutation snapshots in `<user_root>/undo/<id>`, `furinaos undo <id>` |
| End-to-end taint regression guard (WP8, WP-A6, WP-A7) | implemented | Real `CoreRuntime.run_turn` | `tests/test_wp8_regression_guard.py` + `tests/test_stage5f_hostile_content.py` (6 channels) + `tests/test_wp_a6_tainted_egress.py` verify `open_url`, `remember`, `execute`, and unprompted `fetch_page`/`web_search` are `DENY`ed |
| Stage 5A: MCP client | skipped | — | Skipped per user request |
| Stage 5B: Web reader (`fetch_page`, WP-A1, WP-A2) | implemented | Real daemon + local HTTP + offline cache | `core/web_reader.py`: `EgressGate.safe_get` SSRF defense, 512 KB cap, content-type check, `core/sanitize.py` HTMLParser + NFKC/Cf stripping, per-user `web_cache.db`, `reads_external=True` tainting |
| Stage 5C: Unified local index (`search_everything`, WP-A3) | implemented | Real daemon + `index_sync` job + FTS5/RRF | `core/unified_index.py`: BM25 OR/prefix + vector RRF, `since`/source filters, extended secret denylist; `recall@3 = 1.000` (`30/30` on `tests/eval/index_recall_set.json`) |
| Stage 5D: Email & calendar, read-only (WP-A4) | implemented | Real daemon + UID IMAP/ICS stubs + socket spy | `core/mail_calendar.py`: incremental `UIDVALIDITY`/`last_uid` sync, `BODY.PEEK[]`, TLS-by-default, `\Seen` flag, spoof/auth check, `IMAP APPEND` drafts, keyring credentials, `contacts_lookup` `reads_external=True` |
| Stage 5E: Research agent (`research`, `research_digest`, WP-A5, WP-A9) | implemented | Real daemon + RSS stub + offline digest | `core/research.py`: `safe_get` + `robots.txt` + per-source isolation, `skipped_offline`, `source=news` indexing, `research_topics`/`research_add_topic`, `core/summarize.py` map-reduce |
| Stage 6–8: Model router, voice v2, vision, computer use | planned | — | Not started |

## Test Counts & Known Gaps

- **Local Windows (Python 3.12, all libs)**: `151 passed, 3 skipped` (`pytest -q`). Named skips: `test_r3_1_linux_bwrap_runs_real_pytest_and_blocks_secrets_and_network`, `test_r3_1_macos_sandbox_exec_runs_real_pytest`, `test_r3_1_docker_backend_runs_real_pytest` (Docker daemon not running).
- **GitHub Actions CI**: Matrix across `ubuntu-latest`, `windows-latest`, `macos-latest` (Python 3.11/3.12), plus `core-smoke` (`requirements.txt`-only clean venv + `pip check` + daemon-boot smoke test), `docker-sandbox-smoke`, and `test-voice-optional`:
  - `ubuntu-latest` (3.11/3.12): passes `test_r3_1_linux_bwrap_runs_real_pytest_and_blocks_secrets_and_network`; skips `test_r3_1_macos_sandbox_exec_runs_real_pytest`, `test_r3_1_docker_backend_runs_real_pytest` (covered by `docker-sandbox-smoke`), and the 2 `send2trash` tests in `tests/test_policy.py` (`requirements-gui.txt`).
  - `macos-latest` (3.11/3.12): passes `test_r3_1_macos_sandbox_exec_runs_real_pytest`; skips `test_r3_1_linux_bwrap_runs_real_pytest_and_blocks_secrets_and_network`, `test_r3_1_docker_backend_runs_real_pytest`, and the 2 `send2trash` tests in `tests/test_policy.py`.
  - `windows-latest` (3.11/3.12): skips `test_r3_1_linux_bwrap_runs_real_pytest_and_blocks_secrets_and_network`, `test_r3_1_macos_sandbox_exec_runs_real_pytest`, `test_r3_1_docker_backend_runs_real_pytest` (Windows containers cannot run `python:3.12-slim`), and the 2 `send2trash` tests in `tests/test_policy.py`.
  - `docker-sandbox-smoke` (`ubuntu-latest`): passes `test_r3_1_docker_backend_runs_real_pytest` (`python -B -m unittest` inside `python:3.12-slim`).
- **Known Gaps**:
  - `sandbox.backend: podman` is implemented but untested in CI.
  - On Windows without Linux-container `docker` or `podman` (`sandbox.backend: native`), OS-level filesystem and network confinement (`net_enforced`, `fs_confined`) are `False`; `sandbox.mode: strict` intentionally refuses unsandboxed runs.
  - `orchestrator.py` remains as a deprecated compatibility shim delegating to `CoreRuntime` for legacy callers.
  - **Migration note (R3-5)**: Existing background jobs with `exec:python -m <module>` grants outside `{pytest, unittest, mypy, ruff, black, flake8}` are now denied unless updated to `exec.unsafe:python -m <module>`.
