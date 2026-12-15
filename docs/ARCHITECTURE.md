# FurinaOS Architecture

## Core Layers

1. **Configuration & Paths (`paths.py`, `config_loader.py`, `settings_store.py`)**
   - Static configuration lives in `config.yaml` and is validated once via `get_config()`.
   - Mutable runtime choices (`model`, `persona`) live in `<data_dir>/settings.json`.
   - `paths.py` resolves `project_root()`, `data_dir()` (`FURINAOS_HOME` or OS app-data dir), `models_dir()`, and performs one-time non-destructive `memory_db` migration.

2. **LLM Provider Facade (`llm_provider.py`, `ollama_provider.py`, `llm_engine.py`)**
   - `OllamaProvider` talks directly to Ollama REST endpoints (`/api/tags`, `/api/show`, `/api/chat`) using `requests`.
   - `LLMEngine` manages thread-safe runtime model switching, capability-based tool mode (`native` vs `json`), and persisted selection.
   - Failures raise typed `LLMError` subclasses (`LLMUnavailableError`, `ModelNotFoundError`, `LLMTimeoutError`, `LLMProtocolError`) instead of returning fake text.

3. **Prompting & Untrusted Data Containment (`prompt_builder.py`)**
   - Single system prompt per turn in fixed layer order: Core Safety & Tool Protocol -> Persona -> User Profile -> Time Context.
   - Conversation history is passed as real `user` / `assistant` messages.
   - Retrieved memories (`<retrieved_memory>`) and tool outputs (`<tool_result name="..." trust="untrusted">`) have look-alike delimiters neutralized.

4. **Tool Registry & Permission Policy (`tool_registry.py`, `policy.py`, `confirmation.py`, `tools.py`)**
   - All tools are declared as `ToolSpec` entries with explicit `risk` (`SAFE`, `SENSITIVE`, `WRITE`, `DESTRUCTIVE`).
   - `PermissionPolicy.decide(spec, args, origin)` evaluates `ALLOW | ASK | DENY` outside the LLM.
   - Non-user origins (`reminder`, `proactive`, `system`) can only run `SAFE` read-only tools.
   - `ConfirmationBroker` issues per-request IDs and fails closed (`False`) on timeout, error, or `close()`.

5. **Personas, Memory, History & Lifecycle (`persona.py`, `conversation_store.py`, `memory_manager.py`, `knowledge_indexer.py`, `supervisor.py`, `services.py`)**
   - `PersonaManager` loads validated YAML/Markdown persona packs and rejects any permission/tool keys.
   - `ConversationStore` stores redacted turns in SQLite (`PRAGMA user_version = 1`), excluding background origins from prompt history.
   - `KnowledgeIndexer` incrementally syncs `knowledge/` into ChromaDB by file hash.
   - `Supervisor` owns a shared `stop_event` for clean, idempotent shutdown across threads.
