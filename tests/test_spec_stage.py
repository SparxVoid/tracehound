"""Tests for the spec stage (model -> TLA+ spec with TLC feedback loop).

Uses the mock LLM server for replies and the REAL TLC for checking —
every "valid spec" in these tests is verified by actual model checking.
"""

from __future__ import annotations

import json
import re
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

# A genuine PARSE error (stray '@'): SANY reports '***Parse Error***' with the
# offending token's line/column ABOVE the '*** Errors:' block.
PARSE_BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = retries + 1 @
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == retries <= 3
====
"""

# Operator mistakes the model actually makes (it repeats them across
# attempts): "/" where "\/" (disjunction) is meant, and "\~" where "~"
# (negation) is meant. The REAL TLC output these produce is captured in
# tests/fixtures/sany/ and pins the hint matcher.
SLASH_BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == (retries <= 3) / (retries >= 0)
====
"""

BTILDE_BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == \\~(retries > 3)
====
"""

# Follow-up cases (real runs): a list of disjuncts written with "/", a
# junction list with over-escaped disjunctions (two backslashes in the .tla
# file where one is correct), and an UNRELATED precedence conflict (between
# \lor and \land — SANY's internal names for \/ and /\).
SLASH_LIST_BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Reset == retries' = 0
Wait == retries' = retries
Next == Send / Reset / Wait
Spec == Init /\\ [][Next]_retries
bounded == retries <= 3
====
"""

OVERESC_JUNCTION_BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Reset == retries' = 0
Next ==
    \\\\/ Send
    \\\\/ Reset
