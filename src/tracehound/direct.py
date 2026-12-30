"""Direct mode: the model proposes a call sequence and a check directly; the
harness executes it against the ORIGINAL module. No TLA+, no TLC, no trace.

This is the alternative path of the pipeline (``--mode direct``); the default
``tla`` path is unchanged and lives in ``spec.py``/``repro.py``. Everything
that can be reused IS reused: the model stage (with citation grounding), the
plan format and validation (``repro.validate_plan`` — only the trace-order
rule is skipped, there is no trace), the check allowlist, the plan runner
(``repro.run_repro_plan``), the confirmation rule (``repro._classify_result``)
and the confirm-judge (``repro._judge_check_fidelity``, unchanged and
fail-closed).

Guarantees:

- The executed steps THEMSELVES must demonstrate the violation: the check is
  false after exactly these steps, on the original code. A state that only
  makes a later violation possible is not enough (stated in the planner
  prompt).
- A plan that is invalid, a step that fails, or a check that evaluates TRUE
  (no violation shown) sends the CONCRETE result back to the model — the
  validation problems, or the executed step log and the public attributes
  after the last step — for at most ``MAX_REPRO_ATTEMPTS`` attempts per
  invariant.
- A false check goes to the confirm-judge unchanged; a judge rejection or
  failure is FINAL for that invariant (no retry to get a different verdict).
- CONFIRMED only when execution and judge agree. Everything else is
  ``not_demonstrated`` — never "no violation", never proof that the module is
  correct.
- The model's TLA+/plan is never rewritten or auto-corrected; the model gets
  concrete feedback and decides.
"""

from __future__ import annotations

import time
from pathlib import Path

from .llm import LLMClient, LLMError, extract_json
from .repro import (
    DEFAULT_REPRO_TIMEOUT_S,
    MAX_REPRO_ATTEMPTS,
    ReproResult,
    _build_feedback,
    _classify_result,
    _executed_steps_text,
    _judge_check_fidelity,
    _module_constants,
    _normalize_plan,
    pytest_available,
    render_plan_text,
    run_repro_plan,
    validate_plan,
)

DIRECT_SYSTEM_PROMPT = """\
You are the reproduction stage of a bug finder working in DIRECT mode: there
is no model checker and no trace — you propose the call sequence yourself, and
the harness executes it against the original module. You do NOT write Python
code. You return ONE JSON object — a reproduction plan — that a harness
executes for you against the original module.

The plan has exactly three keys:

{
  "setup": {"class": "<public class name>", "args": [<literal arguments>]},
  "steps": [ {"method": "<public method name>", "args": [<argument>], "result": "<optional name>"}, ... ],
  "check": "<one boolean expression>"
}

setup (optional):
- Instantiate this public class of the module; the instance is bound to the
  name `obj`. `args` are literal arguments (strings, numbers, booleans, null,
  lists). If the module has no class to instantiate (only functions), OMIT
  setup entirely; then `obj` is the module itself and the steps call its
  public functions.

steps:
- An ordered list of calls on `obj`. Step k calls obj.<method>(<args>) in order.
- Only PUBLIC methods may be called (a name not starting with underscore).
- Each argument is either a literal, or {"ref": "<name>"} for the result of an
  EARLIER step that bound it via "result".
- "result" is optional: it binds this step's return value to a name that later
  steps and the check can reference.

check:
- ONE boolean expression, evaluated by the harness over the PUBLIC attributes
  of `obj` and the step results. It must be true when the cited requirement
  HOLDS in this execution and false when the requirement is VIOLATED.
- Allowed: comparisons (== != < <= > >= in, not in, is, is not), boolean
  operators (and, or, not), the functions len, set, all, any, attribute reads
  (obj.attr), and index reads (obj.attr[0]).
- NOT allowed: any other function call, assignment, eval, comprehensions,
  lambdas, or reading private (underscore) attributes.
- The check must reference `obj` or at least one step result.

The executed steps THEMSELVES must demonstrate the violation: after exactly
these steps, on the original code, the check must evaluate to FALSE. A step
sequence that only creates a state where a later violation would be possible —
without THIS execution demonstrating it — is not enough.

If a plan you return does not demonstrate a violation (the check evaluates to
TRUE, a step fails, or the plan is invalid), the harness sends the concrete
result back — the validation problems, or the executed step log and the public
attributes after the last step — and you may try again (at most 3 attempts per
invariant).

You write no code; return ONLY the JSON object.
"""


