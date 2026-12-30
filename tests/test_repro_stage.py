"""Tests for the reproduction stage (counterexample trace -> harness-executed plan).

The LLM no longer writes Python. It returns a JSON *plan* (setup / steps /
check); the harness executes it against the original module — calling only
public methods, in the trace's action order — and evaluates the check with a
small allowlisted evaluator. Uses the mock LLM server for plan generation and
REAL subprocess runs against real (buggy / fixed) Python modules in tmp dirs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tracehound.llm import LLMClient
from tracehound.repro import (
    ReproError,
    build_repro_plan,
    eval_check,
    render_plan_text,
    reproduce,
    run_repro_plan,
    validate_plan,
)
from tracehound.tlc import TraceState
from mock_llm import MockLLMServer

# --- function-based fixture: retry bound off by one --------------------------
# A small module with one known bug: the retry bound is off by one, so
# MAX_RETRIES + 1 sends succeed instead of MAX_RETRIES.
BUGGY_SOURCE = """\
MAX_RETRIES = 3
_retries = 0


def send():
    global _retries
    _retries += 1
    if _retries <= MAX_RETRIES + 1:
        return True
    return False


def reset():
    global _retries
    _retries = 0
"""

FIXED_SOURCE = BUGGY_SOURCE.replace("MAX_RETRIES + 1", "MAX_RETRIES")

# A TLC counterexample trace: the initial predicate plus four Send actions.
TRACE = [
    TraceState(1, "Initial predicate", {"_retries": "0"}),
    TraceState(2, "Send line 5, col 9 of module Model", {"_retries": "1"}),
    TraceState(3, "Send line 5, col 9 of module Model", {"_retries": "2"}),
    TraceState(4, "Send line 5, col 9 of module Model", {"_retries": "3"}),
    TraceState(5, "Send line 5, col 9 of module Model", {"_retries": "4"}),
]

INVARIANT_NAME = "success_bound"
INVARIANT_DESC = "at most MAX_RETRIES sends succeed"

# The requirement text QUOTED FROM THE SOURCE — what the verification cites
# (InvariantCheck.cited_text) and what the confirm-judge must judge the check
# against; never the model-written description (INVARIANT_DESC et al.).
CITED_FUNC = "REQUIREMENT: at most MAX_RETRIES sends succeed"
CITED_CLASS = "REQUIREMENT: successes never exceed the limit"
CITED_INBOX = "REQUIREMENT: delivered never contains duplicates"
CITED_ENV = "REQUIREMENT: no secrets leak into the reproduction child"

# A valid plan: four send() steps (matching the trace's four actions), the
# invariant check "not all four sends succeeded". Buggy code succeeds four
# times -> check false -> confirmed; fixed code fails the fourth -> true.
GOOD_PLAN = {
    "steps": [
        {"method": "send", "args": [], "result": "r1"},
        {"method": "send", "args": [], "result": "r2"},
        {"method": "send", "args": [], "result": "r3"},
        {"method": "send", "args": [], "result": "r4"},
    ],
    "check": "not (r1 and r2 and r3 and r4)",
}

# --- class-based fixture: Counter (exercises the setup path) -----------------
CLASS_BUGGY_SOURCE = """\
class Counter:
    def __init__(self, limit=3):
        self.limit = limit
        self.count = 0
        self.successes = []

    def increment(self):
        if self.count < self.limit + 1:
            self.count += 1
            self.successes.append(self.count)
            return True
        return False
