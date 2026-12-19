"""Local http.server fake Ollama server for hermetic tests."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import time
from typing import Any


class FakeOllamaState:
    def __init__(self) -> None:
        self.models: list[str] = ["gemma4:e2b", "llama3.2:3b"]
        self.capabilities_by_model: dict[str, list[str]] = {
            "gemma4:e2b": ["tools"],
            "llama3.2:3b": [],
        }
        self.chat_requests: list[dict[str, Any]] = []
        self.next_reply: str = '{"answer": "Hello from fake Ollama!"}'
        self.next_tool_calls: list[dict[str, Any]] = []
        self.delay_seconds: float = 0.0
        self.stream_response: bool = False
        self.stream_chunks: list[str] = []
        self.stream_chunk_delay: float = 0.0


def start_fake_ollama_server():
    state = FakeOllamaState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if state.delay_seconds > 0:
                time.sleep(state.delay_seconds)
            if self.path == "/api/tags":
                self._send_json(
                    200, {"models": [{"name": m} for m in state.models]}
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            if state.delay_seconds > 0:
                time.sleep(state.delay_seconds)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(raw)

            if self.path == "/api/show":
                model = body.get("model", "")
                if model not in state.models:
                    self._send_json(404, {"error": f"model '{model}' not found"})
                    return
                caps = state.capabilities_by_model.get(model, [])
                self._send_json(200, {"capabilities": caps})
                return

            if self.path == "/api/chat":
                state.chat_requests.append(body)
                model = body.get("model", "")
                if model and model not in state.models:
                    self._send_json(404, {"error": f"model '{model}' not found"})
                    return
                if body.get("keep_alive") == 0 and not body.get("messages"):
                    self._send_json(200, {"model": model, "message": {"role": "assistant", "content": ""}})
                    return
                if body.get("stream") and (state.stream_response or state.stream_chunks):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.flush()
                    chunks = state.stream_chunks or [state.next_reply]
                    for idx, chunk in enumerate(chunks):
                        line = json.dumps(
                            {"model": model, "message": {"role": "assistant", "content": chunk}, "done": False}
                        ) + "\n"
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                        if state.stream_chunk_delay > 0 and idx < len(chunks) - 1:
                            time.sleep(state.stream_chunk_delay)
                    done_line = json.dumps(
                        {"model": model, "message": {"role": "assistant", "content": ""}, "done": True}
                    ) + "\n"
                    self.wfile.write(done_line.encode("utf-8"))
                    self.wfile.flush()
                    return
                msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": state.next_reply,
                }
                if state.next_tool_calls:
                    msg["tool_calls"] = state.next_tool_calls
                self._send_json(200, {"model": model, "message": msg})
                return

            self._send_json(404, {"error": "not found"})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host = f"http://127.0.0.1:{server.server_port}"
    return server, host, state
