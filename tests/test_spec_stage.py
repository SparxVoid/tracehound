"""Tests for the spec stage (model -> TLA+ spec with TLC feedback loop).

Uses the mock LLM server for replies and the REAL TLC for checking —
every "valid spec" in these tests is verified by actual model checking.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tracehound.llm import LLMClient
from tracehound.model import Citation, ModelItem, StateModel
from tracehound.spec import SpecValidationError, build_spec
from mock_llm import MockLLMServer

REPO_ROOT = Path(__file__).resolve().parents[1]
JAR = REPO_ROOT / "tools" / "tla2tools.jar"

MODEL = StateModel(
    states=[ModelItem("state", "retries", "Counter of send attempts.", [Citation(1, 1)])],
    events=[ModelItem("event", "send", "Sends a message, bounded retries.", [Citation(2, 3)])],
    invariants=[ModelItem("invariant", "bounded", "retries never exceeds 3.", [Citation(4, 4)])],
    notes="",
)

VALID_CFG = "SPECIFICATION Spec\nINVARIANT Inv\n"

VALID_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
Inv == retries <= 3
====
"""

BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = y + 1
Next == Send
Spec == Init /\\ [][Next]_retries
Inv == retries <= 3
====
"""

INFINITE_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = retries + 1
Next == Send
Spec == Init /\\ [][Next]_retries
Inv == retries >= 0
====
"""

VIOLATING_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
Inv == retries <= 2
====
"""


def _client(base_url: str) -> LLMClient:
    return LLMClient(base_url=base_url, model="mock-model", api_key="***", retry_backoff_s=0.01)


def _reply(tla: str, cfg: str = VALID_CFG) -> str:
    return json.dumps({"tla": tla, "cfg": cfg})


def test_happy_path_pass():
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "pass"
    assert artifacts.tla == VALID_TLA
    assert "INVARIANT Inv" in artifacts.cfg
    body = srv.requests[0]["body"]
    assert "retries" in body["messages"][1]["content"]  # model was passed in


def test_violation_ends_loop_successfully():
    with MockLLMServer(responses=[_reply(VIOLATING_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "violation"
    assert artifacts.tlc_invariant == "Inv"
    assert len(artifacts.tlc_trace) == 4
    assert artifacts.tlc_trace[-1]["vars"] == {"retries": "3"}


def test_tlc_error_is_fed_back_and_fixed():
    with MockLLMServer(responses=[_reply(BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "TLC reported errors" in feedback
    assert "Unknown operator" in feedback or "Parsing or semantic analysis failed" in feedback


def test_timeout_is_fed_back_as_unbounded_state_space():
    with MockLLMServer(responses=[_reply(INFINITE_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR, tlc_timeout=4)
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "unbounded" in feedback or "too large" in feedback


def test_wrong_module_name_rejected_without_tlc():
    bad_tla = BROKEN_TLA.replace("---- MODULE Model ----", "---- MODULE Wrong ----")
    with MockLLMServer(responses=[_reply(bad_tla), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "module header" in feedback
    assert "(no TLC output)" in feedback  # structural problem: TLC never ran


def test_cfg_missing_specification_rejected():
    with MockLLMServer(responses=[_reply(VALID_TLA, "INVARIANT Inv\n"), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "SPECIFICATION" in feedback


def test_exhaustion_raises_after_five_attempts():
    with MockLLMServer(responses=[_reply(BROKEN_TLA)] * 5) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert len(srv.requests) == 5
    assert exc_info.value.attempts == 5
    assert any("TLC reported errors" in p for p in exc_info.value.problems)


def test_non_json_reply_is_retried():
    with MockLLMServer(responses=["I cannot do that.", _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "not valid JSON" in feedback


def test_artifacts_round_trip():
    with MockLLMServer(responses=[_reply(VIOLATING_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    d = artifacts.to_dict()
    assert d["module_name"] == "Model"
    assert d["tlc_status"] == "violation"
    assert d["tlc_invariant"] == "Inv"
    assert json.loads(json.dumps(d))["attempts"] == 1  # JSON-serializable