"""

CLASS_FIXED_SOURCE = CLASS_BUGGY_SOURCE.replace("self.limit + 1", "self.limit")

CLASS_TRACE = [
    TraceState(1, "Initial predicate", {"count": "0"}),
    TraceState(2, "Increment line 8, col 9 of module Model", {"count": "1"}),
    TraceState(3, "Increment line 8, col 9 of module Model", {"count": "2"}),
    TraceState(4, "Increment line 8, col 9 of module Model", {"count": "3"}),
    TraceState(5, "Increment line 8, col 9 of module Model", {"count": "4"}),
]

CLASS_GOOD_PLAN = {
    "setup": {"class": "Counter", "args": [3]},
    "steps": [{"method": "increment"} for _ in range(4)],
    "check": "len(obj.successes) <= obj.limit",
}

# A check that DEMANDS MORE than the cited requirement: the requirement is
# "successes never exceed the limit" (len(successes) <= limit), but this check
# also demands obj.count < obj.limit — a condition the requirement does not
# impose. On the FIXED Counter (3 successes, limit 3) the requirement HOLDS
# yet the check is FALSE (obj.count < obj.limit is 3 < 3), so a naive
# confirmation would be a false positive. The confirm-judge must catch this.
OVERREACH_PLAN = {
    "setup": {"class": "Counter", "args": [3]},
    "steps": [{"method": "increment"} for _ in range(4)],
    "check": "len(obj.successes) <= obj.limit and obj.count < obj.limit",
}

# The confirm-judge's explicit approval: the check follows from the cited
# requirement alone. CONFIRMED requires it — every scripted confirmed run
# needs one more mock response for this independent call.
JUDGE_APPROVE = json.dumps(
    {"follows": True, "reason": "the check captures exactly the requirement"}
)

# --- judge-context fixture: the live rejection shape --------------------------
# Requirement "Each message is transmitted at most MAX_TRANSMISSIONS times",
# check "len(obj.wire) <= 3" over send(1) + three timeout(1): from the
# requirement + check alone the judge cannot see that only one message is
# involved or that MAX_TRANSMISSIONS is 3. The judge must also receive the
# executed steps and the module constants — then the false check after
# exactly these steps proves the violation (wire grows past the bound while
# only message 1 is driven).
JUDGE_CONTEXT_SOURCE = '''\
"""Transmission module.

REQUIREMENT: Each message is transmitted at most MAX_TRANSMISSIONS times.
"""
MAX_TRANSMISSIONS = 3
wire = []


def send(message):
    wire.append(("send", message))
    return True


def timeout(message):
    wire.append(("timeout", message))
    return False
'''

JUDGE_CONTEXT_TRACE = [
    TraceState(1, "Initial predicate", {"wire": "[]"}),
    TraceState(2, "Send(1) line 9, col 5 of module Model", {"wire": "[('send', 1)]"}),
    TraceState(3, "Timeout(1) line 14, col 5 of module Model",
               {"wire": "[('send', 1), ('timeout', 1)]"}),
    TraceState(4, "Timeout(1) line 14, col 5 of module Model", {"wire": "..."}),
    TraceState(5, "Timeout(1) line 14, col 5 of module Model", {"wire": "..."}),
]

# The check uses the literal 3 (a check may not reference module names —
# validate_check binds only obj and step results); the judge resolves the
# literal against the MAX_TRANSMISSIONS constant it is given.
JUDGE_CONTEXT_PLAN = {
    "steps": [
        {"method": "send", "args": [1], "result": "s1"},
        {"method": "timeout", "args": [1], "result": "t1"},
        {"method": "timeout", "args": [1], "result": "t2"},
        {"method": "timeout", "args": [1], "result": "t3"},
    ],
    "check": "len(obj.wire) <= 3",
}

# --- correct Inbox (review shape B) ------------------------------------------
INBOX_SOURCE = """\
class Inbox:
    def __init__(self):
        self.delivered = []
        self.ahead = set()
        self.low = 1

    def receive(self, seq):
        if seq < self.low or seq in self.ahead:
            return False
        self.delivered.append(seq)
        self.ahead.add(seq)
        while self.low in self.ahead:
            self.low += 1
        return True
