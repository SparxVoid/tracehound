"""Tests for the OpenAI-compatible LLM client and JSON extraction.

Runs against the local mock server (tests/mock_llm.py) — deterministic,
no network, no real inference spend.
"""

from __future__ import annotations

import socket

import pytest

from tracehound.llm import LLMClient, LLMError, extract_json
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
    traceback. Timeouts are now transport-level failures: retried, then a
    clean LLMError whose message states the timeout, with no traceback."""
    with MockLLMServer(responses=["__sleep__:2"]) as srv:
        client = _client(srv.base_url, timeout=0.3, max_retries=0)
        with pytest.raises(LLMError) as exc_info:
            client.chat([{"role": "user", "content": "hi"}])
    msg = str(exc_info.value)
    assert "timed out" in msg
    assert "0.3" in msg
    assert "Traceback" not in msg
