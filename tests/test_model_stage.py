"""Tests for the model stage (source -> states/events/invariants with citations).

Uses the mock LLM server: deterministic, no real inference.
"""

from __future__ import annotations

import json

import pytest

from tracehound.llm import LLMClient
from tracehound.model import ModelValidationError, build_model
from mock_llm import MockLLMServer

SAMPLE = """\
import threading

_lock = threading.Lock()
_retries = 0
inbox = []

def send(msg):
    global _retries
    with _lock:
        _retries += 1
    if _retries > 3:
        return False
    inbox.append(msg)
    return True
"""

_LINES = SAMPLE.splitlines()


def _line_of(fragment: str) -> int:
    for i, line in enumerate(_LINES, start=1):
        if fragment in line:
            return i
    raise AssertionError(f"fragment not found in sample: {fragment!r}")


def _valid_model() -> dict:
    return {
        "states": [
            {
                "name": "_retries",
                "description": "Counter of send attempts.",
                "citations": [{"start_line": _line_of("_retries = 0"), "end_line": _line_of("_retries = 0")}],
            },
            {
                "name": "inbox",
                "description": "List of accepted messages.",
                "citations": [{"start_line": _line_of("inbox = []"), "end_line": _line_of("inbox = []")}],
            },
        ],
        "events": [
            {
                "name": "send",
                "description": "Attempts to deliver a message, retrying under a lock.",
                "citations": [
                    {"start_line": _line_of("def send"), "end_line": _line_of("return True")},
                ],
            },
        ],
        "invariants": [
            {
                "name": "retry_bound",
                "description": "send() returns False once _retries exceeds 3.",
                "citations": [{"start_line": _line_of("if _retries > 3"), "end_line": _line_of("return False")}],
            },
        ],
        "notes": "",
    }


def _client(base_url: str) -> LLMClient:
    return LLMClient(base_url=base_url, model="mock-model", api_key="***", retry_backoff_s=0.01)


def test_happy_path():
    with MockLLMServer(responses=[json.dumps(_valid_model())]) as srv:
        model = build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert [s.name for s in model.states] == ["_retries", "inbox"]
    assert [e.name for e in model.events] == ["send"]
    assert [i.name for i in model.invariants] == ["retry_bound"]
    body = srv.requests[0]["body"]
    assert body["temperature"] == 0.0
    system = body["messages"][0]["content"]
    user = body["messages"][1]["content"]
    assert "L1: import threading" in user  # line numbering present
    assert "L11:" in user and "return False" in user
    assert system  # system prompt sent


def test_bad_line_number_triggers_feedback_retry():
    bad = _valid_model()
    bad["states"][0]["citations"] = [{"start_line": 9999, "end_line": 9999}]
    with MockLLMServer(responses=[json.dumps(bad), json.dumps(_valid_model())]) as srv:
        model = build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert model.states[0].name == "_retries"
    assert len(srv.requests) == 2
    second_user = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "out of range" in second_user  # feedback was sent


def test_bad_quote_triggers_feedback_retry():
    bad = _valid_model()
    bad["events"][0]["citations"][0]["quote"] = "this quote does not exist in the code"
    with MockLLMServer(responses=[json.dumps(bad), json.dumps(_valid_model())]) as srv:
        model = build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert model.events[0].name == "send"
    second_user = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "verbatim" in second_user


def test_good_quote_accepted():
    good = _valid_model()
    line = _line_of("inbox.append(msg)")
    good["states"][1]["citations"].append(
        {"start_line": line, "end_line": line, "quote": _LINES[line - 1].strip()}
    )
    with MockLLMServer(responses=[json.dumps(good)]) as srv:
        model = build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert len(model.states[1].citations) == 2


def test_exhausted_attempts_raise():
    bad = _valid_model()
    bad["states"] = [
        {"name": "x", "description": "d", "citations": [{"start_line": 0, "end_line": 1}]}
    ]
    with MockLLMServer(responses=[json.dumps(bad)] * 3) as srv:
        with pytest.raises(ModelValidationError) as exc_info:
            build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert len(srv.requests) == 3
    assert any("out of range" in p for p in exc_info.value.problems)


def test_non_json_reply_is_retried():
    with MockLLMServer(responses=["I cannot model this.", json.dumps(_valid_model())]) as srv:
        model = build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert model.invariants
    second_user = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "not a valid model JSON object" in second_user


def test_fenced_json_reply_accepted():
    reply = "```json\n" + json.dumps(_valid_model()) + "\n```"
    with MockLLMServer(responses=[reply]) as srv:
        model = build_model(_client(srv.base_url), SAMPLE, "sample.py")
    assert [s.name for s in model.states] == ["_retries", "inbox"]


def test_empty_source_rejected():
    reply = json.dumps(_valid_model())
    with MockLLMServer(responses=[reply] * 3) as srv:
        with pytest.raises(ModelValidationError, match="empty"):
            build_model(_client(srv.base_url), "", "empty.py")
    assert len(srv.requests) == 3
