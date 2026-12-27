"""Stage: state model -> TLA+ spec + TLC config, with a TLC feedback loop.

The LLM translates the validated model into a TLA+ module and a TLC config.
Each candidate spec is checked with the real TLC; syntax/semantic errors (or
an unbounded state space, reported as a timeout) are fed back together with
TLC's output, up to ``max_attempts`` (5 by default). A spec that TLC accepts
— whether it passes or finds a violation — ends the loop successfully.

Invariants are never dropped or weakened to make a run pass: the loop only
fixes genuine spec bugs (syntax, semantics, bounding).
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

{ "tla": <complete TLA+ module as one string>, "cfg": <TLC config as one string> }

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
    tlc_status: str | None = None  # "pass" | "violation" | ...
    tlc_exit_code: int | None = None
    tlc_invariant: str | None = None
    tlc_output: str = ""
    tlc_trace: list[dict] = field(default_factory=list)
    # One TLC run per invariant (fix: a single combined run lets the first
    # violation hide the others). Each entry: {"name", "status",
    # "exit_code", "invariant", "trace", "output"}.
    invariant_results: list[dict] = field(default_factory=list)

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
            "invariant_results": [
                {
                    "name": r["name"],
                    "status": r["status"],
                    "exit_code": r["exit_code"],
                    "invariant": r["invariant"],
                    "trace": [dict(s) for s in r["trace"]],
                    "output_preview": r["output"][:500],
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
    elif not invariant_names and cfg_lines and not any(ln.startswith("INVARIANT ") for ln in cfg_lines):
        problems.append("cfg must contain at least one 'INVARIANT <name>' line")
    return problems, defined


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
    return problems + inv_problems, defined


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
    the real TLC. ``pass``/``violation`` end the loop successfully; ``error``
    and ``timeout`` are fed back with TLC's output. Raises
    ``SpecValidationError`` after ``max_attempts`` failed attempts.
    """
    # NOTE: .replace() instead of .format() — the system template contains a
    # literal JSON example with braces that .format() would try to parse.
    system = SYSTEM_PROMPT_TEMPLATE.replace("{header}", MODULE_TEMPLATE.format(name=module_name))
    model_json = json.dumps(model.to_dict(), indent=2)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": USER_TEMPLATE.replace("{model_json}", model_json)},
    ]
    problems: list[str] = []
    tlc_output = ""
    tla = cfg = ""

    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0)
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
            tlc_output = ""
        else:
            problems, defined_names = _validate_structure(
                payload, module_name, [inv.name for inv in model.invariants]
            )
            if not problems:
                tla, cfg = payload["tla"], payload["cfg"]
                if defined_names:
                    # One TLC run per invariant: a single combined run lets
                    # the first violation hide the others.
                    problems, results, tlc_output = _run_per_invariant(
                        tla, defined_names, module_name, tlc_timeout, jar, java
                    )
                else:
                    problems, results, tlc_output = _run_single(
                        tla, cfg, module_name, tlc_timeout, jar, java
                    )
                if not problems:
                    return _artifacts(module_name, tla, cfg, attempt, results)
        if attempt < max_attempts:
            messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": FEEDBACK_TEMPLATE.replace("{problems}", "\n".join(f"- {p}" for p in problems)).replace(
                        "{tlc_output}", tlc_output or "(no TLC output)"
                    ),
                },
            ]
    raise SpecValidationError(problems, max_attempts)


def _result_dict(name: str | None, result: TlcResult) -> dict:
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
) -> tuple[list[str], list[dict], str]:
    """Run TLC once per invariant so one violation cannot hide another.

    Each run gets its own directory and a single-invariant cfg. A spec-level
    TLC error or timeout aborts the remaining runs (they would fail the same
    way) and is reported through ``problems`` for the feedback loop.
    """
    results: list[dict] = []
    problems: list[str] = []
    feedback = ""
    with tempfile.TemporaryDirectory(prefix="tracehound-spec-") as tmp:
        for name in invariant_names:
            work = Path(tmp) / re.sub(r"\W", "_", name)
            work.mkdir()
            (work / f"{module_name}.tla").write_text(tla, encoding="utf-8")
            (work / f"{module_name}.cfg").write_text(
                f"SPECIFICATION Spec\nINVARIANT {name}\n", encoding="utf-8"
            )
            result = run_tlc(work, module_name, jar=jar, java=java, timeout=tlc_timeout, workdir=work)
            results.append(_result_dict(name, result))
            problems = _classify_tlc_result(result)
            if problems:
                feedback = _feedback_text(result)
                break
    return problems, results, feedback


def _run_single(
    tla: str,
    cfg: str,
    module_name: str,
    tlc_timeout: float,
    jar: str | Path | None,
    java: str | None,
) -> tuple[list[str], list[dict], str]:
    """Fallback for models without named invariants: one run with the given cfg."""
    with tempfile.TemporaryDirectory(prefix="tracehound-spec-") as tmp:
        work = Path(tmp)
        (work / f"{module_name}.tla").write_text(tla, encoding="utf-8")
        (work / f"{module_name}.cfg").write_text(cfg, encoding="utf-8")
        result = run_tlc(work, module_name, jar=jar, java=java, timeout=tlc_timeout, workdir=work)
    results = [_result_dict(None, result)]
    problems = _classify_tlc_result(result)
    feedback = _feedback_text(result) if problems else ""
    return problems, results, feedback


def _artifacts(
    module_name: str, tla: str, cfg: str, attempt: int, results: list[dict]
) -> SpecArtifacts:
    """Build SpecArtifacts; compat fields describe the first violation (or
    the single run), ``invariant_results`` carries every per-invariant run."""
    violation = next((r for r in results if r["status"] == "violation"), None)
    primary = violation or (results[0] if results else None)
    return SpecArtifacts(
        module_name=module_name,
        tla=tla,
        cfg=cfg,
        attempts=attempt,
        invariant_results=results,
        tlc_status=primary["status"] if primary else None,
        tlc_exit_code=primary["exit_code"] if primary else None,
        tlc_invariant=primary["invariant"] if primary else None,
        tlc_output=primary["output"] if primary else "",
        tlc_trace=primary["trace"] if primary else [],
    )
