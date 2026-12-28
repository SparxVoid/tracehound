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

VALID_CFG = "SPECIFICATION Spec\nINVARIANT bounded\n"

VALID_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == retries <= 3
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
bounded == retries <= 3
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
bounded == retries >= 0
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
bounded == retries <= 2
====
"""


def _client(base_url: str) -> LLMClient:
    return LLMClient(base_url=base_url, model="mock-model", api_key="***", retry_backoff_s=0.01)


def _reply(tla: str, cfg: str = VALID_CFG, assumptions: list | None = None) -> str:
    return json.dumps({
        "tla": tla,
        "cfg": cfg,
        "assumptions": assumptions if assumptions is not None else [],
    })


def test_happy_path_pass():
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "pass"
    assert artifacts.tla == VALID_TLA
    assert "INVARIANT bounded" in artifacts.cfg
    body = srv.requests[0]["body"]
    assert "retries" in body["messages"][1]["content"]  # model was passed in


def test_violation_ends_loop_successfully():
    with MockLLMServer(responses=[_reply(VIOLATING_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "violation"
    assert artifacts.tlc_invariant == "bounded"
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
    with MockLLMServer(responses=[_reply(VALID_TLA, "INVARIANT bounded\n"), _reply(VALID_TLA)]) as srv:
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
    assert d["tlc_invariant"] == "bounded"
    assert json.loads(json.dumps(d))["attempts"] == 1  # JSON-serializable


# --- regression (fix 3): separate named invariants -------------------------

TWO_MODEL = StateModel(
    states=[ModelItem("state", "x", "Counter value.", [Citation(1, 1)])],
    events=[ModelItem("event", "step", "Increments x up to 3.", [Citation(2, 3)])],
    invariants=[
        ModelItem("invariant", "non_negative", "x >= 0", [Citation(4, 4)]),
        ModelItem("invariant", "upper_bound", "x <= 2", [Citation(4, 4)]),
    ],
    notes="",
)

TWO_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x
Init == x = 0
Step == x' = IF x < 3 THEN x + 1 ELSE x
Spec == Init /\\ [][Step]_x
non_negative == x >= 0
upper_bound == x <= 2
====
"""

TWO_CFG = "SPECIFICATION Spec\nINVARIANT non_negative\nINVARIANT upper_bound\n"


def test_violated_invariant_is_named():
    """Regression (fix 3): with separate named invariants, TLC's violation
    names the exact operator and the artifacts carry that name — the report
    can say WHICH invariant was violated."""
    with MockLLMServer(responses=[_reply(TWO_TLA, TWO_CFG)]) as srv:
        artifacts = build_spec(_client(srv.base_url), TWO_MODEL, jar=JAR)
    assert artifacts.tlc_status == "violation"
    assert artifacts.tlc_invariant == "upper_bound"


def test_combined_invariant_rejected_with_feedback():
    """A single conjoined 'Inv' hides which invariant failed; validation
    must reject it and feed the missing operator names back."""
    combined_tla = TWO_TLA.replace(
        "non_negative == x >= 0\nupper_bound == x <= 2", "Inv == x <= 2"
    )
    combined_cfg = "SPECIFICATION Spec\nINVARIANT Inv\n"
    with MockLLMServer(
        responses=[_reply(combined_tla, combined_cfg), _reply(TWO_TLA, TWO_CFG)]
    ) as srv:
        artifacts = build_spec(_client(srv.base_url), TWO_MODEL, jar=JAR)
    assert artifacts.attempts == 2
    assert artifacts.tlc_invariant == "upper_bound"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "non_negative" in feedback
    assert "upper_bound" in feedback


# --- regression (fix 3): one TLC run per invariant ---------------------------

BOTH_MODEL = StateModel(
    states=[ModelItem("state", "x", "Counter value.", [Citation(1, 1)])],
    events=[ModelItem("event", "step", "Increments x up to 3.", [Citation(2, 3)])],
    invariants=[
        ModelItem("invariant", "le_one", "x <= 1", [Citation(4, 4)]),
        ModelItem("invariant", "le_two", "x <= 2", [Citation(4, 4)]),
    ],
    notes="",
)