Spec == Init /\\ [][Next]_retries
bounded == retries <= 3
====
"""

LOR_LAND_BROKEN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
bounded == (retries <= 3) \\lor (retries >= 0) \\land TRUE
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


def _reply(
    tla: str,
    cfg: str = VALID_CFG,
    assumptions: list | None = None,
    witnesses: dict | None = None,
) -> str:
    if witnesses is None:
        # Form-valid generic witness: every declared variable gets 4. Specs
        # that reach the witness gate (a clean pass) need an explicit
        # falsifying witness at the call site; validation-failing and
        # violating specs never reach the gate.
        m = re.search(r"^VARIABLES?\s+(.+)$", tla, re.M)
        declared = [v.strip() for v in m.group(1).replace(",", " ").split()] if m else []
        names = re.findall(r"^INVARIANT\s+(\S+)", cfg, re.M)
        witnesses = {n: {v: 4 for v in declared} for n in names}
    return json.dumps({
        "tla": tla,
        "cfg": cfg,
        "assumptions": assumptions if assumptions is not None else [],
        "witnesses": witnesses,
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


def test_parse_error_feedback_includes_line_and_column():
    """Regression (447ee33): SANY reports a parse/lexical error as
    '***Parse Error***' with the offending token's line and column ABOVE the
    '*** Errors:' block, so an error region that starts at '*** Errors:'
    showed the model only the generic 'Could not parse module' line. The
    feedback must carry the parse detail (verified against REAL TLC output):
    the 'Encountered ... at line X, column Y' text."""
    with MockLLMServer(responses=[_reply(PARSE_BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "Encountered" in feedback
    assert "column" in feedback
    # the generic message is still present, but no longer the only thing seen
    assert "Could not parse module" in feedback


def test_slash_disjunction_gets_a_specific_hint():
    """'/' written where '\\/' (disjunction) is meant: the feedback keeps
    the FULL error region AND appends a short hint — line and column, the
    offending operator, the correct TLA+ operator."""
    with MockLLMServer(responses=[_reply(SLASH_BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    # the full error region is kept as it is today
    assert "Couldn't resolve infix operator symbol" in feedback
    hints = [ln for ln in feedback.splitlines() if ln.startswith("hint")]
    assert len(hints) == 1
    assert "line 8" in hints[0] and "col" in hints[0]
    assert "'/'" in hints[0] and "\\/" in hints[0]


def test_bslash_tilde_negation_gets_a_specific_hint():
    """'\\~' written where '~' (negation) is meant: same — the full error
    region plus a short hint with the position, the offending operator and
    the correct TLA+ operator."""
    with MockLLMServer(responses=[_reply(BTILDE_BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    # the full error region is kept as it is today
    assert "Encountered" in feedback
    hints = [ln for ln in feedback.splitlines() if ln.startswith("hint")]
    assert len(hints) == 1
    assert "line 8" in hints[0] and "col" in hints[0]
    assert "~" in hints[0] and "backslash" in hints[0]


def test_unrelated_error_gets_no_operator_hint():
    """No hint may be added for unrelated errors: an undeclared symbol
    (BROKEN_TLA) is not one of the two operator mistakes."""
    with MockLLMServer(responses=[_reply(BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "TLC reported errors" in feedback
    assert not any(ln.startswith("hint") for ln in feedback.splitlines())


def test_operator_hints_match_captured_sany_output():
    """The hint matcher is pinned to the REAL captured SANY/TLC output of
    the two operator mistakes (tests/fixtures/sany/) — no invented error
    text: each captured output yields exactly one hint carrying the
    position and the correct operator; unrelated error text yields none."""
    from tracehound.spec import _operator_hints

    fixtures = REPO_ROOT / "tests" / "fixtures" / "sany"
    slash_out = (fixtures / "slash_disjunction.txt").read_text(encoding="utf-8")
    btilde_out = (fixtures / "btilde_negation.txt").read_text(encoding="utf-8")

    slash_hints = _operator_hints(slash_out)
    assert len(slash_hints) == 1
    assert "line 9, col 28" in slash_hints[0]
    assert "'/'" in slash_hints[0] and "\\/" in slash_hints[0]

    btilde_hints = _operator_hints(btilde_out)
    assert len(btilde_hints) == 1
    assert "line 9, col 9" in btilde_hints[0]
    assert "'~'" in btilde_hints[0]

    assert _operator_hints("Error: Parsing or semantic analysis failed.\n") == []


def test_slash_disjunction_list_gets_hint():
    """A list of disjuncts written with "/" ("Next == Send / Reset / Wait")
    is the most common real "/" failure: SANY reports a precedence conflict
    between ops "/". The feedback gets the same hint as for "/" today, with
    the line and column from the conflict."""
    with MockLLMServer(responses=[_reply(SLASH_LIST_BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    # the full error region is kept as it is today
    assert "Precedence conflict between ops / in block" in feedback
    hints = [ln for ln in feedback.splitlines() if ln.startswith("hint")]
    assert len(hints) == 1
    assert "line 8, col 14" in hints[0]
    assert "'/'" in hints[0] and "\\/" in hints[0]


def test_overescaped_junction_gets_hint():
    """A junction list whose disjunctions carry one backslash too many in
    the .tla file gets the over-escaping hint: one backslash too many, the
    correct operators (disjunction \\/, conjunction /\\) and the JSON-
    escaping requirement."""
    with MockLLMServer(responses=[_reply(OVERESC_JUNCTION_BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    # the full error region is kept as it is today
    assert "requires 2 arguments" in feedback
    hints = [ln for ln in feedback.splitlines() if ln.startswith("hint")]
    assert len(hints) == 1
    assert "line 8" in hints[0] and "col 5" in hints[0]
    assert "one backslash too many" in hints[0]
    assert "\\/" in hints[0] and "/\\" in hints[0] and "JSON" in hints[0]


def test_unrelated_precedence_conflict_gets_no_hint():
    """No hint for unrelated precedence conflicts: a conflict between
    \\lor and \\land (SANY's internal names for \\/ and /\\) is not one of
    the operator mistakes — the feedback carries no hint line."""
    with MockLLMServer(responses=[_reply(LOR_LAND_BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "Precedence conflict" in feedback
    assert not any(ln.startswith("hint") for ln in feedback.splitlines())


def test_operator_hints_cover_new_captured_shapes():
    """The hint matcher is pinned to the REAL captured SANY/TLC output of
    the follow-up cases (tests/fixtures/sany/): the "/" disjunction list
    and both over-escaping shapes get their hints with the captured
    positions; precedence conflicts between other operators get none."""
    from tracehound.spec import _operator_hints

    fixtures = REPO_ROOT / "tests" / "fixtures" / "sany"

    def out(name: str) -> str:
        return (fixtures / name).read_text(encoding="utf-8")

    # Case 1: the "/" disjunction list — same hint as for "/", line/col.
    list_hints = _operator_hints(out("slash_disjunction_list.txt"))
    assert len(list_hints) == 1
    assert "line 8, col 14" in list_hints[0]
    assert "'/'" in list_hints[0] and "\\/" in list_hints[0]

    # Case 2a: junction-list over-escaping (the arity message).
    junction_hints = _operator_hints(out("overescaped_junction.txt"))
    assert len(junction_hints) == 1
    assert "line 9, col 5" in junction_hints[0]
    assert "one backslash too many" in junction_hints[0]
    assert "\\/" in junction_hints[0] and "/\\" in junction_hints[0]
    assert "JSON" in junction_hints[0]

    # Case 2b: the double-backslash precedence conflict (the message shape
    # quoted from the real run).
    prec_hints = _operator_hints(out("overescaped_precedence.txt"))
    assert len(prec_hints) == 1
    assert "line 7, col 10" in prec_hints[0]
    assert "one backslash too many" in prec_hints[0]

    # Unrelated precedence conflicts: no hints.
    assert _operator_hints(out("precedence_conflict_lor_land.txt")) == []
    assert _operator_hints(out("precedence_conflict_or_and.txt")) == []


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
    # The guarded invariant passes the main check; the witness gate needs a
    # state that falsifies it: phase "idle" with y < x.
    with MockLLMServer(
        responses=[
            _reply(
                GUARDED_TLA, GUARDED_CFG,
                witnesses={"y_gte_x": {"x": 5, "y": 0, "phase": "idle"}},
            )
        ]
    ) as srv:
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
    no_assumptions = json.dumps({
        "tla": VALID_TLA, "cfg": VALID_CFG,
        "witnesses": {"bounded": {"retries": 4}},
    })
    with MockLLMServer(responses=[no_assumptions, _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "assumptions" in feedback

    malformed = json.dumps({
        "tla": VALID_TLA, "cfg": VALID_CFG, "assumptions": ["ok", 5],
        "witnesses": {"bounded": {"retries": 4}},
    })
    with MockLLMServer(responses=[malformed, _reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "assumptions" in feedback

    with_assumptions = json.dumps({
        "tla": VALID_TLA,
        "cfg": VALID_CFG,
        "assumptions": ["a retry only happens after a send was attempted"],
        "witnesses": {"bounded": {"retries": 4}},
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
    # The guarded spec passes; the witness gate needs a state that falsifies
    # acked \subseteq sent: an acked id that was never sent.
    with MockLLMServer(
        responses=[
            _reply(
                PENDING_ACK_TLA, PENDING_CFG,
                witnesses={"ack_only_for_sent": {"sent": [1], "pending": [], "acked": [1, 2]}},
            )
        ]
    ) as srv:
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
    problems, _defined, _safety = _validate_structure(payload, "Model", [])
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
    everything else stays 'unknown' — never guessed. The static classifier
    is no longer the falsifiability gate (TLC-verified witnesses are), but
    tautology REJECTION at validation is kept: a tautology can never be
    violated, so its pass would prove nothing."""
    from tracehound.spec import _bool_class, _tautology_problems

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
    # tautology rejection at validation is kept
    tauto = _tautology_problems(TAUTOLOGY_TLA, ["bounded"])
    assert tauto and "tautology" in tauto[0]
    assert _tautology_problems(VALID_TLA, ["bounded"]) == []


# --- regression (falsifiability gate): TLC-verified witnesses ----------------


def test_witness_verified_by_real_tlc_is_falsifiable():
    """The gate's positive path, explicitly: a witness that makes the
    invariant false is verified with real TLC (the witness state becomes the
    initial state) and recorded as falsifiable."""
    with MockLLMServer(
        responses=[_reply(VALID_TLA, witnesses={"bounded": {"retries": 4}})]
    ) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.tlc_status == "pass"
    assert len(artifacts.witness_results) == 1
    w = artifacts.witness_results[0]
    assert w["name"] == "bounded"
    assert w["status"] == "falsifiable"
    assert "witness" in w["detail"]


def test_witness_that_does_not_falsify_is_retried_then_inconclusive():
    """A witness that does not make the invariant false proves nothing: the
    gate retries it; when the retries are exhausted the artifacts report
    falsifiability as inconclusive — never 'no violation', never an
    exception (the spec itself is fine)."""
    # retries = 0 keeps 'retries <= 3' TRUE — the witness never falsifies.
    bad_witness = _reply(VALID_TLA, witnesses={"bounded": {"retries": 0}})
    with MockLLMServer(responses=[bad_witness] * 2) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, max_attempts=2
        )
    assert artifacts.tlc_status == "pass"  # the check itself passed
    assert artifacts.vacuous is False
    assert artifacts.attempts == 2
    assert artifacts.witness_results[0]["status"] == "not_falsified"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "does not make the invariant false" in feedback


