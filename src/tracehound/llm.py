"""Minimal OpenAI-compatible chat-completions client (stdlib only).

One focused responsibility: send a small, focused chat request and return
the assistant's text. Retries happen only at the transport level (5xx /
connection errors); 4xx responses fail fast because they will not fix
themselves. An identical request is NEVER retried after a timeout — a
timeout raises immediately, because resending the same request would only
burn the module time budget. Every call sends max_tokens, logs its duration
and token usage (``tracehound.llm``) and appends to ``call_log`` (persisted
by the pipeline as ``llm_calls.jsonl``). A ``deadline`` (monotonic) caps the
total time per module: exceeding it raises :class:`BudgetExceeded`, which
the pipeline reports as an inconclusive run. JSON extraction for LLM replies
lives in :func:`extract_json`.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

DEFAULT_TIMEOUT_S = 1800.0
DEFAULT_MAX_TOKENS = 16384
RETRIABLE_STATUS = {429, 500, 502, 503, 504}

_log = logging.getLogger("tracehound.llm")


class LLMError(Exception):
    """Raised when the LLM endpoint cannot deliver a usable response."""


class BudgetExceeded(Exception):
    """The total per-module time limit was exceeded.

    Deliberately NOT a subclass of LLMError: the stage handlers catch
    LLMError and would feed it back / retry, but the budget is a hard stop
    that must propagate to the pipeline, which reports the run as
    inconclusive.
    """


@dataclass
class LLMClient:
    base_url: str  # e.g. http://127.0.0.1:8080/v1 (no trailing slash)
    model: str
    api_key: str
    timeout: float = DEFAULT_TIMEOUT_S
    max_retries: int = 2  # transport-level retries after the first attempt
    retry_backoff_s: float = 1.5
    max_tokens: int = DEFAULT_MAX_TOKENS
    # Monotonic cutoff for the whole module run; None disables the budget.
    deadline: float | None = None
    _extra: dict[str, Any] = field(default_factory=dict, repr=False)
    # Per-call record: purpose, duration_s, token counts, status. The
    # pipeline persists it as runs/<id>/llm_calls.jsonl.
    call_log: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        purpose: str = "",
    ) -> str:
        """Send a chat completion request; return the first choice's content.

        ``purpose`` labels the call in the log and ``call_log`` (e.g.
        "model", "spec", "repro", "verify:<name>").
        """
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": self.max_tokens if max_tokens is None else max_tokens,
        }
        body.update(self._extra)
        url = self.base_url.rstrip("/") + "/chat/completions"
        data = json.dumps(body).encode("utf-8")

        started = time.monotonic()
        request_timeout = self.timeout
        if self.deadline is not None:
            remaining = self.deadline - started
            if remaining <= 0:
                self._log_call(
                    purpose, 0.0, status="budget",
                    error="module time limit exceeded",
                )
                raise BudgetExceeded(
                    f"module time limit exceeded before LLM call "
                    f"{purpose or '<unlabeled>'}"
                )
            # Never let an in-flight call push past the module budget.
            request_timeout = max(min(self.timeout, remaining), 0.05)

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
                with urllib.request.urlopen(request, timeout=request_timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                content = self._extract_content(payload)
                usage = payload.get("usage") or {}
                self._log_call(
                    purpose,
                    time.monotonic() - started,
                    prompt=usage.get("prompt_tokens"),
                    completion=usage.get("completion_tokens"),
                    total=usage.get("total_tokens"),
                    status="ok",
                )
                return content
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                if exc.code in RETRIABLE_STATUS and attempt < self.max_retries:
                    last_error = LLMError(f"HTTP {exc.code}: {detail}")
                    continue
                self._log_call(
                    purpose, time.monotonic() - started,
                    status="error", error=f"HTTP {exc.code}",
                )
                raise LLMError(f"HTTP {exc.code} from {url}: {detail}") from None
            except urllib.error.URLError as exc:
                if attempt < self.max_retries:
                    last_error = LLMError(f"connection error: {exc.reason}")
                    continue
                self._log_call(
                    purpose, time.monotonic() - started,
                    status="error", error=f"connection error: {exc.reason}",
                )
                raise LLMError(f"connection error talking to {url}: {exc.reason}") from None
            except TimeoutError:
                # urlopen raises TimeoutError (socket.timeout) on a timeout;
                # it is NOT a URLError. An identical request is NEVER retried
                # after a timeout: resending it would only burn the module
                # time budget, so this raises immediately.
                self._log_call(
                    purpose, time.monotonic() - started,
                    status="timeout", error=f"timed out after {request_timeout}s",
                )
                raise LLMError(
                    f"LLM request timed out after {request_timeout}s talking to "
                    f"{url}; not retrying the identical request"
                ) from None
            except OSError as exc:
                # Transport-level failures urllib does not wrap (e.g. a
                # connection reset while reading the response).
                if attempt < self.max_retries:
                    last_error = LLMError(f"connection error: {exc}")
                    continue
                self._log_call(
                    purpose, time.monotonic() - started,
                    status="error", error=f"connection error: {exc}",
                )
                raise LLMError(f"connection error talking to {url}: {exc}") from None
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                self._log_call(
                    purpose, time.monotonic() - started,
                    status="error", error=f"malformed response: {exc}",
                )
                raise LLMError(f"malformed response from {url}: {exc}") from None
        self._log_call(
            purpose, time.monotonic() - started,
            status="error", error=f"retries exhausted: {last_error}",
        )
        raise LLMError(f"retries exhausted: {last_error}")

    def _log_call(
        self,
        purpose: str,
        duration_s: float,
        *,
        prompt: int | None = None,
        completion: int | None = None,
        total: int | None = None,
        status: str = "ok",
        error: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "purpose": purpose,
            "duration_s": round(duration_s, 3),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
            "status": status,
        }
        if error:
            entry["error"] = error
        self.call_log.append(entry)
        if status == "ok":
            _log.info(
                "llm call [%s] %.2fs tokens prompt=%s completion=%s total=%s",
                purpose or "?", duration_s, prompt, completion, total,
            )
        else:
            _log.warning(
                "llm call [%s] %.2fs status=%s error=%s",
                purpose or "?", duration_s, status, error,
            )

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