BOTH_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x
Init == x = 0
Step == x' = IF x < 3 THEN x + 1 ELSE x
Spec == Init /\\ [][Step]_x
le_one == x <= 1
le_two == x <= 2
====
"""

BOTH_CFG = "SPECIFICATION Spec\nINVARIANT le_one\nINVARIANT le_two\n"


def test_both_violated_invariants_reported():
    """Regression (fix 3): TLC runs once per invariant, so the second
    violation is reported even though the first invariant already failed.
    A single combined run would only ever surface the first one."""
    with MockLLMServer(responses=[_reply(BOTH_TLA, BOTH_CFG)]) as srv:
        artifacts = build_spec(_client(srv.base_url), BOTH_MODEL, jar=JAR)
    results = {r["name"]: r for r in artifacts.invariant_results}
    assert set(results) == {"le_one", "le_two"}
    assert results["le_one"]["status"] == "violation"
    assert results["le_two"]["status"] == "violation"
    # each violation carries its own counterexample trace
    assert results["le_one"]["trace"]
    assert results["le_two"]["trace"]
    # compat fields point at the first violation
    assert artifacts.tlc_invariant == "le_one"


# --- regression (fix 4): completed-operation guard rule ----------------------


def test_completed_operation_guard_rule_in_prompt():
    """The spec prompt must forbid checking completed-operation
    requirements in intermediate states between steps."""
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    system = srv.requests[0]["body"]["messages"][0]["content"]
    assert "intermediate states" in system
    assert "COMPLETED operations" in system


TWO_STEP_MODEL = StateModel(
    states=[ModelItem("state", "x", "Operation input.", [Citation(1, 1)])],
    events=[
        ModelItem("event", "begin", "Starts the operation.", [Citation(2, 2)]),
        ModelItem("event", "end", "Completes the operation.", [Citation(3, 3)]),
    ],
    invariants=[
        ModelItem("invariant", "y_gte_x", "after completion y >= x", [Citation(4, 4)]),
    ],
    notes="",
)

# An operation split into two actions: BeginOp sets x, EndOp copies it to y.
# Between the two actions the system is in an intermediate state (x=5, y=0).
UNGUARDED_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x, y, phase
Init == /\\ x = 0
        /\\ y = 0
        /\\ phase = "idle"
BeginOp == /\\ phase' = "working"
           /\\ x' = 5
           /\\ y' = y
EndOp == /\\ phase' = "idle"
         /\\ y' = x
         /\\ x' = x
Spec == Init /\\ [][BeginOp \\/ EndOp]_<<x, y, phase>>
y_gte_x == y >= x
====
"""

GUARDED_TLA = UNGUARDED_TLA.replace('y_gte_x == y >= x', 'y_gte_x == phase = "idle" => y >= x')

GUARDED_CFG = "SPECIFICATION Spec\nINVARIANT y_gte_x\n"


def test_two_step_guarded_spec_passes():
    """Regression (fix 4, real TLC): with an operation split into two
    actions, an unguarded postcondition is violated in an intermediate
    state (a false positive about a completed operation). The guarded
    invariant — checked only once the operation completed — passes."""
    with MockLLMServer(responses=[_reply(UNGUARDED_TLA, GUARDED_CFG)]) as srv:
        unguarded = build_spec(_client(srv.base_url), TWO_STEP_MODEL, jar=JAR)
    assert unguarded.tlc_status == "violation"
    with MockLLMServer(responses=[_reply(GUARDED_TLA, GUARDED_CFG)]) as srv:
        guarded = build_spec(_client(srv.base_url), TWO_STEP_MODEL, jar=JAR)
    assert guarded.tlc_status == "pass"


# --- regression (fix 1): vacuity — inconclusive, never "no violation" ---------

# 'Timeout' is always enabled but never changes state (coverage 0), and 'y'
# is declared but never written by any action: the run passes (bounded ==
# x <= 5 holds) but the pass is vacuous.
VACUOUS_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x, y
Init == /\\ x = 0
        /\\ y = 0
Send == /\\ x < 3
        /\\ x' = x + 1
        /\\ UNCHANGED y
Timeout == TRUE /\\ UNCHANGED <<x, y>>
Next == Send \\/ Timeout
Spec == Init /\\ [][Next]_<<x, y>>
bounded == x <= 5
====
"""


def test_vacuous_pass_is_inconclusive_and_fed_back():
    """A pass where an action never changes state and a variable is never
    written is NOT 'no violation': the reasons are fed back, and when the
    attempts run out the run is reported inconclusive."""
    with MockLLMServer(responses=[_reply(VACUOUS_TLA)] * 5) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.tlc_status == "inconclusive"
    assert artifacts.vacuous is True
    # compat fields stay empty so nothing downstream reads them as a verdict
    assert artifacts.tlc_invariant is None
    assert artifacts.tlc_trace == []
    reasons = " ".join(artifacts.vacuity_reasons)
    assert "Timeout" in reasons and "never changed state" in reasons
    assert "'y'" in reasons and "no action ever writes" in reasons
    assert len(srv.requests) == 5  # every attempt was fed back
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "never changed state" in feedback
    # the per-run results carry the vacuity detail
    assert artifacts.invariant_results[0]["vacuous"] is True


def test_empty_set_quantifier_invariant_rejected():
    """An invariant quantifying over an always-empty (literal) set is
    vacuously true and must fail validation, with the reason fed back."""
    empty_set_tla = """\
