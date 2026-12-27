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
"""

from __future__ import annotations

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
  "assumptions": [<one string per environment-event precondition>, ...] }

Hard rules:
- The module header must be exactly: {header}
- The tla string must be a complete, self-contained TLA+ module:
  ---- MODULE ... ---- ... ====  with EXTENDS (Integers, FiniteSets, Sequences as needed),
  VARIABLE(S), Init, one action per modeled event, Next, Spec == Init /\\ [][Next]_vars.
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
- An invariant may not quantify over a set that is always empty (e.g.
  "\\A m \\in {} : ..."): such an invariant is vacuously true and fails
  validation. Quantify only over sets the model can actually populate.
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


def _validate_invariants(tla: str, cfg_lines: list[str], invariant_names: list[str]) -> tuple[list[str], list[str]]:
    """Named-invariant rules: one operator per modeled invariant, one cfg
    line per operator. A combined 'Inv' hides which invariant TLC found
    violated, so the report could not name it — require separate names.
    Returns (problems, defined_names)."""
    problems: list[str] = []
    defined: list[str] = []
    for name in invariant_names:
        sanitized = re.sub(r"\W", "_", name)
        if tla and re.search(rf"^{re.escape(name)}\s*==", tla, re.M):
            defined.append(name)
        elif tla and re.search(rf"^{re.escape(sanitized)}\s*==", tla, re.M):
            defined.append(sanitized)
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
    flat; a nested LET definition would truncate the body."""
    for candidate in (name, re.sub(r"\W", "_", name)):
        m = re.search(
            rf"^{re.escape(candidate)}\s*==(.*?)(?=^\w+\s*==|^====|\Z)", tla, re.M | re.S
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


def _validate_structure(
    payload: object, module_name: str, invariant_names: list[str]
) -> tuple[list[str], list[str]]:
    """Structural checks before TLC runs. Returns (problems, defined_names):
    ``defined_names`` lists the invariant operator names actually present in
    the tla (raw model name when valid, else the sanitized variant)."""
    problems, tla, cfg = _validate_structure_head(payload, module_name)
    if problems and not isinstance(payload, dict):
        return problems, []
    cfg_lines = [ln.strip() for ln in cfg.splitlines()]
    inv_problems, defined = _validate_invariants(tla, cfg_lines, invariant_names)
    problems = problems + inv_problems
    problems = problems + _validate_assumptions(payload)
    problems = problems + _empty_set_invariant_problems(tla, invariant_names)
    return problems, defined


# --- vacuity ------------------------------------------------------------------
#
# A TLC "pass" is only valid when the explored state space shows that every
# action can fire and change state and every variable changes somewhere.
# Action coverage comes from TLC's -coverage statistics (first number = how
# often the action changed state; verified: a FALSE-guarded action shows
# 0:0). The variable statistic is NOT a reliable change counter at the 0/1
# boundary (TLC prints 1 both for "never changed" and "changed once" — see
# PROGRESS.md), so "every variable changes somewhere" is checked
# structurally: every declared VARIABLE must be written (primed) by some
# action, not merely UNCHANGED.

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
    tuple prime ``<<..., v, ...>>' =``). UNCHANGED and Init do not count."""
    written: set[str] = set()
    for v in _declared_variables(tla):
        esc = re.escape(v)
        if re.search(rf"\b{esc}'\s*(?:=|\\in)", tla):
            written.add(v)
        elif re.search(rf"<<[^>]*\b{esc}\b[^>]*>>\s*'\s*(?:=|\\in)", tla):
            written.add(v)
    return written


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
    for name, (changed, _evaluated) in sorted(coverage.get("actions", {}).items()):
        if name == "Init":
            continue
        if changed < 1:
            problems.append(
                f"action '{name}' never changed state in the explored state "
                "space (coverage 0) — every action must be able to fire and "
                "change state"
            )
    never_written = _declared_variables(tla) - _written_variables(tla)
    for v in sorted(never_written):
        problems.append(
            f"variable '{v}' is declared but no action ever writes it (only "
            "Init/UNCHANGED) — every variable must change somewhere; let some "
            "action assign its next-state value, or model it as an operator "
            "constant instead of a VARIABLE"
        )
    return problems


def _feedback_text(result: TlcResult) -> str:
    """Compact TLC output for the feedback prompt."""
    text = result.output
    if len(text) > FEEDBACK_OUTPUT_LIMIT:
        text = "...(truncated)...\n" + text[-FEEDBACK_OUTPUT_LIMIT:]
    lines = [f"status: {result.status}"]
    if result.errors:
        lines.append("errors:\n" + "\n".join(result.errors[:8]))
    lines.append(text)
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
) -> SpecArtifacts:
    """Run the spec stage: validated model in, TLC-checkable spec out.

    Each attempt writes the candidate spec to a temporary workdir and runs
    the real TLC (with coverage statistics). ``pass`` (non-vacuous) and
    ``violation`` end the loop successfully; ``error`` and ``timeout`` are
    fed back with TLC's output; a vacuous ``pass`` is fed back with the
    vacuity reasons. Raises ``SpecValidationError`` after ``max_attempts``
    failed attempts — except when the only obstacle was vacuity, in which
    case the artifacts report ``inconclusive`` (never "no violation").

    A model with zero invariants stops immediately with ``inconclusive``
    (review finding 4): there is nothing to model-check, and the spec
    stage never invents an invariant to have something to check.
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
    last_results: list[dict] = []

    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0, purpose="spec")
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
            vacuity = []
            tlc_output = ""
        else:
            problems, defined_names = _validate_structure(
                payload, module_name, [inv.name for inv in model.invariants]
            )
            vacuity = []
            if not problems:
                tla, cfg = payload["tla"], payload["cfg"]
                raw_assumptions = payload.get("assumptions") or []
                assumptions = [str(a) for a in raw_assumptions if isinstance(a, str)]
                if defined_names:
                    problems, vacuity, results, tlc_output = _run_per_invariant(
                        tla, defined_names, module_name, tlc_timeout, jar, java
                    )
                else:
                    problems, vacuity, results, tlc_output = _run_single(
                        tla, cfg, module_name, tlc_timeout, jar, java
                    )
                last_results = results
                if not problems and not vacuity:
                    return _artifacts(module_name, tla, cfg, attempt, results, assumptions)
                if not problems and vacuity:
                    has_violation = any(r["status"] == "violation" for r in results)
                    if has_violation:
                        # A real violation stands; note the vacuous passes
                        # instead of regenerating the spec away.
                        return _artifacts(
                            module_name, tla, cfg, attempt, results, assumptions,
                            vacuous=True, vacuity_reasons=vacuity,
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


def _run_single(
    tla: str,
    cfg: str,
    module_name: str,
    tlc_timeout: float,
    jar: str | Path | None,
    java: str | None,
) -> tuple[list[str], list[str], list[dict], str]:
    """Fallback for models without named invariants: one run with the given cfg."""
    with tempfile.TemporaryDirectory(prefix="tracehound-spec-") as tmp:
        work = Path(tmp)
        (work / f"{module_name}.tla").write_text(tla, encoding="utf-8")
        (work / f"{module_name}.cfg").write_text(cfg, encoding="utf-8")
        result = run_tlc(
            work, module_name, jar=jar, java=java, timeout=tlc_timeout,
            workdir=work, coverage=True,
        )
    vacuity = _vacuity_problems(result, tla)
    results = [_result_dict(None, result, vacuity)]
    problems = _classify_tlc_result(result)
    feedback = _feedback_text(result) if problems else ""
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
        tlc_status="inconclusive" if inconclusive else (primary["status"] if primary else None),
        tlc_exit_code=None if inconclusive else (primary["exit_code"] if primary else None),
        tlc_invariant=None if inconclusive else (primary["invariant"] if primary else None),
        tlc_output="" if inconclusive else (primary["output"] if primary else ""),
        tlc_trace=[] if inconclusive else (primary["trace"] if primary else []),
    )
