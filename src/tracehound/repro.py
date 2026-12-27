"""Stage: TLC counterexample trace -> pytest that reproduces it on the real code.

The LLM writes ONE pytest function that drives the original Python module
through the event sequence implied by the counterexample trace and ends with
a distinctive assertion for the violated invariant:

    raise AssertionError(f"INVARIANT VIOLATED: <name> - <description>")

The test is executed against the *original* source (its directory is put on
PYTHONPATH; nothing is copied or modified). Confirmation rule (from the
task): a finding counts as **confirmed** only if the test FAILS on the
original code for the *predicted reason* — i.e. pytest exits non-zero AND
the failure line (`E ...`) carries the invariant marker. A passing test, or
a failure for any other reason (import error, exception, different assert),
is **unconfirmed** and the report says so.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .llm import LLMError, LLMClient, extract_json
from .model import StateModel
from .tlc import TraceState

MAX_REPRO_ATTEMPTS = 3
DEFAULT_REPRO_TIMEOUT_S = 60.0
MARKER_PREFIX = "INVARIANT VIOLATED:"


class ReproError(Exception):
    """Raised when the reproduction stage cannot produce a runnable test."""

    def __init__(self, problems: list[str], attempts: int) -> None:
        self.problems = problems
        self.attempts = attempts
        super().__init__(f"repro generation failed after {attempts} attempts: " + "; ".join(problems))


@dataclass
class ReproResult:
    test_code: str
    marker: str
    pytest_exit: int | None = None
    pytest_output: str = ""
    confirmed: bool = False
    status: str = "unconfirmed"  # confirmed | unconfirmed | error
    attempts: int = 0
    problems: list[str] = field(default_factory=list)
    duration_s: float = 0.0

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "confirmed": self.confirmed,
            "attempts": self.attempts,
            "pytest_exit": self.pytest_exit,
            "marker": self.marker,
            "problems": self.problems,
            "test_code": self.test_code,
            "pytest_output_tail": self.pytest_output[-1500:],
        }


SYSTEM_PROMPT_TEMPLATE = """\
You are the reproduction-test stage of a bug finder. You are given:
1. the original Python module (each line prefixed "L<n>:"),
2. a TLA+ counterexample trace: the sequence of states TLC explored until
   the invariant was violated,
3. the violated invariant (name + description).

Write ONE pytest test function that reproduces the violation on the REAL
module. Return ONLY a JSON object: { "test_code": <python source as string> }

Hard rules:
- The test file is executed in a directory where the original module is
  importable by its module name: {import_name}. Import it exactly that way
  (e.g. "import {import_name}").
- Drive the module through the event sequence implied by the trace, in order,
  using its real functions/classes. Prefer direct calls; use threads only if
  the trace semantics require interleaving, and keep them bounded and
  deterministic.
- Reset any module-level state the test touches before driving it (the module
  may keep global state between calls).
- End the test with the invariant check as a distinctive failure:
      if not <invariant_condition>:
          raise AssertionError(f"{MARKER_PREFIX} <name> - <description>, got <actual>")
  The marker prefix must appear exactly as shown.
- The test must be deterministic and self-contained (no network, no sleeps
  longer than 0.1s, no input()).
- Do not modify the original module. Do not weaken the invariant.
"""

USER_TEMPLATE = """\
Original module ({module_name}, import as "{import_name}"):

{numbered_source}

Violated invariant: {invariant_name} - {invariant_description}

Counterexample trace (TLC states, in order):

{trace_text}

Write the pytest module. Return ONLY the JSON object.
"""

FEEDBACK_TEMPLATE = """\
Your previous test code did not pass validation.

Problems:
{problems}

