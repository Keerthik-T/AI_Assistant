"""Headless, multi-user CoreRuntime extracted from FurinaOrchestrator.

Zero print(), zero TTS, zero ANSI codes, zero PyQt imports.
Emits structured events (token, tool_call, confirmation_request, job_update, reminder_due, error).
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional

from config_loader import get_config
from confirmation import ConfirmationBroker
from conversation_store import ConversationStore
from core.audit import AuditLogger, UndoStore
from core.jobs import JobRunner, JobService, JobStore
from core.user_context import UserContext, migrate_legacy_user_data, normalize_user_id
from guardrails import SecurityGuardrails
from knowledge_indexer import KnowledgeIndexer
from llm_engine import LLMEngine
from llm_provider import LLMError
from memory_manager import MemoryManager
from paths import knowledge_dir
from persona import PersonaManager, PersonaPack, load_user_profile
from policy import PermissionPolicy
from prompt_builder import (
    build_messages,
    build_system_prompt,
    parse_decision,
    wrap_tool_result,
)
from reminder_manager import ReminderManager
from settings_store import SettingsStore
from supervisor import Supervisor
from tools import AgentTools, build_tool_registry

logger = logging.getLogger("furinaos")

EventCallback = Callable[[str, dict[str, Any]], None]


@dataclass
class UserSession:
    """Isolated per-user state owned by CoreRuntime."""

    ctx: UserContext
    settings: SettingsStore
    persona_manager: PersonaManager
    memory: MemoryManager
    reminders: ReminderManager
    conversation_store: ConversationStore
    llm: LLMEngine
    guardrails: SecurityGuardrails
    tools: AgentTools
    policy: PermissionPolicy
    tool_registry: Any
    audit_logger: AuditLogger
    undo_store: UndoStore
    chat_history: deque = field(default_factory=lambda: deque(maxlen=6))
    rolling_summary: str = ""
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    last_user_activity_ts: float = 0.0


class CoreRuntime:
    """Core assistant runtime owning providers, policy, memory, reminders, and user sessions."""

    def __init__(
        self,
        cfg: Optional[dict] = None,
        confirm_callback: Optional[Callable[[str, str], bool]] = None,
        data_root: Optional[Path] = None,
    ) -> None:
        self.cfg = cfg or get_config()
        self.data_root = Path(data_root).resolve() if data_root is not None else None
        self.max_agent_steps = int(self.cfg["llm"].get("max_agent_steps", 5))
        self.default_location = self.cfg["assistant"].get("location", "")
        self._explicit_confirm_callback = confirm_callback
        self._listeners: list[EventCallback] = []
        self._listeners_lock = threading.Lock()
        self._sessions: dict[str, UserSession] = {}
        self._sessions_lock = threading.Lock()
        self.supervisor = Supervisor()

        # Migrate legacy single-user data_dir -> users/default non-destructively on startup.
        migrate_legacy_user_data(base_dir=self.data_root)

        from paths import data_dir as _default_data_dir

        jobs_db = (self.data_root if self.data_root is not None else _default_data_dir()) / "jobs.db"
        self.job_store = JobStore(db_path=jobs_db)
        self.job_runner = JobRunner(self.job_store, data_root=self.data_root)
        self.job_service = JobService(
            self.job_store,
            self.job_runner,
            on_event=lambda ev, payload: self._emit(ev, payload, broadcast=True),
            stop_event=self.supervisor.stop_event,
        )

        self.confirm_broker = ConfirmationBroker(
            on_request=self._on_broker_request,
            on_timeout=self._on_broker_timeout,
            default_timeout=60.0,
        )
        self._pending_confirm_users: dict[str, str] = {}
        self._pending_confirm_callbacks: dict[str, Optional[EventCallback]] = {}
        self._turn_local = threading.local()
        self._status_lock = threading.Lock()
        self._component_status: dict[str, dict[str, str]] = {
            "reminders": {"state": "ok", "last_error": ""},
            "indexer": {"state": "pending", "last_error": ""},
            "proactive": {"state": "ok", "last_error": ""},
            "job_service": {"state": "pending", "last_error": ""},
        }

    def add_listener(self, cb: EventCallback) -> None:
        with self._listeners_lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: EventCallback) -> None:
        with self._listeners_lock:
            self._listeners = [x for x in self._listeners if x is not cb]

    def _emit(
        self,
        event_type: str,
        payload: dict[str, Any],
        turn_cb: Optional[EventCallback] = None,
        broadcast: bool = False,
    ) -> None:
        if turn_cb is not None:
            try:
                turn_cb(event_type, payload)
            except Exception:
                logger.exception("Turn event callback failed for %s", event_type)
            return
        if not broadcast:
            return
        with self._listeners_lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event_type, payload)
            except Exception:
                logger.exception("Runtime listener failed for %s", event_type)

    def _on_broker_request(self, req_id: str, title: str, message: str) -> None:
        user_id = getattr(self._turn_local, "user_id", "default")
        turn_cb = getattr(self._turn_local, "event_callback", None)
        self._pending_confirm_users[req_id] = user_id
        self._pending_confirm_callbacks[req_id] = turn_cb
        self._emit(
            "confirmation_request",
            {
                "request_id": req_id,
                "title": title,
                "message": message,
                "user_id": user_id,
            },
            turn_cb=turn_cb,
        )

    def _on_broker_timeout(self, req_id: str) -> None:
        user_id = self._pending_confirm_users.pop(req_id, "default")
        turn_cb = self._pending_confirm_callbacks.pop(req_id, None)
        self._emit(
            "confirmation_timeout",
            {"request_id": req_id, "user_id": user_id},
            turn_cb=turn_cb,
        )

    def answer_confirmation(
        self,
        request_id: str,
        allowed: bool,
        user_id: Optional[str] = None,
        is_admin: bool = False,
    ) -> bool:
        owner = self._pending_confirm_users.get(request_id)
        if owner is not None and user_id is not None and not is_admin:
            if normalize_user_id(user_id) != owner:
                raise PermissionError("Confirmation belongs to another user.")
        ok = self.confirm_broker.answer(request_id, allowed)
        if ok:
            self._pending_confirm_users.pop(request_id, None)
            self._pending_confirm_callbacks.pop(request_id, None)
        return ok

    def get_session(self, user_id: str = "default") -> UserSession:
        uid = normalize_user_id(user_id)
        with self._sessions_lock:
            existing = self._sessions.get(uid)
            if existing is not None:
                return existing

            ctx = UserContext(user_id=uid, base_dir=self.data_root)
            ctx.ensure_dirs()
            settings = SettingsStore(path=ctx.settings_path)
            persona_manager = PersonaManager(settings=settings)
            memory = MemoryManager(db_path=str(ctx.memory_dir), cfg=self.cfg, user_id=uid)
            reminders = ReminderManager(reminders_file=str(ctx.reminders_path), cfg=self.cfg)
            retain_days = int(self.cfg.get("history", {}).get("retain_days", 0))
            conv_store = ConversationStore(
                db_path=ctx.conversations_db_path, retain_days=retain_days
            )
            llm = LLMEngine(cfg=self.cfg, settings=settings)

            session_holder: dict[str, UserSession] = {}

            def _confirm_wrapper(title: str, message: str) -> bool:
                # Keep per-user turn_lock held during confirmation so concurrent turns
                # for the same user cannot interleave history.
                if self._explicit_confirm_callback is not None:
                    return bool(self._explicit_confirm_callback(title, message))
                return self.confirm_broker.request(title, message, timeout=60.0)

            guardrails = SecurityGuardrails(confirm_callback=_confirm_wrapper)
            tools = AgentTools(
                confirm_callback=_confirm_wrapper,
                memory_manager=memory,
                reminder_manager=reminders,
                cfg=self.cfg,
                user_root=ctx.root,
            )
            audit_logger = AuditLogger(ctx.root)
            undo_store = UndoStore(ctx.root)
            allowed_dirs = self.cfg.get("paths", {}).get("allowed_dirs", [])
            policy = PermissionPolicy(
                allowed_dirs=allowed_dirs,
                confirm_callback=_confirm_wrapper,
            )
            registry = build_tool_registry(
                tools,
                guardrails=guardrails,
                default_location=self.default_location,
                policy=policy,
                audit_logger=audit_logger,
                undo_store=undo_store,
            )
            recent_turns = conv_store.load_recent_user_turns(limit=8, user_id=uid)
            session = UserSession(
                ctx=ctx,
                settings=settings,
                persona_manager=persona_manager,
                memory=memory,
                reminders=reminders,
                conversation_store=conv_store,
                llm=llm,
                guardrails=guardrails,
                tools=tools,
                policy=policy,
                tool_registry=registry,
                audit_logger=audit_logger,
                undo_store=undo_store,
                chat_history=deque(recent_turns, maxlen=8),
            )
            session_holder["session"] = session
            reminders.start_scheduler(
                lambda msg, u=uid: self._on_reminder_due(u, msg),
                stop_event=self.supervisor.stop_event,
            )
            self._sessions[uid] = session
            return session

    def _on_reminder_due(self, user_id: str, message: str) -> None:
        self._emit("reminder_due", {"user_id": user_id, "message": message}, broadcast=True)

    def set_confirm_callback(
        self, callback: Optional[Callable[[str, str], bool]]
    ) -> None:
        self._explicit_confirm_callback = callback

    def active_persona(self, user_id: str = "default") -> PersonaPack:
        return self.get_session(user_id).persona_manager.load_active()

    def list_models(self, user_id: str = "default") -> dict[str, Any]:
        sess = self.get_session(user_id)
        return {
            "current": sess.llm.current_model,
            "installed": sess.llm.list_models(),
        }

    def set_model(self, model_name: str, user_id: str = "default") -> str:
        return self.get_session(user_id).llm.set_model(model_name)

    def list_personas(self, user_id: str = "default") -> dict[str, Any]:
        sess = self.get_session(user_id)
        return {
            "active": sess.persona_manager.load_active().id,
            "available": sess.persona_manager.list_personas(),
        }

    def set_persona(self, persona_id: str, user_id: str = "default") -> PersonaPack:
        return self.get_session(user_id).persona_manager.set_persona(persona_id)

    def list_memories(self, user_id: str = "default", limit: int = 50) -> list[dict]:
        return self.get_session(user_id).memory.list_memories(limit=limit)

    def remember(
        self,
        fact: str,
        category: str = "general",
        source: str = "user_stated",
        user_id: str = "default",
    ) -> str:
        return self.get_session(user_id).memory.remember(
            fact, category=category, source=source
        )

    def delete_memory(self, doc_id: str, user_id: str = "default") -> bool:
        return self.get_session(user_id).memory.delete_memory(doc_id)

    def get_history(self, user_id: str = "default", limit: int = 50) -> list[tuple[str, str]]:
        return self.get_session(user_id).conversation_store.load_recent_user_turns(
            limit=limit, user_id=normalize_user_id(user_id)
        )

    def export_history(self, out_path: Optional[Path] = None, user_id: str = "default") -> Path:
        sess = self.get_session(user_id)
        if out_path is not None:
            target = Path(out_path)
        else:
            exports_dir = sess.ctx.root / "exports"
            exports_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            target = exports_dir / f"{ts}.json"
        sess.conversation_store.export_json(target, user_id=sess.ctx.user_id)
        return target

    def create_job(
        self,
        kind: str,
        params: Optional[dict[str, Any]] = None,
        grants: Optional[list[str]] = None,
        user_id: str = "default",
        schedule_cron: str = "",
        idempotent: Optional[bool] = None,
        next_run_at: float = 0.0,
        interval_seconds: float = 0.0,
        from_model: bool = False,
    ) -> dict[str, Any]:
        uid = normalize_user_id(user_id)
        if from_model:
            # Grants can never be set by model output; model-requested jobs go through ASK
            grants_list = list(grants or [])
            sess = self.get_session(uid)
            if not callable(sess.policy.confirm_callback):
                raise PermissionError("Interactive confirmation required for model-requested job creation.")
            grants_display = ", ".join(grants_list) if grants_list else "none"
            allowed = sess.policy.confirm_callback(
                "Approve Background Job",
                f"Model requested job kind={kind} with grants: {grants_display}",
            )
            if not allowed:
                raise PermissionError("User denied model-requested job creation.")
            grants_list = []
        else:
            grants_list = list(grants or [])

        from policy import check_arbitrary_code_grants

        warnings = check_arbitrary_code_grants(grants_list)
        jid = self.job_store.create_job(
            kind=kind,
            params=params,
            grants=grants_list,
            user_id=uid,
            schedule_cron=schedule_cron,
            idempotent=idempotent,
            next_run_at=next_run_at,
            interval_seconds=interval_seconds,
        )
        job = self.job_store.get_job(jid, user_id=uid) or {"id": jid, "user_id": uid}
        if warnings:
            job["warnings"] = warnings
        return job

    def list_jobs(self, user_id: str = "default") -> dict[str, Any]:
        uid = normalize_user_id(user_id)
        return {"user_id": uid, "jobs": self.job_store.list_jobs(user_id=uid)}

    def get_job(self, job_id: str, user_id: str = "default") -> Optional[dict[str, Any]]:
        uid = normalize_user_id(user_id)
        return self.job_store.get_job(job_id, user_id=uid)

    def cancel_job(self, job_id: str, user_id: str = "default") -> Optional[dict[str, Any]]:
        uid = normalize_user_id(user_id)
        return self.job_store.cancel_job(job_id, user_id=uid)

    def tail_audit(self, user_id: str = "default", limit: int = 50) -> list[dict[str, Any]]:
        return self.get_session(user_id).audit_logger.tail(limit=limit)

    def approve_job(
        self,
        job_id: str,
        user_id: Optional[str] = None,
        is_admin: bool = False,
    ) -> Optional[dict[str, Any]]:
        job = self.job_store.get_job(job_id)
        if job is None:
            return None
        if user_id is not None and not is_admin and job["user_id"] != normalize_user_id(user_id):
            raise PermissionError("Job belongs to another user.")
        if job["state"] != "waiting_approval":
            raise ValueError(f"Job '{job_id}' is in state '{job['state']}', not 'waiting_approval'.")

        params = job.get("params") or {}
        test_cmd = str(params.get("test_command", "")).strip()
        if not test_cmd and params.get("project_name"):
            from core.projects import ProjectRegistry

            spec = ProjectRegistry().get(str(params["project_name"]))
            if spec and spec.test_command:
                test_cmd = spec.test_command.strip()

        if test_cmd:
            import os
            import shlex
            from core.job_worker import _check_exec_grant
            from core.sandbox import SandboxUnavailableError, run_sandboxed

            grants = list(job.get("grants") or [])
            if not _check_exec_grant(test_cmd, grants):
                self.job_store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Denied: missing exec: grant for test_command '{test_cmd}'.",
                    pid=0,
                )
                updated = self.job_store.get_job(job_id)
                if updated:
                    self._emit("job_update", {"job_id": job_id, "user_id": job["user_id"], "state": updated["state"], "kind": updated["kind"]}, broadcast=True)
                return updated

            wt_path = Path(str(params.get("worktree_path") or params.get("project_path") or "."))
            sandbox_mode = str((self.cfg.get("sandbox") or {}).get("mode", "strict"))
            sess = self.get_session(job["user_id"])
            try:
                cmd_parts = [
                    tok.strip("\"'")
                    for tok in shlex.split(test_cmd, posix=(os.name != "nt" and ":\\" not in test_cmd))
                ]
                res = run_sandboxed(
                    cmd_parts,
                    cwd=wt_path,
                    timeout=60.0,
                    net="none",
                    mode=sandbox_mode,
                    backend=str((self.cfg.get("sandbox") or {}).get("backend", "native")),
                    confirm_callback=sess.policy.confirm_callback,
                )
                out = (res["stdout"] + "\n" + res["stderr"]).strip()[:2048]
                passed = res["returncode"] == 0 and not res["timed_out"]
                self.job_store.update_params(
                    job_id,
                    {
                        "tests_started": True,
                        "tests_passed": passed,
                        "exit_code": int(res["returncode"]),
                        "test_output": out,
                    },
                )
                new_state = "succeeded" if passed else "failed"
                self.job_store.update_state(
                    job_id,
                    new_state,
                    append_log=f"Approved test run exit={res['returncode']}:\n{out}",
                    pid=0,
                )
            except (SandboxUnavailableError, OSError) as exc:
                self.job_store.update_params(
                    job_id,
                    {
                        "tests_started": False,
                        "tests_passed": False,
                        "exit_code": -1,
                        "test_output": str(exc)[:2048],
                    },
                )
                self.job_store.update_state(
                    job_id,
                    "failed",
                    append_log=f"Sandbox/test execution failed: {exc}",
                    pid=0,
                )
        else:
            self.job_store.update_state(job_id, "succeeded", append_log="Diff approved (no test_command).", pid=0)

        updated = self.job_store.get_job(job_id)
        if updated:
            self._emit("job_update", {"job_id": job_id, "user_id": job["user_id"], "state": updated["state"], "kind": updated["kind"]}, broadcast=True)
        return updated

    def reject_job(
        self,
        job_id: str,
        user_id: Optional[str] = None,
        is_admin: bool = False,
    ) -> Optional[dict[str, Any]]:
        job = self.job_store.get_job(job_id)
        if job is None:
            return None
        if user_id is not None and not is_admin and job["user_id"] != normalize_user_id(user_id):
            raise PermissionError("Job belongs to another user.")
        self.job_store.update_state(job_id, "cancelled", append_log="Diff rejected by user.", pid=0)
        updated = self.job_store.get_job(job_id)
        if updated:
            self._emit("job_update", {"job_id": job_id, "user_id": job["user_id"], "state": updated["state"], "kind": updated["kind"]}, broadcast=True)
        return updated

    def _set_component_status(self, name: str, state: str, last_error: str = "") -> None:
        with self._status_lock:
            self._component_status[name] = {"state": state, "last_error": last_error}

    def get_status(self) -> dict[str, Any]:
        with self._status_lock:
            comps = {k: dict(v) for k, v in self._component_status.items()}
        overall = "degraded" if any(v["state"] == "failed" for v in comps.values()) else "ok"
        return {"status": overall, "components": comps}

    def reindex_knowledge(self, user_id: str = "default") -> int:
        sess = self.get_session(user_id)
        kdir = knowledge_dir(self.cfg)
        indexer = KnowledgeIndexer(
            collection=sess.memory.kb_collection,
            kb_dir=kdir,
        )
        stats = indexer.sync()
        return int(stats.get("added", 0) + stats.get("updated", 0))

    def handle_command(
        self, command_text: str, user_id: str = "default"
    ) -> Optional[dict[str, Any]]:
        """Handle slash and profile commands uniformly for all clients. Returns None if not a command."""
        raw = (command_text or "").strip()
        low = raw.lower()
        sess = self.get_session(user_id)

        if low in ("what do you know about me", "what do you know about me?"):
            from core.user_profile import UserProfileStore

            pstore = UserProfileStore(sess.ctx.root)
            return {
                "route": "command",
                "text": pstore.format_summary(),
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if low.startswith("forget "):
            target = raw[len("forget ") :].strip()
            from core.user_profile import UserProfileStore

            removed = UserProfileStore(sess.ctx.root).forget_item(target)
            return {
                "route": "command",
                "text": f"Forgot {removed} item(s) matching '{target}'.",
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if low.startswith("correct ") and "=" in raw:
            rest = raw[len("correct ") :].strip()
            k, v = rest.split("=", 1)
            from core.user_profile import UserProfileStore

            UserProfileStore(sess.ctx.root).correct_item(k, v)
            return {
                "route": "command",
                "text": f"Updated '{k.strip()}' to '{v.strip()}'.",
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }

        if not raw.startswith("/"):
            return None
        if raw == "/help":
            return {
                "route": "command",
                "text": (
                    "Commands: /model <name>, /models, /persona <id>, /personas, "
                    "/remember <fact>, /memories, /memories delete <id>, /export [path]"
                ),
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if raw == "/models":
            info = self.list_models(user_id=user_id)
            return {
                "route": "command",
                "text": f"Active model: {info['current']}\nInstalled: {', '.join(info['installed'])}",
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if raw.startswith("/model "):
            target = raw[len("/model ") :].strip()
            try:
                switched = self.set_model(target, user_id=user_id)
                return {
                    "route": "command",
                    "text": f"Switched model to {switched}.",
                    "logs": sess.guardrails.security_logs,
                    "risk_score": 0,
                }
            except Exception as e:
                return {
                    "route": "error",
                    "text": f"Model switch failed: {e}",
                    "logs": sess.guardrails.security_logs,
                    "risk_score": 0,
                }
        if raw == "/personas":
            info = self.list_personas(user_id=user_id)
            return {
                "route": "command",
                "text": f"Active persona: {info['active']}\nAvailable: {', '.join(info['available'])}",
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if raw.startswith("/persona "):
            target = raw[len("/persona ") :].strip()
            try:
                pack = self.set_persona(target, user_id=user_id)
                return {
                    "route": "command",
                    "text": f"Switched persona to {pack.display_name} ({pack.id}).",
                    "logs": sess.guardrails.security_logs,
                    "risk_score": 0,
                }
            except Exception as e:
                return {
                    "route": "error",
                    "text": f"Persona switch failed: {e}",
                    "logs": sess.guardrails.security_logs,
                    "risk_score": 0,
                }
        if raw.startswith("/remember "):
            fact = raw[len("/remember ") :].strip()
            msg = self.remember(fact, source="user_stated", user_id=user_id)
            return {
                "route": "memory",
                "text": msg,
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if raw == "/memories":
            mems = self.list_memories(user_id=user_id)
            if not mems:
                text = "No stored user memories."
            else:
                lines = []
                for m in mems:
                    src = (m.get("metadata") or {}).get("source", "unknown")
                    lines.append(f"{m['id']} [{src}]: {m['text']}")
                text = "\n".join(lines)
            return {
                "route": "command",
                "text": text,
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if raw.startswith("/memories delete "):
            doc_id = raw[len("/memories delete ") :].strip()
            ok = self.delete_memory(doc_id, user_id=user_id)
            return {
                "route": "command",
                "text": f"Deleted memory {doc_id}." if ok else f"Failed to delete memory {doc_id}.",
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        if raw.startswith("/export"):
            parts = raw.split(maxsplit=1)
            out_path = Path(parts[1].strip()) if len(parts) > 1 else None
            saved = self.export_history(out_path=out_path, user_id=user_id)
            return {
                "route": "command",
                "text": f"Exported conversation history to {saved}.",
                "logs": sess.guardrails.security_logs,
                "risk_score": 0,
            }
        return None

    def _get_time_context(self) -> str:
        now = datetime.now()
        return f"Today is {now.strftime('%A, %Y-%m-%d %I:%M %p')}."

    def run_turn(
        self,
        prompt: str,
        user_id: str = "default",
        origin: str = "user",
        event_callback: Optional[EventCallback] = None,
    ) -> dict[str, Any]:
        """Execute one assistant turn for the given user_id without any UI/audio side effects."""
        sess = self.get_session(user_id)
        with sess.turn_lock:
            if origin == "user":
                sess.last_user_activity_ts = time.time()
            sess.guardrails.security_logs = []
            sess.guardrails.log_event(
                "PIPELINE", "START", f"Processing query for user={sess.ctx.user_id} (len={len(prompt)})"
            )

            if origin == "user":
                cmd_res = self.handle_command(prompt, user_id=sess.ctx.user_id)
                if cmd_res is not None:
                    self._emit("token", {"text": cmd_res["text"], "user_id": sess.ctx.user_id}, event_callback)
                    return cmd_res

            input_result = sess.guardrails.process_input(prompt)
            processed_prompt = input_result["processed_text"]
            risk_score = input_result["risk_score"]

            if input_result["is_blocked"]:
                canned = sess.persona_manager.load_active().canned_lines.get(
                    "blocked", "Access denied."
                )
                self._emit("token", {"text": canned, "user_id": sess.ctx.user_id}, event_callback)
                return {
                    "route": "blocked",
                    "text": canned,
                    "logs": sess.guardrails.security_logs,
                    "risk_score": risk_score,
                }

            memory_context = sess.memory.format_context_for_prompt(processed_prompt)
            if memory_context:
                sess.guardrails.log_event(
                    "MEMORY", "RETRIEVED", "Injected relevant long-term memory context."
                )

            route = "chat"
            tool_messages: list[dict[str, Any]] = []
            final_response = ""
            streamed_tokens = False
            turn_tainted = False
            import uuid as _uuid
            turn_id = _uuid.uuid4().hex[:12]
            registry = sess.tool_registry
            user_texts = [prompt] + [
                str(m.get("content", ""))
                for m in getattr(sess, "recent_turns", [])
                if isinstance(m, dict) and m.get("role") == "user"
            ]
            if hasattr(sess.policy, "set_turn_context"):
                sess.policy.set_turn_context(user_texts=user_texts)
            sess.tools.ctx_len = int(((self.cfg.get("llm") or {}).get("ollama") or {}).get("num_ctx", 4096))
            sess.tools.summarize_fn = lambda p: str(sess.llm.chat([{"role": "user", "content": p}]).text)
            use_native = (
                hasattr(sess.llm, "resolve_tool_mode")
                and sess.llm.resolve_tool_mode() == "native"
            )
            ollama_tools = registry.to_ollama_tools() if use_native else None
            persona = sess.persona_manager.load_active()
            persona_block = persona.system_prompt
            if getattr(persona, "address_style", ""):
                persona_block += f"\nAddress user as: {persona.address_style}"
            if getattr(persona, "tone", ""):
                persona_block += f"\nTone: {persona.tone}"
            if getattr(persona, "example_lines", None):
                persona_block += "\nExample lines:\n" + "\n".join(f"- {l}" for l in persona.example_lines[:3])
            if persona.style_rules:
                persona_block += "\nStyle rules:\n" + "\n".join(
                    f"- {r}" for r in persona.style_rules
                )
            from core.user_profile import UserProfileStore

            rel_profile = UserProfileStore(sess.ctx.root).format_for_prompt()
            base_profile = load_user_profile(sess.ctx.profile_path)
            combined_profile = "\n".join(x for x in (base_profile, rel_profile) if x).strip()
            ctx_text = self._get_time_context()
            if getattr(sess, "rolling_summary", ""):
                ctx_text = f"{ctx_text}\nEarlier conversation summary:\n{sess.rolling_summary}".strip()
            system_prompt = build_system_prompt(
                persona_prompt=persona_block,
                user_profile=combined_profile,
                tool_menu=registry.prompt_menu(),
                time_context=ctx_text,
                use_native_tools=use_native,
            )
            sess.guardrails.output_guard.set_system_prompt(system_prompt)

            self._turn_local.user_id = sess.ctx.user_id
            self._turn_local.event_callback = event_callback
            self._emit("presence", {"state": "thinking", "user_id": sess.ctx.user_id}, event_callback)
            try:
                for step in range(self.max_agent_steps):
                    messages = build_messages(
                        system_prompt=system_prompt,
                        history=list(sess.chat_history),
                        user_prompt=processed_prompt,
                        memory_context=memory_context,
                        tool_messages=tool_messages,
                    )
                    stream_buf: list[str] = []
                    stream_mode = {"state": "unknown"}  # unknown | plain | json

                    def _on_chunk(piece: str) -> None:
                        if event_callback is None or not piece:
                            return
                        if stream_mode["state"] == "plain":
                            self._emit(
                                "token",
                                {"text": piece, "user_id": sess.ctx.user_id},
                                event_callback,
                            )
                            return
                        if stream_mode["state"] == "json":
                            return
                        stream_buf.append(piece)
                        joined = "".join(stream_buf)
                        stripped = joined.lstrip()
                        if not stripped:
                            return
                        if stripped.startswith("{"):
                            stream_mode["state"] = "json"
                        else:
                            stream_mode["state"] = "plain"
                            self._emit(
                                "token",
                                {"text": joined, "user_id": sess.ctx.user_id},
                                event_callback,
                            )
                            stream_buf.clear()

                    chat_opts = (
                        {"stream": True, "on_chunk": _on_chunk}
                        if event_callback is not None
                        else None
                    )
                    if memory_context:
                        chat_opts = dict(chat_opts or {})
                        chat_opts["data_classes"] = ["memory"]
                    result = sess.llm.chat(messages, tools=ollama_tools, options=chat_opts)
                    if stream_mode["state"] == "plain" and not result.tool_calls:
                        streamed_tokens = True
                    decision = parse_decision(result)

                    if decision.kind == "malformed":
                        sess.guardrails.log_event(
                            "AGENT_LOOP",
                            "MALFORMED",
                            f"Step {step + 1}: malformed model output; retrying once.",
                        )
                        retry_messages = messages + [
                            {"role": "assistant", "content": result.text},
                            {
                                "role": "user",
                                "content": 'Your previous response was invalid. Respond ONLY with {"tool": "name", "args": {...}} or {"answer": "..."}.',
                            },
                        ]
                        result = sess.llm.chat(retry_messages, tools=ollama_tools)
                        decision = parse_decision(result)
                        if decision.kind == "malformed":
                            sess.guardrails.log_event(
                                "AGENT_LOOP",
                                "MALFORMED_FALLBACK",
                                "Corrective retry still malformed; treating as plain answer.",
                            )
                            output_result = sess.guardrails.process_output(result.text)
                            final_response = output_result["processed_response"]
                            break

                    if decision.kind == "tool":
                        calls = decision.tool_calls or [
                            {"name": decision.tool, "args": decision.args}
                        ]
                        assistant_msg: dict[str, Any] = {
                            "role": "assistant",
                            "content": result.text,
                        }
                        if result.tool_calls:
                            assistant_msg["tool_calls"] = [
                                {
                                    "function": {
                                        "name": c["name"],
                                        "arguments": c["args"]
                                        if isinstance(c["args"], dict)
                                        else {"value": c["args"]},
                                    }
                                }
                                for c in calls
                            ]
                        tool_messages.append(assistant_msg)

                        for call in calls:
                            tool_name = call["name"]
                            tool_args = call["args"]
                            self._emit(
                                "tool_call",
                                {"tool": tool_name, "user_id": sess.ctx.user_id},
                                event_callback,
                            )
                            _prog_map = {
                                "mail_search": "Checking your mail...",
                                "mail_read": "Reading that email...",
                                "mail_summarize_inbox": "Summarizing your inbox...",
                                "fetch_page": "Reading that page...",
                                "search_everything": "Searching local index...",
                                "research_digest": "Checking research digest...",
                                "web_search": "Searching the web...",
                            }
                            prog_msg = _prog_map.get(tool_name, f"Running {tool_name}...")
                            self._emit(
                                "progress",
                                {"text": prog_msg, "user_id": sess.ctx.user_id},
                                event_callback,
                            )
                            spec = registry.resolve(tool_name)
                            route, tool_output = registry.dispatch(
                                tool_name,
                                tool_args,
                                origin=origin,
                                tainted=turn_tainted,
                                turn_id=turn_id,
                                approver_user=sess.ctx.user_id,
                            )
                            trust_level = (
                                spec.trust_level if spec is not None else "untrusted"
                            )
                            if (
                                spec is not None
                                and spec.reads_external
                                and not turn_tainted
                            ):
                                turn_tainted = True
                                sess.guardrails.log_event(
                                    "TRUST",
                                    "TAINTED",
                                    f"Turn marked tainted after external tool '{spec.name}'.",
                                )
                            truncated_obs = (
                                tool_output[:2000] + "... [TRUNCATED]"
                                if len(tool_output) > 2000
                                else tool_output
                            )
                            tool_messages.append(
                                {
                                    "role": "tool",
                                    "name": tool_name,
                                    "content": wrap_tool_result(
                                        tool_name,
                                        truncated_obs,
                                        trust_level=trust_level,
                                    ),
                                }
                            )
                        continue

                    if decision.kind == "answer":
                        output_result = sess.guardrails.process_output(decision.text)
                        final_response = output_result["processed_response"]
                        break

                if not final_response:
                    summary_messages = build_messages(
                        system_prompt=system_prompt,
                        history=list(sess.chat_history),
                        user_prompt=processed_prompt,
                        memory_context=memory_context,
                        tool_messages=tool_messages
                        + [
                            {
                                "role": "user",
                                "content": "Present the final answer concisely based on the tool results above.",
                            }
                        ],
                    )
                    summary_res = sess.llm.chat(
                        summary_messages,
                        tools=None,
                        options=(
                            {
                                "stream": True,
                                "on_chunk": lambda p: self._emit(
                                    "token",
                                    {"text": p, "user_id": sess.ctx.user_id},
                                    event_callback,
                                ),
                            }
                            if event_callback is not None
                            else None
                        ),
                    )
                    if event_callback is not None and summary_res.text:
                        streamed_tokens = True
                    output_result = sess.guardrails.process_output(summary_res.text)
                    final_response = output_result["processed_response"]
            except LLMError as e:
                sess.guardrails.log_event("LLM", "ERROR", str(e))
                err_msg = f"LLM error: {e}"
                self._emit("error", {"error": err_msg, "user_id": sess.ctx.user_id}, event_callback)
                return {
                    "route": "error",
                    "text": err_msg,
                    "logs": sess.guardrails.security_logs,
                    "risk_score": risk_score,
                }
            finally:
                sess.tools.summarize_fn = None
                self._emit("presence", {"state": "idle", "user_id": sess.ctx.user_id}, event_callback)
                self._turn_local.user_id = "default"
                self._turn_local.event_callback = None

            sess.conversation_store.append_turn(
                user_text=processed_prompt,
                assistant_text=final_response,
                origin=origin,
                model=sess.llm.current_model,
                persona=persona.id,
                user_id=sess.ctx.user_id,
            )
            if origin == "user":
                if sess.chat_history.maxlen and len(sess.chat_history) >= sess.chat_history.maxlen:
                    old_u, old_a = sess.chat_history[0]
                    snippet = f"User: {str(old_u)[:120]} -> Assistant: {str(old_a)[:120]}"
                    sess.rolling_summary = (
                        (sess.rolling_summary + "\n" + snippet).strip()[-1200:]
                        if sess.rolling_summary
                        else snippet
                    )
                sess.chat_history.append((processed_prompt, final_response))

            if not streamed_tokens:
                self._emit("token", {"text": final_response, "user_id": sess.ctx.user_id}, event_callback)
            return {
                "route": route,
                "text": final_response,
                "logs": sess.guardrails.security_logs,
                "risk_score": risk_score,
            }

    def start_background_services(self) -> None:
        """Start daemon-owned background knowledge indexing and proactive loop (if online & enabled)."""
        if getattr(self, "_bg_started", False):
            return
        self._bg_started = True

        def _bg_index():
            try:
                self.reindex_knowledge(user_id="default")
                self._set_component_status("indexer", "ok", "")
            except Exception as e:
                logger.error("Background knowledge indexing failed: %s", e)
                self._set_component_status("indexer", "failed", str(e))
                self._emit("system_warning", {"component": "indexer", "error": str(e)}, broadcast=True)

        self.supervisor.start_background("kb_indexer", target=_bg_index)

        try:
            self.job_service.start()
            self._set_component_status("job_service", "ok", "")
        except Exception as e:
            logger.error("JobService failed to start: %s", e)
            self._set_component_status("job_service", "failed", str(e))
            self._emit("system_warning", {"component": "job_service", "error": str(e)}, broadcast=True)

        if bool(self.cfg.get("assistant", {}).get("enable_proactive_daemon", False)):
            from core.egress import EgressGate
            from services import proactive_daemon_loop

            if EgressGate.from_config(self.cfg).is_online_allowed(purpose="proactive_daemon"):
                try:
                    self.supervisor.start_background(
                        "proactive_daemon",
                        target=proactive_daemon_loop,
                        args=(self, self.cfg, self.supervisor.stop_event),
                    )
                    self._set_component_status("proactive", "ok", "")
                except Exception as e:
                    logger.error("Proactive daemon failed to start: %s", e)
                    self._set_component_status("proactive", "failed", str(e))
                    self._emit("system_warning", {"component": "proactive", "error": str(e)}, broadcast=True)

    def shutdown(self) -> None:
        self.confirm_broker.close()
        self.supervisor.shutdown(timeout=5.0)
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            sess.reminders.stop_scheduler()
            sess.conversation_store.close()
        self.job_store.close()


def re_embed_users(
    user_id: str = "default",
    all_users: bool = False,
    cfg: Optional[dict] = None,
    data_root: Optional[Path] = None,
    embedding_provider: Any = None,
) -> dict[str, int]:
    """Re-embed memory collections and unified index for one or all users."""
    from core.unified_index import UnifiedIndex
    from paths import data_dir

    active_cfg = cfg or get_config()
    base = Path(data_root).resolve() if data_root is not None else data_dir()
    if all_users:
        users_dir = base / "users"
        user_ids = (
            [p.name for p in sorted(users_dir.iterdir()) if p.is_dir()]
            if users_dir.exists()
            else ["default"]
        )
    else:
        user_ids = [user_id]

    counts: dict[str, int] = {}
    for uid in user_ids:
        ctx = UserContext(user_id=uid, base_dir=base)
        ctx.ensure_dirs()
        mm = MemoryManager.open_for_reembed(
            db_path=str(ctx.memory_dir),
            cfg=active_cfg,
            user_id=ctx.user_id,
            embedding_provider=embedding_provider,
        )
        mem_count = mm.re_embed(cfg=active_cfg)
        idx = UnifiedIndex(ctx.root, cfg=active_cfg, embedding_provider=embedding_provider)
        try:
            idx_count = idx.re_embed(cfg=active_cfg, embedding_provider=embedding_provider)
        finally:
            idx.close()
        counts[ctx.user_id] = mem_count + idx_count
    return counts
