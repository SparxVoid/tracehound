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
  one it was.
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
        }


def _validate_structure(payload: object, module_name: str, invariant_names: list[str]) -> list[str]:
    problems: list[str] = []
    if not isinstance(payload, dict):
        return [f"reply must be a JSON object, got {type(payload).__name__}"]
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
    # Named-invariant rules: one operator per modeled invariant, one cfg
    # line per operator. A combined 'Inv' hides which invariant TLC found
    # violated, so the report could not name it — require separate names.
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
    elif not invariant_names and cfg and not any(ln.startswith("INVARIANT ") for ln in cfg_lines):
        problems.append("cfg must contain at least one 'INVARIANT <name>' line")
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
    last_result: TlcResult | None = None
    tla = cfg = ""

    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0)
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
            tlc_output = ""
        else:
            problems = _validate_structure(payload, module_name, [inv.name for inv in model.invariants])
            if not problems:
                tla, cfg = payload["tla"], payload["cfg"]
                problems, last_result, tlc_output = _check_with_tlc(
                    tla, cfg, module_name, tlc_timeout, jar, java
                )
                if not problems:
                    assert last_result is not None
                    return SpecArtifacts(
                        module_name=module_name,
                        tla=tla,
                        cfg=cfg,
                        attempts=attempt,
                        tlc_status=last_result.status,
                        tlc_exit_code=last_result.exit_code,
                        tlc_invariant=last_result.invariant,
                        tlc_output=last_result.output,
                        tlc_trace=[
                            {"number": s.number, "description": s.description, "vars": s.vars}
                            for s in last_result.trace
                        ],
                    )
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


def _check_with_tlc(
    tla: str,
    cfg: str,
    module_name: str,
    tlc_timeout: float,
    jar: str | Path | None,
    java: str | None,
) -> tuple[list[str], TlcResult | None, str]:
    """Write the candidate spec to a temp workdir and run TLC on it."""
    with tempfile.TemporaryDirectory(prefix="tracehound-spec-") as tmp:
        work = Path(tmp)
        (work / f"{module_name}.tla").write_text(tla, encoding="utf-8")
        (work / f"{module_name}.cfg").write_text(cfg, encoding="utf-8")
        result = run_tlc(work, module_name, jar=jar, java=java, timeout=tlc_timeout, workdir=work)
    if result.status in ("pass", "violation"):
        return [], result, ""
    if result.status == "timeout":
        return (
            [
                "TLC timed out: the state space is too large or unbounded. "
                "Bound every counter/queue/set with concrete operator-defined numbers."
            ],
            result,
            _feedback_text(result),
        )
    problems = [f"TLC reported errors (status {result.status}):"] + result.errors[:8]
    return problems, result, _feedback_text(result)