"""

INBOX_TRACE = [
    TraceState(1, "Initial predicate", {"delivered": "[]"}),
    TraceState(2, "Receive line 10, col 9 of module Model", {"seq": "1"}),
    TraceState(3, "Receive line 10, col 9 of module Model", {"seq": "2"}),
    TraceState(4, "Receive line 10, col 9 of module Model", {"seq": "1"}),
]

INBOX_PLAN = {
    "setup": {"class": "Inbox", "args": []},
    "steps": [
        {"method": "receive", "args": [1]},
        {"method": "receive", "args": [2]},
        {"method": "receive", "args": [1]},
    ],
    "check": "len(set(obj.delivered)) == len(obj.delivered)",
}

# --- finding 2 end-to-end fixture: a module that reports the child env --------
ENV_PROBE_SOURCE = """\
import os


def leaked():
    return sorted(
        k for k in os.environ
        if k.upper().startswith("TRACEHOUND") or k.upper() == "GITHUB_TOKEN"
    )
"""

ENV_PROBE_TRACE = [
    TraceState(1, "Initial predicate", {}),
    TraceState(2, "Leaked line 5, col 12 of module Model", {}),
]

# --- finding 6 fixtures: stdlib / non-identifier module names ----------------
TYPES_MODULE_SOURCE = """\
MAX_SENDS = 3
_sends = 0


def send():
    global _sends
    _sends += 1
    return _sends <= MAX_SENDS + 1
"""

TYPES_PLAN = {
    "steps": [
        {"method": "send", "args": [], "result": "r1"},
        {"method": "send", "args": [], "result": "r2"},
        {"method": "send", "args": [], "result": "r3"},
        {"method": "send", "args": [], "result": "r4"},
    ],
    "check": "not (r1 and r2 and r3 and r4)",
}


def _client(base_url: str) -> LLMClient:
    return LLMClient(base_url=base_url, model="mock-model", api_key="***", retry_backoff_s=0.01)


def _reply(plan: dict) -> str:
    return json.dumps(plan)


def _write_source(tmp_path: Path, source: str, name: str = "retry_counter.py") -> Path:
    p = tmp_path / "src" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(source, encoding="utf-8")
    return p


# --- core confirmation rule ---------------------------------------------------

def test_confirmed_on_buggy_code(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_PLAN), JUDGE_APPROVE]) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    assert result.confirmed
    assert result.check_value is False
    assert result.attempts == 1
    # the harness executed every step, in order
    assert len(result.step_log) == 4
    assert result.step_log[0].startswith("1. send()")


def test_unconfirmed_on_fixed_code(tmp_path):
    source = _write_source(tmp_path, FIXED_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert not result.confirmed
    assert result.check_value is True


def test_confirmed_on_buggy_class_setup(tmp_path):
    """The setup path: instantiate the class, run the steps, evaluate the check."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN), JUDGE_APPROVE]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    assert result.confirmed
    assert result.check_value is False
    assert len(result.step_log) == 4