Return ONLY the corrected JSON object.
"""


def _format_trace(trace: list[TraceState]) -> str:
    if not trace:
        return "(no trace available)"
    lines = []
    for s in trace:
        vars_text = ", ".join(f"{k} = {v}" for k, v in s.vars.items())
        lines.append(f"State {s.number} ({s.description}): {vars_text}")
    return "\n".join(lines)


def _validate_test(code: str, import_name: str, marker: str) -> list[str]:
    problems: list[str] = []
    if not code.strip():
        return ["test_code is empty"]
    if "def test_" not in code:
        problems.append("test_code must define a 'def test_...' function")
    if f"import {import_name}" not in code and f"from {import_name}" not in code:
        problems.append(f'test_code must import the module as "{import_name}"')
    if MARKER_PREFIX not in code:
        problems.append(f'test_code must raise AssertionError with the marker "{MARKER_PREFIX} <name> - ..."')
    try:
        compile(code, "<test_code>", "exec")
    except SyntaxError as exc:
        problems.append(f"test_code is not valid Python: {exc}")
    return problems


def _marker_in_failure_lines(output: str, marker_name: str) -> bool:
    """True when a pytest failure line (E ...) carries the invariant marker."""
    needle = f"{MARKER_PREFIX} {marker_name}"
    return any(line.lstrip().startswith("E") and needle in line for line in output.splitlines())


def _classify_repro(
    pytest_exit: int | None, output: str, invariant_name: str
) -> tuple[str, bool, list[str]]:
    """Apply the confirmation rule to a pytest run.

    pytest exit codes: 0 = all tests passed, 1 = tests failed, 2 = interrupted,
    3 = internal error, 4 = usage error (e.g. file/dir not found), 5 = no
    tests collected. Only 0 and 1 are verdicts; anything else (or no exit
    code at all, e.g. a timeout) is a tool error and must NOT be reported as
    "unconfirmed" — the run simply produced no verdict.
    """
    if pytest_exit == 0:
        return "unconfirmed", False, []
    if pytest_exit == 1:
        if _marker_in_failure_lines(output, invariant_name):
            return "confirmed", True, []
        return "unconfirmed", False, []
    if pytest_exit is None:
        detail = "pytest did not return an exit code (timeout or crash)"
    else:
        detail = f"pytest tool error (exit code {pytest_exit})"
    return "error", False, [f"{detail}; the run produced no confirmation verdict"]


def build_repro_test(
    client: LLMClient,
    source_path: str | Path,
    trace: list[TraceState],
    invariant_name: str,
    invariant_description: str,
    *,
    max_attempts: int = MAX_REPRO_ATTEMPTS,
) -> tuple[str, int]:
    """LLM sub-stage: produce validated pytest source for the counterexample.

    Returns ``(test_code, attempts_used)``.
    """
    source_path = Path(source_path)
    source = source_path.read_text(encoding="utf-8")
    lines = source.splitlines()
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, start=1))
    import_name = source_path.stem
    marker = f"{MARKER_PREFIX} {invariant_name}"
    system = SYSTEM_PROMPT_TEMPLATE.replace("{import_name}", import_name).replace(
        "{MARKER_PREFIX}", MARKER_PREFIX
    )
    user = (
        USER_TEMPLATE.replace("{module_name}", source_path.name)
        .replace("{import_name}", import_name)
        .replace("{numbered_source}", numbered)
        .replace("{invariant_name}", invariant_name)
        .replace("{invariant_description}", invariant_description)
        .replace("{trace_text}", _format_trace(trace))
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0, purpose="repro")
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
        else:
            if not isinstance(payload, dict) or not isinstance(payload.get("test_code"), str):
                problems = ["reply must be a JSON object with a 'test_code' string"]
            else:
                problems = _validate_test(payload["test_code"], import_name, marker)
                if not problems:
                    return payload["test_code"], attempt
        if attempt < max_attempts:
            messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": FEEDBACK_TEMPLATE.replace("{problems}", "\n".join(f"- {p}" for p in problems)),
                },
            ]
    raise ReproError(problems, max_attempts)


def run_repro_test(
    test_code: str,
    source_path: str | Path,
    *,
    workdir: str | Path,
    timeout: float = DEFAULT_REPRO_TIMEOUT_S,
) -> tuple[int | None, str, float]:
    """Execute the generated test against the original source. Returns (exit, output, duration).

    All paths are resolved to absolute before the subprocess starts: the
    child runs with cwd=workdir, so a relative test-file path would resolve
    against the child's cwd and pytest would exit 4 ("file or directory not
    found") whenever the caller passed a relative runs dir.
    """
    workdir = Path(workdir).resolve()
    source_path = Path(source_path).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    test_file = workdir / "test_repro.py"
    test_file.write_text(test_code, encoding="utf-8")
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    source_dir = str(source_path.parent)
    env["PYTHONPATH"] = source_dir + (os.pathsep + existing if existing else "")
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                str(test_file),
                "-v",
                "--tb=short",
                "--no-header",
                "-p",
                "no:cacheprovider",
            ],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        return proc.returncode, output, time.monotonic() - start
    except subprocess.TimeoutExpired:
        return None, f"pytest exceeded its timeout of {timeout}s", time.monotonic() - start


def reproduce(
    client: LLMClient,
    source_path: str | Path,
    trace: list[TraceState],
    invariant_name: str,
    invariant_description: str,
    *,
    workdir: str | Path,
    max_attempts: int = MAX_REPRO_ATTEMPTS,
    timeout: float = DEFAULT_REPRO_TIMEOUT_S,
) -> ReproResult:
    """Full repro stage: generate the test, run it against the original code,
    and apply the confirmation rule."""
    marker = f"{MARKER_PREFIX} {invariant_name}"
    start = time.monotonic()
    try:
        test_code, attempts_used = build_repro_test(
            client,
            source_path,
            trace,
            invariant_name,
            invariant_description,
            max_attempts=max_attempts,
        )
    except ReproError as exc:
        return ReproResult(
            test_code="",
            marker=marker,
            status="error",
            attempts=exc.attempts,
            problems=exc.problems,
            duration_s=time.monotonic() - start,
        )
    pytest_exit, output, duration = run_repro_test(
        test_code, source_path, workdir=workdir, timeout=timeout
    )
    status, confirmed, problems = _classify_repro(pytest_exit, output, invariant_name)
    return ReproResult(
        test_code=test_code,
        marker=marker,
        pytest_exit=pytest_exit,
        pytest_output=output,
        confirmed=confirmed,
        status=status,
        attempts=attempts_used,
        problems=problems,
        duration_s=time.monotonic() - start,
    )