def _build_direct_user_message(
    source_path: Path,
    numbered: str,
    invariant_name: str,
    invariant_description: str,
    cited_text: str,
) -> str:
    return (
        f"Original module ({source_path.name}):\n\n{numbered}\n\n"
        f"Invariant to demonstrate: {invariant_name} - {invariant_description}\n\n"
        f"Requirement (quoted from the source):\n{cited_text}\n\n"
        "Propose the call sequence whose execution demonstrates that the\n"
        "requirement is violated, and the check that evaluates to false exactly\n"
        "when the requirement is violated in this execution.\n\n"
        "Return ONLY the JSON plan object (setup/steps/check). No code, no prose."
    )


def _build_exec_feedback(note: str, result: dict) -> str:
    """The concrete result sent back after a failed attempt: the executed step
    log and the public attributes after the last step (harness-generated)."""
    lines = [note, "", "Steps the harness executed, in order:", ""]
    step_log = list(result.get("step_log") or [])
    lines += [f"- {s}" for s in step_log] if step_log else ["- (no steps were executed)"]
    lines += ["", "Public attributes of obj after the last step:", ""]
    attrs = list(result.get("public_attributes") or [])
    lines += [f"- {a}" for a in attrs] if attrs else ["- (none recorded)"]
    lines += ["", "Return ONLY the corrected JSON plan object."]
    return "\n".join(lines)


def _finish(
    status: str,
    plan: dict | None,
    last_exec: dict | None,
    problems: list[str],
    attempts: int,
    start: float,
    confirmed: bool = False,
) -> ReproResult:
    result = (last_exec or {}).get("result") or {}
    return ReproResult(
        plan=plan,
        plan_text=render_plan_text(plan) if plan else "",
        status=status,
        confirmed=confirmed,
        attempts=attempts,
        problems=problems,
        duration_s=time.monotonic() - start,
        check_value=result.get("check_value"),
        step_log=list(result.get("step_log") or []),
        exec_exit=(last_exec or {}).get("exit"),
        exec_output=(last_exec or {}).get("output") or "",
    )


