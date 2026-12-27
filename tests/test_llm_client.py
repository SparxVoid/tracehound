"""Tests for the OpenAI-compatible LLM client and JSON extraction.

Runs against the local mock server (tests/mock_llm.py) — deterministic,
no network, no real inference spend.
"""

from __future__ import annotations

import logging
import socket
import time

import pytest

from tracehound.llm import DEFAULT_MAX_TOKENS, BudgetExceeded, LLMClient, LLMError, extract_json
from mock_llm import MockLLMServer


def _client(base_url: str, **kw) -> LLMClient:
    defaults = dict(model="mock-model", api_key="***" + "key", retry_backoff_s=0.01, max_retries=1)
    defaults.update(kw)
    return LLMClient(base_url=base_url, **defaults)


def test_chat_happy_path():
    with MockLLMServer(responses=["hello from mock"]) as srv:
        client = _client(srv.base_url)
        assert client.chat([{"role": "user", "content": "hi"}]) == "hello from mock"
    req = srv.requests[0]
    assert req["path"] == "/v1/chat/completions"
    body = req["body"]
    assert body["model"] == "mock-model"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["temperature"] == 0.0
    auth = next(v for k, v in req["headers"].items() if k.lower() == "authorization")
    # self-consistent: the header must carry the client's credential
    assert auth == "Bearer " + client.api_key


def test_chat_retries_on_server_error_then_succeeds():
    with MockLLMServer(responses=["__status__:500", "second try works"]) as srv:
        client = _client(srv.base_url)
        assert client.chat([{"role": "user", "content": "hi"}]) == "second try works"
    assert len(srv.requests) == 2


def test_chat_fails_fast_on_client_error():
    with MockLLMServer(responses=["__status__:401"]) as srv:
        client = _client(srv.base_url)
        with pytest.raises(LLMError, match="HTTP 401"):
            client.chat([{"role": "user", "content": "hi"}])
    assert len(srv.requests) == 1  # no retry on 4xx


def test_chat_connection_error_raises_llm_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listening on that port anymore
    client = _client(f"http://127.0.0.1:{port}/v1", max_retries=0)
    with pytest.raises(LLMError, match="connection error"):
        client.chat([{"role": "user", "content": "hi"}])


def test_chat_empty_content_raises():
    with MockLLMServer(responses=["   "]) as srv:
        client = _client(srv.base_url)
        with pytest.raises(LLMError, match="empty"):
            client.chat([{"role": "user", "content": "hi"}])


def test_chat_max_tokens_forwarded():
    with MockLLMServer(responses=["ok"]) as srv:
        client = _client(srv.base_url)
        client.chat([{"role": "user", "content": "hi"}], max_tokens=512)
    assert srv.requests[0]["body"]["max_tokens"] == 512


def test_extract_json_bare():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_fenced():
    text = 'Sure! Here you go:\n```json\n{"a": [1, 2]}\n```\nHope that helps.'
    assert extract_json(text) == {"a": [1, 2]}


def test_extract_json_prose_wrapped():
    text = 'The model is {"states": [], "events": [], "invariants": []} as requested.'
    assert extract_json(text)["states"] == []


def test_extract_json_braces_inside_strings():
    text = 'prefix {"text": "} not the end {", "n": 2} suffix'
    assert extract_json(text) == {"text": "} not the end {", "n": 2}


def test_extract_json_top_level_array():
    assert extract_json('garbage [{"x": 1}] tail') == [{"x": 1}]


def test_extract_json_failure_raises():
    with pytest.raises(LLMError, match="no JSON"):
        extract_json("I cannot help with that.")


def test_timeout_raises_clean_llm_error():
    """Regression (fix 4): urlopen timeouts raise TimeoutError, which is NOT
    a URLError — it used to escape chat() uncaught and surface as a raw
    traceback. Timeouts now raise a clean LLMError whose message states the
    timeout, with no traceback — and the identical request is never retried
    (see test_timeout_does_not_retry_identical_request)."""
    with MockLLMServer(responses=["__sleep__:2"]) as srv:
        client = _client(srv.base_url, timeout=0.3, max_retries=0)
        with pytest.raises(LLMError) as exc_info:
            client.chat([{"role": "user", "content": "hi"}])
    msg = str(exc_info.value)
    assert "timed out" in msg
    assert "0.3" in msg
    assert "Traceback" not in msg


# --- regression (LLM discipline): max_tokens, logging, no timeout retry, budget


def test_chat_sends_default_max_tokens():
    """Every call carries max_tokens (default 4096) — never left unset."""
    with MockLLMServer(responses=["ok"]) as srv:
        client = _client(srv.base_url)
        client.chat([{"role": "user", "content": "hi"}])
    assert srv.requests[0]["body"]["max_tokens"] == DEFAULT_MAX_TOKENS


def test_timeout_does_not_retry_identical_request():
    """An identical request is NEVER retried after a timeout: one request,
    one timeout, immediate raise — resending would only burn the module
    time budget."""
    with MockLLMServer(responses=["__sleep__:2"]) as srv:
        client = _client(srv.base_url, timeout=0.3, max_retries=3)
        with pytest.raises(LLMError, match="timed out"):
            client.chat([{"role": "user", "content": "hi"}], purpose="model")
    assert len(srv.requests) == 1  # no retry of the identical request
    entry = client.call_log[-1]
    assert entry["status"] == "timeout"
    assert entry["purpose"] == "model"


def test_chat_logs_duration_and_token_counts(caplog):
    """Every call logs its duration and token counts (logger + call_log)."""
    with MockLLMServer(responses=["ok"]) as srv:
        client = _client(srv.base_url)
        with caplog.at_level(logging.INFO, logger="tracehound.llm"):
            client.chat([{"role": "user", "content": "hi there"}], purpose="model")
    entry = client.call_log[-1]
    assert entry["status"] == "ok"
    assert entry["purpose"] == "model"
    assert entry["duration_s"] >= 0.0
    # the mock reports usage derived from the request/response sizes
    assert entry["prompt_tokens"] > 0
    assert entry["completion_tokens"] > 0
    assert entry["total_tokens"] == entry["prompt_tokens"] + entry["completion_tokens"]
    assert any(
        "llm call [model]" in r.getMessage() and "total=" in r.getMessage()
        for r in caplog.records
    )


def test_budget_exceeded_raises_without_calling_endpoint():
    """The module time budget is a hard stop: BudgetExceeded (deliberately
    NOT an LLMError, so stage handlers cannot swallow it) is raised before
    the endpoint is hit, and recorded in call_log."""
    assert not issubclass(BudgetExceeded, LLMError)
    with MockLLMServer(responses=["ok"]) as srv:
        client = _client(srv.base_url, deadline=time.monotonic() - 1.0)
        with pytest.raises(BudgetExceeded):
            client.chat([{"role": "user", "content": "hi"}], purpose="model")
    assert len(srv.requests) == 0  # never hit the endpoint
    assert client.call_log[-1]["status"] == "budget"


def test_deadline_caps_in_flight_request_timeout():
    """An in-flight call never pushes past the module budget: the request
    timeout shrinks to the remaining budget."""
    with MockLLMServer(responses=["__sleep__:2"]) as srv:
        client = _client(srv.base_url, timeout=30.0, deadline=time.monotonic() + 0.3)
        with pytest.raises(LLMError, match="timed out"):
            client.chat([{"role": "user", "content": "hi"}])
    assert client.call_log[-1]["status"] == "timeout"
