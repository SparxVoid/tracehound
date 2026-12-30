"""Stage: state model -> TLA+ spec + TLC config, with a TLC feedback loop.

The LLM translates the validated model into a TLA+ module and a TLC config.
Each candidate spec is checked with the real TLC; syntax/semantic errors (or
an unbounded state space, reported as a timeout) are fed back together with
TLC's output, up to ``max_attempts`` (5 by default). A spec that TLC accepts
— whether it passes or finds a violation — ends the loop successfully.

Invariants are never dropped or weakened to make a run pass: the loop only
fixes genuine spec bugs (syntax, semantics, bounding).

Vacuity (fix 2026-12-27): every TLC run uses ``-coverage``. A passing run
only counts when TLC shows every action can fire and change state and every
variable changes somewhere; otherwise the run is fed back, and a spec that
never becomes non-vacuous is reported as **inconclusive** — never as "no
violation". The reply also carries ``assumptions``: the explicit
preconditions on environment events (acks, replies, timeouts), which the
report lists next to each counterexample trace.

Spec pitfalls: validation also rejects two generated-spec shapes and feeds
them back like every other structural problem — an integer constant that
shares a name with a module-level constant in the analyzed source but
carries a different value, and quantification over '{a .. b}': 'a .. b' is
already a set, so the braces make a set containing a set and are always
wrong (the bare '\\in a .. b' form is the fix).
"""

from __future__ import annotations

import ast
import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .llm import LLMError, LLMClient, extract_json
from .model import StateModel
from .tlc import TlcResult, run_tlc

MAX_SPEC_ATTEMPTS = 5
DEFAULT_SPEC_TLC_TIMEOUT_S = 60.0
FEEDBACK_OUTPUT_LIMIT = 2000

MODULE_TEMPLATE = "---- MODULE {name} ----"

SYSTEM_PROMPT_TEMPLATE = """\
You are the TLA+ translation stage of a bug finder. You receive a JSON model
of a small Python module (states, events, invariants) and must translate it
into a TLA+ specification that TLC can model-check.

Return ONLY a JSON object (no prose, no markdown fences) with exactly:

{ "tla": <complete TLA+ module as one string>, "cfg": <TLC config as one string>,
  "assumptions": [<one string per environment-event precondition>, ...],
  "not_checked": [<claim not expressed as an invariant>, ...],
  "witnesses": { "<invariant name>": { "<variable>": <value>, ... } } }

"not_checked" is optional. "witnesses" is required — see the rules.

Hard rules:
- The module header must be exactly: {header}
- The tla string must be a complete, self-contained TLA+ module:
  ---- MODULE ... ---- ... ====  with EXTENDS (Integers, FiniteSets, Sequences as needed),
  VARIABLE(S), Init, one action per modeled event, Next, Spec == Init /\\ [][Next]_vars.
- A constructor is Init, never an action: the source's constructor /
  initial setup builds the FIRST state — express it as Init, a predicate
  over the variables, never as a primed transition. Actions are steps
  between states; nothing is "constructed" by an action.
- ONE invariant operator per modeled invariant, named EXACTLY after the
  modeled invariant name (if a name is not a valid TLA+ identifier, sanitize
  it by replacing invalid characters with "_" — and use that sanitized name
  consistently). Do NOT conjoin the invariants into a single operator: TLC
  reports the name of the violated invariant, and the report must say which
  one it was. Each invariant is model-checked in its OWN TLC run, so an
  invariant may only be violated on its own terms.
- Requirements about COMPLETED operations must not be checked in
  intermediate states between steps: when the model splits an operation
  into several actions, guard such an invariant so it applies only once the
  operation has completed or the system is quiescent (e.g.
  "phase = \"idle\" => property"), never on in-flight intermediate states.
- An "eventually X" (liveness) claim is NOT a safety invariant. Never state
  one as work that must be complete in an arbitrary state (e.g.
  `\\A m \\in Sent : m \\in Acked` requires every message to be acked in
  EVERY state, including intermediate ones — that is a false requirement).
  Either express the claim in the safety form "done or still pending" — a
  disjunction, e.g. `\\A m \\in Sent : m \\in Acked \\/ m \\in Pending` (at
  any state, each work item is done or still pending) — or list the claim
  under "not_checked" in your reply and do NOT define it as an invariant.
- An invariant may not quantify over a set that is always empty (e.g.
  "\\A m \\in {} : ..."): such an invariant is vacuously true and fails
  validation. Quantify only over sets the model can actually populate.
- A range "a .. b" is ALREADY a set: never wrap it in braces. Writing
  "\\A x \\in {a .. b} : ..." quantifies over a set CONTAINING a set (a
  singleton whose element is the range) — always wrong, rejected at
  validation. Write the bare range instead: "\\A x \\in a .. b : ..."
  (same for "\\E" and for every other "\\in" range).
- Every invariant must be able to be FALSE in some state: never write a
  tautology ("x = x", "x <= x", "x < x + 1", "TRUE", "P => P"). A
  tautology can never be violated, so checking it proves nothing; it is
  rejected at validation. An invariant whose falsifiability cannot be
  decided is reported as inconclusive, never as "no violation".
- The cfg string must contain "SPECIFICATION Spec" and exactly one
  "INVARIANT <name>" line per invariant operator defined in the tla.
- The state space MUST be finite: bound every counter, queue and set with
  concrete numbers defined as operators (== ). No CONSTANTS, no unbounded
  sequences, no recursion without a base case.
- Sequence operators (from Sequences): concatenation is the INFIX operator
  \\o (write "s \\o t", never "s Append t"); Append(s, e) appends one element;
  Head(s)/Tail(s)/Len(s)/SubSeq(s, m, n) are available (there are no hd/tl).
- Operator definitions are NOT recursive: an operator may not refer to
  itself. Use CHOOSE/LET/SubSeq/SelectSeq or a helper relation instead.
- EVERY action must define (frame) EVERY variable: if an action does not
  change a variable, write "x' = x" or "UNCHANGED x" for it explicitly.
- EXCEPT updates an EXISTING key or field only — it cannot add keys to a
  function or fields to a record. The form that parses is
  "[f EXCEPT ![k] = v]" (the brackets wrap the whole expression;
  "f [EXCEPT ...]" does not parse). EXCEPT with a new key fails at runtime
  ("... argument k, which is not in the domain of the function"), and
  "!.m" inside EXCEPT selects field "m" of the record — a field the record
  does not have fails ("Attempted to select nonexistent field"). To ADD a
  key or field, build the updated function/record with a constructor:
  "[x \\in (DOMAIN f) \\cup {k} |-> IF x = k THEN v ELSE f[x]]".
- Record field access is "r.m". "!.m" (bang-dot) means field "m" and is only
  valid inside an EXCEPT update; "r!.m" outside EXCEPT does not parse.
- Set difference is the infix operator "\\" (backslash space): "s \\ t".
  "\\setminus" does not exist (parse error). Union is "\\cup", membership is
  "\\in" / "\\notin", subset is "\\subseteq".
- Boolean operators: "/\\" (conjunction), "\\/" (disjunction), "~" (negation),
  "=>" (implication), "<=>" (equivalence). Never write "/" for disjunction
  and never "\\~" for negation — both are parse errors.
- Environment events (acks, replies, timeouts, external input) need explicit
  preconditions on what caused them: an action modeling an environment event
  may fire only when its cause is present in the state (e.g. an ack only for
  a message that was sent and not yet acked; a timeout only after the
  modeled waiting condition). List every such precondition in the
  "assumptions" array — the report prints them next to each trace.
- Statements about what callers or the environment do (preconditions such as
  "X is only called with Y", timing allowances such as "acks may be delayed
  arbitrarily", external behavior) are assumptions, not requirements the
  implementation must guarantee. Use them as action guards — they constrain
  when the affected action may fire — and list them in the "assumptions"
  array; never check them as invariants. An invariant states a property the
  code must guarantee, never a property the caller or environment promises.
- Every invariant you define needs a WITNESS in "witnesses": a complete
  assignment of every declared VARIABLE (each variable exactly once, no
  extras) to type-correct values, in which the invariant is FALSE. The
  harness checks each witness with TLC as an initial state: if the
  invariant is violated from that state, it is falsifiable; a witness that
  does not make the invariant false, or is not type-correct, is rejected
  and you get feedback — fix it in your next reply. An invariant without a
  valid witness cannot support a "no violation" verdict (falsifiability
  stays inconclusive), so a passing check would prove nothing. Value
  encoding: integers as numbers, booleans as true/false, strings as JSON
  strings, sets as JSON arrays (empty array = the empty set), records as
  JSON objects. No floats, no null. Sequence/tuple variables use
  {"__seq__": [e1, e2]} (renders <<e1, e2>>); integer-domain functions use
  {"__fun__": [[k1, v1], [k2, v2]]} (renders a function over the integer
  domain {k1, k2}) — a plain array can never express a sequence or a
  function.
- Define `TypeOK` as the well-formedness predicate of the state: every
  VARIABLE within its intended domain (counters non-negative, sets over
  known ids, ...). The witness gate checks every witness state against
  TypeOK — a witness outside the declared domains is not type-correct
  evidence and is rejected.
- A sentinel for "no value" must have the same type as the values it is compared with:
  an integer-valued variable uses an integer sentinel (e.g. -1), never a
  string or a record — comparing a sentinel of a different type with the
  values fails in TLC.
- Value flow between methods: when one action returns a value that another
  action accepts (e.g. send() returns a message id that ack(id) consumes),
  model the pending values explicitly as a set (e.g. Pending). The
  accepting action may fire only with a value that was actually returned
  earlier and is still pending: guard it by membership in the pending set
  and remove the value when it is consumed. A stale or delayed value stays
  pending until consumed — never let an accepting action fire with a value
  that was never returned.
- TLC runs with coverage statistics: a "pass" only counts when every action
  can fire and change state and every variable changes somewhere. Do not
  model actions that can never change state, and do not declare a VARIABLE
  that no action ever writes (use an operator constant instead). A spec
  that violates this is reported as inconclusive, never as "no violation".
- Do not use THEOREM (no SMT solver is configured); invariants go through the cfg.
- Keep the model small and faithful: do not add behavior absent from the model.
"""

USER_TEMPLATE = """\
State model (JSON):

{model_json}

Translate it into TLA+ as described. Return ONLY the JSON object.
"""

FEEDBACK_TEMPLATE = """\
Your previous attempt did not produce a checkable spec.

Problems found:
{problems}

TLC output (truncated):
{tlc_output}

Fix exactly these problems. Never remove or weaken an invariant to make the
check pass — fix the spec itself. Return ONLY the corrected JSON object.
"""


class SpecValidationError(Exception):
    """Raised when the spec stage exhausts its attempts."""

    def __init__(self, problems: list[str], attempts: int) -> None:
        self.problems = problems
        self.attempts = attempts
        super().__init__(f"spec validation failed after {attempts} attempts: " + "; ".join(problems))


