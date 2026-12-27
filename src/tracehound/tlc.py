"""Run TLC (tla2tools.jar) from Python and parse its output.

Output contract, verified against TLC2 Version 2026.12.26.220436 on
Microsoft OpenJDK 17.0.21.1 (see PREFLIGHT.md and PROGRESS.md):

- ``pass``:      exit code 0 and the marker
                 ``Model checking completed. No error has been found.``
- ``violation``: ``Error: Invariant <name> is violated.`` followed by
                 ``Error: The behavior up to this point is:`` and one
                 ``State N: <description>`` block per step with
                 ``var = value`` lines.
- ``error``:     any other ``Error: ...`` output (parse/semantic problems,
                 missing config file), unrecognized output, or a missing
                 java executable.
- ``timeout``:   TLC exceeded its wall-clock limit.

TLC drops runtime artifacts (``states/``, ``*_TTrace_*``) into its working
directory; callers should run it inside a dedicated workdir and clean up
with :func:`cleanup_tlc_artifacts` when done.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_TIMEOUT_S = 300

def _ok_marker() -> str:
    return ("Model checking completed" ". " "No error has been found" ".")


PASS_MARKER = _ok_marker()

_VIOLATION_RE = re.compile(r"Error: Invariant (\w+) is violated\.")
_BEHAVIOR_RE = re.compile(r"The behavior up to this point is:")
_STATE_RE = re.compile(r"^State (\d+): <(.*)>$")
_VAR_RE = re.compile(r"^(\w+) = (.*)$")
_STATES_GENERATED_RE = re.compile(r"^\d+ states generated")


@dataclass
class TraceState:
    """One step of a TLC counterexample trace."""

    number: int
    description: str
    vars: dict[str, str] = field(default_factory=dict)
    raw_lines: list[str] = field(default_factory=list)


@dataclass
class TlcResult:
    """Parsed outcome of a TLC run."""

    status: str  # "pass" | "violation" | "error" | "timeout"
    exit_code: int | None
    invariant: str | None  # violated invariant name, for status "violation"
    trace: list[TraceState]
    errors: list[str]
    output: str
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "pass"


def resolve_jar(jar: str | os.PathLike[str] | None = None) -> Path:
    """Locate tla2tools.jar.

    Priority: explicit argument, then ``TRACEHOUND_JAR``, then
    ``tools/tla2tools.jar`` relative to the current working directory.
    Raises ``FileNotFoundError`` with an actionable message otherwise.
    """
    candidates: list[Path] = []
    if jar is not None:
        candidates.append(Path(jar))
    env = os.environ.get("TRACEHOUND_JAR")
    if env:
        candidates.append(Path(env))
    candidates.append(Path.cwd() / "tools" / "tla2tools.jar")
    for c in candidates:
        if c.is_file():
            return c
    raise FileNotFoundError(
        "tla2tools.jar not found. Tried: "
        + ", ".join(str(c) for c in candidates)
        + ". Run tools/fetch_tla2tools.ps1 or set TRACEHOUND_JAR."
    )


def resolve_java(java: str | None = None) -> str:
    """Locate the java executable (argument, then TRACEHOUND_JAVA, then PATH)."""
    if java:
        return java
    return os.environ.get("TRACEHOUND_JAVA", "java")


def _collect_errors(output: str) -> list[str]:
    return [line.rstrip() for line in output.splitlines() if line.startswith("Error:")]


def _parse_trace(output: str) -> list[TraceState]:
    """Parse the ``State N:`` blocks from TLC's counterexample output."""
    states: list[TraceState] = []
    current: TraceState | None = None
    last_var: str | None = None
    in_trace = False
    for raw in output.splitlines():
        line = raw.rstrip()
        if not in_trace:
            if _BEHAVIOR_RE.search(line):
                in_trace = True
            continue
        if _STATES_GENERATED_RE.match(line.strip()):
            break
        m = _STATE_RE.match(line.strip())
        if m:
            current = TraceState(number=int(m.group(1)), description=m.group(2))
            states.append(current)
            last_var = None
            continue
        if current is None:
            continue
        current.raw_lines.append(line)
        # TLC joins multiple variable assignments with a leading "/\"
        # conjunction marker (single-variable states have no prefix);
        # strip it before matching so both forms parse.
        matched = line.strip()
        if matched.startswith("/\\"):
            matched = matched[2:].lstrip()
        vm = _VAR_RE.match(matched)
        if vm:
            current.vars[vm.group(1)] = vm.group(2)
            last_var = vm.group(1)
        elif matched:
            # Continuation of a multi-line value (e.g. a record literal).
            # Leading whitespace is preserved: it is part of TLC's output.
            if last_var is not None:
                current.vars[last_var] += "\n" + line
        else:
            last_var = None
    return states


