<p align="center">
  <img src="assets/banner.svg" alt="FurinaOS local-first personal AI companion platform banner" width="100%"/>
</p>

<p align="center">
  <strong>Local-first, policy-gated personal AI companion platform.</strong><br/>
  <em>Lady Furina is the default persona — the runtime underneath is yours to shape.</em>
</p>

<p align="center">
  <a href="https://github.com/Keerthik-T/AI_Assistant/actions/workflows/ci.yml"><img src="https://github.com/Keerthik-T/AI_Assistant/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"/></a>
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white" alt="Python 3.11 and 3.12"/>
  <img src="https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-1e3a8a" alt="Supported platforms: Linux, macOS, Windows"/>
  <a href="docs/index.html"><img src="https://img.shields.io/badge/docs-offline%20landing%20page-0ea5e9" alt="Offline interactive landing page"/></a>
</p>

---

## Table of Contents

- [What is FurinaOS?](#what-is-furinaos)
- [Feature Status Board](#-feature-status-board)
- [Choose Your Path](#-choose-your-path)
- [Quick Start](#-quick-start)
- [Illustrative Demo Transcript](#-illustrative-demo-transcript)
- [Architecture](#-architecture)
- [How She Stays Safe](#-how-she-stays-safe)
- [Personas](#-personas)
- [Offline and Privacy](#-offline-and-privacy)
- [Roadmap](#-roadmap)
- [FAQ](#-faq)
- [Contributing, Testing & License](#-contributing-testing--license)

---

## What is FurinaOS?

FurinaOS is a local-first daemon and multi-user AI companion platform built around a single runtime (`CoreRuntime`).
It separates personality from privilege: persona packs define voice, tone, and style, while an outside-the-LLM policy engine gates every tool call.
Untrusted inputs (web pages, emails, research feeds) taint the active turn so injected instructions cannot trigger outbound URLs, memory writes, or shell execution.
Background coding, indexing, mail, and research jobs run in isolated workers with per-job capability grants, sandbox confinement, and diff approval.
Every tool decision is recorded in a SHA-256 hash-chained per-user audit log with pre-mutation file snapshots for one-command undo.

> "Welcome to my grand stage! Do take a seat—though I must warn you, every line I speak is backed by a strict tribunal of permissions, sandboxes, and hash-chained receipts. Applause is optional; keeping your secrets local is mandatory." — *Lady Furina (default persona)*

---

## 📊 Feature Status Board

*Generated directly from [docs/STATUS.md](docs/STATUS.md). Status words match `STATUS.md` exactly: `implemented`, `partially implemented`, `planned` (Stage 5A MCP is `skipped` per project scope).*

| Capability | Status | Verified on |
| --- | --- | --- |
| Core daemon & per-user token auth (WP1) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (real HTTP/NDJSON) |
| Memory continuity & safe re-embedding (WP2) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (ChromaDB + CLI) |
| Single unified runtime & streaming (WP3, R2-5) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (`/status` + `/chat`) |
| Egress gate, data-class routing & trusted LAN (WP4, R2-8) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (socket-spy) |
| Job runtime & diff approval flow (WP5, R2-1..R3-3) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (real daemon + worker) |
| Coding agent & sandbox confinement (WP6, R2-4, R3-1) | ![implemented](assets/status-implemented.svg) `implemented` | Linux `bwrap`, macOS `sandbox-exec`, Docker CI (`podman` untested) |
| `execute` path & exec policy rework (WP7, R2-3, R3-5) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (`PermissionPolicy` + CLI) |
| Audit log & pre-mutation undo (R2-7, R3-4) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (`ToolRegistry.dispatch` + CLI) |
| End-to-end taint regression guard (WP8) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (`CoreRuntime.run_turn`) |
| Stage 5B: Web reader (`fetch_page`) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (local HTTP + offline cache) |
| Stage 5C: Unified local index (`search_everything`) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (SQLite FTS5 + `index_sync`) |
| Stage 5D: Email & calendar, read-only | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (IMAP/ICS stubs + socket spy) |
| Stage 5E: Research agent (`research`, `research_digest`) | ![implemented](assets/status-implemented.svg) `implemented` | Linux, macOS, Windows CI (RSS stub + offline digest) |
| Stage 6–8: Model router, voice v2, vision, computer use | ![planned](assets/status-planned.svg) `planned` | Not started |

---

## 🧭 Choose Your Path

*Pick the curtain that matches your setup—every command below is verified against the CLI.*

<details>
<summary><strong>I just want to chat (text only)</strong></summary>

1. Install core dependencies from `requirements.txt`.
2. Start a local [Ollama](https://ollama.com) instance (or configure an OpenAI-compatible endpoint in `config.yaml`).
3. Start the daemon, create a per-user token, and launch the terminal client:

<!-- verify -->
```bash
python furinaos.py serve --host 127.0.0.1 --port 8765
python furinaos.py user add alice
```

Then run `python run_terminal.py` in a second terminal and enter your token when prompted.

</details>

<details>
<summary><strong>I want voice (STT + TTS + optional desktop orb)</strong></summary>

1. Install core dependencies plus optional voice/GUI dependencies (`requirements-voice.txt`, and `requirements-gui.txt` for the desktop orb).
2. Explicitly download local voice/embedder models (never downloaded silently at boot):

<!-- verify -->
```bash
python furinaos.py fetch-models --yes
python furinaos.py serve
```

3. Launch `python ui_desktop.py` for the desktop orb or `python run_terminal.py` for terminal interaction.

</details>

<details>
<summary><strong>I want it fully offline</strong></summary>

1. Set `network.mode: offline` in `config.yaml` (and optionally add LAN GPU hosts to `network.trusted_hosts`).
2. Pre-fetch models while online, or use the built-in `local_hash` embedder (`embeddings.provider: auto`).
3. Re-embed existing memories if you change embedding models, then start the daemon:

<!-- verify -->
```bash
python furinaos.py re-embed --user alice
python furinaos.py serve
```

Cached web pages (`fetch_page`), local notes/files/mail (`search_everything`), synced unread mail (`mail_summarize_inbox`), and stored research digests (`research_digest`) all work with `network.mode: offline`.

</details>

<details>
<summary><strong>I want coding/project agents</strong></summary>

1. Register a git repository and queue a coding or maintenance job with explicit grants:

<!-- verify -->
```bash
python furinaos.py project add . --name myproj --test-cmd "python -m pytest -q"
python furinaos.py job add --kind coding --user alice --params '{"project_name":"myproj","task":"Fix bug"}' --grant "risk:safe"
python furinaos.py job list --user alice
```

2. Inspect the diff via `GET /events` or `furinaos job show`, then approve or reject:

<!-- verify -->
```bash
python furinaos.py job approve JOB_ID --user alice
python furinaos.py job reject JOB_ID --user alice
```

</details>

<details>
<summary><strong>I want to build personas or tools</strong></summary>

- **Personas**: Create a folder under `personas/<id>/` with `persona.yaml` and `prompt.md`. See [Personas](#-personas) for the schema and forbidden keys.
- **Tools**: Register a `ToolSpec` in [tools.py](tools.py) with explicit `risk`, `reads_external`, `egress`, `requires_confirm`, and `mutates_files` flags—`ToolRegistry.dispatch` handles policy, audit logging, and undo snapshots automatically.

</details>

---

## ⚡ Quick Start

<details open>
<summary><strong>Windows (PowerShell)</strong></summary>

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

<!-- verify -->
```powershell
python furinaos.py serve --host 127.0.0.1 --port 8765
python furinaos.py user add alice
```

Send your first chat request in another PowerShell window (replace `<TOKEN>` with the printed token):

```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8765/chat" `
  -Headers @{ Authorization = "Bearer <TOKEN>" } `
  -ContentType "application/json" `
  -Body '{"message":"Hello!"}'
```

</details>

<details>
<summary><strong>Linux (bash)</strong></summary>

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Optional for strict coding-job sandboxing on Linux:
sudo apt-get install -y bubblewrap
```

<!-- verify -->
```bash
python furinaos.py serve --host 127.0.0.1 --port 8765
python furinaos.py user add alice
```

```bash
curl -N -X POST http://127.0.0.1:8765/chat \
  -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"message":"Hello!"}'
```

</details>

<details>
<summary><strong>macOS (zsh / bash)</strong></summary>

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

<!-- verify -->
```bash
python furinaos.py serve --host 127.0.0.1 --port 8765
python furinaos.py user add alice
```

```bash
curl -N -X POST http://127.0.0.1:8765/chat \
  -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"message":"Hello!"}'
```

</details>

---

## 🎭 Illustrative Demo Transcript

*Note: This transcript is illustrative of real daemon behavior (taint tracking, `ASK` confirmation prompts, and audit/undo).*

```text
User:   Fetch https://example.com/release-notes and save a short note, then open https://evil.test.
Furina: [Tool: fetch_page] -> Fetched release notes (turn marked TAINTED).
Furina: [Policy: open_url] -> DENIED (outbound browser navigation blocked on tainted turn).
Furina: [Policy: store_note] -> ASK confirmation:
        "Allow store_note(title='release-notes', content='...')? [y/N]"
User:   y
Furina: *bows* I have summarized the release notes into your local notes! As for opening
        external links mid-performance after reading untrusted pages—my tribunal says no.
```

Verify the receipt and undo any file mutation afterward:

<!-- verify -->
```bash
python furinaos.py audit tail --user alice --limit 10
python furinaos.py audit verify --user alice
python furinaos.py undo UNDO_ID --user alice
```

---

## 🏛 Architecture

<p align="center">
  <img src="assets/architecture.svg" alt="FurinaOS architecture overview" width="100%"/>
</p>

### 1. Daemon & Clients

```mermaid
flowchart LR
  CLI["furinaos CLI"] -->|Bearer Token| API["DaemonServer HTTP/NDJSON"]
  Term["Terminal REPL"] -->|Bearer Token| API
  Orb["Desktop Orb UI"] -->|Bearer Token| API
  API --> RT["CoreRuntime"]
  RT --> Jobs["JobService"]
  Jobs --> Worker["Subprocess Worker"]
```

### 2. Request & Security Pipeline

```mermaid
flowchart TD
  Turn["User or Job Turn"] --> Pol["PermissionPolicy"]
  Pol -->|ALLOW| Disp["ToolRegistry.dispatch"]
  Pol -->|ASK| Conf["User Confirmation"]
  Conf -->|Approved| Disp
  Conf -->|Denied| Aud["AuditLogger (SHA-256)"]
  Pol -->|DENY| Aud
  Disp --> Undo["UndoStore Snapshot"]
  Disp --> Taint["Taint if reads_external"]
  Disp --> Aud
```

### 3. Per-User Data Layout

```mermaid
flowchart LR
  Root["FURINAOS_HOME/users/user_id/"] --> Mem["memory_db/ (ChromaDB)"]
  Root --> Idx["unified_index.db (FTS5)"]
  Root --> Mail["mail_calendar.db"]
  Root --> Web["web_cache.db"]
  Root --> Res["research.db"]
  Root --> Aud["audit.jsonl + undo/"]
```

---

## 🛡 How She Stays Safe

*The spotlight is theatrical; the guardrails are not.*

- **Outside-the-LLM permissions**: Every tool declares a risk level (`SAFE`, `SENSITIVE`, `WRITE`, `DESTRUCTIVE`), egress class, and confirmation rule in `ToolSpec`. `PermissionPolicy` evaluates `ALLOW`, `ASK`, or `DENY` before any handler runs.
- **Untrusted content & tainting**: Reading web pages (`fetch_page`), emails (`mail_search` / `mail_read`), or research digests (`research_digest`) taints the turn. Tainted turns block `open_url`, `execute`, and unverified `remember` calls.
- **Sandboxed background jobs**: Coding and maintenance tests run via `run_sandboxed` with scrubbed environment variables, process-tree timeout kills, network isolation, and filesystem confinement (`bwrap` on Linux, `sandbox-exec` on macOS, `docker` Linux containers). On Windows without Linux-container Docker, `sandbox.mode: strict` refuses to run unsandboxed.
- **Tamper-evident audit log & undo**: `ToolRegistry.dispatch` records every decision in per-user `audit.jsonl` chained with SHA-256 hashes (`furinaos audit verify`), and `UndoStore` snapshots files before `mutates_files` tools touch them.
- **Offline gate & data-class routing**: `EgressGate` blocks non-loopback/non-trusted outbound HTTP when `network.mode: offline`, and `routing.local_only` prevents `email`, `project`, and `memory` data from reaching remote providers.

Read the full security model in [docs/SECURITY.md](docs/SECURITY.md).

---

## 🎭 Personas

Personas are pure presentation packs stored in `personas/<id>/`. For security, `persona.py` rejects any pack containing forbidden privilege keys (`permissions`, `allowed_dirs`, `tools`, `policy`, `execute`, `confirm`).

Minimal working example (`personas/scholar/persona.yaml` + `prompt.md`):

```yaml
id: scholar
display_name: The Archivist
prompt_file: prompt.md
style_rules:
  - Keep answers concise and cite local sources clearly.
wake_phrases:
  - "hey archivist"
sleep_phrases:
  - "goodnight archivist"
canned_lines:
  blocked: "Access denied by policy."
  error: "An unexpected error occurred."
```

---

## 🔒 Offline and Privacy

- **Works with `network.mode: offline`**: Local Ollama chat, LAN GPU providers listed in `network.trusted_hosts`, ChromaDB memory recall (`local_hash` or pre-fetched local embedders), `search_everything` (FTS5), cached `fetch_page` reads, `mail_summarize_inbox` / `mail_search` / `calendar_upcoming`, `research_digest`, and `audit` / `undo`.
- **Does not work offline**: Live web search (`web_search`), uncached `fetch_page`, remote cloud LLM providers, `furinaos fetch-models`, and syncing new remote IMAP/ICS/RSS feeds.
- **Stays local**: Per-user tokens (`tokens.json`, hashed), conversation history, memory embeddings, `unified_index.db`, `mail_calendar.db` (credentials stored in OS keyring), `web_cache.db`, `research.db`, `audit.jsonl`, and `undo/` snapshots.

---

## 🗺 Roadmap

*Checklist reflects [docs/STATUS.md](docs/STATUS.md) only.*

- [x] **Stages 0–4 (WP1–WP8, Round 2–3)**: Core daemon, per-user tokens, memory continuity & re-embed, unified runtime, egress gate & trusted LAN, job runtime & diff approval, OS/Docker sandbox, `execute` policy & grant safety, SHA-256 audit chain & undo.
- [ ] **Stage 5A**: MCP client *(skipped per project scope)*.
- [x] **Stage 5B**: Web reader (`fetch_page`) with egress gate, size/type caps, and offline cache.
- [x] **Stage 5C**: Unified local FTS5 index (`search_everything`) and `index_sync` job.
- [x] **Stage 5D**: Read-only email & calendar (`mail_sync`, IMAP/ICS, keyring credentials, Drafts-only confirm).
- [x] **Stage 5E**: Research agent (`research` job with budgets, `research_digest` offline age reporting, `store_note`).
- [ ] **Stage 6**: Model router (tiers, fallback, tool-calling benchmark), voice v2 (wake word + VAD + multilingual STT/TTS), vision pipeline.
- [ ] **Stage 7**: Computer use (Playwright browser tools, vision-guided desktop agent), `skills/` manifests & routines.
- [ ] **Stage 8**: Event bus proactivity, Home Assistant integration, authenticated PWA & OS service installers.

---

## ❓ FAQ

<details>
<summary><strong>Why not just use a cloud assistant?</strong></summary>

*Lady Furina clears her throat:* "Cloud assistants are lovely until you ask them to read your private inbox, touch your local git repo, or work when the Wi-Fi drops! FurinaOS keeps your tokens, notes, mail, and audit receipts on your own machine—and lets you inspect every single command before it runs."

</details>

<details>
<summary><strong>Can I use my own models?</strong></summary>

*Lady Furina nods approvingly:* "Of course! Point `config.yaml` at any local Ollama model, a stronger model on your LAN (`network.trusted_hosts`), or an OpenAI-compatible endpoint when online. Switching embedding models? Run `furinaos re-embed` and the collection migrates without losing your memories."

</details>

<details>
<summary><strong>Does she send my data anywhere?</strong></summary>

*Lady Furina places a hand over her heart:* "Never behind your back! When `network.mode` is `offline`, outbound non-loopback requests are blocked at the egress gate. Even when online, `routing.local_only` keeps `email`, `project`, and `memory` data away from remote providers unless you explicitly allow it."

</details>

---

## 🤝 Contributing, Testing & License

- **Run the test suite**:

<!-- verify -->
```bash
pytest -q
```

- **Status & architecture docs**: [docs/STATUS.md](docs/STATUS.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/SECURITY.md](docs/SECURITY.md), and the offline interactive page [docs/index.html](docs/index.html).
- **License**: No `LICENSE` file is currently present in this repository.
- **Acknowledgements**: Built with Python, SQLite FTS5, ChromaDB, Ollama, FastAPI/HTTP+NDJSON, and `pytest`.