@dataclass
class SpecArtifacts:
    module_name: str
    tla: str
    cfg: str
    attempts: int
    tlc_status: str | None = None  # "pass" | "violation" | "inconclusive" | ...
    tlc_exit_code: int | None = None
    tlc_invariant: str | None = None
    tlc_output: str = ""
    tlc_trace: list[dict] = field(default_factory=list)
    # One TLC run per invariant (fix: a single combined run lets the first
    # violation hide the others). Each entry: {"name", "status",
    # "exit_code", "invariant", "trace", "output", "vacuous", "vacuity",
    # "coverage"}.
    invariant_results: list[dict] = field(default_factory=list)
    # Explicit preconditions on environment events (acks, replies,
    # timeouts) from the spec reply; the report lists them next to each
    # trace.
    assumptions: list[str] = field(default_factory=list)
    # True when the check could not produce a valid verdict because of
    # vacuity (an action never changes state / a variable never changes):
    # the run must be reported as inconclusive, never as "no violation".
    vacuous: bool = False
    vacuity_reasons: list[str] = field(default_factory=list)
    # Falsifiability evidence (the witness gate): one entry per invariant —
    # {name, status, detail}. status: "falsifiable" (TLC violated the
    # invariant from the witness state) | "not_falsified" (the witness did
    # not make it false) | "invalid" (not type-correct / bad witness) |
    # "inconclusive" (no valid witness survived the retries) | "not_needed"
    # (the invariant was violated by the main check — falsifiability is
    # proven empirically, no witness needed) | "not_checked" (the main
    # check violated a DIFFERENT invariant, so this invariant's witness was
    # never checked — its falsifiability is not established).
    witness_results: list[dict] = field(default_factory=list)
    # Claims deliberately not expressed as safety invariants ("eventually"
    # claims and the like), listed by the spec instead of being forced into
    # a false requirement.
    not_checked: list[str] = field(default_factory=list)
    # Invariants whose "eventually" claim was approximated by a 'done or
    # still pending' safety check: they check the SAFETY property only —
    # liveness (eventual completion) was NOT verified. Reported explicitly.
    liveness_not_verified: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "module_name": self.module_name,
            "tla": self.tla,
            "cfg": self.cfg,
            "attempts": self.attempts,
            "tlc_status": self.tlc_status,
            "tlc_exit_code": self.tlc_exit_code,
            "tlc_invariant": self.tlc_invariant,
            "tlc_trace": [dict(s) for s in self.tlc_trace],
            "tlc_errors_preview": self.tlc_output[:500],
            "assumptions": list(self.assumptions),
            "vacuous": self.vacuous,
            "vacuity_reasons": list(self.vacuity_reasons),
            "witness_results": [dict(w) for w in self.witness_results],
            "not_checked": list(self.not_checked),
            "liveness_not_verified": list(self.liveness_not_verified),
            "invariant_results": [
                {
                    "name": r["name"],
                    "status": r["status"],
                    "exit_code": r["exit_code"],
                    "invariant": r["invariant"],
                    "trace": [dict(s) for s in r["trace"]],
                    "output_preview": r["output"][:500],
                    "vacuous": r.get("vacuous", False),
                    "vacuity": list(r.get("vacuity", [])),
                }
                for r in self.invariant_results
            ],
        }


def _validate_structure_head(payload: object, module_name: str) -> tuple[list[str], str, str]:
    """Shared prologue: extract and check tla/cfg strings. Returns
    (problems, tla, cfg)."""
    problems: list[str] = []
    if not isinstance(payload, dict):
        return [f"reply must be a JSON object, got {type(payload).__name__}"], "", ""
    tla = payload.get("tla")
    cfg = payload.get("cfg")
    if not isinstance(tla, str) or not tla.strip():
        problems.append("'tla' must be a non-empty string")
        tla = ""
    if not isinstance(cfg, str) or not cfg.strip():
        problems.append("'cfg' must be a non-empty string")
        cfg = ""
    if tla and MODULE_TEMPLATE.format(name=module_name) not in tla:
        problems.append(f"tla must start with the module header: {MODULE_TEMPLATE.format(name=module_name)!r}")
    if tla and "====" not in tla:
        problems.append("tla module is missing the closing '====' line")
    cfg_lines = [ln.strip() for ln in cfg.splitlines()]
    if cfg and "SPECIFICATION" not in cfg:
        problems.append("cfg must contain 'SPECIFICATION Spec'")
    return problems, tla, cfg


