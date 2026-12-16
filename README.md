# FurinaOS

Local-first AI companion powered by **Ollama**, with runtime model switching, decoupled persona packs, outside-the-LLM permission policies, persistent SQLite conversation history, and optional voice (Kokoro TTS + Faster-Whisper STT) and PyQt5 desktop orb UI.

## 1. Prerequisites & Ollama Setup

1. Install [Ollama](https://ollama.com).
2. Start the Ollama server:
   ```bash
   ollama serve
   ```
3. Pull the default model (or any model you prefer):
   ```bash
   ollama pull gemma4:e2b
   ```
4. If Ollama is running on a non-default host/port, set `OLLAMA_HOST` (for example `http://127.0.0.1:11434`) or configure `llm.ollama.host` in `config.yaml`.

## 2. Installation

Install core dependencies (text mode):
```bash
pip install -r requirements.txt
```

Optional extras:
- Voice (STT/TTS): `pip install -r requirements-voice.txt`
- Desktop GUI & OS tools: `pip install -r requirements-gui.txt`
- Development / tests: `pip install -r requirements-dev.txt`

Download Kokoro TTS models (optional, for voice output):
```bash
python download_models.py
```

## 3. Running

- **Local core daemon:** `python furinaos.py serve` (listens on `127.0.0.1:8765` with bearer token in `<data_dir>/daemon.token`)
- **Terminal mode:** `python run_terminal.py` (connects to the running daemon or starts one automatically)
- **Desktop orb GUI:** `python ui_desktop.py` (connects to the same daemon)
- **Project & model CLI:**
  - `python furinaos.py project add <path> [--name ...] [--test-cmd "..."]`
  - `python furinaos.py fetch-models` (requires `network.mode` != `offline`)
  - `python furinaos.py re-embed`

### Runtime Commands
- `/help` — list available slash commands
- `/models` / `/model <name>` — list or switch the active model
- `/personas` / `/persona <id>` — list or switch persona packs
- `/remember <fact>` — store a `user_stated` long-term memory
- `/memories` / `/memories delete <id>` — list or delete stored user memories
- `/export [path]` — export conversation history to JSON
- `exit` / `quit` / `bye` — clean shutdown

## 4. Personas & User Profile

- Persona packs live under `personas/<id>/` (bundled default: `personas/furina/`).
- Personas control prompt, style, voice blend/speed, wake/sleep phrases, canned lines, and UI labels, and cannot declare tool or permission keys.
- Personal user profile is stored outside the repo at `<data_dir>/profile.yaml` (see `profile.example.yaml`).

## 5. Data Directory

By default, FurinaOS stores per-user mutable data under `<data_dir>/users/<id>/` (`conversations.db`, `settings.json`, `memory/`, `reminders.json`, `profile.yaml`):
- **Windows:** `%APPDATA%\FurinaOS`
- **macOS:** `~/Library/Application Support/FurinaOS`
- **Linux:** `$XDG_DATA_HOME/furinaos` or `~/.local/share/furinaos`

Override with `FURINAOS_HOME=/path/to/dir`.

## 6. Docker (Windows, macOS, Linux)

```bash
docker compose up --build
```
`docker-compose.yml` mounts a single persistent volume at `FURINAOS_HOME=/data/furinaos` and includes `extra_hosts: ["host.docker.internal:host-gateway"]` so containers can reach the host's Ollama server. On native Linux hosts that need ALSA audio passthrough, use:
```bash
docker compose -f docker-compose.yml -f docker-compose.audio.yml up --build
```

## 7. Security & Privacy

- **Taint-aware policy:** See [docs/SECURITY.md](docs/SECURITY.md) for the full tool security matrix. External/untrusted tool outputs taint the turn, blocking exfiltration primitives (`open_url`, `push_github`, `execute`, model-inferred `remember`) and escalating other writes to explicit confirmation.
- **Offline mode:** Set `network.mode: offline` in `config.yaml` to block all outbound HTTP via `EgressGate` and use deterministic local embeddings (`local-hash-384`).
- **Egress-only PII redaction:** Local models (`is_local: true`) receive raw user text; `PIIRedactor` scrubs emails, phone numbers, credit cards, and API/GitHub/AWS/Slack tokens from logs, stored history, and any non-local provider (`is_local: false`).

## 8. Troubleshooting

- **"Ollama is not reachable at ...":** Run `ollama serve` and verify `OLLAMA_HOST`.
- **"Model '...' is not installed":** Run `ollama pull <name>` or switch with `/models` and `/model <name>`.
- **"voice unavailable: ...":** Run `python download_models.py` or continue in text-only mode.
- **Running tests:** `pytest -q` (runs completely headless with fakes; no GPU, audio, display, or Ollama required).