def reproduce_direct(
    client: LLMClient,
    source_path: str | Path,
    invariant_name: str,
    invariant_description: str,
    *,
    cited_text: str,
    workdir: str | Path,
    max_attempts: int = MAX_REPRO_ATTEMPTS,
    timeout: float = DEFAULT_REPRO_TIMEOUT_S,
) -> ReproResult:
    """Direct-mode reproduction for ONE invariant. Returns a :class:`ReproResult`
    whose ``status`` is ``confirmed`` or ``not_demonstrated``.

    Loop per attempt (at most ``max_attempts``): ask for a plan -> validate
    (no trace-order rule) -> execute with the existing runner -> classify.
    An invalid plan, a failed step or a check that evaluates TRUE sends the
    concrete result back for the next attempt. A false check goes to the
    confirm-judge (unchanged, fail-closed); its verdict is final — rejection
    or failure is ``not_demonstrated``, never retried.

    ``LLMError`` from the planner call propagates (the pipeline records it as
    an error, exactly as in tla mode); a budget overrun propagates too.
    """
    start = time.monotonic()
    source_path = Path(source_path)
    if not pytest_available():
        return _finish(
            "not_demonstrated",
            None,
            None,
            [
                "pytest is not installed/importable, so the reproduction runner "
                "could not run; nothing could be demonstrated"
            ],
            0,
            start,
        )

    source = source_path.read_text(encoding="utf-8")
    lines = source.splitlines()
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, start=1))
    cited = (cited_text or "").strip()
    messages: list[dict[str, str]] = [
        {"role": "system", "content": DIRECT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": _build_direct_user_message(
                source_path, numbered, invariant_name, invariant_description, cited
            ),
        },
    ]

    attempts_used = 0
    problems: list[str] = []
    plan: dict | None = None
    last_exec: dict | None = None

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        reply = client.chat(messages, temperature=0.0, purpose="repro")
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
            if attempt < max_attempts:
                messages = [
                    *messages,
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": _build_feedback(problems)},
                ]
            continue
        if not isinstance(payload, dict):
            problems = ["the reply must be a JSON object with keys setup, steps and check"]
            if attempt < max_attempts:
                messages = [
                    *messages,
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": _build_feedback(problems)},
                ]
            continue

        # Plan validation: everything except the trace-order rule (there is
        # no TLC trace in direct mode).
        problems = validate_plan(payload, source_path, None, check_trace_order=False)
        if problems:
            if attempt < max_attempts:
                messages = [
                    *messages,
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": _build_feedback(problems)},
                ]
            continue

        plan = _normalize_plan(payload)
        result, exit_code, output, _duration = run_repro_plan(
            plan, source_path, workdir=workdir, timeout=timeout
        )
        last_exec = {"result": result, "exit": exit_code, "output": output}
        status, _confirmed, exec_problems = _classify_result(result, exit_code, output)

        if status == "error":
            problems = exec_problems or ["the reproduction plan could not be executed"]
            if attempt < max_attempts:
                detail = (result or {}).get("error") or (
                    f"the runner produced no result (exit code: {exit_code})"
                )
                messages = [
                    *messages,
                    {"role": "assistant", "content": reply},
                    {
                        "role": "user",
                        "content": _build_exec_feedback(
                            f"The plan did not execute to completion: {detail}",
                            result or {},
                        ),
                    },
                ]
            continue

        if status == "unconfirmed":
            # The check evaluated TRUE: the executed steps did not show a
            # violation. Send the concrete result back.
            problems = [
                "the check evaluated to TRUE after the executed steps — no "
                "violation was shown"
            ]
            if attempt < max_attempts:
                messages = [
                    *messages,
                    {"role": "assistant", "content": reply},
                    {
                        "role": "user",
                        "content": _build_exec_feedback(
                            "The check evaluated to TRUE after the executed "
                            "steps — the executed steps did not demonstrate a "
                            "violation.",
                            result or {},
                        ),
                    },
                ]
            continue

        # status == "confirmed": the execution shows the violation (the check
        # evaluated to FALSE after exactly these steps). The judge gate is
        # unchanged and fail-closed; its verdict is FINAL for this invariant.
        if not cited:
            return _finish(
                "not_demonstrated",
                plan,
                last_exec,
                [
                    "the verification cites no requirement text from the source, "
                    "so the check cannot be judged against the requirement — "
                    "CONFIRMED requires the judge's explicit approval"
                ],
                attempts_used,
                start,
            )
        follows, reason = _judge_check_fidelity(
            client,
            invariant_name,
            cited,
            str(plan.get("check") or ""),
            _executed_steps_text(plan, result or {}),
            _module_constants(source_path),
        )
        if follows:
            return _finish(
                "confirmed", plan, last_exec, [], attempts_used, start, confirmed=True
            )
        return _finish(
            "not_demonstrated",
            plan,
            last_exec,
            [reason or "the confirm-judge did not approve the check"],
            attempts_used,
            start,
        )

    # Attempts exhausted: not demonstrated — never "no violation", never
    # proof that the module is correct.
    return _finish(
        "not_demonstrated",
        plan,
        last_exec,
        problems + [f"no executed plan demonstrated a violation after {attempts_used} attempt(s)"],
        attempts_used,
        start,
    )