---- MODULE Model ----
EXTENDS Integers, FiniteSets
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == \\A m \\in {} : m = m
====
"""
    with MockLLMServer(responses=[_reply(empty_set_tla)] * 5) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert exc_info.value.attempts == 5
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "empty set" in feedback


# --- regression (fix 3): environment-event assumptions ------------------------


def test_assumptions_required_validated_and_carried():
    """The spec reply must carry 'assumptions' (the explicit preconditions
    on environment events); shape problems are fed back, valid ones reach
    the artifacts (the report prints them next to each trace)."""
    no_assumptions = json.dumps({"tla": VALID_TLA, "cfg": VALID_CFG})
    with MockLLMServer(responses=[no_assumptions, _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "assumptions" in feedback

    malformed = json.dumps({"tla": VALID_TLA, "cfg": VALID_CFG, "assumptions": ["ok", 5]})
    with MockLLMServer(responses=[malformed, _reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "assumptions" in feedback

    with_assumptions = json.dumps({
        "tla": VALID_TLA,
        "cfg": VALID_CFG,
        "assumptions": ["a retry only happens after a send was attempted"],
    })
    with MockLLMServer(responses=[with_assumptions]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.assumptions == ["a retry only happens after a send was attempted"]
    assert artifacts.to_dict()["assumptions"] == artifacts.assumptions


# --- regression (fix 2): TLA+ pitfall rules in the prompt ---------------------


def test_prompt_contains_tla_pitfall_and_environment_rules():
    """The spec prompt carries the verified TLA+ pitfalls (EXCEPT cannot
    add keys; !.m means field "m") and the environment-event precondition
    rule with the assumptions list."""
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    system = srv.requests[0]["body"]["messages"][0]["content"]
    assert "EXCEPT updates an EXISTING key" in system
    assert "cannot add keys" in system
    assert "!.m" in system
    assert "Environment events" in system
    assert "assumptions" in system


# --- regression (fix 1): value flow / explicit pending set -------------------


def test_prompt_contains_value_flow_pending_rule():
    """The spec prompt requires explicit pending-set modeling for values
    that flow between methods (e.g. an ack consuming a previously returned
    message id): only values actually returned earlier and still pending
    may be accepted; stale/delayed values stay pending until consumed."""
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    system = srv.requests[0]["body"]["messages"][0]["content"]
    assert "Value flow between methods" in system
    assert "actually returned" in system
    assert "still pending" in system
    assert "stays" in system and "pending until consumed" in system


def test_prompt_treats_caller_environment_statements_as_guards_not_invariants():
    """Statements about what callers or the environment do (preconditions,
    "may be delayed") are assumptions: action guards and the assumptions
    list — never invariants to check."""
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    system = srv.requests[0]["body"]["messages"][0]["content"]
    assert "assumptions, not requirements" in system
    assert "action guards" in system
    assert "never check them as invariants" in system


PENDING_MODEL = StateModel(
    states=[ModelItem("state", "pending", "Messages sent but not yet acknowledged.", [Citation(1, 1)])],
    events=[
        ModelItem("event", "send", "Sends a message id.", [Citation(2, 2)]),
        ModelItem("event", "ack", "Acknowledges a message id.", [Citation(3, 3)]),
    ],
    invariants=[
        ModelItem(
            "invariant",
            "ack_only_for_sent",
            "an ack only acknowledges a message that was sent and is still pending",
            [Citation(4, 4)],
        ),
    ],
    notes="",
)

# An ack guarded only by the id domain can fire with a message id that was
# never sent — a spurious violation of ack_only_for_sent.
UNGUARDED_ACK_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE sent, pending, acked
MsgIds == 1 .. 2
Init == /\\ sent = {}
        /\\ pending = {}
        /\\ acked = {}
Send(id) == /\\ id \\in MsgIds
            /\\ id \\notin pending
            /\\ sent' = sent \\cup {id}
            /\\ pending' = pending \\cup {id}
            /\\ UNCHANGED acked
Ack(id) == /\\ id \\in MsgIds
           /\\ acked' = acked \\cup {id}
           /\\ UNCHANGED <<sent, pending>>
Next == \\E id \\in MsgIds : (Send(id) \\/ Ack(id))
Spec == Init /\\ [][Next]_<<sent, pending, acked>>
ack_only_for_sent == acked \\subseteq sent
====
"""

