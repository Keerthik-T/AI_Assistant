import os
import shlex
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from urllib.parse import parse_qs, urlparse

import psutil

from core.egress import EgressBlockedError
from tool_registry import ToolRegistry, ToolSpec, coerce_arg


POWER_COMMANDS = {
    "win32": {
        "lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
        "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        "restart": ["shutdown", "/r", "/t", "0"],
    },
    "linux": {
        "lock": ["loginctl", "lock-session"],
        "sleep": ["systemctl", "suspend"],
        "restart": ["systemctl", "reboot"],
    },
    "darwin": {
        "lock": ["pmset", "displaysleepnow"],
        "sleep": ["pmset", "sleepnow"],
        "restart": ["osascript", "-e", 'tell app "System Events" to restart'],
    },
}


def build_power_command(
    action: str, platform_name: str | None = None
) -> list[str] | None:
    """Return the OS-specific command list for system_power, or None if unsupported."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("linux"):
        plat_key = "linux"
    elif plat.startswith("win"):
        plat_key = "win32"
    elif plat == "darwin":
        plat_key = "darwin"
    else:
        return None
    return POWER_COMMANDS.get(plat_key, {}).get(action)


class AgentTools:
    def __init__(
        self,
        confirm_callback=None,
        memory_manager=None,
        reminder_manager=None,
        cfg=None,
        egress_gate=None,
        user_root=None,
        summarize_fn=None,
        ctx_len: int = 4096,
    ):
        # We lazily import guardrails to avoid circular imports if needed
        self.guardrails = None
        self.confirm_callback = confirm_callback
        self.memory_manager = memory_manager
        self.reminder_manager = reminder_manager
        self.user_root = user_root
        self._web_cache = None
        self.summarize_fn = summarize_fn
        self.ctx_len = int(ctx_len or 4096)
        from core.egress import EgressGate

        self.egress_gate = egress_gate or EgressGate.from_config(cfg)

    def _get_web_cache(self):
        if self._web_cache is None and self.user_root is not None:
            from core.web_reader import WebPageCache

            self._web_cache = WebPageCache(self.user_root)
        return self._web_cache

    def fetch_page(self, url: str) -> str:
        """Fetch a web page through the egress gate with readability extraction and offline cache."""
        from core.web_reader import fetch_page as _fetch_page

        return _fetch_page(
            url,
            egress=self.egress_gate,
            cache=self._get_web_cache(),
            summarize_fn=self.summarize_fn,
            ctx_len=self.ctx_len,
        )

    def search_everything(self, query: str, source: str = "", limit: int = 8) -> str:
        """Search the per-user unified local index (notes, files, mail, projects, cached web pages)."""
        if self.user_root is None:
            return "Error: unified index requires a user_root."
        from core.unified_index import UnifiedIndex

        idx = UnifiedIndex(self.user_root)
        try:
            hits = idx.search(query, source=(source or None), limit=int(limit or 8))
        finally:
            idx.close()
        if not hits:
            return f"No matches found in unified index for '{query}'."
        lines = []
        for i, h in enumerate(hits, 1):
            lines.append(
                f"[{i}] source={h['source']} trust={h['trust']} uri={h['uri']}\n"
                f"    title={h['title']}\n"
                f"    snippet={h['snippet']}"
            )
        return "\n".join(lines)

    def _get_mail_store(self):
        if self.user_root is None:
            return None
        from core.mail_calendar import MailCalendarStore

        uid = self.user_root.name if self.user_root.parent.name == "users" else "default"
        return MailCalendarStore(self.user_root, user_id=uid)

    def mail_search(self, query: str, unread_only: bool = False) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: mail store requires a user_root."
        try:
            rows = store.search_mail(query, unread_only=bool(unread_only), limit=10)
        finally:
            store.close()
        if not rows:
            return f"No emails matched '{query}'."
        return "\n\n".join(
            f"[{r['message_id']}] From: {r['sender']} | Subject: {r['subject']} | data_class={r['data_class']}\n{r['body_text'][:400]}"
            for r in rows
        )

    def mail_read(self, message_id: str) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: mail store requires a user_root."
        try:
            r = store.read_mail(message_id)
        finally:
            store.close()
        if r is None:
            return f"Message '{message_id}' not found."
        return (
            f"Message-ID: {r['message_id']}\nThread-ID: {r['thread_id']}\n"
            f"From: {r['sender']}\nTo: {r['recipient']}\nSubject: {r['subject']}\n"
            f"Attachments: {r['attachments_json']}\n\n{r['body_text']}"
        )

    def mail_thread(self, thread_id: str) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: mail store requires a user_root."
        try:
            rows = store.read_thread(thread_id)
        finally:
            store.close()
        if not rows:
            return f"Thread '{thread_id}' not found."
        return "\n---\n".join(f"From: {r['sender']} | Subject: {r['subject']}\n{r['body_text']}" for r in rows)

    def mail_summarize_inbox(self, days: int = 7, unread_only: bool = True) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: mail store requires a user_root."
        try:
            rows = store.summarize_inbox(days=int(days or 7), unread_only=bool(unread_only), limit=200)
        finally:
            store.close()
        if not rows:
            return "No matching emails in local inbox."
        if self.summarize_fn is not None:
            from core.summarize import summarize_items

            return summarize_items(
                [
                    {
                        "id": r["message_id"],
                        "text": f"From {r['sender']}: {r['subject']} - {r['body_text'][:200].strip()}",
                    }
                    for r in rows
                ],
                self.summarize_fn,
                ctx_len=self.ctx_len,
            )
        return "\n".join(
            f"- [{r['message_id']}] From {r['sender']}: {r['subject']} ({r['body_text'][:120].strip()})"
            for r in rows
        )

    def mail_draft(self, to: str, subject: str, body: str) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: mail store requires a user_root."
        try:
            _did, msg = store.save_draft_imap(to=to, subject=subject, body=body, egress=self.egress_gate)
            return msg
        finally:
            store.close()

    def calendar_upcoming(self, days: int = 7) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: calendar store requires a user_root."
        try:
            events = store.upcoming_events(days=int(days or 7))
        finally:
            store.close()
        if not events:
            return f"No upcoming events in the next {days} days."
        return "\n".join(
            f"- {ev['summary']} @ {ev['location'] or 'TBD'} (uid={ev['uid']})"
            for ev in events
        )

    def contacts_lookup(self, query: str) -> str:
        store = self._get_mail_store()
        if store is None:
            return "Error: contacts store requires a user_root."
        try:
            rows = store.lookup_contacts(query)
        finally:
            store.close()
        if not rows:
            return f"No contacts found matching '{query}'."
        return "\n".join(f"- {r['name']} <{r['email']}>" for r in rows)

    def research_digest(self, topic: str = "") -> str:
        if self.user_root is None:
            return "Error: research store requires a user_root."
        from core.research import ResearchStore

        store = ResearchStore(self.user_root)
        try:
            return store.get_digest(topic=topic)
        finally:
            store.close()

    def store_note(self, title: str, content: str) -> str:
        if self.user_root is None:
            return "Error: notes store requires a user_root."
        from core.research import save_note

        return save_note(self.user_root, title=title, content=content)

    def research_topics(self) -> str:
        if self.user_root is None:
            return "Error: research store requires a user_root."
        from core.research import list_research_topics

        topics = list_research_topics(self.user_root)
        if not topics:
            return "No configured research topics."
        return "\n".join(f"- {t['topic']}: sources={t.get('sources')} schedule={t.get('schedule') or 'manual'}" for t in topics)

    def research_add_topic(self, topic: str, sources: list[str], schedule: str = "") -> str:
        if self.user_root is None:
            return "Error: research store requires a user_root."
        from core.research import add_research_topic

        uid = self.user_root.name if self.user_root.parent.name == "users" else "default"
        entry = add_research_topic(self.user_root, topic=topic, sources=list(sources or []), schedule=schedule, user_id=uid)
        return f"Added research topic '{entry['topic']}' (schedule={entry.get('schedule') or 'manual'})."

    def set_confirm_callback(self, callback):
        self.confirm_callback = callback
        if hasattr(self, "_policy") and self._policy is not None:
            self._policy.confirm_callback = callback

    def web_search(self, query: str, max_results: int = 3) -> str:
        """
        Runs a web search. First tries a local SearXNG node (http://localhost:8080/search),
        then falls back to a keyless DuckDuckGo HTML scraper.
        """
        if not self.egress_gate.is_online_allowed(purpose="web_search"):
            return "Blocked by offline mode (network.mode=offline): web_search is disabled."
        print(f"Running web search for query: '{query}'...")
        results = []

        # 1. Try local SearXNG node
        searxng_url = "http://localhost:8080/search"
        try:
            response = self.egress_gate.get(
                searxng_url, purpose="web_search_searxng", params={"q": query, "format": "json"}, timeout=3
            )
            if response.status_code == 200:
                data = response.json()
                for item in data.get("results", [])[:max_results]:
                    results.append(
                        {
                            "title": item.get("title", ""),
                            "href": item.get("url", ""),
                            "body": item.get("content", ""),
                        }
                    )
                print("SearXNG search succeeded.")
        except EgressBlockedError:
            raise
        except Exception:
            print("SearXNG offline. Rerouting search through DuckDuckGo fallback...")

        # 2. Fallback to keyless DDG HTML scraper via duckduckgo_search library
        if not results:
            try:
                ddg_results = self.egress_gate.ddgs_text(query, max_results=max_results)
                for item in ddg_results:
                    results.append(
                        {
                            "title": item.get("title", ""),
                            "href": item.get("href", ""),
                            "body": item.get("body", ""),
                        }
                    )
            except EgressBlockedError:
                raise
            except Exception as e:
                print(f"DuckDuckGo fallback also failed: {e}")

        if not results:
            return "Error: Could not fetch web search results."
        results_text = []
        for i, r in enumerate(results):
            results_text.append(
                f"[{i+1}] Title: {r.get('title')}\nURL: {r.get('href')}\nSnippet: {r.get('body')}\n"
            )
        return "\n".join(results_text)

    def read_file(self, filepath: str) -> str:
        """Reads the content of a file."""
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as e:
            return f"Error reading file {filepath}: {e}"

    def write_file(self, filepath: str, content: str) -> str:
        """Writes content to a file."""
        try:
            parent = os.path.dirname(os.path.abspath(filepath))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(content)
            return f"Successfully wrote to {filepath}"
        except Exception as e:
            return f"Error writing file {filepath}: {e}"

    def execute_arbitrary_command(
        self, cmd_string: str, timeout: int = 60, shell: bool = False
    ) -> str:
        """Executes a command with shlex.split, shell=False by default, timeout, and 20 KB cap."""
        max_output_bytes = 20 * 1024
        try:
            cmd_arg = cmd_string if shell else shlex.split(cmd_string)
            if not cmd_arg:
                return "Failed to execute command: empty command."
            result = subprocess.run(
                cmd_arg,
                shell=shell,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
            output = (
                result.stdout.decode("utf-8", errors="replace")
                + "\n"
                + result.stderr.decode("utf-8", errors="replace")
            ).strip()
            if not output:
                return f"Command executed successfully with return code {result.returncode} but no output."
            if len(output) > max_output_bytes:
                return output[:max_output_bytes] + "\n... [OUTPUT TRUNCATED AT 20KB]"
            return output
        except Exception as e:
            return f"Failed to execute command: {e}"

    def get_system_metrics(self) -> str:
        try:
            cpu = psutil.cpu_percent(interval=0.1)
            ram = psutil.virtual_memory()
            root_path = os.path.abspath(os.sep)
            disk = psutil.disk_usage(root_path)

            metrics = (
                f"=== FurinaOS Performance Panel ===\n"
                f"CPU Usage: {cpu}%\n"
                f"RAM Usage: {ram.percent}% ({ram.used / 1024**3:.2f} GB / {ram.total / 1024**3:.2f} GB)\n"
                f"Disk Space: {disk.percent}% free ({disk.free / 1024**3:.2f} GB free of {disk.total / 1024**3:.2f} GB)"
            )
            return metrics
        except Exception as e:
            return f"Failed to acquire system performance metrics: {e}"

    def push_github(
        self,
        repo: str,
        filepath: str,
        content: str,
        commit_message: str,
    ) -> str:
        """
        Commits and pushes a single file directly to a GitHub repository using the GitHub API.
        Token is read strictly from FURINAOS_GITHUB_TOKEN environment variable.
        """
        token = os.environ.get("FURINAOS_GITHUB_TOKEN", "").strip()
        if not token:
            return "Error: FURINAOS_GITHUB_TOKEN environment variable is required to push."

        import base64
        import re

        repo_clean = str(repo or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_clean):
            return "Error: Invalid GitHub repository format; expected 'owner/repo'."

        path_clean = str(filepath or "").strip().replace("\\", "/")
        if (
            not path_clean
            or path_clean.startswith("/")
            or any(part in ("", ".", "..") for part in path_clean.split("/"))
            or any(ch in path_clean for ch in ("?", "#"))
        ):
            return "Error: Invalid repository filepath; must be a clean relative path."

        url = f"https://api.github.com/repos/{repo_clean}/contents/{path_clean}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }

        # Check if file exists to get its SHA for updating
        sha = None
        get_response = self.egress_gate.get(url, purpose="push_github", headers=headers, timeout=15)
        if get_response.status_code == 200:
            sha = get_response.json().get("sha")

        # Create or update the file
        encoded_content = base64.b64encode(content.encode("utf-8")).decode("utf-8")
        payload = {"message": commit_message, "content": encoded_content}
        if sha:
            payload["sha"] = sha

        put_response = self.egress_gate.put(url, purpose="push_github", headers=headers, json=payload, timeout=15)
        if put_response.status_code in [200, 201]:
            return f"Successfully pushed '{path_clean}' to '{repo_clean}'."
        else:
            return f"Failed to push to GitHub. Status Code {put_response.status_code}: {put_response.text}"

    def get_weather(self, location: str = "") -> str:
        """Fetches the current weather using the keyless wttr.in API."""
        if not self.egress_gate.is_online_allowed(purpose="weather", url="https://wttr.in"):
            return "Blocked by offline mode (network.mode=offline): weather is disabled."
        try:
            url = f"https://wttr.in/{location}?format=3"
            response = self.egress_gate.get(url, purpose="weather", timeout=5)
            if response.status_code == 200:
                weather_data = response.text.strip()
                if not weather_data:
                    return "Weather data empty."
                return f"Live Weather Data: {weather_data}"
            else:
                return f"Failed to fetch weather. Status code: {response.status_code}"
        except Exception as e:
            return f"Error connecting to weather service: {e}"

    def media_control(self, action: str) -> str:
        try:
            import pyautogui
        except ImportError as e:
            return f"unavailable on this system: {e}"
        try:
            if action == "playpause":
                pyautogui.press("playpause")
            elif action == "next":
                pyautogui.press("nexttrack")
            elif action == "prev":
                pyautogui.press("prevtrack")
            elif action == "mute":
                pyautogui.press("volumemute")
            elif action == "up":
                pyautogui.press("volumeup")
            elif action == "down":
                pyautogui.press("volumedown")
            else:
                return "Unknown media action."
            return f"Executed media control: {action}"
        except Exception as e:
            return f"Failed media control: {e}"

    def take_screenshot(self) -> str:
        try:
            from PIL import ImageGrab
        except ImportError as e:
            return f"unavailable on this system: {e}"
        try:
            filename = "screenshot.png"
            img = ImageGrab.grab()
            img.save(filename)
            return f"Screenshot saved successfully as {filename}."
        except Exception as e:
            return f"Screenshot failed: {e}"

    def network_scan(self) -> str:
        try:
            result = subprocess.run(
                "arp -a", shell=True, capture_output=True, text=True
            )
            return f"Network scan results:\n{result.stdout[:500]}..."  # Truncated
        except Exception as e:
            return f"Network scan failed: {e}"

    def manage_processes(self, action: str, process_name: str = "") -> str:
        try:
            if action == "list":
                procs = [
                    (p.info["name"], p.info["cpu_percent"])
                    for p in psutil.process_iter(["name", "cpu_percent"])
                ]
                procs = sorted(procs, key=lambda p: p[1] or 0, reverse=True)[:5]
                return f"Top 5 processes: {procs}"
            elif action == "kill":
                target = process_name.strip().lower()
                if not target:
                    return "Exact process name is required to kill a process."
                killed = False
                for p in psutil.process_iter(["name"]):
                    pname = p.info.get("name")
                    if pname and pname.lower() == target:
                        p.kill()
                        killed = True
                if killed:
                    return f"Successfully killed process '{process_name}'."
                return f"No process found matching exact name '{process_name}'."
            return "Unknown process action."
        except Exception as e:
            return f"Failed to manage processes: {e}"

    def system_power(self, action: str) -> str:
        cmd = build_power_command(action)
        if cmd is None:
            return (
                f"Unsupported power action '{action}' on platform '{sys.platform}'."
            )
        try:
            subprocess.run(cmd, shell=False, check=False)
            return f"System power action '{action}' executed."
        except Exception as e:
            return f"Power action failed: {e}"

    def create_folder(self, path: str) -> str:
        try:
            os.makedirs(path, exist_ok=True)
            return f"Folder {path} created successfully."
        except Exception as e:
            return f"Failed to create folder: {e}"

    def delete_item(self, path: str) -> str:
        try:
            import send2trash
        except ImportError as e:
            return f"unavailable on this system: {e}"
        try:
            if os.path.exists(path):
                send2trash.send2trash(path)
                return f"Sent {path} to recycle bin safely."
            return f"Path {path} does not exist."
        except Exception as e:
            return f"Failed to delete {path}: {e}"

    def spotify_play(self, query: str) -> str:
        try:
            safe_query = urllib.parse.quote(query)
            uri = f"spotify:search:{safe_query}"
            webbrowser.open(uri)
            return f"Opened Spotify and searched for: {query}"
        except Exception as e:
            return f"Failed to open Spotify: {e}"

    def post_linkedin(self, content: str) -> str:
        try:
            safe_content = urllib.parse.quote(content)
            url = f"https://www.linkedin.com/feed/?shareActive=true&text={safe_content}"
            webbrowser.open(url)
            return f"Opened LinkedIn ready to post your content."
        except Exception as e:
            return f"Failed to post to LinkedIn: {e}"

    def watch_youtube(self, url: str) -> str:
        if not self.egress_gate.is_online_allowed(purpose="watch_youtube", url=url):
            return "Blocked by offline mode (network.mode=offline): watch_youtube is disabled."
        try:
            video_id = ""
            if "v=" in url:
                video_id = url.split("v=")[1].split("&")[0]
            elif "youtu.be/" in url:
                video_id = url.split("youtu.be/")[1].split("?")[0]
            else:
                return "Invalid YouTube URL format."

            transcript = self.egress_gate.youtube_transcript(video_id)
            text = " ".join([snippet.text for snippet in transcript.snippets])
            if len(text) > 4000:
                text = text[:4000] + "... [TRUNCATED]"
            return f"YouTube Transcript: {text}"
        except EgressBlockedError:
            raise
        except Exception as e:
            return f"Failed to extract YouTube transcript: {e}"

    def clipboard_read(self) -> str:
        try:
            import pyperclip
        except ImportError as e:
            return f"unavailable on this system: {e}"
        try:
            content = pyperclip.paste()
            if not content:
                return "Clipboard is currently empty."
            return f"Clipboard content:\n{content[:3000]}"
        except Exception as e:
            return f"Failed to read clipboard: {e}"

    def clipboard_write(self, text: str) -> str:
        try:
            import pyperclip
        except ImportError as e:
            return f"unavailable on this system: {e}"
        try:
            pyperclip.copy(text)
            return "Copied text to clipboard."
        except Exception as e:
            return f"Failed to write to clipboard: {e}"

    def open_url(self, url: str = "https://www.google.com") -> str:
        try:
            url = (url or "https://www.google.com").strip()
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            webbrowser.open(url, new=2)
            return f"Opened URL in browser: {url}"
        except Exception as e:
            return f"Failed to open URL: {e}"

    def remember(
        self, fact: str, category: str = "general", source: str = "model_inferred"
    ) -> str:
        if not self.memory_manager:
            return "Memory manager is not initialized."
        return self.memory_manager.remember(fact, category=category, source=source)

    def recall(self, query: str) -> str:
        if not self.memory_manager:
            return "Memory manager is not initialized."
        docs = self.memory_manager.recall(query)
        if not docs:
            return "No matching memories found."
        return "Recalled memories:\n" + "\n".join(f"- {d}" for d in docs)

    def set_reminder(self, message: str, delay_minutes: float = 5.0) -> str:
        if not self.reminder_manager:
            return "Reminder manager is not initialized."
        return self.reminder_manager.set_reminder(message, delay_minutes)

    def list_reminders(self) -> str:
        if not self.reminder_manager:
            return "Reminder manager is not initialized."
        return self.reminder_manager.list_reminders()

    def cancel_reminder(self, reminder_id: str) -> str:
        if not self.reminder_manager:
            return "Reminder manager is not initialized."
        return self.reminder_manager.cancel_reminder(reminder_id)


def build_tool_registry(
    tools: AgentTools,
    guardrails=None,
    default_location: str = "UTC",
    policy=None,
    audit_logger=None,
    undo_store=None,
) -> ToolRegistry:
    """Register all AgentTools methods into a ToolRegistry."""
    if policy is not None:
        tools._policy = policy
    registry = ToolRegistry(policy=policy, audit_logger=audit_logger, undo_store=undo_store)

    def _handle_write_file(args):
        filepath = coerce_arg(args, "filepath", 0)
        content = coerce_arg(args, "content", 1)
        if not filepath:
            return "write_file", "Error: missing filepath for write_file."
        return "write_file", tools.write_file(filepath, content)

    def _handle_execute(args):
        raw_cmd = coerce_arg(args, "command")
        return "pc_control", tools.execute_arbitrary_command(raw_cmd)

    def _handle_push_github(args):
        supplied_token = (
            (isinstance(args, dict) and "token" in args)
            or (isinstance(args, list) and len(args) > 4)
            or (isinstance(args, str) and len(args.split("|")) > 4)
        )
        if supplied_token:
            if guardrails is not None:
                guardrails.log_event(
                    "SECURITY",
                    "IGNORED_PARAM",
                    "Ignored LLM-supplied token argument for push_github.",
                )
        repo = coerce_arg(args, "repo", 0)
        filepath = coerce_arg(args, "filepath", 1)
        content = coerce_arg(args, "content", 2)
        msg = coerce_arg(args, "commit_msg", 3, "Update via FurinaOS")
        return "push_github", tools.push_github(repo, filepath, content, msg)

    def _validate_read_file(args, active_policy):
        filepath = coerce_arg(args, "filepath", 0, "")
        if active_policy is not None and active_policy._is_path_allowed(filepath):
            return ("ALLOW", "Inside allowed_dirs")
        return ("ASK", "Outside allowed_dirs")

    def _validate_manage_processes(args, active_policy):
        action = coerce_arg(args, "action", 0, "list").strip().lower()
        proc_name = coerce_arg(args, "name", 1, "").strip()
        if action == "kill":
            if not proc_name:
                return ("DENY", "Denied: manage_processes kill requires an exact process name.")
            return ("ASK", "Process termination requires confirmation")
        return ("ALLOW", "Read-only process listing")

    specs = [
        ToolSpec(
            name="web_search",
            description="Search the web for information.",
            params_schema={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Search query"}},
                "required": ["query"],
            },
            risk="SAFE",
            reads_external=True,
            egress="network",
            non_user_allowed=True,
            handler=lambda args: ("web_search", tools.web_search(coerce_arg(args, "query"))),
            prompt_hint='{"query": "..."}',
        ),
        ToolSpec(
            name="fetch_page",
            description="Fetch and extract readable text from a web page URL (cached for offline reading).",
            params_schema={
                "type": "object",
                "properties": {"url": {"type": "string", "description": "HTTP/HTTPS URL to fetch"}},
                "required": ["url"],
            },
            risk="SAFE",
            reads_external=True,
            egress="network",
            non_user_allowed=False,
            handler=lambda args: ("fetch_page", tools.fetch_page(coerce_arg(args, "url"))),
            prompt_hint='{"url": "https://..."}',
        ),
        ToolSpec(
            name="search_everything",
            description="Search the unified local index across notes, files, mail, projects, and cached web pages.",
            params_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "source": {"type": "string", "description": "Optional source filter"},
                },
                "required": ["query"],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            non_user_allowed=False,
            handler=lambda args: (
                "search_everything",
                tools.search_everything(
                    coerce_arg(args, "query", 0),
                    coerce_arg(args, "source", 1, ""),
                ),
            ),
            prompt_hint='{"query": "..."}',
        ),
        ToolSpec(
            name="mail_search",
            description="Search locally synced emails (read-only).",
            params_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "unread_only": {"type": "boolean", "description": "Only unread"},
                },
                "required": ["query"],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: (
                "mail_search",
                tools.mail_search(
                    coerce_arg(args, "query", 0),
                    bool(args.get("unread_only", False)) if isinstance(args, dict) else False,
                ),
            ),
            prompt_hint='{"query": "..."}',
        ),
        ToolSpec(
            name="mail_read",
            description="Read a single locally synced email by message_id.",
            params_schema={
                "type": "object",
                "properties": {"message_id": {"type": "string", "description": "Email Message-ID"}},
                "required": ["message_id"],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: ("mail_read", tools.mail_read(coerce_arg(args, "message_id", 0))),
            prompt_hint='{"message_id": "<...>"}',
        ),
        ToolSpec(
            name="mail_thread",
            description="Read all locally synced emails in a thread.",
            params_schema={
                "type": "object",
                "properties": {"thread_id": {"type": "string", "description": "Thread ID"}},
                "required": ["thread_id"],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: ("mail_thread", tools.mail_thread(coerce_arg(args, "thread_id", 0))),
            prompt_hint='{"thread_id": "<...>"}',
        ),
        ToolSpec(
            name="mail_summarize_inbox",
            description="List recent/unread locally synced emails for summarization (works offline).",
            params_schema={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Lookback days"},
                    "unread_only": {"type": "boolean", "description": "Only unread"},
                },
                "required": [],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: (
                "mail_summarize_inbox",
                tools.mail_summarize_inbox(
                    int(args.get("days", 7)) if isinstance(args, dict) else 7,
                    bool(args.get("unread_only", True)) if isinstance(args, dict) else True,
                ),
            ),
            prompt_hint='{"days": 7, "unread_only": true}',
        ),
        ToolSpec(
            name="mail_draft",
            description="Save an email draft to the local Drafts folder (requires confirmation; never sends).",
            params_schema={
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient"},
                    "subject": {"type": "string", "description": "Subject"},
                    "body": {"type": "string", "description": "Draft body"},
                },
                "required": ["to", "subject", "body"],
            },
            risk="WRITE",
            requires_confirm=True,
            egress="none",
            handler=lambda args: (
                "mail_draft",
                tools.mail_draft(
                    coerce_arg(args, "to", 0),
                    coerce_arg(args, "subject", 1),
                    coerce_arg(args, "body", 2),
                ),
            ),
            prompt_hint='{"to": "...", "subject": "...", "body": "..."}',
        ),
        ToolSpec(
            name="calendar_upcoming",
            description="List upcoming calendar events from the local calendar store.",
            params_schema={
                "type": "object",
                "properties": {"days": {"type": "integer", "description": "Days ahead"}},
                "required": [],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: (
                "calendar_upcoming",
                tools.calendar_upcoming(int(args.get("days", 7)) if isinstance(args, dict) else 7),
            ),
            prompt_hint='{"days": 7}',
        ),
        ToolSpec(
            name="contacts_lookup",
            description="Look up contacts from synced mail and calendar.",
            params_schema={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Name or email"}},
                "required": ["query"],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: ("contacts_lookup", tools.contacts_lookup(coerce_arg(args, "query", 0))),
            prompt_hint='{"query": "..."}',
        ),
        ToolSpec(
            name="research_digest",
            description="Read stored offline research digests and their age.",
            params_schema={
                "type": "object",
                "properties": {"topic": {"type": "string", "description": "Optional topic filter"}},
                "required": [],
            },
            risk="SAFE",
            reads_external=True,
            egress="none",
            handler=lambda args: ("research_digest", tools.research_digest(coerce_arg(args, "topic", 0, ""))),
            prompt_hint='{"topic": "..."}',
        ),
        ToolSpec(
            name="research_topics",
            description="List configured per-user research topics and schedules.",
            params_schema={"type": "object", "properties": {}, "required": []},
            risk="SAFE",
            egress="none",
            handler=lambda args: ("research_topics", tools.research_topics()),
            prompt_hint="{}",
        ),
        ToolSpec(
            name="research_add_topic",
            description="Add a recurring research topic with sources and schedule (requires confirmation).",
            params_schema={
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "Topic name"},
                    "sources": {"type": "array", "description": "List of feed/page URLs"},
                    "schedule": {"type": "string", "description": "Cron schedule"},
                },
                "required": ["topic", "sources"],
            },
            risk="WRITE",
            requires_confirm=True,
            egress="none",
            handler=lambda args: (
                "research_add_topic",
                tools.research_add_topic(
                    coerce_arg(args, "topic", 0),
                    list(args.get("sources", [])) if isinstance(args, dict) else [coerce_arg(args, "sources", 1)],
                    coerce_arg(args, "schedule", 2, ""),
                ),
            ),
            prompt_hint='{"topic": "...", "sources": ["https://..."], "schedule": "0 * * * *"}',
        ),
        ToolSpec(
            name="store_note",
            description="Save a markdown note to the local notes store.",
            params_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Note title"},
                    "content": {"type": "string", "description": "Note markdown content"},
                },
                "required": ["title", "content"],
            },
            risk="WRITE",
            requires_confirm=True,
            tainted_deny=False,
            egress="none",
            handler=lambda args: (
                "store_note",
                tools.store_note(coerce_arg(args, "title", 0), coerce_arg(args, "content", 1)),
            ),
            prompt_hint='{"title": "...", "content": "..."}',
        ),
        ToolSpec(
            name="get_system_metrics",
            aliases=("metrics",),
            description="Get CPU, RAM, and disk metrics.",
            params_schema={"type": "object", "properties": {}, "required": []},
            risk="SAFE",
            non_user_allowed=True,
            handler=lambda args: ("pc_metrics", tools.get_system_metrics()),
            prompt_hint="{}",
        ),
        ToolSpec(
            name="weather",
            description="Get weather for a location.",
            params_schema={
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": f"city or empty for {default_location}",
                    }
                },
                "required": [],
            },
            risk="SAFE",
            reads_external=True,
            egress="network",
            non_user_allowed=True,
            handler=lambda args: (
                "weather",
                tools.get_weather(coerce_arg(args, "location") or default_location),
            ),
            prompt_hint=f'{{"location": "city or empty for {default_location}"}}',
        ),
        ToolSpec(
            name="read_file",
            description="Read a file from disk.",
            params_schema={
                "type": "object",
                "properties": {"filepath": {"type": "string", "description": "Path to file"}},
                "required": ["filepath"],
            },
            risk="SENSITIVE",
            reads_external=True,
            arg_validator=_validate_read_file,
            handler=lambda args: ("read_file", tools.read_file(coerce_arg(args, "filepath"))),
            prompt_hint='{"filepath": "..."}',
        ),
        ToolSpec(
            name="write_file",
            description="Write content to a file.",
            params_schema={
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Target file path"},
                    "content": {"type": "string", "description": "Text content to write"},
                },
                "required": ["filepath", "content"],
            },
            risk="WRITE",
            requires_confirm=True,
            mutates_files=True,
            handler=_handle_write_file,
            prompt_hint='{"filepath": "...", "content": "..."}',
        ),
        ToolSpec(
            name="execute",
            description="Execute an OS command.",
            params_schema={
                "type": "object",
                "properties": {"command": {"type": "string", "description": "Shell command"}},
                "required": ["command"],
            },
            risk="DESTRUCTIVE",
            requires_confirm=True,
            tainted_deny=True,
            handler=_handle_execute,
            prompt_hint='{"command": "..."}',
        ),
        ToolSpec(
            name="open_url",
            description="Open a URL in the default browser.",
            params_schema={
                "type": "object",
                "properties": {"url": {"type": "string", "description": "URL to open"}},
                "required": ["url"],
            },
            risk="WRITE",
            egress="browser",
            tainted_deny=True,
            handler=lambda args: ("browser", tools.open_url(coerce_arg(args, "url"))),
            prompt_hint='{"url": "https://..."}',
        ),
        ToolSpec(
            name="clipboard_read",
            description="Read text from the system clipboard.",
            params_schema={"type": "object", "properties": {}, "required": []},
            risk="SENSITIVE",
            reads_external=True,
            requires_confirm=True,
            handler=lambda args: ("clipboard", tools.clipboard_read()),
            prompt_hint="{}",
        ),
        ToolSpec(
            name="clipboard_write",
            description="Write text to the system clipboard.",
            params_schema={
                "type": "object",
                "properties": {"text": {"type": "string", "description": "Text to copy"}},
                "required": ["text"],
            },
            risk="WRITE",
            egress="clipboard",
            handler=lambda args: ("clipboard", tools.clipboard_write(coerce_arg(args, "text"))),
            prompt_hint='{"text": "..."}',
        ),
        ToolSpec(
            name="remember",
            description="Store a long-term memory fact.",
            params_schema={
                "type": "object",
                "properties": {
                    "fact": {"type": "string", "description": "Fact to remember"},
                    "category": {
                        "type": "string",
                        "description": "preference|project|personal|general",
                    },
                },
                "required": ["fact"],
            },
            risk="WRITE",
            tainted_behavior="deny_unless_user_stated",
            handler=lambda args: (
                "memory",
                tools.remember(
                    coerce_arg(args, "fact", 0),
                    coerce_arg(args, "category", 1, "general"),
                    source="model_inferred",
                ),
            ),
            prompt_hint='{"fact": "...", "category": "preference|project|personal"}',
        ),
        ToolSpec(
            name="recall",
            description="Recall long-term memories.",
            params_schema={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Search query"}},
                "required": ["query"],
            },
            risk="SAFE",
            non_user_allowed=True,
            handler=lambda args: ("memory", tools.recall(coerce_arg(args, "query"))),
            prompt_hint='{"query": "..."}',
        ),
        ToolSpec(
            name="set_reminder",
            description="Schedule a reminder.",
            params_schema={
                "type": "object",
                "properties": {
                    "message": {"type": "string", "description": "Reminder message"},
                    "delay_minutes": {"type": "number", "description": "Delay in minutes"},
                },
                "required": ["message"],
            },
            risk="WRITE",
            handler=lambda args: (
                "reminder",
                tools.set_reminder(
                    coerce_arg(args, "message", 0),
                    coerce_arg(args, "delay_minutes", 1, "5"),
                ),
            ),
            prompt_hint='{"message": "...", "delay_minutes": 5}',
        ),
        ToolSpec(
            name="list_reminders",
            description="List pending reminders.",
            params_schema={"type": "object", "properties": {}, "required": []},
            risk="SAFE",
            non_user_allowed=True,
            handler=lambda args: ("reminder", tools.list_reminders()),
            prompt_hint="{}",
        ),
        ToolSpec(
            name="cancel_reminder",
            description="Cancel a reminder by ID.",
            params_schema={
                "type": "object",
                "properties": {"reminder_id": {"type": "string", "description": "Reminder ID"}},
                "required": ["reminder_id"],
            },
            risk="WRITE",
            handler=lambda args: ("reminder", tools.cancel_reminder(coerce_arg(args, "reminder_id"))),
            prompt_hint='{"reminder_id": "..."}',
        ),
        ToolSpec(
            name="media_control",
            aliases=("media",),
            description="Control system media playback.",
            params_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "playpause|next|prev|mute|up|down",
                    }
                },
                "required": ["action"],
            },
            risk="WRITE",
            handler=lambda args: ("media", tools.media_control(coerce_arg(args, "action"))),
            prompt_hint='{"action": "playpause|next|prev|mute|up|down"}',
        ),
        ToolSpec(
            name="take_screenshot",
            aliases=("screenshot",),
            description="Capture a screenshot.",
            params_schema={"type": "object", "properties": {}, "required": []},
            risk="SENSITIVE",
            requires_confirm=True,
            handler=lambda args: ("screenshot", tools.take_screenshot()),
            prompt_hint="{}",
        ),
        ToolSpec(
            name="network_scan",
            aliases=("network",),
            description="Inspect local network interfaces.",
            params_schema={"type": "object", "properties": {}, "required": []},
            risk="SENSITIVE",
            handler=lambda args: ("network", tools.network_scan()),
            prompt_hint="{}",
        ),
        ToolSpec(
            name="manage_processes",
            aliases=("process",),
            description="List or kill OS processes.",
            params_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "list|kill"},
                    "name": {"type": "string", "description": "Exact process name"},
                },
                "required": ["action"],
            },
            risk="DESTRUCTIVE",
            arg_validator=_validate_manage_processes,
            handler=lambda args: (
                "process",
                tools.manage_processes(
                    coerce_arg(args, "action", 0, "list"),
                    coerce_arg(args, "name", 1, ""),
                ),
            ),
            prompt_hint='{"action": "list|kill", "name": "..."}',
        ),
        ToolSpec(
            name="system_power",
            aliases=("power",),
            description="Lock, sleep, or restart the system.",
            params_schema={
                "type": "object",
                "properties": {"action": {"type": "string", "description": "lock|sleep|restart"}},
                "required": ["action"],
            },
            risk="DESTRUCTIVE",
            requires_confirm=True,
            handler=lambda args: ("power", tools.system_power(coerce_arg(args, "action"))),
            prompt_hint='{"action": "lock|sleep|restart"}',
        ),
        ToolSpec(
            name="create_folder",
            description="Create a folder on disk.",
            params_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Folder path"}},
                "required": ["path"],
            },
            risk="WRITE",
            requires_confirm=True,
            mutates_files=True,
            handler=lambda args: ("os", tools.create_folder(coerce_arg(args, "path"))),
            prompt_hint='{"path": "..."}',
        ),
        ToolSpec(
            name="delete_item",
            description="Move a file or folder to trash.",
            params_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path to delete"}},
                "required": ["path"],
            },
            risk="DESTRUCTIVE",
            requires_confirm=True,
            mutates_files=True,
            handler=lambda args: ("os", tools.delete_item(coerce_arg(args, "path"))),
            prompt_hint='{"path": "..."}',
        ),
        ToolSpec(
            name="spotify_play",
            aliases=("spotify",),
            description="Play a track or query on Spotify.",
            params_schema={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Track or artist"}},
                "required": ["query"],
            },
            risk="WRITE",
            handler=lambda args: ("spotify", tools.spotify_play(coerce_arg(args, "query"))),
            prompt_hint='{"query": "..."}',
        ),
        ToolSpec(
            name="post_linkedin",
            aliases=("linkedin",),
            description="Open LinkedIn share draft.",
            params_schema={
                "type": "object",
                "properties": {"content": {"type": "string", "description": "Post content"}},
                "required": ["content"],
            },
            risk="WRITE",
            egress="browser",
            handler=lambda args: ("linkedin", tools.post_linkedin(coerce_arg(args, "content"))),
            prompt_hint='{"content": "..."}',
        ),
        ToolSpec(
            name="watch_youtube",
            aliases=("youtube",),
            description="Watch or summarize a YouTube video.",
            params_schema={
                "type": "object",
                "properties": {"url": {"type": "string", "description": "YouTube URL"}},
                "required": ["url"],
            },
            risk="SAFE",
            reads_external=True,
            egress="network",
            handler=lambda args: ("youtube", tools.watch_youtube(coerce_arg(args, "url"))),
            prompt_hint='{"url": "..."}',
        ),
        ToolSpec(
            name="push_github",
            description="Push a file to a GitHub repository.",
            params_schema={
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "owner/repo"},
                    "filepath": {"type": "string", "description": "Relative repository filepath"},
                    "content": {"type": "string", "description": "File content"},
                    "commit_msg": {"type": "string", "description": "Commit message"},
                },
                "required": ["repo", "filepath", "content"],
            },
            risk="DESTRUCTIVE",
            requires_confirm=True,
            tainted_deny=True,
            egress="network",
            handler=_handle_push_github,
            prompt_hint='{"repo": "user/repo", "filepath": "...", "content": "...", "commit_msg": "..."}',
        ),
    ]

    for spec in specs:
        registry.register(spec)

    return registry