def test_witness_form_validation_rejects_bad_values():
    """Form validation (before TLC): a float has no TLA+ counterpart, and a
    witness must assign exactly the declared variables — no extras, no
    missing."""
    float_reply = json.dumps({
        "tla": VALID_TLA, "cfg": VALID_CFG, "assumptions": [],
        "witnesses": {"bounded": {"retries": 1.5}},
    })
    with MockLLMServer(responses=[float_reply] * 2) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(_client(srv.base_url), MODEL, jar=JAR, max_attempts=2)
    assert any("float" in p for p in exc_info.value.problems)

    wrong_vars_reply = json.dumps({
        "tla": VALID_TLA, "cfg": VALID_CFG, "assumptions": [],
        "witnesses": {"bounded": {"other": 1}},
    })
    with MockLLMServer(responses=[wrong_vars_reply] * 2) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(_client(srv.base_url), MODEL, jar=JAR, max_attempts=2)
    problems = exc_info.value.problems
    assert any("unknown variable" in p for p in problems)
    assert any("missing variable" in p for p in problems)


# --- regression (falsifiability finding 2): eventually claims ----------------

EVENTUALLY_MODEL = StateModel(
    states=[
        ModelItem("state", "sent", "Ids of sent messages.", [Citation(1, 1)]),
        ModelItem("state", "pending", "Ids still awaiting an ack.", [Citation(1, 1)]),
        ModelItem("state", "acked", "Ids acknowledged.", [Citation(1, 1)]),
    ],
    events=[ModelItem("event", "send", "Sends a message id.", [Citation(2, 2)])],
    invariants=[
        ModelItem(
            "invariant", "ack_eventually",
            "every message is eventually acknowledged", [Citation(3, 3)],
        ),
    ],
    notes="",
)

# The bare completion form: 'every message in sent is acked' — that requires
# ack in EVERY state, including intermediate ones. Not a safety invariant.
BARE_EVENTUALLY_TLA = """\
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
ack_eventually == \\A m \\in sent : m \\in acked
====
"""

# The 'done or still pending' safety form: at any state, each message is
# acked (done) or still pending.
DISJUNCTIVE_EVENTUALLY_TLA = BARE_EVENTUALLY_TLA.replace(
    "ack_eventually == \\A m \\in sent : m \\in acked",
    "ack_eventually == \\A m \\in sent : m \\in acked \\/ m \\in pending",
)

EVENTUALLY_CFG = "SPECIFICATION Spec\nINVARIANT ack_eventually\n"
# A state that falsifies the disjunction: a sent message that is neither
# acked nor pending.
EVENTUALLY_WITNESS = {
    "ack_eventually": {"sent": [1], "pending": [], "acked": []},
}


