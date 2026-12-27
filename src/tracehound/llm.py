"""Minimal OpenAI-compatible chat-completions client (stdlib only).

One focused responsibility: send a small, focused chat request and return
the assistant's text. Retries happen only at the transport level (5xx /
connection errors); 4xx responses fail fast because they will not fix
themselves. JSON extraction for LLM replies lives in :func:`extract_json`.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

DEFAULT_TIMEOUT_S = 1800.0
RETRIABLE_STATUS = {429, 500, 502, 503, 504}


class LLMError(Exception):
    """Raised when the LLM endpoint cannot deliver a usable response."""


@dataclass
class LLMClient:
    base_url: str  # e.g. http://127.0.0.1:8080/v1 (no trailing slash)
    model: str
    api_key: str
    timeout: float = DEFAULT_TIMEOUT_S
    max_retries: int = 2  # transport-level retries after the first attempt
    retry_backoff_s: float = 1.5
    _extra: dict[str, Any] = field(default_factory=dict, repr=False)

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> str:
        """Send a chat completion request; return the first choice's content."""
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        body.update(self._extra)
        url = self.base_url.rstrip("/") + "/chat/completions"
        data = json.dumps(body).encode("utf-8")

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                time.sleep(self.retry_backoff_s * attempt)
            request = urllib.request.Request(
                url,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                return self._extract_content(payload)
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                if exc.code in RETRIABLE_STATUS and attempt < self.max_retries:
                    last_error = LLMError(f"HTTP {exc.code}: {detail}")
                    continue
                raise LLMError(f"HTTP {exc.code} from {url}: {detail}") from None
            except urllib.error.URLError as exc:
                if attempt < self.max_retries:
                    last_error = LLMError(f"connection error: {exc.reason}")
                    continue
                raise LLMError(f"connection error talking to {url}: {exc.reason}") from None
            except TimeoutError:
                # urlopen raises TimeoutError (socket.timeout) on a timeout;
                # it is NOT a URLError and used to escape chat() uncaught.
                if attempt < self.max_retries:
                    last_error = LLMError(f"request timed out after {self.timeout}s")
                    continue
                raise LLMError(
                    f"LLM request timed out after {self.timeout}s talking to {url}"
                ) from None
            except OSError as exc:
                # Transport-level failures urllib does not wrap (e.g. a
                # connection reset while reading the response).
                if attempt < self.max_retries:
                    last_error = LLMError(f"connection error: {exc}")
                    continue
                raise LLMError(f"connection error talking to {url}: {exc}") from None
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                raise LLMError(f"malformed response from {url}: {exc}") from None
        raise LLMError(f"retries exhausted: {last_error}")

    @staticmethod
    def _extract_content(payload: dict[str, Any]) -> str:
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"response lacks choices[0].message.content: {payload!r:.300}")
        if not isinstance(content, str) or not content.strip():
            raise LLMError("response content is empty")
        return content


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n(.*?)```", re.DOTALL)


def extract_json(text: str) -> Any:
    """Extract the first JSON value from an LLM reply.

    Tries, in order: direct parse; a fenced ```json``` block; a scan for the
    first balanced ``{...}`` or ``[...]`` block. Raises ``LLMError`` when no
    JSON value can be recovered — callers must never guess.
    """
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = _FENCE_RE.search(text)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    # Try candidate start positions in the order they appear in the text,
    # so a top-level array is not skipped in favor of an inner object.
    for start in sorted(m.start() for m in re.finditer(r"[\[{]", text)):
        opener = text[start]
        closer = "}" if opener == "{" else "]"
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    candidate = text[start : i + 1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        break
    raise LLMError("no JSON value found in LLM reply")