def _validate_invariants(
    tla: str, cfg_lines: list[str], invariant_names: list[str],
    exempt: frozenset[str] | set[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Named-invariant rules: one operator per modeled invariant, one cfg
    line per operator. A combined 'Inv' hides which invariant TLC found
    violated, so the report could not name it — require separate names.
    ``exempt`` names (eventually claims listed under 'not_checked') may
    stay undefined — they are deliberately not checked.
    Returns (problems, defined_names)."""
    problems: list[str] = []
    defined: list[str] = []
    for name in invariant_names:
        sanitized = re.sub(r"\W", "_", name)
        if tla and re.search(rf"^{re.escape(name)}\s*==", tla, re.M):
            defined.append(name)
        elif tla and re.search(rf"^{re.escape(sanitized)}\s*==", tla, re.M):
            defined.append(sanitized)
        elif name in exempt:
            continue  # listed as not checked — allowed to stay undefined
        else:
            problems.append(
                f"tla must define the invariant '{name}' as its own operator "
                f"'{name} == ...' (sanitize the name if it is not a valid TLA+ identifier); "
                "do not conflate invariants into one operator"
            )
    if defined:
        for name in defined:
            if f"INVARIANT {name}" not in cfg_lines:
                problems.append(f"cfg must contain the line 'INVARIANT {name}' for invariant '{name}'")
    elif not invariant_names and any(ln.startswith("INVARIANT ") for ln in cfg_lines):
        # Review finding 4: a model with zero invariants must not get an
        # invented invariant pushed into the cfg — the spec stage never
        # fabricates one. (build_spec stops earlier for such models; this
        # is defense in depth.)
        problems.append(
            "the model has no invariants — the spec must not invent one: "
            "remove the 'INVARIANT <name>' line(s) from the cfg"
        )
    return problems, defined


def _validate_assumptions(payload: object) -> list[str]:
    """The reply must carry 'assumptions' (a list of non-empty strings):
    the explicit preconditions on environment events. An empty list is the
    honest answer when the model has no environment events."""
    if not isinstance(payload, dict):
        return []
    if "assumptions" not in payload:
        return [
            "reply must include 'assumptions': a list of strings — one per "
            "environment-event precondition (empty list when there are none)"
        ]
    assumptions = payload["assumptions"]
    if not isinstance(assumptions, list):
        return ["'assumptions' must be a list of strings"]
    problems = []
    for i, item in enumerate(assumptions):
        if not isinstance(item, str) or not item.strip():
            problems.append(f"'assumptions'[{i}] must be a non-empty string")
    return problems


# \A / \E / \AA / \EE quantifying over a literal empty set: vacuously true.
_EMPTY_SET_QUANT_RE = re.compile(r"\\[AE][AE]?\s+\w+\s+\\in\s+\{\s*\}")


def _invariant_body(tla: str, name: str) -> str | None:
    """Text of the ``name == ...`` operator definition (up to the next
    top-level definition or the module end). Heuristic: generated specs are
    flat; a nested LET definition would truncate the body. The lookahead
    also recognizes parameterized definitions ('Send(id) ==') so a body is
    never swallowed by a following parameterized operator."""
    for candidate in (name, re.sub(r"\W", "_", name)):
        m = re.search(
            rf"^{re.escape(candidate)}\s*==(.*?)(?=^\w+(?:\s*\([^)]*\))?\s*==|^====|\Z)",
            tla, re.M | re.S
        )
        if m:
            return m.group(1)
    return None


def _empty_set_invariant_problems(tla: str, invariant_names: list[str]) -> list[str]:
    """Invariants quantifying over an always-empty (literal) set are
    vacuously true and must fail validation."""
    problems: list[str] = []
    if not tla:
        return problems
    for name in invariant_names:
        body = _invariant_body(tla, name)
        if body and _EMPTY_SET_QUANT_RE.search(body):
            problems.append(
                f"invariant '{name}' quantifies over the empty set {{}} — it is "
                "vacuously true; quantify only over a set the model can populate"
            )
    return problems


# --- spec pitfalls: braced ranges + constant fidelity -------------------------
#
# '{a .. b}' is a set CONTAINING a set: 'a .. b' is already a set, so the
# braces wrap it in a singleton and a quantifier over it binds the variable
# to the set itself — always wrong; the range is used bare: '\in a .. b'.
# Set comprehensions ('{x \in S : P}') are a different, legitimate form:
# their brace content carries a top-level ':'.
#
# An integer constant in the spec that shares a name with a module-level
# integer constant in the analyzed source must carry the source's value:
# the spec models THAT source, so a same-named constant with a different
# value silently checks a different program. Names are compared ignoring
# case and underscores ('MaxTransmissions' vs 'MAX_TRANSMISSIONS'), so a
# rename that keeps the letters does not escape the check; bounds under a
# genuinely different name stay free — they are the spec's own vocabulary.
# When two source constants collide under that normalization the match is
# ambiguous and only an EXACT name match decides — a fuzzy one stays
# silent. Only plain integer literals are decided on both sides (a spec
# RHS that is an expression, a source value that is not a literal): the
# rest stays silent — never guess.

# '\in' followed by a brace group without nested braces; the content is
# checked for a bare range before anything is flagged.
_SET_IN_SET_QUANT_RE = re.compile(r"\\in\s+\{([^{}]*)\}")

# A top-level operator definition whose right-hand side is one integer
# literal ('NAME == 5'); comments are stripped before matching.
_TLA_INT_CONST_RE = re.compile(r"^([A-Za-z_]\w*)\s*==\s*(-?\d+)\s*$", re.M)


def _set_in_set_quant_problems(tla: str) -> list[str]:
    """Quantifying (or testing membership) over '{a .. b}' — a set
    containing a set — is always wrong and fails validation."""
    problems: list[str] = []
    if not tla:
        return problems
    body = _strip_comments(tla)
    for m in _SET_IN_SET_QUANT_RE.finditer(body):
        inner = m.group(1)
        if ".." in inner and ":" not in inner:
            problems.append(
                "quantifier range '{" + inner.strip() + "}' is a set containing "
                "a set: 'a .. b' is already a set, so the braces wrap it in a "
                "singleton and the quantified variable would range over the "
                "set itself — use '\\in a .. b' (the bare range), never "
                "'\\in {a .. b}'"
            )
    return problems


def _int_literal(node: ast.expr) -> int | None:
    """Integer value of a literal expression node (an int constant, with a
    leading unary minus allowed); None for anything else. bool is excluded
    even though Python treats it as an int subclass."""
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    ):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _int_literal(node.operand)
        if inner is not None:
            return -inner
    return None


def _module_int_constants(source_text: str | None) -> dict[str, int]:
    """Module-level integer constants of the analyzed source (name -> value):
    top-level assignments of integer literals only. An absent or unparseable
    source yields no constants — the fidelity check stays silent."""
    if not source_text:
        return {}
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return {}
    constants: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        ivalue = _int_literal(value)
        if ivalue is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                constants[target.id] = ivalue
    return constants


def _normalize_const_name(name: str) -> str:
    """Comparison key for constant names: case- and underscore-insensitive
    ('MAX_TRANSMISSIONS' and 'MaxTransmissions' both give
    'maxtransmissions')."""
    return name.lower().replace("_", "")


def _constant_mismatch_problems(tla: str, source_constants: dict[str, int]) -> list[str]:
    """An integer constant in the spec that shares a name with a module-level
    integer constant in the analyzed source must carry the source's value;
    names are compared ignoring case and underscores. Two source constants
    colliding under that normalization make the match ambiguous — only an
    exact name match decides then, a fuzzy one stays silent."""
    problems: list[str] = []
    if not tla or not source_constants:
        return problems
    by_norm: dict[str, list[str]] = {}
    for name in source_constants:
        by_norm.setdefault(_normalize_const_name(name), []).append(name)
    body = _strip_comments(tla)
    for m in _TLA_INT_CONST_RE.finditer(body):
        name, value = m.group(1), int(m.group(2))
        if name in source_constants:
            source_name = name
        else:
            candidates = by_norm.get(_normalize_const_name(name), [])
            if len(candidates) != 1:
                continue  # no candidate, or an ambiguous collision: exact only
            source_name = candidates[0]
        source_value = source_constants[source_name]
        if source_value != value:
            problems.append(
                f"spec constant '{name} == {value}' contradicts the source "
                f"module-level constant '{source_name} = {source_value}': an "
                f"integer constant in the spec that shares a name with a "
                f"source constant (ignoring case and underscores) must have "
                f"the same value — use {source_value}, or give the operator "
                f"a genuinely different name if it models a different bound"
            )
    return problems


# --- tautology / falsifiability (review finding 5) ---------------------------
#
# An invariant that is a tautology — true in every state — can never be
# violated: a TLC "pass" on it proves nothing. Two sound, partial checks:
#
# 1. Validation rejects invariants that are provably true in every state
#    (the feedback loop then asks for a property that can be false).
# 2. A "none" verdict additionally requires that every checked invariant
#    CAN be false in some type-correct state. "Type-correct" here means a
#    valuation of the declared variables under which the invariant
#    expression is evaluable (TLA+ is untyped): for a linear comparison
#    whose difference depends on a variable, moving that variable across
#    the comparison threshold yields such a valuation, so the invariant
#    can be false. Falsifiability that cannot be decided with these tools
#    is reported as such — never as "no violation".
#
# Both checks are conservative: anything they cannot prove true or false
# stays "unknown" — it is never guessed.


def _strip_comments(expr: str) -> str:
    """Remove TLA+ comments (\\* line comments and (* ... *) blocks)."""
    e = re.sub(r"\\\*[^\n]*", "", expr)
    e = re.sub(r"\(\*.*?\*\)", "", e, flags=re.S)
    return e


def _norm(expr: str) -> str:
    """Whitespace-insensitive form for operand-identity checks."""
    return re.sub(r"\s+", "", _strip_comments(expr))


def _strip_outer_parens(expr: str) -> str:
    """Remove redundant outermost parentheses (balanced pairs only)."""
    e = expr.strip()
    while e.startswith("(") and e.endswith(")"):
        depth = 0
        close = -1
        for i, ch in enumerate(e):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close = i
                    break
        if close != len(e) - 1:
            break
        e = e[1:-1].strip()
    return e


def _split_top_level(expr: str, op: str) -> list[str] | None:
    """Split ``expr`` on top-level occurrences of the infix operator
    ``op`` (depth-aware: operators inside (), [], {} or "..." are not top
    level). Returns None when ``op`` does not occur at top level. Callers
    must check longer operators first (``<=>`` before ``=>``)."""
    parts: list[str] = []
    depth = 0
    in_str = False
    start = 0
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_str:
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and expr.startswith(op, i):
            parts.append(expr[start:i])
            i += len(op)
            start = i
            continue
        i += 1
    parts.append(expr[start:])
    if len(parts) == 1:
        return None
    return [p.strip() for p in parts]


def _find_top_level_char(s: str, ch: str) -> int | None:
    """Index of the first depth-0 occurrence of ``ch`` (or None)."""
    depth = 0
    in_str = False
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if in_str:
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c == ch:
            return i
        i += 1
    return None


def _linear_form(expr: str) -> tuple[dict[str, int], int] | None:
    """Parse a linear integer expression into (variable coefficients,
    constant). Accepted grammar (after whitespace removal): terms ``num``,
    ``var``, ``num*var`` or ``var*num`` joined by ``+``/``-`` with an
    optional leading unary sign. Anything else (functions, sets, nested
    arithmetic, parentheses, juxtaposition like ``2x``) returns None — the
    caller must then treat the expression as not linear."""
    s = re.sub(r"\s+", "", _strip_comments(expr))
    if not s:
        return None
    coeffs: dict[str, int] = {}
    const = 0
    i = 0
    n = len(s)
    sign = 1
    if s[i] in "+-":
        if s[i] == "-":
            sign = -1
        i += 1
    expect_term = True
    while i < n:
        if expect_term:
            m = re.match(r"(\d+)\*([A-Za-z_]\w*)", s[i:])
            if m:
                coeffs[m.group(2)] = coeffs.get(m.group(2), 0) + sign * int(m.group(1))
                i += m.end()
                expect_term = False
                continue
            m = re.match(r"([A-Za-z_]\w*)\*(\d+)", s[i:])
            if m:
                coeffs[m.group(1)] = coeffs.get(m.group(1), 0) + sign * int(m.group(2))
                i += m.end()
                expect_term = False
                continue
            m = re.match(r"\d+", s[i:])
            if m:
                const += sign * int(m.group(0))
                i += m.end()
                expect_term = False
                continue
            m = re.match(r"[A-Za-z_]\w*", s[i:])
            if m:
                coeffs[m.group(0)] = coeffs.get(m.group(0), 0) + sign
                i += m.end()
                expect_term = False
                continue
            return None
        else:
            if s[i] == "+":
                sign = 1
                i += 1
                expect_term = True
            elif s[i] == "-":
                sign = -1
                i += 1
                expect_term = True
            else:
                return None
    return coeffs, const


def _linear_diff(left: str, right: str) -> tuple[dict[str, int], int] | None:
    """(coefficients, constant) of ``left - right`` when both sides are
    linear; None otherwise."""
    lf = _linear_form(left)
    rf = _linear_form(right)
    if lf is None or rf is None:
        return None
    lc, lk = lf
    rc, rk = rf
    diff = dict(lc)
    for k, v in rc.items():
        diff[k] = diff.get(k, 0) - v
    return diff, lk - rk


def _implies_class(a: str, b: str) -> str:
    if a == "true":
        return b
    if a == "false":
        return "true"
    if b == "true":
        return "true"
    return "unknown"


def _fold_and(parts: list[str]) -> str:
    classes = [_bool_class(p) for p in parts]
    if all(c == "true" for c in classes):
        return "true"
    if any(c == "false" for c in classes):
        return "false"
    return "unknown"


def _fold_or(parts: list[str]) -> str:
    classes = [_bool_class(p) for p in parts]
    if any(c == "true" for c in classes):
        return "true"
    if all(c == "false" for c in classes):
        return "false"
    return "unknown"


def _fold_implies(parts: list[str]) -> str:
    if len(parts) == 2 and _norm(parts[0]) == _norm(parts[1]):
        return "true"  # P => P
    classes = [_bool_class(p) for p in parts]
    # TLA+ '=>' is right-associative: a => b => c == a => (b => c)
    acc = classes[-1]
    for c in reversed(classes[:-1]):
        acc = _implies_class(c, acc)
    return acc


def _fold_iff(parts: list[str]) -> str:
    if len(parts) == 2 and _norm(parts[0]) == _norm(parts[1]):
        return "true"  # P <=> P
    classes = [_bool_class(p) for p in parts]
    acc = classes[0]
    for c in classes[1:]:
        if acc == "unknown" or c == "unknown":
            acc = "unknown"
        elif acc == c:
            acc = "true"
        else:
            acc = "false"
    return acc


# Reflexive operators: identical operands make the whole formula true.
_REFLEXIVE_OPS = ("=", "<=>", "<=", ">=", "\\subseteq", "\\supseteq", "=>")
# Irreflexive operators: identical operands make it false.
_IRREFLEXIVE_OPS = ("<", ">")


def _classify_comparison(left: str, op: str, right: str) -> str:
    l = _strip_comments(left).strip()
    r = _strip_comments(right).strip()
    if _norm(l) == _norm(r):
        if op in _REFLEXIVE_OPS:
            return "true"
        if op in _IRREFLEXIVE_OPS:
            return "false"
    diff = _linear_diff(l, r)
    if diff is None:
        return "unknown"
    coeffs, const = diff
    depends = any(v != 0 for v in coeffs.values())
    if op == "=":
        if not depends:
            return "true" if const == 0 else "false"
        return "unknown"  # depends on a variable's value -> falsifiable
    if op == "#":
        if not depends:
            return "false" if const == 0 else "true"
        return "unknown"
    if op in ("<", "<=", ">", ">="):
        # Evaluate D <op> 0 where D = left - right.
        if not depends:
            if op == "<":
                return "true" if const < 0 else "false"
            if op == "<=":
                return "true" if const <= 0 else "false"
            if op == ">":
                return "true" if const > 0 else "false"
            return "true" if const >= 0 else "false"
        return "unknown"  # depends on a variable's value -> falsifiable
    return "unknown"


def _bool_class(expr: str) -> str:
    """Classify a TLA+ boolean expression as provably ``"true"``, provably
    ``"false"``, or ``"unknown"``. Sound and partial: only the structural
    rules below decide; ``"unknown"`` is the honest answer for everything
    else — it never means "probably true"."""
    e = _strip_outer_parens(_strip_comments(expr).strip())
    if not e:
        return "unknown"
    if e == "TRUE":
        return "true"
    if e == "FALSE":
        return "false"
    if e.startswith("~"):
        rest = e[1:].strip()
        if rest.startswith("("):
            depth = 0
            close = -1
            for i, ch in enumerate(rest):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        close = i
                        break
            if close == len(rest) - 1:
                inner = _bool_class(rest[1:-1])
                return {"true": "false", "false": "true"}.get(inner, "unknown")
        return "unknown"
    # Universal quantifier: \A x \in S : B — true when B is provably true.
    m = re.match(r"\\[Aa]{1,2}\s+[A-Za-z_]\w*\s+\\in\s+", e)
    if m:
        body = e[m.end():]
        colon = _find_top_level_char(body, ":")
        if colon is not None and _bool_class(body[colon + 1:]) == "true":
            return "true"
        return "unknown"
    if re.match(r"\\[Ee]{1,2}\s+", e):
        return "unknown"  # existential: depends on the set's values
    if e.startswith("LET ") or e.startswith("CHOOSE"):
        return "unknown"
    # Boolean structure (longest operators first).
    for op, folder in (
        ("<=>", _fold_iff),
        ("/\\", _fold_and),
        ("\\/", _fold_or),
        ("=>", _fold_implies),
    ):
        parts = _split_top_level(e, op)
        if parts is not None:
            return folder(parts)
    # Arithmetic comparisons.
    for op in ("<=", ">=", "=", "#", "<", ">"):
        parts = _split_top_level(e, op)
        if parts is not None:
            return _classify_comparison(parts[0], op, parts[1])
    # Set comparisons: reflexive inclusion is provable; anything else is not.
    for op in ("\\subseteq", "\\supseteq"):
        parts = _split_top_level(e, op)
        if parts is not None and _norm(parts[0]) == _norm(parts[1]):
            return "true"
    return "unknown"


def _tautology_problems(tla: str, invariant_names: list[str]) -> list[str]:
    """Invariants that are provably true in every state can never be
    violated: a TLC pass on them proves nothing (review finding 5).
    Reject them at validation so the feedback loop asks for a property
    that can be false. Sound: only provable tautologies are flagged."""
    problems: list[str] = []
    if not tla:
        return problems
    for name in invariant_names:
        body = _invariant_body(tla, name)
        if body and _bool_class(body) == "true":
            problems.append(
                f"invariant '{name}' is a tautology — it is true in every "
                "state, so it can never be violated and the check would prove "
                "nothing; state a property that can be false in some state "
                "(e.g. a bound on a variable, a membership or ordering claim)"
            )
    return problems


# --- falsifiability gate: TLC-verified witnesses ------------------------------
#
# A TLC "pass" only proves something when the invariant CAN be false. The
# gate is no longer a static classifier: for every invariant the spec reply
# must carry a WITNESS — a complete, type-correct assignment of every
# declared VARIABLE in which the invariant is FALSE. The harness checks each
# witness with TLC as an initial state (Init is replaced by the witness):
# a violation from that state = falsifiable; a witness that does not falsify
# (or is not type-correct) is fed back for a retry. No valid witness after
# the retries = falsifiability inconclusive — the module is never reported
# as clean on an invariant whose falsiness was never demonstrated.


# Liveness markers in an invariant's model description. Lexical detection is
# inherently bypassable (a liveness claim phrased without these words slips
# through) — the model prompt is the first line of defence, and the harness
# labels every caught invariant as a SAFETY CHECK ONLY (liveness is never
# verified); see liveness_not_verified in SpecArtifacts.
_EVENTUALLY_RE = re.compile(
    r"\b(eventually|eventual|liveness|someday|at some point)\b", re.IGNORECASE
)


def _eventually_gate(
    tla: str, descriptions: dict[str, str], not_checked: list[str]
) -> tuple[list[str], set[str], list[str]]:
    """'Eventually' claims are not safety invariants: never require work to
    be complete in an arbitrary state. For every modeled invariant whose
    description states an 'eventually' claim:

    - defined in the spec -> its body must be a top-level disjunction (the
      'done or still pending' safety form, e.g. ``\\A m \\in Sent : m \\in
      Acked \\/ m \\in Pending``); a bare completion requirement is rejected.
      Such an invariant checks the SAFETY property only — liveness (eventual
      completion) is NOT verified; the name goes into ``safety_only``;
    - not defined -> allowed only when the claim is listed in
      'not_checked' (an entry mentioning the invariant name or the word
      'eventually').

    Returns (problems, exempt_names, safety_only): exempt names may stay
    undefined (listed as not checked) without the 'every invariant must be
    defined' error; safety_only lists the invariant names whose liveness
    was approximated by a safety check."""
    problems: list[str] = []
    exempt: set[str] = set()
    safety_only: list[str] = []
    if not tla:
        return problems, exempt, safety_only
    joined_nc = " ".join(not_checked).lower()
    for name, description in descriptions.items():
        if not _EVENTUALLY_RE.search(description or ""):
            continue
        body = _invariant_body(tla, name)
        if body is not None:
            if _split_top_level(body, "\\/") is None:
                problems.append(
                    f"invariant '{name}' comes from an 'eventually' claim — "
                    "that is not a safety invariant: never require work to be "
                    "complete in an arbitrary state. Express it in the 'done "
                    "or still pending' form (a disjunction, e.g. \\A m \\in "
                    "Sent : m \\in Acked \\/ m \\in Pending) or list the claim "
                    "under 'not_checked' and do not define it as an invariant"
                )
            else:
                safety_only.append(name)
        else:
            if name.lower() in joined_nc or "eventually" in joined_nc:
                exempt.add(name)
            else:
                problems.append(
                    f"invariant '{name}' comes from an 'eventually' claim — "
                    "that is not a safety invariant: never require work to be "
                    "complete in an arbitrary state. Express it in the 'done "
                    "or still pending' form (a disjunction) or list the claim "
                    "under 'not_checked'"
                )
    return problems, exempt, safety_only


def _validate_not_checked(payload: object) -> tuple[list[str], list[str]]:
    """The optional 'not_checked' list: claims deliberately not expressed
    as safety invariants (eventually claims and the like). Returns
    (problems, items)."""
    if not isinstance(payload, dict):
        return [], []
    if "not_checked" not in payload:
        return [], []
    nc = payload["not_checked"]
    if not isinstance(nc, list):
        return ["'not_checked' must be a list of strings"], []
    problems: list[str] = []
    items: list[str] = []
    for i, item in enumerate(nc):
        if not isinstance(item, str) or not item.strip():
            problems.append(f"'not_checked'[{i}] must be a non-empty string")
        else:
            items.append(item)
    return problems, items


def _render_witness_value(value: object, depth: int = 0) -> tuple[str | None, str | None]:
    """One witness value -> (TLA+ literal, error). JSON encoding of TLA+
    values: integers/booleans/strings are scalars, arrays are sets, objects
    are records. Plain arrays are ALWAYS sets — sequences/tuples use the
    reserved single-key object {"__seq__": [...]} (-> <<e1, e2>>; TLA+ has
    no separate tuple type), integer-domain functions use
    {"__fun__": [[k1, v1], [k2, v2]]} (-> [k1 |-> v1 @@ k2 |-> v2]).
    Floats and null have no TLA+ counterpart."""
    if depth > 4:
        return None, "witness nesting is too deep (limit 4 levels)"
    if isinstance(value, bool):  # before int: bool is an int subclass
        return ("TRUE" if value else "FALSE"), None
    if isinstance(value, int):
        return str(value), None
    if isinstance(value, float):
        return None, "witness value is a float — TLA+ has no real numbers; use an integer"
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"', None
    if value is None:
        return None, "witness value is null — null is not a TLA+ value"
    if isinstance(value, list):
        items: list[str] = []
        for i, item in enumerate(value):
            lit, err = _render_witness_value(item, depth + 1)
            if err:
                return None, f"witness list element {i}: {err}"
            items.append(lit)
        return "{" + ", ".join(items) + "}", None  # empty list -> {} (empty set)
    if isinstance(value, dict):
        # Reserved wrappers: the ONLY way to express sequences/tuples and
        # integer-domain functions (a plain array is always a set).
        if len(value) == 1:
            key = next(iter(value))
            if key == "__seq__":
                return _render_witness_sequence(value[key], depth)
            if key == "__fun__":
                return _render_witness_function(value[key], depth)
        if not value:
            return None, "witness record is empty — give the record at least one field"
        fields: list[str] = []
        for key, item in value.items():
            lit, err = _render_witness_value(item, depth + 1)
            if err:
                return None, f"witness record field '{key}': {err}"
            field = key if re.fullmatch(r"[A-Za-z_]\w*", key) else f'"{key}"'
            fields.append(f"{field} |-> {lit}")
        return "[ " + ", ".join(fields) + " ]", None
    return None, f"witness value of type {type(value).__name__} is not encodable"


def _render_witness_sequence(value: object, depth: int) -> tuple[str | None, str | None]:
    """{"__seq__": [...]} -> <<e1, e2>> (sequence/tuple)."""
    if not isinstance(value, list):
        return None, "'__seq__' must wrap a JSON array (the sequence elements)"
    items: list[str] = []
    for i, item in enumerate(value):
        lit, err = _render_witness_value(item, depth + 1)
        if err:
            return None, f"sequence element {i}: {err}"
        items.append(lit)
    return "<<" + ", ".join(items) + ">>", None  # empty list -> <<>> (empty sequence)


def _render_witness_function(value: object, depth: int) -> tuple[str | None, str | None]:
    """{"__fun__": [[k1, v1], [k2, v2]]} ->
    [x \\in {k1, k2} |-> CASE x = k1 -> v1 [] x = k2 -> v2]
    (integer-domain function). The domain+CASE form is used because this
    TLC build rejects literal keys in plain function literals ([1 |-> 5]
    fails to parse — verified against the vendored jar; identifier keys
    and domain forms parse)."""
    if not isinstance(value, list) or not value:
        return None, (
            "'__fun__' must wrap a non-empty JSON array of [key, value] pairs "
            "(an integer-domain function witness needs at least one entry)"
        )
    keys: list[str] = []
    parts: list[str] = []
    for i, pair in enumerate(value):
        if not isinstance(pair, list) or len(pair) != 2:
            return None, f"function pair {i} must be a [key, value] array"
        key, val = pair
        if isinstance(key, bool) or not isinstance(key, int):
            return None, (
                f"function pair {i}: the domain is integer — the key must be "
                "an integer (use a record for string-keyed mappings)"
            )
        lit, err = _render_witness_value(val, depth + 1)
        if err:
            return None, f"function pair {i}: {err}"
        keys.append(str(key))
        parts.append(f"x = {key} -> {lit}")
    return (
        f"[x \\in {{ {', '.join(keys)} }} |-> CASE "
        + " [] ".join(parts)
        + "]",
        None,
    )


def _witness_problems(payload: object, tla: str, defined_names: list[str]) -> list[str]:
    """Form validation of the witness map: an entry per defined invariant,
    assigning exactly the declared VARIABLES to encodable values. Whether
    the witness actually falsifies the invariant is decided by TLC
    (_run_witness_checks), not here."""
    problems: list[str] = []
    if not isinstance(payload, dict):
        return problems
    if "witnesses" not in payload:
        return [
            "reply must include 'witnesses': for every invariant, a complete "
            "assignment of every declared VARIABLE (type-correct values) in "
            "which the invariant is FALSE — the harness checks each witness "
            "with TLC as an initial state"
        ]
    witnesses = payload["witnesses"]
    if not isinstance(witnesses, dict):
        return ["'witnesses' must be an object mapping invariant name -> state assignment"]
    if not tla or not defined_names:
        return problems
    declared = _declared_variables(tla)
    for name in defined_names:
        entry = witnesses.get(name)
        if entry is None:
            problems.append(
                f"'witnesses' has no entry for invariant '{name}' — every "
                "invariant needs a witness: a type-correct assignment of "
                "every declared variable in which the invariant is FALSE"
            )
            continue
        if not isinstance(entry, dict):
            problems.append(
                f"witness for '{name}' must be an object assigning every "
                "declared variable"
            )
            continue
        extra = sorted(set(entry) - declared)
        missing = sorted(declared - set(entry))
        if extra:
            problems.append(
                f"witness for '{name}' assigns unknown variable(s) {extra} — "
                f"it must assign exactly the declared VARIABLES {sorted(declared)}"
            )
        if missing:
            problems.append(
                f"witness for '{name}' is missing variable(s) {missing} — it "
                "must assign every declared variable"
            )
        for var in sorted(set(entry) & declared):
            _lit, err = _render_witness_value(entry[var])
            if err:
                problems.append(f"witness for '{name}' variable '{var}': {err}")
    return problems


def _witness_init_expr(literals: dict[str, str]) -> str:
    """Conjunction 'v1 = l1 /\\ v2 = l2' for the witness initial state."""
    parts = [f"{var} = {lit}" for var, lit in literals.items()]
    if len(parts) == 1:
        return parts[0]
    return "/\\ " + " /\\ ".join(parts)


# The next top-level definition (optionally parameterized), module end, or
# a following top-level construct — the witness Init replacement stops here.
_NEXT_DEF_RE = re.compile(
    r"^(?:[A-Za-z_]\w*(?:\s*\([^)]*\))?)\s*=="
    r"|^====|^THEOREM\b|^ASSUME\b|^VARIABLES?\b"
    r"|^SPECIFICATION\b|^INSTANCES\b|^MODULE\b",
    re.M,
)


def _replace_init(tla: str, init_expr: str) -> str | None:
    """Replace the Init definition with the witness state. The original
    definition body (possibly multi-line) is dropped up to the next
    top-level definition or module end. None when the spec has no Init."""
    m = re.search(r"^Init\s*==", tla, re.M)
    if not m:
        return None
    rest = tla[m.end():]
    stop = _NEXT_DEF_RE.search(rest)
    end = m.end() + (stop.start() if stop else len(rest))
    # The trailing newline keeps the next definition on its own line: the
    # replaced span ends exactly where the next definition begins.
    return tla[:m.start()] + f"Init == {init_expr}\n" + tla[end:]


def _append_witness_init(tla: str, init_expr: str) -> str | None:
    """Append 'WitnessInit == <expr>' before the module end (the first
    '====' line). The witness spec then selects WitnessInit through the TLC
    cfg (INIT/NEXT fields) instead of editing Init's body — appending is
    robust where body replacement is not. None when there is no '====' line
    (validation rejects those)."""
    idx = tla.find("\n====")
    if idx == -1:
        return None
    return tla[:idx] + f"\nWitnessInit == {init_expr}" + tla[idx:]


def _violation_run_witnesses(names: list[str], results: list[dict]) -> list[dict]:
    """Witness-gate entries for a run whose main check violated at least
    one invariant.

    A violated invariant needs no witness: the violation proves
    falsifiability empirically ("not_needed"). An invariant that PASSED
    was NOT witness-checked — the falsifiability gate is skipped when the
    run produced a violation — so it is recorded as "not_checked": its
    falsifiability was not established, and labelling it "not needed —
    invariant violated" would state a violation that never happened for
    it. ``results`` covers the runs of this attempt (one per defined
    invariant); a name without a result also counts as not checked.
    """
    status_by_name = {r.get("name"): r.get("status") for r in results}
    entries: list[dict] = []
    for n in names:
        if status_by_name.get(n) == "violation":
            entries.append({
                "name": n,
                "status": "not_needed",
                "detail": "the invariant was violated by the main check — "
                "falsifiability is proven empirically, no witness needed",
            })
        else:
            entries.append({
                "name": n,
                "status": "not_checked",
                "detail": "the witness was not checked — the main check "
                "violated another invariant, so the falsifiability gate was "
                "skipped; whether this invariant can be false was NOT "
                "established",
            })
    return entries


# --- attempt diagnostics: persist every attempt as it happens -----------------
#
# The run directory is the audit trail of a spec stage: what the model
# produced on EVERY attempt and what TLC actually said about it. The
# feedback sent to the model is truncated and reformatted — these files
# are not. Writing them never changes what is sent to the model.


def _attempt_log_dir(attempts_dir: str | Path, attempt: int) -> Path:
    return Path(attempts_dir) / f"attempt-{attempt:02d}"


def _write_attempt_files(
    log_dir: Path, module_name: str, reply: str, payload: object = None
) -> None:
    """Persist one attempt's model output for diagnostics — raw and
    unmodified.

    The .tla/.cfg exactly as the model produced them (saved even when
    validation or TLC rejects the candidate — that is the point), and the
    raw reply as reply.txt ALWAYS: witnesses and assumptions live only in
    the reply, so they would otherwise be lost from the run directory
    (e.g. when the witness gate fails and the attempt is retried).
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    tla = payload.get("tla") if isinstance(payload, dict) else None
    cfg = payload.get("cfg") if isinstance(payload, dict) else None
    if not isinstance(tla, str):
        tla = None
    if not isinstance(cfg, str):
        cfg = None
    if tla is not None:
        (log_dir / f"{module_name}.tla").write_text(tla, encoding="utf-8")
    if cfg is not None:
        (log_dir / f"{module_name}.cfg").write_text(cfg, encoding="utf-8")
    (log_dir / "reply.txt").write_text(reply, encoding="utf-8")


def _write_attempt_tlc_outputs(log_dir: Path, results: list[dict]) -> None:
    """The FULL TLC output of one attempt's per-invariant check runs."""
    for r in results:
        stem = re.sub(r"\W", "_", r.get("name") or "run")
        (log_dir / f"tlc-{stem}.txt").write_text(
            r.get("output") or "", encoding="utf-8"
        )


def _run_witness_checks(
    tla: str,
    defined_names: list[str],
    witnesses: dict,
    module_name: str,
    tlc_timeout: float,
    jar: str | Path | None,
    java: str | None,
    tlc_log_dir: Path | None = None,
) -> tuple[list[dict], list[str]]:
    """Falsifiability gate: verify every invariant's witness with real TLC —
    the witness state becomes the spec's initial state (Init replaced).

    violation from the witness state -> falsifiable; pass (no violation) ->
    the witness does not falsify; error -> not type-correct; timeout ->
    inconclusive. Returns (witness_results, problems): problems drive the
    feedback loop; an exhausted retry budget leaves the results as they
    are (falsifiability inconclusive), it is not a spec error.

    ``tlc_log_dir`` (when given): the FULL output of every TLC run of the
    gate is written there (witness-<name>.txt, and witness-<name>-typeok.txt
    for the TypeOK gate run) — diagnostics only, never model-facing.
    """
    results: list[dict] = []
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="tracehound-witness-") as tmp:
        for name in defined_names:
            assignment = witnesses.get(name)
            if not isinstance(assignment, dict):
                results.append({
                    "name": name,
                    "status": "invalid",
                    "detail": "no witness assignment for this invariant",
                })
                problems.append(
                    f"'witnesses' has no usable entry for invariant '{name}'"
                )
                continue
            literals: dict[str, str] = {}
            render_error = ""
            for var, val in assignment.items():
                lit, err = _render_witness_value(val)
                if err:
                    render_error = f"variable '{var}': {err}"
                    break
                literals[var] = lit
            if render_error:
                results.append({
                    "name": name, "status": "invalid",
                    "detail": f"witness {render_error}",
                })
                problems.append(f"witness for '{name}' is not valid: {render_error}")
                continue
            init_expr = _witness_init_expr(literals)
            # Witness spec: prefer appending WitnessInit and selecting it via
            # the TLC cfg (INIT/NEXT fields — verified: TLC refuses INIT
            # together with SPECIFICATION, so the fields replace it); fall
            # back to replacing Init's body for specs without a Next
            # operator.
            has_next = re.search(r"^Next\s*==", tla, re.M) is not None
            witness_tla = _append_witness_init(tla, init_expr)
            if has_next and witness_tla is not None:
                spec_cfg = f"INIT WitnessInit\nNEXT Next\nINVARIANT {name}\n"
            else:
                witness_tla = _replace_init(tla, init_expr)
                if witness_tla is None:
                    results.append({
                        "name": name, "status": "invalid",
                        "detail": "the spec defines no 'Init' operator to "
                        "replace with the witness state",
                    })
                    problems.append(
                        f"witness for '{name}' could not be applied: the spec "
                        "defines no 'Init' operator"
                    )
                    continue
                spec_cfg = f"SPECIFICATION Spec\nINVARIANT {name}\n"
            # TypeOK gate: when the spec defines TypeOK and the invariant
            # under test is not TypeOK itself, the witness state must
            # SATISFY TypeOK — a state outside the spec's declared domains
            # is not type-correct evidence, however the invariant reads.
            has_typeok = re.search(r"^TypeOK\s*==", tla, re.M) is not None
            if has_typeok and name != "TypeOK":
                to_work = Path(tmp) / (re.sub(r"\W", "_", name) + "_typeok")
                to_work.mkdir()
                (to_work / f"{module_name}.tla").write_text(
                    witness_tla, encoding="utf-8"
                )
                to_cfg = (
                    f"INIT WitnessInit\nNEXT Next\nINVARIANT TypeOK\n"
                    if has_next
                    else f"SPECIFICATION Spec\nINVARIANT TypeOK\n"
                )
                (to_work / f"{module_name}.cfg").write_text(to_cfg, encoding="utf-8")
                to_result = run_tlc(
                    to_work, module_name, jar=jar, java=java,
                    timeout=tlc_timeout, workdir=to_work, coverage=False,
                )
                if tlc_log_dir is not None:
                    stem = re.sub(r"\W", "_", name)
                    (tlc_log_dir / f"witness-{stem}-typeok.txt").write_text(
                        to_result.output or "", encoding="utf-8"
                    )
                if to_result.status == "error" and (
                    "violated by the initial state" in (to_result.output or "")
                ):
                    results.append({
                        "name": name, "status": "invalid",
                        "detail": "the witness state does not satisfy TypeOK — "
                        "it is outside the spec's declared domains, so it is "
                        "not type-correct evidence",
                    })
                    problems.append(
                        f"witness for '{name}' is not type-correct: the "
                        "witness state violates the spec's TypeOK — every "
                        "witness value must fit the variable's intended "
                        "domain (TypeOK)"
                    )
                    continue
                if to_result.status == "timeout":
                    results.append({
                        "name": name, "status": "inconclusive",
                        "detail": "the TypeOK witness check timed out",
                    })
                    problems.append(
                        f"TypeOK witness check for '{name}' timed out"
                    )
                    continue
                if to_result.status not in ("pass", "violation"):
                    short = "; ".join(to_result.errors[:3]) if to_result.errors else (
                        f"TLC status {to_result.status}"
                    )
                    # The model feedback carries the WHOLE error block —
                    # the exception text and the source positions included
                    # (the report detail stays a single line).
                    block = _error_region(to_result.output) or short
                    results.append({
                        "name": name, "status": "invalid",
                        "detail": "the witness state is not type-correct "
                        f"(TypeOK check: {short})",
                    })
                    problems.append(
                        f"witness for '{name}' is not type-correct (TypeOK "
                        f"check reported:\n{block})"
                    )
                    continue
            work = Path(tmp) / re.sub(r"\W", "_", name)
            work.mkdir()
            (work / f"{module_name}.tla").write_text(witness_tla, encoding="utf-8")
            (work / f"{module_name}.cfg").write_text(spec_cfg, encoding="utf-8")
            result = run_tlc(
                work, module_name, jar=jar, java=java, timeout=tlc_timeout,
                workdir=work, coverage=False,
            )
            if tlc_log_dir is not None:
                stem = re.sub(r"\W", "_", name)
                (tlc_log_dir / f"witness-{stem}.txt").write_text(
                    result.output or "", encoding="utf-8"
                )
            if result.status == "violation" or (
                result.status == "error"
                and "violated by the initial state" in (result.output or "")
            ):
                # TLC reports an initial-state violation as an error (no
                # trace to show) — either way the witness falsifies the
                # invariant: falsifiable.
                results.append({
                    "name": name, "status": "falsifiable",
                    "detail": "TLC reported the invariant violated from the "
                    "witness state — the invariant can be false",
                })
            elif result.status == "pass":
                results.append({
                    "name": name, "status": "not_falsified",
                    "detail": "TLC found no violation from the witness state — "
                    "the witness does not make the invariant FALSE",
                })
                problems.append(
                    f"witness for '{name}' does not make the invariant false: "
                    "TLC checked the invariant from that state and found no "
                    "violation — provide a type-correct state in which the "
                    "invariant is FALSE"
                )
            elif result.status == "timeout":
                results.append({
                    "name": name, "status": "inconclusive",
                    "detail": "the witness check timed out",
                })
                problems.append(
                    f"witness check for '{name}' timed out — reduce the state "
                    "space or simplify the witness"
                )
            else:
                short = "; ".join(result.errors[:3]) if result.errors else (
                    f"TLC status {result.status}"
                )
                # The model feedback carries the WHOLE error block — the
                # exception text and the source positions included — not
                # just the 'Error:' lines (the report detail stays short).
                block = _error_region(result.output) or short
                results.append({
                    "name": name, "status": "invalid",
                    "detail": f"the witness state is not type-correct: {short}",
                })
                problems.append(
                    f"witness for '{name}' is not type-correct (TLC reported:\n"
                    f"{block}) — every witness value must fit the variable's "
                    "type"
                )
    return results, problems


def _validate_structure(
    payload: object,
    module_name: str,
    invariant_names: list[str],
    source_constants: dict[str, int] | None = None,
    model_descriptions: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Structural checks before TLC runs. Returns (problems, defined_names):
    ``defined_names`` lists the invariant operator names actually present in
    the tla (raw model name when valid, else the sanitized variant).
    ``source_constants`` (when given) enables the constant-fidelity check:
    same-named integer constants must agree with the analyzed source.
    ``model_descriptions`` (name -> description) enables the eventually
    gate: invariants from 'eventually' claims must be safety invariants.
    Returns (problems, defined_names, safety_only): ``safety_only`` lists
    the invariants whose 'eventually' claim was approximated by a 'done or
    still pending' safety check — liveness was NOT verified for them."""
    problems, tla, cfg = _validate_structure_head(payload, module_name)
    if problems and not isinstance(payload, dict):
        return problems, [], []
    cfg_lines = [ln.strip() for ln in cfg.splitlines()]
    nc_problems, not_checked = _validate_not_checked(payload)
    problems = problems + nc_problems
    eventually_problems, exempt, safety_only = _eventually_gate(
        tla, model_descriptions or {}, not_checked
    )
    problems = problems + eventually_problems
    inv_problems, defined = _validate_invariants(tla, cfg_lines, invariant_names, exempt)
    problems = problems + inv_problems
    problems = problems + _validate_assumptions(payload)
    problems = problems + _empty_set_invariant_problems(tla, invariant_names)
    problems = problems + _tautology_problems(tla, invariant_names)
    problems = problems + _set_in_set_quant_problems(tla)
    problems = problems + _constant_mismatch_problems(tla, source_constants or {})
    problems = problems + _witness_problems(payload, tla, defined)
    return problems, defined, safety_only


# --- vacuity ------------------------------------------------------------------
#
# A TLC "pass" is only valid when the explored state space shows that every
# action can fire and change state and every variable changes somewhere.
# Action coverage comes from TLC's -coverage statistics. The first number is
# NOT "how often the action changed state" in the value sense: it counts
# transitions to NEW (unseen) states (verified 2026-12-28 with a probe: a
# FALSE-guarded action shows 0:0, but an action whose successors are all
# already-seen — e.g. a reset back to Init — shows 0:n exactly like a real
# no-op). Coverage alone therefore cannot tell a reset from a no-op: an
# action is only reported as "never changed state" when it FIRES
# (evaluated >= 1) and its DEFINITION really never changes any variable
# (every primed assignment is the identity, or UNCHANGED / TRUE only). An
# action that never fires (0:0) is reported separately. The variable
# statistic is NOT a reliable change counter at the 0/1 boundary (TLC prints
# 1 both for "never changed" and "changed once" — see PROGRESS.md), so
# "every variable changes somewhere" is checked structurally: every declared
# VARIABLE must be written (primed) by some action, not merely UNCHANGED.

_VARIABLE_DECL_RE = re.compile(r"^VARIABLES?\s+(.+)$", re.M)


def _declared_variables(tla: str) -> set[str]:
    declared: set[str] = set()
    for m in _VARIABLE_DECL_RE.finditer(tla):
        for part in m.group(1).split(","):
            name = part.strip()
            if name:
                declared.add(name)
    return declared


def _written_variables(tla: str) -> set[str]:
    """Variables assigned a next-state value (``v' =`` / ``v' \\in``, or a
    variable inside a primed tuple ``<<..., v, ...>>' = ...`` at any nesting
    depth). UNCHANGED and Init do not count.

    Review finding 8: the old tuple regex (``<<[^>]*>>\\s*'``) could not
    cross an inner ``>>``, so writes through NESTED primed tuples were
    invisible to the vacuity check. The tuple scan below walks back from
    every ``>>'`` (or ``>>' \\in``) to the matching ``<<`` with a
    balanced-token walk and counts every declared variable inside it.
    """
    declared = _declared_variables(tla)
    written: set[str] = set()
    for v in declared:
        esc = re.escape(v)
        if re.search(rf"\b{esc}'\s*(?:=|\\in)", tla):
            written.add(v)
    for m in re.finditer(r">>'\s*(?:=|\\in)", tla):
        end = m.start()  # index of the closing ">>" of the primed tuple
        depth = 0
        i = end
        start = None
        while i >= 2:
            token = tla[i - 2:i]
            if token == ">>":
                depth += 1
                i -= 2
            elif token == "<<":
                if depth == 0:
                    start = i - 2  # the opening "<<" starts at i-2
                    break
                depth -= 1
                i -= 2
            else:
                i -= 1
        if start is None:
            continue  # unbalanced: nothing to count
        content = tla[start + 2:end]
        for v in declared:
            if re.search(rf"\b{re.escape(v)}\b", content):
                written.add(v)
    return written


def _action_body(tla: str, name: str) -> str | None:
    """Text of the action definition ``name == ...`` (up to the next
    top-level definition or the module end — the same heuristic as
    _invariant_body). The definition may be parameterized ('Send(id) ==').
    None when the tla does not define the operator."""
    m = re.search(
        rf"^{re.escape(name)}\s*(?:\([^)]*\))?\s*=="
        rf"(.*?)(?=^\w+(?:\s*\([^)]*\))?\s*==|^====|\Z)",
        tla, re.M | re.S,
    )
    return m.group(1) if m else None


def _norm_tuple(content: str) -> str:
    """Whitespace-insensitive comparison key for a tuple literal's content
    (the outer << >> stripped when present)."""
    s = content.strip()
    if s.startswith("<<") and s.endswith(">>"):
        s = s[2:-2]
    return re.sub(r"\s+", "", s)


def _action_branches(body: str) -> list[str]:
    """Top-level conjuncts/disjuncts of an action body — the branches whose
    primed assignments decide whether the action can change state.
    Depth-aware: splits on top-level '/\\' first, then '\\/'; comments and
    redundant outer parentheses are stripped from each branch. An
    assignment nested inside an IF or a set comprehension is NOT a
    top-level branch — such a body yields no assignable branch and the
    caller treats it as undecidable."""
    branches: list[str] = []

    def _collect(expr: str) -> None:
        expr = _strip_outer_parens(_strip_comments(expr).strip())
        if not expr:
            return
        subs = _split_top_level(expr, "/\\")
        if subs is None:
            subs = _split_top_level(expr, "\\/")
        if subs is None:
            branches.append(expr)
            return
        for s in subs:
            _collect(s)

    _collect(body)
    return branches


def _action_can_change_state(tla: str, name: str, declared: set[str]) -> bool:
    """Is a change POSITIVELY SHOWN for this action's definition?

    TLC's coverage 'changed' counter counts transitions to NEW states, so
    an action whose successors are all already-seen (a reset back to Init)
    shows 0 there — TLC cannot decide from coverage whether such an action
    CAN change: a reset and a real no-op both show 0:n (verified with a
    probe, see PROGRESS.md). The definition is therefore analysed as a
    fallback, but only a POSITIVELY SHOWN change may suppress the vacuity
    problem: an action whose every top-level primed assignment is the
    identity ('v' = v, or a tuple assigned to itself), or that has no
    primed assignment at all (TRUE / UNCHANGED only), really never changes
    a declared variable. An UNDECIDABLE shape — no definition found, an
    assignment nested inside an IF/comprehension, a malformed branch — is
    NOT a positive showing: it returns False and the vacuity check flags
    the action exactly as before the reset fix. A reset back to Init
    (x' = 0) IS a positive showing and stays accepted.
    """
    body = _action_body(tla, name)
    if body is None:
        return False  # undecidable: never suppress a signal it cannot show
    for branch in _action_branches(body):
        # Primed single-variable assignment: 'v' = <rhs> or 'v' \in <rhs>.
        m = re.fullmatch(r"(\w+)'\s*(?:=|\\in)\s*(.+)", branch, re.DOTALL)
        if m:
            var = m.group(1)
            rhs = _strip_outer_parens(m.group(2).strip())
            if var in declared and _norm(rhs) != var:
                return True  # a change is positively shown
            continue
        # Primed tuple assignment: identity iff the tuple content is unchanged.
        m = re.fullmatch(r"<<(.*?)>>'\s*(?:=|\\in)\s*(.+)", branch, re.DOTALL)
        if m and _norm_tuple(m.group(1)) != _norm_tuple(m.group(2)):
            return True
    return False


def _vacuity_problems(result: TlcResult, tla: str) -> list[str]:
    """Why a passing TLC run may be vacuous; empty list = non-vacuous pass.
    Only evaluated for status "pass" (a violation is a verdict; errors feed
    back through their own path)."""
    if result.status != "pass":
        return []
    problems: list[str] = []
    coverage = result.coverage
    if coverage is None:
        return [
            "TLC pass without coverage statistics — non-vacuity cannot be "
            "verified; the run must not be reported as 'no violation'"
        ]
    declared = _declared_variables(tla)
    for name, (changed, evaluated) in sorted(coverage.get("actions", {}).items()):
        if name == "Init":
            continue
        if changed < 1:
            if evaluated < 1:
                problems.append(
                    f"action '{name}' never fired in the explored state "
                    "space (coverage 0:0) — every action must be able to "
                    "fire and change state"
                )
            elif _action_can_change_state(tla, name, declared):
                # Successors all already-seen (e.g. a reset back to Init):
                # the counter shows 0 because no NEW state was reached —
                # a property of the explored state space, not of the
                # action. The action CAN change state: not a vacuity signal.
                continue
            else:
                problems.append(
                    f"action '{name}' never changed state in the explored state "
                    "space (coverage 0) — every action must be able to fire and "
                    "change state"
                )
    never_written = declared - _written_variables(tla)
    for v in sorted(never_written):
        problems.append(
            f"variable '{v}' is declared but no action ever writes it (only "
            "Init/UNCHANGED) — every variable must change somewhere; let some "
            "action assign its next-state value, or model it as an operator "
            "constant instead of a VARIABLE"
        )
    return problems


# --- feedback: the error block must survive the truncation --------------------
#
# TLC's error reporting: parse/semantic errors print a '*** Errors: N'
# detail block (source positions + messages) BEFORE the
# 'Error: Parsing or semantic analysis failed.' line; runtime errors print
# the 'Error:' line followed by continuation lines (the offending value,
# the source positions, the nested-expression positions — and for an
# unexpected exception, the exception text). The coverage statistics block
# comes last and can be long: the feedback keeps the WHOLE error region, so
# the statistics never push the error block out (the model could not see
# the exception text and source positions it needed to fix the spec).

_ERROR_MARK_RE = re.compile(
    r"^(?:Error: |\*\*\* Errors: |\*\*\*Parse Error\*\*\*)"
)
_STATS_MARK_RE = re.compile(
    r"^(?:The coverage statistics at |\d+ states generated|End of statistics\.)"
)


def _error_region(output: str) -> str:
    """TLC's error-reporting region: from the first error-marker line to the
    first statistics marker ('The coverage statistics at ...', 'N states
    generated', 'End of statistics.') or the end of the output.

    The start marker is one of:
      - '***Parse Error***' — SANY's parse/lexical error header. The
        offending token's line and column ('Encountered "..." at line X,
        column Y') are printed RIGHT BELOW it and ABOVE the '*** Errors:'
        block, so the region must start here or the model only sees the
        generic 'Could not parse module ...' line (regression from 447ee33).
      - '*** Errors:' — the structured error-detail block (semantic errors
        carry their line/col beneath it).
      - 'Error:' — a bare TLC error line.

    Everything TLC prints under an error is part of the region — the
    exception text, the source positions, the nested-expression positions —
    while the coverage statistics that follow are not. Returns "" when the
    output carries no error marker (e.g. a timeout's partial output).
    """
    lines = output.splitlines()
    start = next((i for i, ln in enumerate(lines) if _ERROR_MARK_RE.match(ln)), None)
    if start is None:
        return ""
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if _STATS_MARK_RE.match(lines[i]):
            end = i
            break
    return "\n".join(lines[start:end]).strip()


# --- operator-mistake hints (feedback only — never auto-correct) -------------
#
# The model repeatedly writes "/" where it means "\/" (disjunction) and
# "\~" where it means "~" (negation) — and repeats the mistake across all
# attempts. When the TLC/SANY output matches one of these two mistakes,
# append a short, specific hint to the feedback: the line and column (when
# SANY printed one), the offending operator and the correct TLA+ operator.
# The full error region is kept as it is; no hint is added for unrelated
# errors; the model's TLA+ is never rewritten or auto-corrected.
#
# The patterns are the REAL captured SANY output of tla2tools.jar
# 2026.12.26.220436 for exactly these mistakes (fixtures:
# tests/fixtures/sany/slash_disjunction.txt and btilde_negation.txt):
#   semantic:  "Could not find declaration or definition of symbol '/'."
#              and "Couldn't resolve infix operator symbol `/'. "
#              (a 'line X, col Y' position line sits directly above)
#   parse:     'Encountered "~" at line X, column Y and token "\\" '
#              (SANY lexes "\~" as a backslash token followed by "~")
#
# Follow-up cases (also captured from real runs, fixtures in
# tests/fixtures/sany/):
#   "/" disjunction list ("Next == Send / Reset / Wait"):
#       "Precedence conflict between ops / in block line X, col Y ... and /."
#       -> the same "/" hint, with the conflict's line/column.
#   over-escaping (one backslash too many in the .tla text):
#       junction list "\\/ X \\/ Y" -> "The operator \ requires 2 arguments."
#           (a 'line X, col Y' position line sits directly above)
#       "\\ X \\ Y" -> "Precedence conflict between ops \ in block line X,
#           col Y ... and \."
#       -> the over-escaping hint (one backslash too many; disjunction "\/",
#       conjunction "/\\"; the JSON escaping must produce exactly one
#       backslash in the resulting .tla file).
#   Unrelated precedence conflicts (e.g. ops \lor ... \land) get NO hint.
#   Over-escaping INSIDE an expression ("a \\/ b") was captured but is NOT
#   covered: it falls through to generic TLC runtime errors ("TLC expected
#   a boolean value, but did not find one." / "A non-boolean expression (a
#   set of the form S \ T) was used as the condition of an IF."), which are
#   not specific to over-escaping — saying so instead of guessing.

_SLASH_SYMBOL_MARK = "Could not find declaration or definition of symbol '/'."
_SLASH_INFIX_RE = re.compile(r"Couldn't resolve infix operator symbol `/'\.")
_PRECEDENCE_SLASH_RE = re.compile(
    r"Precedence conflict between ops / in block line (\d+), col (\d+)"
)
_BSLASH_TILDE_RE = re.compile(
    r'Encountered "~" at line (\d+), column (\d+) and token "\\\\"'
)
_PRECEDENCE_BSLASH_RE = re.compile(
    r"Precedence conflict between ops \\ in block line (\d+), col (\d+)"
)
_BSLASH_ARITY_MARK = "The operator \\ requires 2 arguments."
_LINE_COL_RE = re.compile(r"line (\d+), col (\d+)")


def _operator_hints(output: str) -> list[str]:
    """Short hints for the recurring operator mistakes; [] otherwise.

    One hint per mistake type. The slash hint carries the position of the
    '/' token when SANY printed one (the 'line X, col Y' line above the
    message, or inline in a precedence conflict). The over-escaping hint
    carries the position of the offending over-escape (a 'line X, col Y'
    line above the arity message, or inline in a precedence conflict). The
    backslash-tilde hint carries the 'Encountered' position.
    """
    pos: tuple[int, int] | None = None
    slash_pos: tuple[int, int] | None = None
    slash_seen = False
    btilde_pos: tuple[int, int] | None = None
    overesc_pos: tuple[int, int] | None = None
    arity_seen = False
    for line in output.splitlines():
        m = _LINE_COL_RE.search(line)
        if m:
            pos = (int(m.group(1)), int(m.group(2)))
        if _SLASH_SYMBOL_MARK in line or _SLASH_INFIX_RE.search(line):
            slash_seen = True
            if slash_pos is None:
                slash_pos = pos
        m3 = _PRECEDENCE_SLASH_RE.search(line)
        if m3:
            slash_seen = True
            if slash_pos is None:
                slash_pos = (int(m3.group(1)), int(m3.group(2)))
        m2 = _BSLASH_TILDE_RE.search(line)
        if m2:
            btilde_pos = (int(m2.group(1)), int(m2.group(2)))
        m4 = _PRECEDENCE_BSLASH_RE.search(line)
        if m4 and overesc_pos is None:
            overesc_pos = (int(m4.group(1)), int(m4.group(2)))
        if _BSLASH_ARITY_MARK in line:
            arity_seen = True
            if overesc_pos is None:
                overesc_pos = pos
    hints: list[str] = []
    if slash_seen:
        if slash_pos is not None:
            hints.append(
                f"hint: line {slash_pos[0]}, col {slash_pos[1]} — '/' is not "
                "the disjunction operator; disjunction is written '\\/' "
                "('/' is division in TLA+)."
            )
        else:
            hints.append(
                "hint — '/' is not the disjunction operator; disjunction is "
                "written '\\/' ('/' is division in TLA+)."
            )
    if btilde_pos is not None:
        hints.append(
            f"hint: line {btilde_pos[0]}, col {btilde_pos[1]} — '\\~' is not "
            "a TLA+ operator; negation is written '~' (no backslash)."
        )
    if arity_seen or overesc_pos is not None:
        if overesc_pos is not None:
            hints.append(
                f"hint: line {overesc_pos[0]}, col {overesc_pos[1]} — the "
                "operator has one backslash too many in the TLA+ text; "
                "disjunction is '\\/' and conjunction is '/\\'; the JSON "
                "escaping must produce exactly one backslash in the resulting "
                ".tla file."
            )
        else:
            hints.append(
                "hint — the operator has one backslash too many in the TLA+ "
                "text; disjunction is '\\/' and conjunction is '/\\'; the "
                "JSON escaping must produce exactly one backslash in the "
                "resulting .tla file."
            )
    return hints


def _feedback_text(result: TlcResult) -> str:
    """Compact TLC output for the feedback prompt.

    The error region is kept IN FULL — it carries the exception text and
    the source positions the model needs — and the coverage statistics that
    follow it never push it out; an error block larger than the budget (a
    long stack trace) is kept whole anyway, the block being the point.
    Output without an error marker (a timeout's partial output) falls back
    to the tail window. When the output matches one of the two recurring
    operator mistakes, a short hint is appended (see _operator_hints).
    """
    text = result.output
    region = _error_region(text)
    if region:
        text = region
    elif len(text) > FEEDBACK_OUTPUT_LIMIT:
        text = "...(truncated)...\n" + text[-FEEDBACK_OUTPUT_LIMIT:]
    lines = [f"status: {result.status}"]
    if result.errors:
        lines.append("errors:\n" + "\n".join(result.errors[:8]))
    lines.append(text)
    lines.extend(_operator_hints(result.output))
    return "\n".join(lines)


def build_spec(
    client: LLMClient,
    model: StateModel,
    module_name: str = "Model",
    *,
    max_attempts: int = MAX_SPEC_ATTEMPTS,
    tlc_timeout: float = DEFAULT_SPEC_TLC_TIMEOUT_S,
    jar: str | Path | None = None,
    java: str | None = None,
    source_text: str | None = None,
    attempts_dir: str | Path | None = None,
) -> SpecArtifacts:
    """Run the spec stage: validated model in, TLC-checkable spec out.

    Each attempt writes the candidate spec to a temporary workdir and runs
    the real TLC (with coverage statistics). ``pass`` (non-vacuous) and
    ``violation`` end the loop successfully; ``error`` and ``timeout`` are
    fed back with TLC's output; a vacuous ``pass`` is fed back with the
    vacuity reasons. Raises ``SpecValidationError`` after ``max_attempts``
    failed attempts — except when the only obstacle was vacuity, in which
    case the artifacts report ``inconclusive`` (never "no violation").

    Falsifiability gate (replaces the old static classifier): a clean pass
    is only returned when every invariant's WITNESS — a complete,
    type-correct assignment of every declared variable in which the
    invariant is FALSE — was verified with TLC as an initial state (Init
    replaced by the witness). A violation from the witness state makes the
    invariant falsifiable; a witness that does not falsify (or is not
    type-correct) is fed back for a retry. When the retries are exhausted
    with the witness gate as the only obstacle, the artifacts report
    falsifiability as inconclusive (``witness_results``) — never "no
    violation", and never an exception. A violated invariant needs no
    witness: the violation proves falsifiability empirically. An
    invariant that PASSED while another was violated is recorded as
    ``not_checked`` — the gate was skipped, so its falsifiability was not
    established (never "not needed — invariant violated", which would
    state a violation that never happened for it).

    "Eventually" claims are not safety invariants: an invariant whose
    model description states an 'eventually' claim must be expressed in
    the 'done or still pending' form (a disjunction), or listed under
    'not_checked' — never as work that must be complete in an arbitrary
    state (see _eventually_gate).

    A model with zero invariants stops immediately with ``inconclusive``
    (review finding 4): there is nothing to model-check, and the spec
    stage never invents an invariant to have something to check.

    When ``source_text`` is given, integer constants in the spec that share
    a name with module-level constants in the source must carry the source's
    values (spec pitfalls); mismatches are fed back like every other
    structural problem.

    When ``attempts_dir`` is given, every attempt is persisted there for
    diagnostics — the raw ``.tla``/``.cfg`` exactly as the model produced
    them, the raw reply as ``reply.txt`` (always: witnesses and assumptions
    live only in it), and the FULL TLC output of every run of the attempt
    (per-invariant check runs and witness-gate runs). The files are
    written as the attempts proceed, so they exist even when the stage
    fails; saving them never changes what is sent to the model.
    """
    if not model.invariants:
        return SpecArtifacts(
            module_name=module_name,
            tla="",
            cfg="",
            attempts=0,
            tlc_status="inconclusive",
            vacuity_reasons=[
                "the state model has no invariants — there is nothing to "
                "model-check; the spec stage never invents an invariant"
            ],
        )
    source_constants = _module_int_constants(source_text)
    # NOTE: .replace() instead of .format() — the system template contains a
    # literal JSON example with braces that .format() would try to parse.
    system = SYSTEM_PROMPT_TEMPLATE.replace("{header}", MODULE_TEMPLATE.format(name=module_name))
    model_json = json.dumps(model.to_dict(), indent=2)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": USER_TEMPLATE.replace("{model_json}", model_json)},
    ]
    problems: list[str] = []
    vacuity: list[str] = []
    tlc_output = ""
    tla = cfg = ""
    assumptions: list[str] = []
    not_checked: list[str] = []
    safety_only: list[str] = []
    last_results: list[dict] = []
    # Witness-gate state for the exhausted-retries path: the spec itself
    # validated and checked clean, but falsifiability was never established.
    witness_exhausted = False
    last_witness_results: list[dict] = []
    last_not_checked: list[str] = []
    last_safety_only: list[str] = []

    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0, purpose="spec")
        # Diagnostics: persist this attempt as it happens — the raw
        # candidate and the FULL TLC output — so the run directory holds
        # every attempt even when the stage later fails. Saving never
        # changes what is sent to the model.
        log_dir = (
            _attempt_log_dir(attempts_dir, attempt)
            if attempts_dir is not None
            else None
        )
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
            vacuity = []
            tlc_output = ""
            if log_dir is not None:
                _write_attempt_files(log_dir, module_name, reply)
        else:
            if log_dir is not None:
                _write_attempt_files(log_dir, module_name, reply, payload)
            problems, defined_names, safety_only = _validate_structure(
                payload,
                module_name,
                [inv.name for inv in model.invariants],
                source_constants,
                model_descriptions={inv.name: inv.description for inv in model.invariants},
            )
            vacuity = []
            if not problems:
                tla, cfg = payload["tla"], payload["cfg"]
                raw_assumptions = payload.get("assumptions") or []
                assumptions = [str(a) for a in raw_assumptions if isinstance(a, str)]
                raw_not_checked = payload.get("not_checked") or []
                not_checked = [str(c) for c in raw_not_checked if isinstance(c, str)]
                if not defined_names:
                    # Every modeled invariant was listed under 'not_checked'
                    # (eventually claims and the like): nothing was
                    # model-checked — never "no violation".
                    return _artifacts(
                        module_name, tla, cfg, attempt, [], assumptions,
                        not_checked=not_checked,
                        liveness_not_verified=safety_only,
                        vacuity_reasons=[
                            "every modeled invariant was listed under "
                            "'not_checked' — no invariant was model-checked"
                        ],
                        inconclusive=True,
                    )
                problems, vacuity, results, tlc_output = _run_per_invariant(
                    tla, defined_names, module_name, tlc_timeout, jar, java
                )
                last_results = results
                if log_dir is not None:
                    _write_attempt_tlc_outputs(log_dir, results)
                if not problems and not vacuity:
                    has_violation = any(r["status"] == "violation" for r in results)
                    if has_violation:
                        # A real violation stands — the witness gate is
                        # skipped: violated invariants need no witness,
                        # passed ones are recorded as not checked.
                        return _artifacts(
                            module_name, tla, cfg, attempt, results, assumptions,
                            witness_results=_violation_run_witnesses(
                                defined_names, results
                            ),
                            not_checked=not_checked,
                            liveness_not_verified=safety_only,
                        )
                    # Clean pass — falsifiability gate: every invariant needs
                    # a TLC-verified witness (the witness state as initial
                    # state), or "no violation" would prove nothing.
                    witness_results, witness_problems = _run_witness_checks(
                        tla, defined_names, payload.get("witnesses") or {},
                        module_name, tlc_timeout, jar, java,
                        tlc_log_dir=log_dir,
                    )
                    if not witness_problems:
                        return _artifacts(
                            module_name, tla, cfg, attempt, results, assumptions,
                            witness_results=witness_results, not_checked=not_checked,
                            liveness_not_verified=safety_only,
                        )
                    if attempt < max_attempts:
                        problems = witness_problems
                    else:
                        # Retries exhausted with the witness gate as the only
                        # obstacle: the spec is fine — report falsifiability
                        # as inconclusive, never raise, never "no violation".
                        witness_exhausted = True
                        last_witness_results = witness_results
                        last_not_checked = not_checked
                        last_safety_only = safety_only
                        break
                elif not problems and vacuity:
                    has_violation = any(r["status"] == "violation" for r in results)
                    if has_violation:
                        # A real violation stands; note the vacuous passes
                        # instead of regenerating the spec away.
                        return _artifacts(
                            module_name, tla, cfg, attempt, results, assumptions,
                            vacuous=True, vacuity_reasons=vacuity,
                            witness_results=_violation_run_witnesses(
                                defined_names, results
                            ),
                            not_checked=not_checked,
                            liveness_not_verified=safety_only,
                        )
        if attempt < max_attempts:
            feedback_problems = problems or vacuity
            messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": FEEDBACK_TEMPLATE.replace(
                        "{problems}", "\n".join(f"- {p}" for p in feedback_problems)
                    ).replace("{tlc_output}", tlc_output or "(no TLC output)"),
                },
            ]
    if witness_exhausted:
        # The spec validated and checked clean; only falsifiability is
        # unestablished (no valid witness survived the retries).
        return _artifacts(
            module_name, tla, cfg, max_attempts, last_results, assumptions,
            witness_results=last_witness_results, not_checked=last_not_checked,
            liveness_not_verified=last_safety_only,
        )
    if vacuity and not problems:
        # Attempts exhausted, but the only obstacle to a verdict was
        # vacuity: report inconclusive — never "no violation".
        return _artifacts(
            module_name, tla, cfg, max_attempts, last_results, assumptions,
            vacuous=True, vacuity_reasons=vacuity, inconclusive=True,
        )
    raise SpecValidationError(problems, max_attempts)