def test_eventually_claim_requires_done_or_pending_form():
    """Regression (falsifiability finding 2, real TLC): an 'eventually'
    claim stated as a bare completion requirement ('every message is acked'
    in an arbitrary state) is rejected with the 'done or still pending'
    guidance; the disjunctive safety form passes the gate and its witness is
    verified with real TLC."""
    with MockLLMServer(responses=[
        _reply(BARE_EVENTUALLY_TLA, EVENTUALLY_CFG,
               witnesses=EVENTUALLY_WITNESS),
        _reply(DISJUNCTIVE_EVENTUALLY_TLA, EVENTUALLY_CFG,
               witnesses=EVENTUALLY_WITNESS),
    ]) as srv:
        artifacts = build_spec(_client(srv.base_url), EVENTUALLY_MODEL, jar=JAR)
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "eventually" in feedback
    assert "done or still pending" in feedback
    assert "arbitrary state" in feedback


def test_eventually_claim_listed_not_checked():
    """Regression (falsifiability finding 2): an 'eventually' claim may be
    listed under 'not_checked' instead of being forced into a false
    requirement — the invariant may stay undefined, the claim reaches the
    artifacts (the report lists it), and a real safety invariant is still
    model-checked with real TLC."""
    mixed_model = StateModel(
        states=EVENTUALLY_MODEL.states,
        events=EVENTUALLY_MODEL.events,
        invariants=[
            EVENTUALLY_MODEL.invariants[0],
            ModelItem("invariant", "bound",
                      "only known message ids are ever sent", [Citation(4, 4)]),
        ],
        notes="",
    )
    mixed_tla = BARE_EVENTUALLY_TLA.replace(
        "ack_eventually == \\A m \\in sent : m \\in acked",
        "bound == \\A m \\in sent : m \\in MsgIds",
    )
    # sent = {1, 2, 3} falsifies the bound (3 is not in MsgIds); the witness
    # replaces Init, so the Send guard never applies to it.
    mixed_witness = {"bound": {"sent": [1, 2, 3], "pending": [], "acked": []}}
    not_checked = [
        "every message is eventually acknowledged — liveness, not a safety "
        "invariant",
    ]
    reply = json.dumps({
        "tla": mixed_tla,
        "cfg": "SPECIFICATION Spec\nINVARIANT bound\n",
        "assumptions": [],
        "not_checked": not_checked,
        "witnesses": mixed_witness,
    })
    with MockLLMServer(responses=[reply]) as srv:
        artifacts = build_spec(_client(srv.base_url), mixed_model, jar=JAR)
    assert artifacts.attempts == 1
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"
    assert artifacts.not_checked == not_checked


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
    with MockLLMServer(
        responses=[_reply(free_tla, witnesses={"bounded": {"retries": 6}})]
    ) as srv:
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
bounded == \\A m \\in {0 .. retries} : m <= 3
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


# --- regression (review point 1): witnesses must satisfy TypeOK --------------

TYPEOK_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x
TypeOK == x \\in 0 .. 5
Init == x = 0
Step == x' = IF x < 3 THEN x + 1 ELSE x
Next == Step
Spec == Init /\\ [][Step]_x
bounded == x <= 3
====
"""


def test_witness_violating_typeok_is_rejected_not_falsifying():
    """Regression (review point 1, real TLC): a witness OUTSIDE the spec's
    declared domains (x = 7 for TypeOK == x \\in 0 .. 5) is not type-correct
    evidence even though it falsifies the invariant — the witness state must
    satisfy TypeOK (when the invariant under test is not TypeOK itself). The
    rejected witness is fed back and retried; the in-domain witness (x = 4)
    falsifies 'bounded' and is accepted."""
    bad_reply = _reply(TYPEOK_TLA, "SPECIFICATION Spec\nINVARIANT bounded\n",
                       witnesses={"bounded": {"x": 7}})
    good_reply = _reply(TYPEOK_TLA, "SPECIFICATION Spec\nINVARIANT bounded\n",
                        witnesses={"bounded": {"x": 4}})
    with MockLLMServer(responses=[bad_reply, good_reply]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, max_attempts=2
        )
    assert artifacts.tlc_status == "pass"
    assert artifacts.attempts == 2
    assert artifacts.witness_results[0]["status"] == "falsifiable"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "TypeOK" in feedback
    assert "not type-correct" in feedback


# --- regression (review point 2): sequences and functions in witnesses -------

SEQ_TLA = """\
---- MODULE Model ----
EXTENDS Integers, Sequences
VARIABLE seq
Init == seq = <<>>
Step == seq' = IF Len(seq) < 3 THEN seq \\o <<1>> ELSE seq
Next == Step
Spec == Init /\\ [][Step]_seq
bounded == Len(seq) <= 3
====
"""

SEQ_MODEL = StateModel(
    states=[ModelItem("state", "seq", "Buffer of sent items.", [Citation(1, 1)])],
    events=[ModelItem("event", "append", "Appends an item.", [Citation(2, 2)])],
    invariants=[
        ModelItem("invariant", "bounded", "the buffer never exceeds 3.",
                  [Citation(3, 3)]),
    ],
    notes="",
)


def test_sequence_witness_via_seq_wrapper_is_falsifiable():
    """Regression (review point 2, real TLC): a plain JSON array is ALWAYS a
    set — a sequence/tuple variable needs the reserved {"__seq__": [...]}
    wrapper (renders <<e1, e2>>). The witness <<1,1,1,1>> falsifies
    'Len(seq) <= 3' from the initial state."""
    reply = _reply(SEQ_TLA, "SPECIFICATION Spec\nINVARIANT bounded\n",
                   witnesses={"bounded": {"seq": {"__seq__": [1, 1, 1, 1]}}})
    with MockLLMServer(responses=[reply]) as srv:
        artifacts = build_spec(_client(srv.base_url), SEQ_MODEL, jar=JAR)
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"


FUN_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE f
Init == f = [x \\in 1 .. 2 |-> 0]
Step == f' = [f EXCEPT ![1] = IF f[1] < 3 THEN f[1] + 1 ELSE f[1]]
Next == Step
Spec == Init /\\ [][Step]_f
values_small == \\A x \\in DOMAIN f : f[x] <= 3
====
"""

