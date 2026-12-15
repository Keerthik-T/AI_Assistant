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

- **Terminal mode:** `python run_terminal.py`
- **Desktop orb GUI:** `python ui_desktop.py`

### Runtime Commands (Terminal)
- `/models` — list installed Ollama models
- `/model <name>` — switch and persist the active model (also `"switch model to <name>"`)
- `/persona` / `/persona <id>` — list or switch persona packs
- `/history [N]` — show recent stored messages
- `/clear` — clear stored conversation history
- `/export [path]` — export conversation history to JSON
- `/memories` / `/memories delete <id>` — list or delete stored user memories
- `/reindex` — incrementally re-index `knowledge/` into ChromaDB
- `exit` / `quit` / `bye` — clean shutdown

## 4. Personas & User Profile

- Persona packs live under `personas/<id>/` (bundled default: `personas/furina/`).
- Personas control prompt, style, voice blend/speed, wake/sleep phrases, canned lines, and UI labels, and cannot declare tool or permission keys.
- Personal user profile is stored outside the repo at `<data_dir>/profile.yaml` (see `profile.example.yaml`).

## 5. Data Directory

By default, FurinaOS stores mutable user data (`conversations.db`, `settings.json`, `memory_db/`, `models/`, `profile.yaml`) in an OS-specific data directory:
- **Windows:** `%APPDATA%\FurinaOS`
- **macOS:** `~/Library/Application Support/FurinaOS`
- **Linux:** `$XDG_DATA_HOME/furinaos` or `~/.local/share/furinaos`

Override with `FURINAOS_HOME=/path/to/dir`.

## 6. Docker (Windows, macOS, Linux)

```bash
docker compose up --build
```
`docker-compose.yml` mounts `./knowledge`, `./memory_db`, and Kokoro model files, and includes `extra_hosts: ["host.docker.internal:host-gateway"]` so containers can reach the host's Ollama server on Windows, macOS, and Linux.

## 7. Privacy

- **Local by default:** LLM inference (Ollama), STT (Faster-Whisper), TTS (Kokoro), conversation history (SQLite), and RAG memory (ChromaDB) all run locally.
- **External network tools:** `web_search` (DuckDuckGo / local SearXNG), `weather` (`wttr.in`), `watch_youtube`, and `push_github` contact external services when invoked.
- **Redaction:** `PIIRedactor` and `RedactingFilter` scrub emails, phone numbers, credit cards, and API/GitHub/AWS/Slack tokens from logs and stored history.

## 8. Troubleshooting

- **"Ollama is not reachable at ...":** Run `ollama serve` and verify `OLLAMA_HOST`.
- **"Model '...' is not installed":** Run `ollama pull <name>` or switch with `/models` and `/model <name>`.
- **"voice unavailable: ...":** Run `python download_models.py` or continue in text-only mode.
- **Running tests:** `pytest -q` (runs completely headless with fakes; no GPU, audio, display, or Ollama required).
