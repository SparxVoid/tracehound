"""A local mock OpenAI-compatible chat-completions server for tests.

Serves scripted responses from ``tests.mock_llm.MockLLMServer`` so the LLM
client and the pipeline stages can be tested deterministically, without
network access and without spending real inference. This is test
infrastructure — the live endpoint is verified separately (PROGRESS.md).

Usage::

    with MockLLMServer(responses=["first reply", "second reply"]) as srv:
        client = LLMClient(base_url=srv.base_url, model="mock", api_key=***")
        text = client.chat([{"role": "user", "content": "hi"}])

Each request pops the next scripted response. A script entry can also be a
callable ``fn(request_body_dict) -> str`` for stateful behavior. If the
script runs out, the server returns a 500. All request bodies are recorded
in ``srv.requests`` for assertions.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Union

ScriptEntry = Union[str, Callable[[dict], str]]


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockLLM/0.1"

    # The actual server object is attached to the ThreadingHTTPServer subclass.
    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        if self.path != "/v1/chat/completions":
            self.send_error(404, "not found")
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except json.JSONDecodeError:
            self.send_error(400, "invalid json")
            return
        mock: MockLLMServer = self.server.mock  # type: ignore[attr-defined]
        mock.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        response = mock.next_response(body)
        if response is None:
            self.send_error(500, "mock script exhausted")
            return
        if response.startswith("__sleep__:"):
            # Scripted delay: hold the response for N seconds. When the
            # client's timeout is shorter it has already disconnected, so
            # the write below may fail harmlessly.
            time.sleep(float(response.split(":", 1)[1]))
            response = "slept"
        if response.startswith("__status__:"):
            # Scripted failure: "__status__:429" -> respond with that status.
            code = int(response.split(":", 1)[1])
            payload = json.dumps({"error": {"message": "mock scripted failure"}}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        prompt_tokens = max(1, sum(len(m.get("content", "")) for m in body.get("messages", [])) // 4)
        completion_tokens = max(1, len(response) // 4)
        payload = json.dumps(
            {
                "id": "mock-chatcmpl",
                "object": "chat.completion",
                "model": body.get("model", "mock"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": response},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            # Client disconnected (e.g. timed out on a __sleep__ response).
            pass

    def log_message(self, *args: object) -> None:  # silence request logging
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    mock: "MockLLMServer"


class MockLLMServer:
    """Context-managed mock server on an ephemeral localhost port."""

    def __init__(self, responses: list[ScriptEntry] | None = None) -> None:
        self._responses = list(responses or [])
        self.requests: list[dict] = []
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.mock = self
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def next_response(self, body: dict) -> str | None:
        if not self._responses:
            return None
        entry = self._responses.pop(0)
        return entry(body) if callable(entry) else entry

    def __enter__(self) -> "MockLLMServer":
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)
