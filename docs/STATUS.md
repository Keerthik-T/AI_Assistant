# FurinaOS Capability Status

Status legend: `implemented` | `partially implemented` | `planned`

| Capability | Status | Verification Scope | Notes |
| --- | --- | --- | --- |
| Core daemon & per-user token auth (WP1) | implemented | Real daemon HTTP/NDJSON | Per-user hashed tokens in `tokens.json`, per-turn event routing, `GET /events`, atomic `DaemonLock`, 1 MB body cap, confirmation ownership, lock-held confirmation wait |
| Memory continuity & safe re-embedding (WP2) | implemented | Real ChromaDB + CLI | Legacy `furina_user_memory` / `furina_long_term_memory` idempotent migration (`migrated_from`), `open_for_reembed`, crash-safe `__new` swap, `embeddings.provider: auto`, `local_hash` recall@3 = `0.700` (`21/30` on `tests/eval/recall_set.json`) |
| Single unified runtime & streaming (WP3, R2-5) | implemented | Real daemon + `/status` + `/chat` | `orchestrator.py` reduced to deprecated `CoreRuntime` shim, `KnowledgeIndexer(collection=..., kb_dir=...)` fixed, `GET /status` + `system_warning` events, real provider streaming + `SentenceStreamer` |
| Egress gate, data-class routing & trusted LAN (WP4, R2-8) | implemented | Socket-spy + provider tests | `EgressSession`, loopback + `network.trusted_hosts` (hostnames/CIDRs) allowed offline and `is_local=True`, `routing.local_only` / `allow_remote`, AST import guard |
| Job runtime & diff approval flow (WP5, R2-1, R2-2) | implemented | Real daemon + subprocess worker | `JobService` (`BEGIN IMMEDIATE` claim, concurrency limit, cron/interval, idempotent-only recovery), `LocalCodingAdapter` in worker, `waiting_approval`, `POST /jobs/<id>/approve\|reject`, `furinaos job approve\|reject` |
| Coding agent & sandbox confinement (WP6, R2-4) | implemented | Real sandbox + worker | `(net_enforced, fs_confined)` reporting, Linux `bwrap` / macOS `sandbox-exec` / `docker`\|`podman` container backend, `strict` refuses unless both `net_enforced` & `fs_confined`, `pathspec` declared in `requirements.txt` + secret denylist |
| `execute` path & exec policy rework (WP7, R2-3) | implemented | `PermissionPolicy` tests | Exact full-argv `exec:` grant for `job` origin; shells and inline-code flags (`-c`, `-e`, `--eval`, `-p`, `-Command`, `/c`, `/k`, `env <shell>`) `DENY`ed on `job` origin and tainted user turns; `python -m pytest -q` / `node --test` / `npm test` `ALLOW`ed with exact grant |
| Audit log & pre-mutation undo (R2-7) | implemented | Real daemon + `CoreRuntime` + CLI | Append-only per-user `audit.jsonl`, `GET /audit`, `furinaos audit tail`, pre-write/delete snapshots in `<user_root>/undo/<id>`, `furinaos undo <id>` |
| End-to-end taint regression guard (WP8) | implemented | Real `CoreRuntime.run_turn` | `tests/test_wp8_regression_guard.py` verifies `open_url`, `remember`, and `execute` are blocked after injected tool output |
| Stage 5: MCP client, read-only email sync, research digests | planned | — | Not started; ready once Round 2 CI is verified |
| Stage 6–8: Model router, voice v2, vision, computer use | planned | — | Not started |

## Test Counts & Known Gaps

- **Local Windows (Python 3.12, all libs)**: `147 passed, 0 failed, 0 skipped` (`pytest -q`).
- **GitHub Actions CI**: Matrix across `ubuntu-latest`, `windows-latest`, `macos-latest` (Python 3.11/3.12), plus `core-smoke` (`requirements.txt`-only clean venv + `pip check` + daemon-boot smoke test) and `test-voice-optional`.
  - On `ubuntu-latest` / `macos-latest` core-only runs, the 2 `send2trash` tests in `tests/test_policy.py` skip via `pytest.importorskip("send2trash")` (`requirements-gui.txt`).
- **Known Gaps**:
  - On Windows without `docker` or `podman` (`sandbox.backend: native`), OS-level filesystem and network confinement (`net_enforced`, `fs_confined`) are `False`; `sandbox.mode: strict` intentionally refuses unsandboxed runs unless `sandbox.backend` is `docker` or `podman`.
  - `orchestrator.py` remains as a deprecated compatibility shim delegating to `CoreRuntime` for legacy callers.