FUN_MODEL = StateModel(
    states=[ModelItem("state", "f", "Integer-keyed state function.",
                      [Citation(1, 1)])],
    events=[ModelItem("event", "bump", "Increments one entry.",
                      [Citation(2, 2)])],
    invariants=[
        ModelItem("invariant", "values_small", "every value stays <= 3.",
                  [Citation(3, 3)]),
    ],
    notes="",
)


def test_function_witness_via_fun_wrapper_is_falsifiable():
    """Regression (review point 2, real TLC): an integer-domain function
    variable needs the reserved {"__fun__": [[k, v], ...]} wrapper (rendered
    as a function over the integer domain — this TLC build rejects literal
    keys in plain function literals) — a plain array can never express it.
    The witness f = [1 |-> 5, 2 |-> 0] falsifies 'values_small' from the
    initial state."""
    reply = _reply(FUN_TLA, "SPECIFICATION Spec\nINVARIANT values_small\n",
                   witnesses={"values_small": {"f": {"__fun__": [[1, 5], [2, 0]]}}})
    with MockLLMServer(responses=[reply]) as srv:
        artifacts = build_spec(_client(srv.base_url), FUN_MODEL, jar=JAR)
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"


def test_fun_wrapper_rejects_non_integer_domain():
    """Regression (review point 2): the function domain is integer — a
    string key is rejected with clear feedback (form validation, before
    TLC), not silently mis-encoded."""
    reply = json.dumps({
        "tla": FUN_TLA, "cfg": "SPECIFICATION Spec\nINVARIANT values_small\n",
        "assumptions": [],
        "witnesses": {"values_small": {"f": {"__fun__": [["a", 5]]}}},
    })
    with MockLLMServer(responses=[reply] * 2) as srv:
        with pytest.raises(SpecValidationError) as exc_info:
            build_spec(_client(srv.base_url), FUN_MODEL, jar=JAR, max_attempts=2)
    assert any("domain is integer" in p for p in exc_info.value.problems)


# --- regression (review point 5): bypassed eventually detection --------------

SOMEDAY_MODEL = StateModel(
    states=EVENTUALLY_MODEL.states,
    events=EVENTUALLY_MODEL.events,
    invariants=[
        ModelItem(
            "invariant", "ack_eventually",
            "every message is someday acknowledged", [Citation(3, 3)],
        ),
    ],
    notes="",
)


def test_eventually_detection_beyond_keyword_labels_safety_only():
    """Regression (review point 5, real TLC): keyword detection is lexical
    and can be bypassed — the marker set is broadened ('someday'/'liveness'
    /...), and every caught invariant is labelled as a SAFETY CHECK ONLY:
    it checks the 'done or still pending' form, and liveness (eventual
    completion) was NOT verified. The bare form is still rejected."""
    with MockLLMServer(responses=[
        _reply(BARE_EVENTUALLY_TLA, EVENTUALLY_CFG,
               witnesses=EVENTUALLY_WITNESS),
        _reply(DISJUNCTIVE_EVENTUALLY_TLA, EVENTUALLY_CFG,
               witnesses=EVENTUALLY_WITNESS),
    ]) as srv:
        artifacts = build_spec(_client(srv.base_url), SOMEDAY_MODEL, jar=JAR)
    # 'someday' triggers the gate: the bare completion form is rejected.
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "done or still pending" in feedback
    # The disjunctive invariant is a safety check only — liveness was not
    # verified, and the artifacts say so (the report renders them).
    assert artifacts.liveness_not_verified == ["ack_eventually"]


# --- spec diagnostics: every attempt is saved --------------------------------