def _result_dict(name: str | None, result: TlcResult, vacuity: list[str] | None = None) -> dict:
    return {
        "name": name,
        "status": result.status,
        "exit_code": result.exit_code,
        "invariant": result.invariant,
        "trace": [
            {"number": s.number, "description": s.description, "vars": s.vars}
            for s in result.trace
        ],
        "output": result.output,
        "vacuous": bool(vacuity),
        "vacuity": list(vacuity or []),
        "coverage": result.coverage,
    }


def _classify_tlc_result(result: TlcResult) -> list[str]:
    """Feedback problems for one TLC run; empty when the spec was checkable."""
    if result.status in ("pass", "violation"):
        return []
    if result.status == "timeout":
        return [
            "TLC timed out: the state space is too large or unbounded. "
            "Bound every counter/queue/set with concrete operator-defined numbers."
        ]
    return [f"TLC reported errors (status {result.status}):"] + result.errors[:8]


def _run_per_invariant(
    tla: str,
    invariant_names: list[str],
    module_name: str,
    tlc_timeout: float,
    jar: str | Path | None,
    java: str | None,
) -> tuple[list[str], list[str], list[dict], str]:
    """Run TLC once per invariant so one violation cannot hide another.

    Each run gets its own directory, a single-invariant cfg and coverage
    statistics. Returns (error_problems, vacuity_problems, results,
    feedback). A spec-level TLC error or timeout aborts the remaining runs
    (they would fail the same way) and is reported through
    ``error_problems``; a vacuous pass is noted in ``vacuity_problems`` but
    does not abort the remaining runs (the state space is the same for
    every invariant — the first pass already tells).
    """
    results: list[dict] = []
    problems: list[str] = []
    vacuity: list[str] = []
    feedback = ""
    with tempfile.TemporaryDirectory(prefix="tracehound-spec-") as tmp:
        for name in invariant_names:
            work = Path(tmp) / re.sub(r"\W", "_", name)
            work.mkdir()
            (work / f"{module_name}.tla").write_text(tla, encoding="utf-8")
            (work / f"{module_name}.cfg").write_text(
                f"SPECIFICATION Spec\nINVARIANT {name}\n", encoding="utf-8"
            )
            result = run_tlc(
                work, module_name, jar=jar, java=java, timeout=tlc_timeout,
                workdir=work, coverage=True,
            )
            run_vacuity = _vacuity_problems(result, tla)
            results.append(_result_dict(name, result, run_vacuity))
            if result.status == "pass" and run_vacuity:
                vacuity.extend(run_vacuity)
                continue
            problems = _classify_tlc_result(result)
            if problems:
                feedback = _feedback_text(result)
                break
    return problems, vacuity, results, feedback