# The pending set is modeled explicitly: ack fires only for a message that
# was actually returned earlier (in pending) and is still pending; consuming
# it removes it. A stale/delayed value stays pending until consumed.
PENDING_ACK_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE sent, pending, acked
MsgIds == 1 .. 2
Init == /\\ sent = {}
        /\\ pending = {}
        /\\ acked = {}
Send(id) == /\\ id \\in MsgIds
            /\\ id \\notin pending
            /\\ sent' = sent \\cup {id}
            /\\ pending' = pending \\cup {id}
            /\\ UNCHANGED acked
Ack(id) == /\\ id \\in pending
           /\\ acked' = acked \\cup {id}
           /\\ pending' = pending \\ {id}
           /\\ UNCHANGED sent
Next == \\E id \\in MsgIds : (Send(id) \\/ Ack(id))
Spec == Init /\\ [][Next]_<<sent, pending, acked>>
ack_only_for_sent == acked \\subseteq sent
====
"""

PENDING_CFG = "SPECIFICATION Spec\nINVARIANT ack_only_for_sent\n"


def test_ack_guarded_by_pending_set_passes_real_tlc():
    """Regression (fix 1, real TLC): an accepting action guarded only by
    the id domain fires with a value that was never returned — spurious
    violation. Guarded by the explicit pending set, the invariant holds and
    the check is non-vacuous (every action changes state, every variable is
    written)."""
    with MockLLMServer(responses=[_reply(UNGUARDED_ACK_TLA, PENDING_CFG)]) as srv:
        unguarded = build_spec(_client(srv.base_url), PENDING_MODEL, jar=JAR)
    assert unguarded.tlc_status == "violation"
    with MockLLMServer(responses=[_reply(PENDING_ACK_TLA, PENDING_CFG)]) as srv:
        pending = build_spec(_client(srv.base_url), PENDING_MODEL, jar=JAR)
    assert pending.tlc_status == "pass"
    assert pending.vacuous is False
    assert pending.vacuity_reasons == []


# --- regression (review finding 4): zero invariants -> inconclusive ----------

NO_INVARIANT_MODEL = StateModel(
    states=[ModelItem("state", "retries", "Counter of send attempts.", [Citation(1, 1)])],
    events=[ModelItem("event", "send", "Sends a message.", [Citation(2, 3)])],
    invariants=[],
    notes="",
)


def test_zero_invariant_model_is_inconclusive_without_llm():
    """Regression (review finding 4): a model with zero invariants has
    nothing to model-check. The spec stage stops with 'inconclusive' and
    never invents an invariant — not even one LLM call is made."""
    with MockLLMServer(responses=[]) as srv:
        artifacts = build_spec(_client(srv.base_url), NO_INVARIANT_MODEL, jar=JAR)
    assert artifacts.tlc_status == "inconclusive"
    assert artifacts.tla == ""
    assert artifacts.cfg == ""
    assert artifacts.attempts == 0
    assert any("no invariants" in r for r in artifacts.vacuity_reasons)
    assert srv.requests == []


def test_fabricated_invariant_for_zero_invariant_model_rejected():
    """Defense in depth: if a zero-invariant model ever reached the spec
    loop, a cfg containing an invented INVARIANT line must be rejected —
    the spec stage must never fabricate an invariant."""
    from tracehound.spec import _validate_structure

    payload = json.loads(_reply(VALID_TLA, "SPECIFICATION Spec\nINVARIANT invented\n"))
    problems, _defined = _validate_structure(payload, "Model", [])
    assert any("must not invent" in p for p in problems)


# --- regression (review finding 5): tautologies are not verdicts ------------

TAUTOLOGY_TLA = VALID_TLA.replace(
    "bounded == retries <= 3", "bounded == retries = retries"
)


def test_tautological_invariant_rejected_with_feedback():
    """Regression (review finding 5): 'retries = retries' is true in every
    state — a tautology. Validation rejects it and feeds the reason back;
    a check on an invariant that can never be false must never end the
    loop with a passing verdict."""
    with MockLLMServer(responses=[_reply(TAUTOLOGY_TLA)] * 5) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert exc_info.value.attempts == 5
    assert any("tautology" in p for p in exc_info.value.problems)
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "tautology" in feedback


def test_bool_classifier_decides_common_shapes_and_stays_honest():
    """Unit level: provable tautologies/contradictions are decided;
    everything else stays 'unknown' — never guessed. A 'pass' on a
    tautology proves nothing, and falsifiability that cannot be decided
    must be reported as such, never as 'no violation'."""
    from tracehound.spec import _bool_class, invariant_falsifiability

    # provable tautologies (can never be false)
    assert _bool_class("retries = retries") == "true"
    assert _bool_class("x < x + 1") == "true"
    assert _bool_class("x = x + 0") == "true"
    assert _bool_class("x <= x") == "true"
    assert _bool_class("TRUE") == "true"
    assert _bool_class("P => P") == "true"
    assert _bool_class("x \\subseteq x") == "true"
    assert _bool_class("\\A m \\in S : m = m") == "true"
    assert _bool_class("x = x /\\ y = y") == "true"
    # provable contradictions (false in every state)
    assert _bool_class("x < x") == "false"
    # undecided shapes stay honest
    assert _bool_class("retries <= 3") == "unknown"
    assert _bool_class("acked \\subseteq sent") == "unknown"
    assert _bool_class("\\A m \\in S : m \\in T") == "unknown"
    # falsifiability verdicts on real spec bodies
    assert invariant_falsifiability(VALID_TLA, "bounded") == "falsifiable"
    assert invariant_falsifiability(TAUTOLOGY_TLA, "bounded") == "tautology"


# --- regression (review finding 8): nested tuple writes ----------------------

NESTED_TUPLE_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLES a, b
Init == /\\ a = 0
        /\\ b = 0
Act == <<a, <<a, b>>>>' = <<1, <<1, 2>>>>
Next == Act
Spec == Init /\\ [][Act]_<<a, b>>
bounded == a + b <= 10
====
"""