def test_overreaching_check_is_judged_unconfirmed(tmp_path):
    """A confirmed finding can rest on a check that DEMANDS MORE than the
    cited requirement. Seen live: requirement "transmitted at most
    MAX_TRANSMISSIONS times", check "len(obj.wire) <= 3 and
    obj.tries[1] == len(obj.wire)", false after one send — the second
    conjunct is not part of the requirement, so the false check did not
    prove the requirement was violated. Before reporting CONFIRMED an
    independent LLM call judges whether the check follows from the cited
    requirement alone; if not, the finding is reported unconfirmed with the
    judge's reason. Here the requirement HOLDS on the fixed Counter yet the
    overreaching check is false — the judge must downgrade it."""
    source = _write_source(tmp_path, CLASS_FIXED_SOURCE, name="counter.py")
    judge_no = json.dumps({
        "follows": False,
        "reason": "the check also demands obj.count < obj.limit, which the "
                  "requirement does not impose",
    })
    with MockLLMServer(responses=[_reply(OVERREACH_PLAN), judge_no]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.confirmed is False
    assert result.check_value is False  # the check itself ran and was false
    # the judge's reason is reported
    assert any("obj.count < obj.limit" in p for p in result.problems)
    # the judge is an INDEPENDENT call: plan + judge = two LLM requests
    assert len(srv.requests) == 2


def test_faithful_check_stays_confirmed_when_judged(tmp_path):
    """The judge confirms a faithful check: the buggy Counter lets the
    successes exceed the limit, the check captures exactly the requirement,
    it evaluates false, and the independent judge finds it follows from the
    requirement alone -> the finding stays CONFIRMED. The judge can only
    downgrade, never upgrade an unconfirmed finding."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    judge_yes = json.dumps({"follows": True, "reason": "the check captures the requirement"})
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN), judge_yes]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    assert result.confirmed
    assert result.check_value is False
    assert len(srv.requests) == 2  # plan + judge


def test_judge_failure_downgrades_confirmed_to_unconfirmed(tmp_path):
    """CONFIRMED requires the judge's explicit approval. When the judge call
    itself fails (endpoint error, retries exhausted), nobody approved the
    check: the finding is reported unconfirmed with the reason — a
    confirmation that could not be independently judged is not a
    confirmation."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    # The script holds only the plan reply: the judge call hits the
    # exhausted script (HTTP 500, retries exhausted -> LLMError).
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.confirmed is False
    assert result.check_value is False  # the check itself ran and was false
    assert any("confirm-judge" in p for p in result.problems)


def test_judge_timeout_downgrades_confirmed_to_unconfirmed(tmp_path):
    """A judge that times out has not approved: unconfirmed with the reason.
    (The timed-out request is not retried — resending the identical request
    would only burn the module time budget.)"""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN), "__sleep__:2"]) as srv:
        client = LLMClient(
            base_url=srv.base_url, model="mock-model", api_key="***",
            retry_backoff_s=0.01, timeout=0.3,
        )
        result = reproduce(
            client, source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.confirmed is False
    assert any("timed out" in p for p in result.problems)


def test_judge_unparseable_answer_downgrades_confirmed_to_unconfirmed(tmp_path):
    """A reply with no extractable verdict JSON is not an approval:
    unconfirmed with the reason."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    with MockLLMServer(
        responses=[_reply(CLASS_GOOD_PLAN), "the check looks reasonable to me"]
    ) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.confirmed is False
    assert any("unparseable" in p for p in result.problems)
    assert len(srv.requests) == 2  # plan + judge


def test_judge_without_explicit_approval_downgrades_confirmed(tmp_path):
    """CONFIRMED requires an EXPLICIT approval: a verdict JSON without a
    usable ``follows`` value is not an approval — unconfirmed with the
    reason."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    with MockLLMServer(
        responses=[_reply(CLASS_GOOD_PLAN), json.dumps({"reason": "looks fine"})]
    ) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.confirmed is False
    assert any("confirm-judge" in p for p in result.problems)
    assert len(srv.requests) == 2  # plan + judge