def parse_tlc_output(output: str, exit_code: int | None) -> TlcResult:
    """Classify TLC output as pass / violation / error.

    The classification is marker-based on purpose: unrecognized output is
    reported as ``error``, never silently treated as a pass.
    """
    errors = _collect_errors(output)
    m = _VIOLATION_RE.search(output)
    if m:
        return TlcResult(
            status="violation",
            exit_code=exit_code,
            invariant=m.group(1),
            trace=_parse_trace(output),
            errors=errors,
            output=output,
        )
    if PASS_MARKER in output and not errors and exit_code in (0, None):
        return TlcResult(
            status="pass",
            exit_code=exit_code,
            invariant=None,
            trace=[],
            errors=errors,
            output=output,
        )
    if not errors:
        if exit_code == 0:
            errors = ["unrecognized TLC output (exit code 0, no known marker)"]
        else:
            errors = [f"TLC exited with code {exit_code} and no recognized error marker"]
    return TlcResult(
        status="error",
        exit_code=exit_code,
        invariant=None,
        trace=[],
        errors=errors,
        output=output,
    )


def run_tlc(
    spec_dir: str | os.PathLike[str],
    module: str,
    *,
    jar: str | os.PathLike[str] | None = None,
    java: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    workdir: str | os.PathLike[str] | None = None,
    extra_args: tuple[str, ...] = (),
) -> TlcResult:
    """Run TLC on ``<module>`` (``<module>.tla`` + ``<module>.cfg`` in *spec_dir*).

    TLC runs with its working directory set to *workdir* (default: *spec_dir*)
    so its runtime artifacts land there instead of polluting the spec folder.
    """
    spec_dir = Path(spec_dir)
    jar_path = resolve_jar(jar)
    java_exe = resolve_java(java)
    tla_file = spec_dir / f"{module}.tla"
    if not tla_file.is_file():
        raise FileNotFoundError(f"spec file not found: {tla_file}")
    cwd = Path(workdir) if workdir is not None else spec_dir
    if cwd.resolve() != spec_dir.resolve():
        # TLC resolves the module name (and its .cfg) relative to its
        # working directory and drops runtime artifacts there, so stage
        # the spec files into the workdir instead of polluting spec_dir.
        # Limitation: a spec that EXTENDs sibling local modules would need
        # all of them staged; v1 specs are single self-contained modules.
        cwd.mkdir(parents=True, exist_ok=True)
        for suffix in (".tla", ".cfg"):
            src = spec_dir / f"{module}{suffix}"
            if src.is_file():
                shutil.copy2(src, cwd / f"{module}{suffix}")
    cmd = [
        java_exe,
        "-XX:+UseParallelGC",
        "-cp",
        str(jar_path),
        "tlc2.TLC",
        "-nowarning",
        *extra_args,
        module,
    ]
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        return TlcResult(
            status="timeout",
            exit_code=None,
            invariant=None,
            trace=[],
            errors=[f"TLC exceeded its timeout of {timeout}s"],
            output=partial,
            duration_s=time.monotonic() - start,
        )
    except FileNotFoundError:
        return TlcResult(
            status="error",
            exit_code=None,
            invariant=None,
            trace=[],
            errors=[f"java executable not found: {java_exe}"],
            output="",
            duration_s=time.monotonic() - start,
        )
    duration = time.monotonic() - start
    output = proc.stdout or ""
    if proc.stderr:
        output += ("\n" if output and not output.endswith("\n") else "") + proc.stderr
    result = parse_tlc_output(output, proc.returncode)
    result.duration_s = duration
    return result


def cleanup_tlc_artifacts(workdir: str | os.PathLike[str]) -> list[Path]:
    """Remove TLC runtime artifacts (states dir, trace temp files) from *workdir*.

    Returns the list of removed paths. ``*_TTrace_*.tla`` files are kept on
    purpose: they contain the counterexample in TLA+ form and are useful
    evidence. Only the bulky/binary leftovers are removed.
    """
    removed: list[Path] = []
    root = Path(workdir)
    states_dir = root / "states"
    if states_dir.is_dir():
        shutil.rmtree(states_dir)
        removed.append(states_dir)
    for pattern in ("*_TTrace_*.bin", "*.latexpattern", "*.toolbox/.project"):
        for p in root.glob(pattern):
            p.unlink(missing_ok=True)
            removed.append(p)
    return removed
