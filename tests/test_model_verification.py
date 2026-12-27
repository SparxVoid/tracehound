"""Tests for invariant grounding verification.

An invariant may only be reported as a confirmed bug when an explicit
requirement (docstring or requirements file) states it AND a separate
adversarial LLM call cannot reject that claim. These tests pin the
verification rules: structural citation checks, the adversarial call, and
fail-safe behaviour (verification problems never confirm anything).

Uses the mock LLM server: deterministic, no real inference.
"""

from __future__ import annotations

import json

import pytest

from tracehound.llm import LLMClient
from tracehound.model import (
    Citation,
    ModelItem,
    StateModel,
    _docstring_ranges,
    find_requirements_file,
    verify_invariants,
)
from mock_llm import MockLLMServer

# Fixture source: the requirement lives in the module docstring (lines 1-4).
SOURCE = '''\
"""Counter module.

REQUIREMENT: the counter never exceeds 7.
"""
MAX = 9


def bump(state):
    return state + 1
'''


def _model(inv_desc: str = "the counter never exceeds 7", cite: tuple = (3, 3), file: str = "") -> StateModel:
    return StateModel(
        states=[],
        events=[],
        invariants=[
            ModelItem(
                "invariant",
                "upper_seven",
                inv_desc,
                [Citation(start_line=cite[0], end_line=cite[1], file=file)],
            )
        ],
        notes="",
    )


def _client(base_url: str) -> LLMClient:
    return LLMClient(base_url=base_url, model="mock-model", api_key=("mock" + chr(45) + "key"),
                     retry_backoff_s=0.01)


def _accept(reason: str = "the quote states the bound explicitly") -> str:
    return json.dumps({"verdict": "accept", "reason": reason})


def test_accepted_grounded_and_prompt_content():
    """An explicit accept grounds the invariant; the adversarial call must
    carry the invariant, the quoted text and a reject-first stance."""
    with MockLLMServer(responses=[_accept()]) as srv:
        checks = verify_invariants(_client(srv.base_url), _model(), SOURCE)
    assert len(checks) == 1
    assert checks[0].grounded is True
    assert checks[0].verdict == "accepted"
    body = srv.requests[0]["body"]
    assert body["temperature"] == 0.0
    system = body["messages"][0]["content"]
    user = body["messages"][1]["content"]
    assert "REJECT" in system  # adversarial stance
    assert "upper_seven" in user
    assert "never exceeds 7" in user  # the quoted requirement text
    assert "Try to reject" in user


def test_rejected_is_ungrounded_with_reason():
    with MockLLMServer(
        responses=[json.dumps({"verdict": "reject", "reason": "the quote says something else"})]
    ) as srv:
        checks = verify_invariants(
            _client(srv.base_url), _model(inv_desc="the counter never exceeds 5"), SOURCE
        )
    assert checks[0].grounded is False
    assert checks[0].verdict == "rejected"
    assert "something else" in checks[0].reason


def test_code_citation_is_invalid_without_llm_call():
    """Ordinary code is not a requirement: structural failure short-circuits
    before any LLM call."""
    with MockLLMServer(responses=[]) as srv:
        checks = verify_invariants(_client(srv.base_url), _model(cite=(8, 8)), SOURCE)
    assert checks[0].grounded is False
    assert checks[0].verdict == "invalid_citation"
    assert "docstring" in checks[0].reason
    assert srv.requests == []


def test_failed_verification_call_is_ungrounded_never_raises():
    """A broken endpoint must not confirm anything and must not crash the
    pipeline: verdict 'unavailable', grounded False."""
    with MockLLMServer(responses=[]) as srv:  # script exhausted -> 500
        checks = verify_invariants(_client(srv.base_url), _model(), SOURCE)
    assert checks[0].grounded is False
    assert checks[0].verdict == "unavailable"
    assert "verification call failed" in checks[0].reason


def test_malformed_verdict_is_ungrounded():
    with MockLLMServer(responses=["I think it is fine, honestly"]) as srv:
        checks = verify_invariants(_client(srv.base_url), _model(), SOURCE)
    assert checks[0].grounded is False
    assert checks[0].verdict == "unavailable"


def test_requirements_file_citation_grounded():
    req_text = "# Requirements\n\nThe counter never exceeds 7.\n"
    model = _model(cite=(3, 3), file="requirements")
    with MockLLMServer(responses=[_accept()]) as srv:
        checks = verify_invariants(_client(srv.base_url), model, SOURCE, req_text)
    assert checks[0].grounded is True
    user = srv.requests[0]["body"]["messages"][1]["content"]
    assert "never exceeds 7" in user


def test_docstring_ranges_and_requirements_discovery(tmp_path):
    ranges = _docstring_ranges(SOURCE)
    assert (1, 4) in ranges  # module docstring spans lines 1-4
    assert _docstring_ranges("def f():\n    return 1\n") == []  # no docstring
    assert _docstring_ranges("not python at all ((( ") == []  # syntax error tolerated
    assert find_requirements_file(tmp_path) is None
    (tmp_path / "REQUIREMENTS.md").write_text("# Req\n\nRule one.\n", encoding="utf-8")
    assert find_requirements_file(tmp_path).name == "REQUIREMENTS.md"


def test_one_call_per_invariant():
    """Each invariant gets its own small adversarial call (focused prompts)."""
    model = StateModel(
        states=[],
        events=[],
        invariants=[
            ModelItem("invariant", "inv_a", "property a", [Citation(3, 3)]),
            ModelItem("invariant", "inv_b", "property b", [Citation(3, 3)]),
        ],
        notes="",
    )
    with MockLLMServer(responses=[_accept("a ok"), _accept("b ok")]) as srv:
        checks = verify_invariants(_client(srv.base_url), model, SOURCE)
    assert [c.name for c in checks] == ["inv_a", "inv_b"]
    assert all(c.grounded for c in checks)
    assert len(srv.requests) == 2
    # each call mentions exactly its own invariant
    assert "inv_a" in srv.requests[0]["body"]["messages"][1]["content"]
    assert "inv_b" in srv.requests[1]["body"]["messages"][1]["content"]