def test_judge_receives_cited_requirement_not_model_description(tmp_path):
    """The confirm-judge must judge the check against the requirement text
    QUOTED FROM THE SOURCE (the verification's cited_text) — never the
    model-written invariant description, which is the model's own paraphrase
    and may drift from what the source actually requires. The judge request
    must contain the cited text and not the model description."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    judge_yes = json.dumps({"follows": True, "reason": "the check captures the requirement"})
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN), judge_yes]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound",
            "MODEL-DESCRIPTION-SENTINEL successes never exceed the limit",
            cited_text="CITED-REQUIREMENT-SENTINEL the counter value stays <= limit",
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    # the judge is the second LLM request (the plan comes first)
    assert len(srv.requests) == 2
    judge_text = " ".join(
        m.get("content", "") for m in srv.requests[1]["body"]["messages"]
    )
    assert "CITED-REQUIREMENT-SENTINEL" in judge_text
    assert "MODEL-DESCRIPTION-SENTINEL" not in judge_text


def test_empty_cited_text_is_never_confirmed(tmp_path):
    """When the verification cites no requirement text from the source there
    is nothing to judge the check against: the finding is never confirmed —
    unconfirmed with that reason, and the judge is not called."""
    source = _write_source(tmp_path, CLASS_BUGGY_SOURCE, name="counter.py")
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text="",
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.confirmed is False
    assert result.check_value is False  # the check itself ran and was false
    assert any("cites no requirement text" in p for p in result.problems)
    assert len(srv.requests) == 1  # plan only — the judge was never called


def test_judge_receives_executed_steps_and_module_constants(tmp_path):
    """A valid finding must not be rejected for lack of execution context:
    with requirement "Each message is transmitted at most MAX_TRANSMISSIONS
    times" and check "len(obj.wire) <= 3" over send(1) + three timeout(1),
    the judge cannot see from the requirement + check alone that only one
    message is involved or that MAX_TRANSMISSIONS is 3. The judge request
    must carry the cited text, the check, the EXECUTED STEPS and the MODULE
    CONSTANTS — and never the model-written description."""
    source = _write_source(tmp_path, JUDGE_CONTEXT_SOURCE, name="transmission.py")
    model_desc = "MODEL-DESCRIPTION-SENTINEL: transmissions stay bounded"
    judge_yes = json.dumps({"follows": True, "reason": "the steps bound message 1"})
    with MockLLMServer(responses=[_reply(JUDGE_CONTEXT_PLAN), judge_yes]) as srv:
        result = reproduce(
            _client(srv.base_url), source, JUDGE_CONTEXT_TRACE,
            "transmission_bound", model_desc,
            cited_text="REQUIREMENT: Each message is transmitted at most "
                       "MAX_TRANSMISSIONS times.",
            workdir=tmp_path / "work",
        )
    # The judge approves with the context it was given: the finding stands.
    assert result.status == "confirmed"
    assert len(srv.requests) == 2
    judge_text = " ".join(
        m.get("content", "") for m in srv.requests[1]["body"]["messages"]
    )
    # the cited requirement text and the check ...
    assert "Each message is transmitted at most MAX_TRANSMISSIONS times" in judge_text
    assert "len(obj.wire) <= 3" in judge_text
    # ... the executed steps: send(1) and three timeout(1) ...
    assert "send(1)" in judge_text
    assert judge_text.count("timeout(1)") == 3
    # ... the module constant with its value ...
    assert "MAX_TRANSMISSIONS = 3" in judge_text
    # ... and never the model-written description.
    assert "MODEL-DESCRIPTION-SENTINEL" not in judge_text


def test_unconfirmed_on_fixed_class(tmp_path):
    source = _write_source(tmp_path, CLASS_FIXED_SOURCE, name="counter.py")
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.check_value is True


def test_execution_error_is_error_not_unconfirmed(tmp_path):
    """A step that raises (or a check that cannot evaluate) is an error, never
    'unconfirmed' — a run that produced no verdict is never 'unconfirmed'.

    The plan passes validation (public method, valid check, right step count)
    but calls send() with an argument, so the module raises TypeError when the
    harness executes it.
    """
    source = _write_source(tmp_path, BUGGY_SOURCE)
    bad_plan = {
        "steps": [
            {"method": "send", "args": [1], "result": "r1"},  # send() takes no args
            {"method": "send", "args": [], "result": "r2"},
            {"method": "send", "args": [], "result": "r3"},
            {"method": "send", "args": [], "result": "r4"},
        ],
        "check": "not (r1 and r2 and r3 and r4)",
    }
    with MockLLMServer(responses=[_reply(bad_plan)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir=tmp_path / "work",
        )
    assert result.status == "error"
    assert not result.confirmed
    assert result.problems


# --- action order -------------------------------------------------------------

def test_wrong_step_count_is_fed_back(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    too_few = {
        "steps": [
            {"method": "send", "args": [], "result": "r1"},
            {"method": "send", "args": [], "result": "r2"},
            {"method": "send", "args": [], "result": "r3"},
        ],
        "check": "not (r1 and r2 and r3)",
    }
    with MockLLMServer(responses=[_reply(too_few), _reply(GOOD_PLAN), JUDGE_APPROVE]) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    assert result.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "action" in feedback


def test_wrong_action_order_is_rejected(tmp_path):
    """A step that does not follow the trace's action order is rejected."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    # trace actions are all send(); a reset() first breaks the order
    wrong_order = {
        "steps": [
            {"method": "reset"},
            {"method": "send", "args": [], "result": "r2"},
            {"method": "send", "args": [], "result": "r3"},
            {"method": "send", "args": [], "result": "r4"},
        ],
        "check": "not (r2 and r3 and r4)",
    }
    problems = validate_plan(wrong_order, source, TRACE)
    assert any("action order" in p or "action 1" in p for p in problems)