def _artifacts(
    module_name: str,
    tla: str,
    cfg: str,
    attempt: int,
    results: list[dict],
    assumptions: list[str] | None = None,
    *,
    vacuous: bool = False,
    vacuity_reasons: list[str] | None = None,
    inconclusive: bool = False,
    witness_results: list[dict] | None = None,
    not_checked: list[str] | None = None,
    liveness_not_verified: list[str] | None = None,
) -> SpecArtifacts:
    """Build SpecArtifacts; compat fields describe the first violation (or
    the single run), ``invariant_results`` carries every per-invariant run.
    ``inconclusive=True`` marks a run whose verdict is "inconclusive"
    (vacuity blocked a valid verdict) — its compat fields stay empty so no
    downstream stage can read them as "no violation"."""
    violation = next((r for r in results if r["status"] == "violation"), None)
    primary = violation or (results[0] if results else None)
    return SpecArtifacts(
        module_name=module_name,
        tla=tla,
        cfg=cfg,
        attempts=attempt,
        invariant_results=results,
        assumptions=list(assumptions or []),
        vacuous=vacuous,
        vacuity_reasons=list(vacuity_reasons or []),
        witness_results=list(witness_results or []),
        not_checked=list(not_checked or []),
        liveness_not_verified=list(liveness_not_verified or []),
        tlc_status="inconclusive" if inconclusive else (primary["status"] if primary else None),
        tlc_exit_code=None if inconclusive else (primary["exit_code"] if primary else None),
        tlc_invariant=None if inconclusive else (primary["invariant"] if primary else None),
        tlc_output="" if inconclusive else (primary["output"] if primary else ""),
        tlc_trace=[] if inconclusive else (primary["trace"] if primary else []),
    )