def test_written_variables_sees_nested_tuple_writes():
    """Regression (review finding 8): a variable written inside a NESTED
    primed tuple counts as written — the old regex could not cross the
    inner '>>', so a valid spec was fed back as vacuous."""
    from tracehound.spec import _written_variables

    assert _written_variables(NESTED_TUPLE_TLA) == {"a", "b"}
    # a flat primed tuple still counts
    flat = NESTED_TUPLE_TLA.replace(
        "<<a, <<a, b>>>>' = <<1, <<1, 2>>>>", "<<a, b>>' = <<1, 2>>"
    )
    assert _written_variables(flat) == {"a", "b"}
    # UNCHANGED does not count
    unchanged = NESTED_TUPLE_TLA.replace(
        "<<a, <<a, b>>>>' = <<1, <<1, 2>>>>", "UNCHANGED <<a, b>>"
    )
    assert _written_variables(unchanged) == set()


def test_nested_tuple_write_not_flagged_vacuous():
    """Regression (review finding 8): the vacuity gate accepts a pass whose
    only writes go through a NESTED primed tuple — the old write-scan could
    not cross the inner '>>' and flagged both variables as never written.
    (This TLC version rejects tuple-primed LHS assignment outright —
    verified against the vendored jar — so the gate is exercised with a
    recorded-shape TLC result; the write-scan is the component under test.)
    """
    from tracehound.spec import _vacuity_problems
    from tracehound.tlc import TlcResult

    result = TlcResult(
        status="pass",
        exit_code=0,
        invariant=None,
        trace=[],
        errors=[],
        output="",
        coverage={"actions": {"Act": (1, 1)}, "variables": {"a": 2, "b": 2}},
    )
    assert _vacuity_problems(result, NESTED_TUPLE_TLA) == []


# --- regression (spec pitfalls): constant fidelity + braced-range quantifiers


CONST_SOURCE = """\
MAX_RETRIES = 3
OFFSET = "3"
"""