def test_plan_text_is_plain_text():
    text = render_plan_text(CLASS_GOOD_PLAN)
    assert "setup: Counter(3)" in text
    assert "increment()" in text
    assert "check: len(obj.successes) <= obj.limit" in text


# --- review shape A / shape B regressions (new format) ------------------------

def test_regression_shape_a_correct_code_not_confirmed(tmp_path):
    """Shape A (old): ``Processor(); flag = True; if flag: raise <marker>`` —
    a trivially-true condition confirmed a bug on CORRECT code without ever
    checking the invariant.

    The new format has no conditions and no raises: the harness runs every
    step and evaluates the check honestly. A genuine check on correct code is
    true -> unconfirmed. And a check that references no state (a trivially
    false constant, the nearest analogue of 'always raise') is rejected.
    """
    source = _write_source(tmp_path, CLASS_FIXED_SOURCE, name="counter.py")
    with MockLLMServer(responses=[_reply(CLASS_GOOD_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, CLASS_TRACE,
            "success_bound", "successes never exceed the limit",
            cited_text=CITED_CLASS,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.check_value is True
    # the 'always confirm' route: a constant check that references nothing
    problems = validate_plan(
        {
            "setup": {"class": "Counter", "args": [3]},
            "steps": [{"method": "increment"} for _ in range(4)],
            "check": "1 == 2",
        },
        source, CLASS_TRACE,
    )
    assert any("must reference obj or at least one step result" in p for p in problems)


def test_regression_shape_b_tampering_not_expressible(tmp_path):
    """Shape B (old): ``b = Inbox(); b.receive(1); b.delivered = [1, 1]; then
    check and raise`` — assigning to ``delivered`` forced a duplicate and
    faked a confirmation on CORRECT code.

    The new format has NO assignment: steps only call public methods and the
    check cannot assign. A genuine plan against the correct Inbox leaves the
    invariant intact -> unconfirmed. There is also no plan field in which to
    smuggle an assignment.
    """
    source = _write_source(tmp_path, INBOX_SOURCE, name="inbox.py")
    with MockLLMServer(responses=[_reply(INBOX_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, INBOX_TRACE,
            "delivered_has_no_duplicates", "delivered never contains duplicates",
            cited_text=CITED_INBOX,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert result.check_value is True
    # no plan field for an assignment
    problems = validate_plan(
        {
            "setup": {"class": "Inbox", "args": []},
            "steps": INBOX_PLAN["steps"],
            "check": INBOX_PLAN["check"],
            "assign": "obj.delivered = [1, 1]",
        },
        source, INBOX_TRACE,
    )
    assert any("unexpected keys" in p for p in problems)


# --- arbitrary code cannot be submitted --------------------------------------

def test_arbitrary_code_cannot_be_submitted(tmp_path):
    """Every route for smuggling arbitrary code into the plan is rejected by
    validation: other calls, assignment/walrus, lambda, comprehension, private
    attributes, private methods and embedded code keys."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    base_steps = [
        {"method": "send", "args": [], "result": f"r{i}"} for i in range(1, 5)
    ]

    def problems_for(check: str) -> list[str]:
        return validate_plan({"steps": base_steps, "check": check}, source, TRACE)

    # an arbitrary function call
    assert any("len, set, all or any" in p for p in problems_for("print(obj) == 0"))
    # assignment / walrus
    assert any("NamedExpr" in p or "unsupported expression" in p
               for p in problems_for("(x := 5) == 5"))
    # lambda
    assert any("Lambda" in p or "unsupported expression" in p
               for p in problems_for("(lambda: obj) == obj"))
    # comprehension
    assert any("ListComp" in p or "unsupported expression" in p
               for p in problems_for("[y for y in r1] == []"))
    # private attribute read
    assert any("non-public attribute" in p for p in problems_for("obj._retries == 0"))
    # a constant check that references no state
    assert any("must reference obj or at least one step result" in p
               for p in problems_for("1 == 1"))
    # a private method in the steps
    priv = validate_plan({"steps": [{"method": "_hidden"}], "check": "obj"}, source, TRACE)
    assert any("public method name" in p for p in priv)
    # embedded code under an unexpected key
    odd = validate_plan(
        {"steps": base_steps, "check": "not (r1 and r2 and r3 and r4)", "code": "import os"},
        source, TRACE,
    )
    assert any("unexpected keys" in p for p in odd)


def test_eval_check_allowlist_rejects_code():
    """The evaluator itself refuses anything outside the allowlist."""
    env = {"obj": type("O", (), {"n": 3})(), "r1": True}
    assert eval_check("len([1, 2]) == 2", env) is True
    assert eval_check("obj.n <= 3", env) is True
    for bad in ("__import__('os')", "(x := 1)", "(lambda: 1)()", "[y for y in [1]]"):
        with pytest.raises(ValueError):
            eval_check(bad, env)


def test_arbitrary_code_plan_is_never_confirmed(tmp_path):
    """An LLM plan whose check smuggles arbitrary code is rejected by
    validation; after exhausting the attempts the run is an error — never a
    confirmation."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    bad = {
        "steps": [
            {"method": "send", "args": [], "result": f"r{i}"} for i in range(1, 5)
        ],
        "check": "__import__('os').system('echo hi') == 0",
    }
    with MockLLMServer(responses=[_reply(bad)] * 3) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir=tmp_path / "work",
        )
    assert result.status == "error"
    assert not result.confirmed


# --- plan-building feedback / exhaustion -------------------------------------

def test_invalid_plan_is_fed_back(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    bad = {"steps": [{"method": "send"}], "check": "1 == 1"}  # wrong count + constant
    with MockLLMServer(responses=[_reply(bad), _reply(GOOD_PLAN)]) as srv:
        plan, attempts = build_repro_plan(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC
        )
    assert attempts == 2
    assert plan["check"] == GOOD_PLAN["check"]


def test_repro_error_exception_fields(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with pytest.raises(ReproError) as exc_info:
        with MockLLMServer(responses=["no json here"] * 3) as srv:
            build_repro_plan(
                _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC
            )
    assert exc_info.value.attempts == 3
    assert exc_info.value.problems


def test_relative_workdir_confirmed(tmp_path, monkeypatch):
    """Regression: a relative workdir used to make the runner exit with a
    'file or directory not found' error because the test-file path resolved
    against the child's cwd. Paths are now absolute; the verdict is real."""
    monkeypatch.chdir(tmp_path)
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_PLAN), JUDGE_APPROVE]) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir="relwork",  # relative on purpose
        )
    assert result.status == "confirmed"
    assert result.confirmed
    assert (tmp_path / "relwork" / "test_repro.py").is_file()


# --- regression (review finding 2): minimal allowlisted child environment ----

def test_child_env_drops_secrets(monkeypatch):
    """The plan-execution child environment is built from an allowlist:
    TRACEHOUND_* and other secret-shaped variables never reach it."""
    from tracehound.repro import _child_env

    monkeypatch.setenv("TRACEHOUND_API_KEY", "sk-***")
    monkeypatch.setenv("TRACEHOUND_BASE_URL", "http://secret.example")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_***")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-***")
    env = _child_env()
    assert not any(k.upper().startswith("TRACEHOUND") for k in env)
    assert "GITHUB_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env.get("PYTHONDONTWRITEBYTECODE") == "1"
    for essential in ("PATH", "SYSTEMROOT", "TMP", "TEMP", "TMPDIR", "HOME"):
        if essential.upper() in {k.upper() for k in os.environ}:
            assert any(k.upper() == essential for k in env), essential


def test_child_env_drops_secrets_end_to_end(tmp_path, monkeypatch):
    """End-to-end: a module method reporting the child's os.environ must see
    no TRACEHOUND_*/GITHUB_TOKEN secrets from the parent process."""
    monkeypatch.setenv("TRACEHOUND_API_KEY", "sk-***")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_***")
    source = _write_source(tmp_path, ENV_PROBE_SOURCE, name="envprobe.py")
    plan = {
        "steps": [{"method": "leaked", "args": [], "result": "keys"}],
        "check": "len(keys) == 0",
    }
    with MockLLMServer(responses=[_reply(plan)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, ENV_PROBE_TRACE,
            "no_env_leak", "no secrets leak into the reproduction child",
            cited_text=CITED_ENV,
            workdir=tmp_path / "work",
        )
    # keys empty -> len(keys) == 0 is True -> unconfirmed. A leak would make
    # it False (confirmed).
    assert result.status == "unconfirmed"
    assert result.check_value is True


# --- regression (review finding 6): safe import names ------------------------

def test_module_import_name_is_safe():
    """Regression (review finding 6): the import name must be a valid
    identifier and must never shadow the stdlib, a keyword or a name the
    harness itself owns in the workdir."""
    from tracehound.repro import _module_import_name

    assert _module_import_name(Path("retry_counter.py")) == "retry_counter"
    for unsafe in ("types", "json", "signal", "code", "typing", "class",
                   "conftest", "test_repro", "my-module", "1mod"):
        name = _module_import_name(Path(f"{unsafe}.py"))
        assert name.startswith("tracehound_target_"), f"{unsafe} -> {name}"
        assert name.isidentifier(), name


def test_stdlib_named_module_is_analyzable(tmp_path):
    """Regression (review finding 6): a module named types.py must not be
    imported as 'types' (shadowing the stdlib for the whole child). The
    harness loads the original file under a safe alias; the source is never
    copied or modified."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source = source_dir / "types.py"
    source.write_text(TYPES_MODULE_SOURCE, encoding="utf-8")
    result, _exit, output, _duration = run_repro_plan(
        TYPES_PLAN, source, workdir=tmp_path / "work", timeout=60
    )
    assert result is not None, output
    assert result["status"] == "ok"
    assert result["check_value"] is False  # buggy: all four sends succeeded
    assert result["step_log"], "the harness must record the steps it executed"
    assert source.read_text(encoding="utf-8") == TYPES_MODULE_SOURCE


def test_non_identifier_stem_is_analyzable(tmp_path):
    """Regression (review finding 6): 'my-module.py' has no valid import
    name — demanding 'import my-module' is impossible in compilable Python.
    The harness provides a stable alias and loads the original file under it."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source = source_dir / "my-module.py"
    source.write_text(TYPES_MODULE_SOURCE, encoding="utf-8")
    result, _exit, output, _duration = run_repro_plan(
        TYPES_PLAN, source, workdir=tmp_path / "work", timeout=60
    )
    assert result is not None, output
    assert result["status"] == "ok"
    assert result["check_value"] is False
    assert result["step_log"]
    assert source.read_text(encoding="utf-8") == TYPES_MODULE_SOURCE


# --- regression (review finding 3): a run with no verdict is an error ---------

def test_repro_errors_when_pytest_missing(tmp_path, monkeypatch):
    """The repro stage fails fast with an error verdict when pytest is not
    importable — no LLM calls are wasted, and the status is never
    'unconfirmed'."""
    import tracehound.repro as repro_mod

    monkeypatch.setattr(repro_mod, "pytest_available", lambda: False, raising=False)
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_PLAN)]) as srv:
        result = reproduce(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC,
            cited_text=CITED_FUNC,
            workdir=tmp_path / "work",
        )
    assert result.status == "error"
    assert not result.confirmed
    assert any("pytest is not installed" in p for p in result.problems)
    assert srv.requests == []