def test_every_attempt_is_saved_with_raw_spec_and_full_tlc_output(tmp_path):
    """Regression (spec diagnostics): every attempt is persisted under the
    attempts dir — the raw .tla/.cfg exactly as the model produced them
    (even when TLC rejects the candidate), and the FULL output of every TLC
    run of the attempt (per-invariant check runs and witness-gate runs).
    The feedback sent to the model is truncated and reformatted; the saved
    artifacts are not."""
    attempts_dir = tmp_path / "spec" / "attempts"
    with MockLLMServer(responses=[_reply(BROKEN_TLA), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, attempts_dir=attempts_dir
        )
    assert artifacts.attempts == 2
    # attempt 1: the broken candidate exactly as the model wrote it
    a1 = attempts_dir / "attempt-01"
    assert (a1 / "Model.tla").read_text(encoding="utf-8") == BROKEN_TLA
    assert (a1 / "Model.cfg").read_text(encoding="utf-8") == VALID_CFG
    # the FULL TLC output for the attempt's check run — not the tail-
    # truncated feedback: the version line at the top of the output is intact
    tlc1 = (a1 / "tlc-bounded.txt").read_text(encoding="utf-8")
    assert tlc1.startswith("TLC2 Version")
    assert "Unknown operator" in tlc1
    assert "Error: Parsing or semantic analysis failed." in tlc1
    # attempt 2: the valid candidate, its passing check run, and the
    # witness-gate run.
    a2 = attempts_dir / "attempt-02"
    assert (a2 / "Model.tla").read_text(encoding="utf-8") == VALID_TLA
    assert (a2 / "Model.cfg").read_text(encoding="utf-8") == VALID_CFG
    tlc2 = (a2 / "tlc-bounded.txt").read_text(encoding="utf-8")
    assert tlc2.startswith("TLC2 Version")
    assert "Model checking completed" in tlc2
    witness_tlc = (a2 / "witness-bounded.txt").read_text(encoding="utf-8")
    assert witness_tlc.startswith("TLC2 Version")


def test_saving_attempts_does_not_change_what_the_model_receives(tmp_path):
    """The attempt log is pure diagnostics: the requests sent to the model
    are byte-identical with and without an attempts dir. The comparison uses
    a structural failure (TLC never runs), because the feedback message for
    a TLC failure embeds TLC's output — which is inherently non-deterministic
    across runs (pid, seed, timestamps) — and can only be compared
    structurally."""
    bad_header = BROKEN_TLA.replace(
        "---- MODULE Model ----", "---- MODULE Wrong ----"
    )

    def run(with_dir: bool) -> list[dict]:
        with MockLLMServer(
            responses=[_reply(bad_header), _reply(bad_header)]
        ) as srv:
            kwargs = {"attempts_dir": tmp_path / "attempts"} if with_dir else {}
            with pytest.raises(SpecValidationError):
                build_spec(
                    _client(srv.base_url), MODEL, jar=JAR,
                    max_attempts=2, **kwargs,
                )
            return [r["body"] for r in srv.requests]

    without = run(with_dir=False)
    with_dir = run(with_dir=True)
    assert len(without) == 2 and len(with_dir) == 2
    # every request, byte for byte — the model-facing protocol is untouched
    assert without == with_dir


def test_failed_spec_stage_still_saves_every_attempt(tmp_path):
    """Regression (spec diagnostics): the attempts dir is written as the
    attempts proceed, so a stage that ultimately FAILS still leaves every
    attempt on disk — the raw candidate spec and its full TLC output. A
    reply that was not JSON at all is saved raw as reply.txt."""
    attempts_dir = tmp_path / "attempts"
    with MockLLMServer(responses=[_reply(BROKEN_TLA)] * 2) as srv:
        with pytest.raises(SpecValidationError):
            build_spec(
                _client(srv.base_url), MODEL, jar=JAR,
                max_attempts=2, attempts_dir=attempts_dir,
            )
    for i in (1, 2):
        d = attempts_dir / f"attempt-{i:02d}"
        assert (d / "Model.tla").read_text(encoding="utf-8") == BROKEN_TLA
        assert (d / "Model.cfg").read_text(encoding="utf-8") == VALID_CFG
        tlc = (d / "tlc-bounded.txt").read_text(encoding="utf-8")
        assert tlc.startswith("TLC2 Version")
        assert "Error: Parsing or semantic analysis failed." in tlc
    # a reply that is not JSON at all: the raw reply is the attempt's record
    raw_dir = tmp_path / "raw-attempts"
    with MockLLMServer(responses=["I cannot do that."] * 2) as srv:
        with pytest.raises(SpecValidationError):
            build_spec(
                _client(srv.base_url), MODEL, jar=JAR,
                max_attempts=2, attempts_dir=raw_dir,
            )
    for i in (1, 2):
        d = raw_dir / f"attempt-{i:02d}"
        assert (d / "reply.txt").read_text(encoding="utf-8") == "I cannot do that."
        assert not (d / "Model.tla").exists()


def test_reply_txt_is_saved_in_every_attempt_even_when_spec_is_extracted(tmp_path):
    """Regression (spec diagnostics): the raw reply is saved as reply.txt in
    EVERY attempt directory — also when .tla/.cfg could be extracted.
    Witnesses and assumptions live only in the reply: when the witness gate
    fails, that attempt's witness JSON and assumptions would otherwise be
    lost from the run directory. What is sent to the model is untouched."""
    attempts_dir = tmp_path / "spec" / "attempts"
    # attempt 1: valid spec, but the witness does not falsify (the gate
    # fails -> retry), plus a non-empty assumptions list.
    reply1 = _reply(
        VALID_TLA,
        assumptions=["retries counts the send attempts."],
        witnesses={"bounded": {"retries": 0}},
    )
    # attempt 2: valid witness -> the gate passes.
    reply2 = _reply(VALID_TLA, witnesses={"bounded": {"retries": 4}})
    with MockLLMServer(responses=[reply1, reply2]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, attempts_dir=attempts_dir
        )
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"
    for i, reply in ((1, reply1), (2, reply2)):
        d = attempts_dir / f"attempt-{i:02d}"
        # the spec is extracted as before...
        assert (d / "Model.tla").read_text(encoding="utf-8") == VALID_TLA
        assert (d / "Model.cfg").read_text(encoding="utf-8") == VALID_CFG
        # ...and the raw reply is saved alongside it.
        assert (d / "reply.txt").read_text(encoding="utf-8") == reply
    # the reply-only information is preserved: the failed gate's witness
    # and the assumptions.
    a1 = (attempts_dir / "attempt-01" / "reply.txt").read_text(encoding="utf-8")
    assert '"retries": 0' in a1
    assert "retries counts the send attempts." in a1


# --- regression (report honesty): not_needed is for violated invariants only --


def test_passed_invariant_in_violating_run_is_labelled_not_checked():
    """Regression (report honesty): when another invariant is violated, an
    invariant that PASSED its own TLC run must be recorded as 'not
    checked' — its witness was never checked (the falsifiability gate is
    skipped when the run produced a violation). Labelling it 'not needed —
    invariant violated' would state a violation that never happened for it.
    The violated invariant itself stays 'not_needed': the violation proves
    falsifiability empirically."""
    with MockLLMServer(responses=[_reply(TWO_TLA, TWO_CFG)]) as srv:
        artifacts = build_spec(_client(srv.base_url), TWO_MODEL, jar=JAR)
    assert artifacts.tlc_status == "violation"
    results = {r["name"]: r for r in artifacts.invariant_results}
    assert results["non_negative"]["status"] == "pass"
    assert results["upper_bound"]["status"] == "violation"
    by_name = {w["name"]: w for w in artifacts.witness_results}
    assert by_name["upper_bound"]["status"] == "not_needed"
    assert by_name["non_negative"]["status"] == "not_checked"
    assert "not checked" in by_name["non_negative"]["detail"]
    assert "another invariant" in by_name["non_negative"]["detail"]


# --- spec feedback: the whole error block reaches the model --------------------


def _big_runtime_error_tla(n: int = 16) -> str:
    """A spec with n+1 variables whose invariant fails at runtime in the
    initial state (a record field that does not exist). Many variables make
    TLC's coverage block (entries + sub-lines) large, so the error block
    sits far from the end of the output: a feedback that keeps only a tail
    window lets the coverage statistics push the error block out."""
    names = [f"v{i:02d}" for i in range(1, n + 1)]
    init_conj = " \n        /\\ ".join([f"{v} = 0" for v in names] + ["r = [a |-> 1]"])
    step_conj = " \n        /\\ ".join(
        ["v01' = IF v01 < 2 THEN v01 + 1 ELSE v01"]
        + [f"{v}' = {v}" for v in names[1:]]
        + ["r' = r"]
    )
    frame = "<<v01, " + ", ".join(names[1:]) + ", r>>"
    return f"""\
---- MODULE Model ----
EXTENDS Integers
VARIABLES {", ".join(names)}, r
Init == /\\ {init_conj}
Step == /\\ {step_conj}
Next == Step
Spec == Init /\\ [][Step]_{frame}
bounded == r.b = 1
====
"""


def test_tlc_error_feedback_keeps_the_whole_error_block():
    """Regression (spec feedback): the feedback for a TLC error carries the
    WHOLE error block — the source positions and the nested-expression
    positions TLC prints under the 'Error:' lines — even when the coverage
    statistics (which follow the block and are long) would push it out of
    a tail window. The model needs the positions to fix the spec."""
    big_tla = _big_runtime_error_tla()
    with MockLLMServer(responses=[_reply(big_tla), _reply(VALID_TLA)]) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "Error: Attempted to select nonexistent field" in feedback
    # the nested-expression positions: continuation lines of the error
    # block in a format the coverage entries never use — outside any tail
    # window of the full output
    assert "expressions at the following positions" in feedback
    assert re.search(
        r"^\d+\. Line \d+, column \d+ to line \d+, column \d+ in Model",
        feedback,
        re.M,
    )


def test_witness_error_feedback_keeps_the_whole_error_block():
    """Regression (spec feedback): a witness TLC run that errors (a string
    witness for an integer variable) is fed back with the WHOLE error block
    — the exception text and the nested-expression positions — not just the
    'Error:' lines the old excerpt joined."""
    bad = _reply(VALID_TLA, witnesses={"bounded": {"retries": "not a number"}})
    good = _reply(VALID_TLA, witnesses={"bounded": {"retries": 4}})
    with MockLLMServer(responses=[bad, good]) as srv:
        artifacts = build_spec(
            _client(srv.base_url), MODEL, jar=JAR, max_attempts=2
        )
    assert artifacts.attempts == 2
    assert artifacts.tlc_status == "pass"
    assert artifacts.witness_results[0]["status"] == "falsifiable"
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "not type-correct" in feedback
    # the numbered nested-expression positions are continuation lines of
    # the witness run's error block
    assert re.search(
        r"Line \d+, column \d+ to line \d+, column \d+ in Model", feedback
    )


# --- regression (vacuity): a reset back to Init is not 'never changed state' --

RESET_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 3 THEN retries + 1 ELSE retries
Reset == retries' = 0
Next == Send \\/ Reset
Spec == Init /\\ [][Next]_retries
bounded == retries <= 3
====
"""


def test_reset_action_with_already_seen_successors_is_not_vacuous():
    """Regression (vacuity, real TLC): 'Reset' assigns retries' = 0 — its
    successors are the already-seen Init state, so TLC's coverage counter
    (transitions to NEW states) shows 0 for it. That is a property of the
    explored state space, not of the action: Reset CAN change state, so the
    pass is NOT vacuous because of it. (The counter cannot tell Reset from
    a real no-op — both show 0:n — so the check must be structural.)"""
    with MockLLMServer(
        responses=[_reply(RESET_TLA, witnesses={"bounded": {"retries": 4}})] * 5
    ) as srv:
        artifacts = build_spec(_client(srv.base_url), MODEL, jar=JAR)
    assert artifacts.tlc_status == "pass"
    assert artifacts.vacuous is False
    assert artifacts.vacuity_reasons == []
    assert artifacts.witness_results[0]["status"] == "falsifiable"


STRUCT_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLES x, y
Init == /\\ x = 0
        /\\ y = 0
Reset == x' = 0
Noop == /\\ x' = x
        /\\ y' = y
Stut == TRUE /\\ UNCHANGED <<x, y>>
Mixed == /\\ x' = x
         /\\ y' = y + 1
BumpTuple == <<x, y>>' = <<x + 1, y>>
IdentTuple == <<x, y>>' = <<x, y>>
SendId(id) == /\\ id \\in {1, 2}
              /\\ x' = id
====
"""


def test_action_can_change_state_is_structural():
    """Unit level (vacuity fix): 'can change state' is decided from the
    action's DEFINITION, not from TLC's coverage counter (Reset and a real
    no-op show the same 0:n). An action whose every top-level primed
    assignment is the identity (or UNCHANGED / TRUE only) really never
    changes any variable. Only a POSITIVELY SHOWN change returns True; an
    undecidable shape (no definition found) returns False so the vacuity
    check flags it — the conservative default, as before the reset fix."""
    from tracehound.spec import _action_can_change_state

    declared = {"x", "y"}
    assert _action_can_change_state(STRUCT_TLA, "Reset", declared) is True
    assert _action_can_change_state(STRUCT_TLA, "Noop", declared) is False
    assert _action_can_change_state(STRUCT_TLA, "Stut", declared) is False
    assert _action_can_change_state(STRUCT_TLA, "Mixed", declared) is True
    assert _action_can_change_state(STRUCT_TLA, "BumpTuple", declared) is True
    assert _action_can_change_state(STRUCT_TLA, "IdentTuple", declared) is False
    assert _action_can_change_state(STRUCT_TLA, "SendId", declared) is True
    # undecidable (no definition found) -> False -> the vacuity check flags it
    assert _action_can_change_state(STRUCT_TLA, "Missing", declared) is False


# A no-op written three ways the old rhs extraction misread as changing.
NOOP_SHAPES_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLES x, y
Init == /\\ x = 0
        /\\ y = 0
NoopLine == /\\ x' = x /\\ y' = y
NoopComment == /\\ x' = x  \\* unchanged
NoopParens == (x' = x) /\\ UNCHANGED y
====
"""


def test_noop_shapes_are_reported_never_changed_state():
    """Regression (vacuity): no-op actions written in these three shapes
    really never change any variable and MUST be reported as 'never
    changed state' — two conjuncts on one line, a trailing comment, and
    parentheses. The old rhs extraction read the rest of the line as the
    value and misjudged all three as changing. Only a positively shown
    change may suppress the vacuity problem; an undecidable shape is
    flagged (a reset back to Init — x' = 0 — is still accepted)."""
    from tracehound.spec import _action_can_change_state, _vacuity_problems
    from tracehound.tlc import TlcResult

    declared = {"x", "y"}
    for name in ("NoopLine", "NoopComment", "NoopParens"):
        assert (
            _action_can_change_state(NOOP_SHAPES_TLA, name, declared) is False
        ), name

    # and the vacuity check reports them: each fires but never reaches a
    # new state (a no-op's successors are the current state — already seen)
    result = TlcResult(
        status="pass",
        exit_code=0,
        invariant=None,
        trace=[],
        errors=[],
        output="",
        coverage={
            "actions": {
                "NoopLine": (0, 4),
                "NoopComment": (0, 4),
                "NoopParens": (0, 4),
            },
            "variables": {"x": 4, "y": 4},
        },
    )
    problems = _vacuity_problems(result, NOOP_SHAPES_TLA)
    for name in ("NoopLine", "NoopComment", "NoopParens"):
        assert any(name in p and "never changed state" in p for p in problems), (
            name,
            problems,
        )


# --- regression (spec prompt): constructor + sentinel rules -------------------


def test_prompt_contains_constructor_and_sentinel_rules():
    """Regression (spec prompt): the spec prompt carries two rules —
    a constructor is Init, never an action; and a sentinel for 'no value'
    must have the same type as the values it is compared with."""
    with MockLLMServer(responses=[_reply(VALID_TLA)]) as srv:
        build_spec(_client(srv.base_url), MODEL, jar=JAR)
    system = srv.requests[0]["body"]["messages"][0]["content"]
    assert "A constructor is Init, never an action" in system
    assert "same type as the values it is compared with" in system