CONST_MISMATCH_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
MAX_RETRIES == 5
Init == retries = 0
Send == retries' = IF retries < MAX_RETRIES THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == retries <= MAX_RETRIES
====
"""

CONST_FIXED_TLA = CONST_MISMATCH_TLA.replace("MAX_RETRIES == 5", "MAX_RETRIES == 3")


def test_spec_constant_matching_source_name_must_match_value():
    """Regression (spec pitfalls): an integer constant in the spec that
    shares a name with a module-level constant in the analyzed source must
    carry the source's value — the spec models THAT source. A mismatch is
    rejected with feedback naming both values (TLC never runs); the
    corrected spec passes. A bound under a DIFFERENT name stays free."""
    with MockLLMServer(
        responses=[_reply(CONST_MISMATCH_TLA), _reply(CONST_FIXED_TLA)]
    ) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, source_text=CONST_SOURCE
        )
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "MAX_RETRIES == 5" in feedback
    assert "MAX_RETRIES = 3" in feedback
    assert "(no TLC output)" in feedback  # structural problem: TLC never ran

    # the source value itself is accepted on the first attempt
    with MockLLMServer(responses=[_reply(CONST_FIXED_TLA)]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, source_text=CONST_SOURCE
        )
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "pass"

    # a differently named bound is free, even with a different value
    free_tla = CONST_MISMATCH_TLA.replace("MAX_RETRIES", "BOUND")
    with MockLLMServer(responses=[_reply(free_tla)]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, source_text=CONST_SOURCE
        )
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "pass"


# --- regression (spec pitfalls, real case): name comparison ignores case and
# underscores; colliding source constants decide by exact name only


TRANSMISSION_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
MaxTransmissions == 2
Init == retries = 0
Send == retries' = IF retries < MaxTransmissions THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == retries <= MaxTransmissions
====
"""


def test_constant_fidelity_ignores_case_and_underscores():
    """Regression (spec pitfalls, real case): the spec defined
    'MaxTransmissions == 2' while the source has 'MAX_TRANSMISSIONS = 3' —
    exact-name matching missed it. Names are compared ignoring case and
    underscores, so the mismatch is rejected with feedback naming both
    spellings (TLC never runs); the corrected value passes. When two source
    constants collide under that normalization the match is ambiguous: only
    an exact name match decides, a fuzzy one stays free."""
    source = "MAX_TRANSMISSIONS = 3\n"
    fixed = TRANSMISSION_TLA.replace("MaxTransmissions == 2", "MaxTransmissions == 3")
    with MockLLMServer(
        responses=[_reply(TRANSMISSION_TLA), _reply(fixed)]
    ) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, source_text=source
        )
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "MaxTransmissions == 2" in feedback
    assert "MAX_TRANSMISSIONS = 3" in feedback
    assert "(no TLC output)" in feedback  # structural problem: TLC never ran

    # collision: two source constants normalize to the same key. A fuzzy
    # spec name is ambiguous then and stays free; an exact name decides.
    collide_source = "MAX_TRANSMISSIONS = 3\nMAXTRANSMISSIONS = 5\n"
    with MockLLMServer(responses=[_reply(TRANSMISSION_TLA)]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, source_text=collide_source
        )
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "pass"

    exact_bad = TRANSMISSION_TLA.replace("MaxTransmissions", "MAXTRANSMISSIONS")
    with MockLLMServer(responses=[_reply(exact_bad)] * 5) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(
                _client(srv.base_url), MODEL, jar=JAR, source_text=collide_source
            )
    assert exc_info.value.attempts == 5
    assert any("MAXTRANSMISSIONS" in p for p in exc_info.value.problems)
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "MAXTRANSMISSIONS == 2" in feedback
    assert "MAXTRANSMISSIONS = 5" in feedback


BRACED_RANGE_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == \\A m \\in {0 .. retries} : m >= 0
====
"""

BRACED_RANGE_FIXED_TLA = BRACED_RANGE_TLA.replace(
    "\\in {0 .. retries}", "\\in 0 .. retries"
)


def test_quantification_over_braced_range_rejected():
    """Regression (spec pitfalls): '{a .. b}' is a set CONTAINING a set —
    'a .. b' is already a set — so quantifying over it binds the variable
    to the set itself and is always wrong. Validation rejects it with
    feedback to use the bare range ('\\in a .. b'); the corrected spec
    passes, and the rule is stated in the spec prompt."""
    with MockLLMServer(
        responses=[_reply(BRACED_RANGE_TLA), _reply(BRACED_RANGE_FIXED_TLA)]
    ) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "set containing a set" in feedback
    assert "\\in a .. b" in feedback
    assert "(no TLC output)" in feedback  # structural problem: TLC never ran

    # the rule is stated in the spec prompt too
    system = srv.requests[0]["body"]["messages"][0]["content"]
    assert "{a .. b}" in system
    assert "\\in a .. b" in system
