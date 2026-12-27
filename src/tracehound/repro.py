"""Stage: TLC counterexample trace -> pytest that reproduces it on the real code.

The LLM writes ONE pytest function that drives the original Python module
through the event sequence implied by the counterexample trace and ends with
a distinctive assertion for the violated invariant:

    raise AssertionError(f"INVARIANT VIOLATED: <name> - <description>")

The test is executed against the *original* source: the harness conftest
loads the original file under a safe import name (nothing is copied or
modified, and the source directory never shadows the stdlib — review
finding 6). Confirmation rule (from the
task): a finding counts as **confirmed** only if the test FAILS on the
original code for the *predicted reason* — i.e. pytest exits non-zero AND
the failure line (`E ...`) carries the invariant marker. A passing test, or
a failure for any other reason (import error, exception, different assert),
is **unconfirmed** and the report says so.

The harness also *earns* the verdict (review finding 1): run_repro_test
installs a generated conftest.py in the workdir that wraps every function
of the target module with a call recorder and checks at session end that
the module was not replaced, patched or assigned to. A failing run with
the marker is confirmed only when the harness recorded calls to the
module's functions AND detected no tampering; no recorded calls means no
confirmation. Validation rejects tests that raise the marker
unconditionally, that patch/replace the module, or that assign to its
state instead of calling its functions.

What this still cannot prove: that the recorded calls correspond to the
TLC counterexample trace (the test may drive the module in a different
order or with different arguments); that the module was exercised in every
relevant respect (the recorder only sees calls through the module's
namespace — exec/ctypes/subprocess side channels are out of scope); or that
the invariant holds for inputs the trace never produced. CONFIRMED means
"the real module, driven by harness-recorded calls, failed for the
predicted reason" — not a proof about untested behaviour.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import keyword
import os
import re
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

# Environment variables passed through to the pytest child process (review
# finding 2). The generated test is LLM-written code executing on the user's
# machine; the child gets a minimal allowlisted environment so that secrets
# in the parent environment (TRACEHOUND_API_KEY, cloud credentials, tokens)
# are never inherited by it.
#
# This is NOT a sandbox: the child still has full access to the filesystem,
# the network and the analyzed module. Only trusted source files should be
# analyzed with tracehound.
_CHILD_ENV_ALLOWLIST = frozenset({
    # platform essentials the child interpreter/pytest may need
    "PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL", "PROCESSOR_REVISION",
    # temp dirs
    "TMP", "TEMP", "TMPDIR",
    # home / locale / timezone
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "LANG", "LC_ALL", "TZ",
    # python behavior knobs (not secrets)
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONHASHSEED", "PYTHONWARNINGS",
})


def _child_env() -> dict[str, str]:
    """Build the minimal allowlisted environment for the pytest child.

    Only variables whose (upper-cased) name is in ``_CHILD_ENV_ALLOWLIST``
    are passed through; everything else — including every ``TRACEHOUND_*``
    variable and any other secret-shaped variable — is dropped. A defensive
    second pass strips ``TRACEHOUND*`` even if the allowlist is ever widened
    carelessly. ``PYTHONDONTWRITEBYTECODE`` is set so that importing the
    analyzed module cannot write bytecode caches next to the user's source.

    Not a sandbox — see ``_CHILD_ENV_ALLOWLIST``.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() in _CHILD_ENV_ALLOWLIST}
    env = {k: v for k, v in env.items() if not k.upper().startswith("TRACEHOUND")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def pytest_available() -> bool:
    """True when pytest is importable by the interpreter running tracehound.

    The repro stage executes the generated test with ``python -m pytest``
    under the same interpreter, so this mirrors what the child can do. A run
    where the test never executed is an error, never 'unconfirmed' (review
    finding 3), so both the CLI and the repro stage check this up front.
    """
    try:
        return importlib.util.find_spec("pytest") is not None
    except (ImportError, ValueError):
        return False


_PYTEST_MISSING_RE = re.compile(r"No module named ['\"]?pytest")


def _pytest_failed_to_start(output: str) -> bool:
    """True when pytest exited without running a test session.

    Review finding 3: a pytest startup failure (e.g. pytest not installed:
    "No module named pytest") produces no test session output. Classifying
    that as 'unconfirmed' would be a false verdict — the run produced no
    verdict at all, which is an error. A real pytest session always renders
    test-id lines (``::``), section separators (``=====``) or traceback
    lines (``E ...`` — pytest's own failure rendering); the absence of all
    of them on a failing exit means the session never started.
    """
    if _PYTEST_MISSING_RE.search(output):
        return True
    if not output.strip():
        return True
    has_session_marker = ("::" in output) or ("=====" in output) or any(
        line.startswith("E") and line[1:2].isspace()
        for line in output.splitlines()
    )
    return not has_session_marker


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
    # Harness call-recorder evidence (review finding 1): which functions of
    # the target module actually ran during the test, and any tampering the
    # harness detected. Empty calls + confirmed=False is the honest state.
    calls: list[str] = field(default_factory=list)
    tampering: list[str] = field(default_factory=list)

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
            "calls": self.calls,
            "tampering": self.tampering,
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
- Reset module-level state ONLY by calling the module's own reset function
  if it has one, or by using a fresh instance. Never reset by assignment:
  the harness rejects "mod.attr = ..." and any other state injection, even
  a reset to the initial value.
- Define EXACTLY ONE test function.
- The invariant check must be CONDITIONAL: the marker AssertionError may
  only be raised inside a non-constant condition over values the module
  produced. Raising the marker unconditionally is rejected.
- Never replace, patch or reload the module or its functions (no
  monkeypatch/mock/patch/setattr/reload/sys.modules tricks). The harness
  records every call to the module's functions and checks that the module
  was not tampered with; a test that never calls the module, or that
  patches it, cannot confirm anything.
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


def _module_alias_names(tree: ast.AST, import_name: str) -> set[str]:
    """Names the test binds to the target module object ("import X [as Y]")."""
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == import_name:
                    aliases.add(alias.asname or import_name)
    return aliases


def _attribute_base(node: ast.AST) -> str | None:
    """Root name of an attribute chain: a.b.c -> "a"."""
    while isinstance(node, ast.Attribute):
        node = node.value
    if isinstance(node, ast.Name):
        return node.id
    return None


def _targets_module(node: ast.expr, aliases: set[str], import_name: str) -> bool:
    """True when an expression names the target module: the module object
    itself (via an import alias), or a dotted import path string such as
    "retry_counter.send"."""
    if isinstance(node, ast.Name):
        return node.id in aliases
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == import_name or node.value.startswith(import_name + ".")
    return False


def _is_constant_expr(node: ast.AST) -> bool:
    """True for expressions with a fixed truth value (True, 1 == 1, not False)."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
        return _is_constant_expr(node.operand)
    if isinstance(node, ast.BoolOp):
        return all(_is_constant_expr(v) for v in node.values)
    if isinstance(node, ast.Compare):
        return all(_is_constant_expr(x) for x in (node.left, *node.comparators))
    return False


def _node_in_block(node: ast.AST, block: list[ast.stmt]) -> bool:
    return any(node is n for stmt in block for n in ast.walk(stmt))


def _marker_raise_is_conditional(node: ast.AST, parents: dict) -> bool:
    """True when the node is lexically nested inside a non-constant if/while
    block — i.e. it only executes under a condition, not unconditionally."""
    cur: ast.AST = node
    while cur in parents:
        parent = parents[cur]
        if isinstance(parent, (ast.If, ast.While)) and not _is_constant_expr(parent.test):
            if isinstance(parent, ast.If):
                blocks = [parent.body, parent.orelse]
            else:
                blocks = [parent.body]
            if any(_node_in_block(cur, b) for b in blocks):
                return True
        cur = parent
    return False


def _validate_test(code: str, import_name: str) -> list[str]:
    """Structural validation of generated test code (review finding 1).

    Beyond the string checks, the AST is inspected so that a test cannot:
    raise the marker unconditionally, assign to the module under test
    (including resetting its state by assignment), rebind or delete the
    module name, or patch/replace/reload it. Tests that do any of this are
    rejected and fed back to the LLM; the harness call recorder (a
    conftest generated into the workdir) enforces the same rules
    dynamically at run time.
    """
    problems: list[str] = []
    if not code.strip():
        return ["test_code is empty"]
    if f"import {import_name}" not in code and f"from {import_name}" not in code:
        problems.append(f'test_code must import the module as "{import_name}"')
    if MARKER_PREFIX not in code:
        problems.append(f'test_code must raise AssertionError with the marker "{MARKER_PREFIX} <name> - ..."')
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        problems.append(f"test_code is not valid Python: {exc}")
        return problems
    test_funcs = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name.startswith("test_")
    ]
    if len(test_funcs) != 1:
        problems.append(
            f"test_code must define exactly one 'def test_...' function "
            f"(found {len(test_funcs)})"
        )
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise):
            segment = ast.get_source_segment(code, node) or ""
            if MARKER_PREFIX in segment and not _marker_raise_is_conditional(node, parents):
                problems.append(
                    "the invariant check must be conditional: the AssertionError "
                    f'carrying the marker "{MARKER_PREFIX}" may only be raised '
                    "inside a non-constant condition over values the module "
                    "produced (e.g. 'if not <observed> <= <bound>:'); an "
                    "unconditional raise is rejected"
                )
        elif isinstance(node, ast.Assert):
            segment = ast.get_source_segment(code, node) or ""
            if MARKER_PREFIX in segment and _is_constant_expr(node.test):
                problems.append(
                    "an assert carrying the invariant marker must have a "
                    "non-constant condition"
                )
    aliases = _module_alias_names(tree, import_name)
    if aliases:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Attribute) and _attribute_base(target) in aliases:
                        problems.append(
                            f"the test must not assign to the module under test "
                            f"('{ast.unparse(target)}'): drive the module through "
                            "its functions, or use a fresh instance; injecting "
                            "state by assignment (even a reset to the initial "
                            "value) is rejected"
                        )
                        break
                    if isinstance(target, ast.Name) and target.id in aliases:
                        problems.append(f"the test must not rebind the module name '{target.id}'")
                        break
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and _attribute_base(target) in aliases:
                        problems.append(
                            "the test must not delete attributes of the module under test"
                        )
                        break
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "setattr":
                    if node.args and _targets_module(node.args[0], aliases, import_name):
                        problems.append("setattr() on the module under test is rejected")
                elif isinstance(func, ast.Attribute):
                    attr = func.attr
                    if attr in ("setattr", "patch") and node.args and _targets_module(
                        node.args[0], aliases, import_name
                    ):
                        problems.append(
                            f"{attr}(...) targeting the module under test is "
                            "rejected: the test must drive the real module, not "
                            "replace its functions"
                        )
                    elif (
                        attr == "object"
                        and isinstance(func.value, ast.Attribute)
                        and func.value.attr == "patch"
                        and node.args
                        and _targets_module(node.args[0], aliases, import_name)
                    ):
                        problems.append(
                            "patch.object(...) on the module under test is rejected"
                        )
                    elif attr == "reload" and node.args and _targets_module(
                        node.args[0], aliases, import_name
                    ):
                        problems.append("reloading the module under test is rejected")
    sys_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys":
                    sys_aliases.add(alias.asname or "sys")
    if sys_aliases:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Attribute)
                        and target.value.attr == "modules"
                        and _attribute_base(target.value) in sys_aliases
                    ):
                        problems.append("the test must not replace entries in sys.modules")
                        break
    return problems


def _marker_in_failure_lines(output: str, marker_name: str) -> bool:
    """True when a pytest failure line (E ...) carries the invariant marker."""
    needle = f"{MARKER_PREFIX} {marker_name}"
    return any(line.lstrip().startswith("E") and needle in line for line in output.splitlines())


def _classify_repro(
    pytest_exit: int | None,
    output: str,
    invariant_name: str,
    evidence: dict | None = None,
) -> tuple[str, bool, list[str]]:
    """Apply the confirmation rule to a pytest run.

    pytest exit codes: 0 = all tests passed, 1 = tests failed, 2 = interrupted,
    3 = internal error, 4 = usage error (e.g. file/dir not found), 5 = no
    tests collected. Only 0 and 1 are verdicts; anything else (or no exit
    code at all, e.g. a timeout) is a tool error and must NOT be reported as
    "unconfirmed" — the run simply produced no verdict.

    A failing run whose failure line carries the marker is confirmed only
    when the harness evidence shows the test actually called the target
    module and did not tamper with it (review finding 1). Missing evidence
    fails closed: no recorded calls means no confirmation.
    """
    if pytest_exit == 0:
        return "unconfirmed", False, []
    if pytest_exit == 1 and _pytest_failed_to_start(output):
        return "error", False, [
            "pytest exited 1 without running a test session (startup "
            "failure, e.g. pytest not installed); a run where the test "
            "never executed is an error, never 'unconfirmed'"
        ]
    if pytest_exit == 1:
        if _marker_in_failure_lines(output, invariant_name):
            ev = evidence or {}
            tampering = [str(t) for t in (ev.get("tampering") or [])]
            if tampering:
                return "unconfirmed", False, [
                    f"harness rejected the test: {t}" for t in tampering
                ]
            if ev.get("import_error"):
                return "unconfirmed", False, [
                    f"the harness could not load the target module: {ev['import_error']}; "
                    "the test cannot have driven the real module"
                ]
            if not ev.get("present"):
                return "unconfirmed", False, [
                    "the harness recorded no evidence for this run "
                    "(module_calls.json missing); CONFIRMED requires "
                    "harness-recorded calls to the module"
                ]
            calls = [str(c) for c in (ev.get("calls") or [])]
            if not calls:
                return "unconfirmed", False, [
                    "the test never called any function of the target module "
                    "(the harness recorded 0 calls); a CONFIRMED verdict "
                    "requires the test to drive the real module"
                ]
            return "confirmed", True, []
        return "unconfirmed", False, []
    if pytest_exit is None:
        detail = "pytest did not return an exit code (timeout or crash)"
    else:
        detail = f"pytest tool error (exit code {pytest_exit})"
    return "error", False, [f"{detail}; the run produced no confirmation verdict"]


_CONFTEST_TEMPLATE = '''\
"""tracehound harness call-recorder — generated by the repro stage.

Not part of the analyzed module and not LLM code. It loads the target
module, wraps every top-level function and every top-level class method
with a call recorder, and writes the recorded calls plus a tamper check to
module_calls.json. The harness uses this evidence to decide whether a
CONFIRMED verdict is earned (review finding 1): the failing test must have
called the module's functions, and the module must not have been replaced,
patched or assigned to by the test.
"""
import functools
import importlib.util
import json
import sys
import types as _types
from pathlib import Path

_IMPORT_NAME = __IMPORT_NAME__
_SOURCE_PATH = __SOURCE_PATH__
_LOG_PATH = Path(__file__).resolve().parent / "module_calls.json"

_state = {
    "calls": [],
    "tampering": [],
    "import_error": None,
    "module": None,
    "wrapped": {},
    "class_wrappers": {},
}


def _record(label):
    _state["calls"].append(label)


def _make_wrapper(fn, label):
    if getattr(fn, "_tracehound_recorded", False):
        return fn

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        _record(label)
        return fn(*args, **kwargs)

    wrapper._tracehound_recorded = True
    return wrapper


def _load_and_wrap():
    # The source directory is APPENDED (never prepended) to sys.path so the
    # analyzed module's siblings stay importable without shadowing the
    # stdlib or site-packages (review finding 6).
    source_dir = str(Path(_SOURCE_PATH).resolve().parent)
    if source_dir not in sys.path:
        sys.path.append(source_dir)
    try:
        # Load the ORIGINAL file under the harness-provided import name
        # (a safe alias when the file stem would shadow the stdlib, is not
        # a valid identifier, or collides with a harness-owned workdir
        # name — review finding 6). Nothing is copied or modified.
        spec = importlib.util.spec_from_file_location(_IMPORT_NAME, _SOURCE_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {_SOURCE_PATH}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_IMPORT_NAME] = mod
        spec.loader.exec_module(mod)
    except BaseException as exc:  # never take pytest down with the recorder
        sys.modules.pop(_IMPORT_NAME, None)
        _state["import_error"] = type(exc).__name__ + ": " + str(exc)
        return
    _state["module"] = mod
    try:
        for name, obj in list(vars(mod).items()):
            if isinstance(obj, _types.FunctionType):
                wrapper = _make_wrapper(obj, name)
                setattr(mod, name, wrapper)
                _state["wrapped"][name] = wrapper
        for name, obj in list(vars(mod).items()):
            if isinstance(obj, type) and getattr(obj, "__module__", None) == _IMPORT_NAME:
                for attr, member in list(vars(obj).items()):
                    if isinstance(member, _types.FunctionType):
                        wrapper = _make_wrapper(member, name + "." + attr)
                        setattr(obj, attr, wrapper)
                        _state["class_wrappers"].setdefault(name, {})[attr] = wrapper
    except BaseException as exc:
        _state["tampering"].append(
            "recorder failure: " + type(exc).__name__ + ": " + str(exc)
        )


def _write_log():
    tampering = list(_state["tampering"])
    mod = _state["module"]
    if mod is not None:
        if sys.modules.get(_IMPORT_NAME) is not mod:
            tampering.append("the test replaced the target module object (sys.modules)")
        for name, wrapper in _state["wrapped"].items():
            if getattr(mod, name, None) is not wrapper:
                tampering.append(
                    "module function '" + name + "' was replaced by the test"
                )
        for cls_name, methods in _state["class_wrappers"].items():
            cls = getattr(mod, cls_name, None)
            if not isinstance(cls, type):
                tampering.append("class '" + cls_name + "' was replaced by the test")
                continue
            for attr, wrapper in methods.items():
                if getattr(cls, attr, None) is not wrapper:
                    tampering.append(
                        "class '" + cls_name + "' method '" + attr
                        + "' was replaced by the test"
                    )
    try:
        _LOG_PATH.write_text(
            json.dumps(
                {
                    "import_name": _IMPORT_NAME,
                    "calls": _state["calls"],
                    "tampering": tampering,
                    "import_error": _state["import_error"],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except BaseException:
        pass


def pytest_configure(config):
    try:
        _load_and_wrap()
    except BaseException as exc:
        _state["tampering"].append(
            "recorder setup failure: " + type(exc).__name__ + ": " + str(exc)
        )


def pytest_sessionfinish(session, exitstatus):
    try:
        _write_log()
    except BaseException:
        pass
'''


# Names the harness itself owns in the repro workdir — a target module with
# one of these stems must not be registered under it.
_HARNESS_RESERVED_NAMES = frozenset({"conftest", "test_repro"})


def _module_import_name(source_path: Path) -> str:
    """The module name the generated test must import the target by.

    The file stem is used when it is a safe import name: a valid
    identifier, not a keyword, not a stdlib module name (review finding 6:
    a module named types.py must not shadow the stdlib for the whole
    pytest process) and not a name the harness itself owns in the workdir.
    Otherwise a stable alias (``tracehound_target_<sanitized stem>``) is
    used: the harness conftest loads the ORIGINAL file under that name, so
    the source is never copied, modified or shadowed.

    Limitation: a stem colliding with an installed third-party package name
    is not detected here (rare; the alias mechanism would still load the
    original file under the colliding name).
    """
    stem = source_path.stem
    if (
        stem.isidentifier()
        and not keyword.iskeyword(stem)
        and stem not in sys.stdlib_module_names
        and stem not in _HARNESS_RESERVED_NAMES
    ):
        return stem
    return "tracehound_target_" + re.sub(r"\W", "_", stem)


def _write_conftest(workdir: Path, import_name: str, source_path: Path) -> None:
    (workdir / "conftest.py").write_text(
        _CONFTEST_TEMPLATE.replace("__IMPORT_NAME__", repr(import_name)).replace(
            "__SOURCE_PATH__", repr(str(source_path))
        ),
        encoding="utf-8",
    )


def _read_evidence(workdir: Path) -> dict:
    """Read the harness call-recorder evidence for a repro run.

    A missing or unreadable log means no evidence: callers must fail closed
    (no recorded calls -> no confirmation).
    """
    evidence = {"present": False, "calls": [], "tampering": [], "import_error": None}
    log = Path(workdir) / "module_calls.json"
    if not log.is_file():
        return evidence
    try:
        data = json.loads(log.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return evidence
    evidence["present"] = True
    evidence["calls"] = [str(c) for c in data.get("calls", [])]
    evidence["tampering"] = [str(t) for t in data.get("tampering", [])]
    error = data.get("import_error")
    evidence["import_error"] = str(error) if error else None
    return evidence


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
    import_name = _module_import_name(source_path)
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
                problems = _validate_test(payload["test_code"], import_name)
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
) -> tuple[int | None, str, float, dict]:
    """Execute the generated test against the original source.

    Returns ``(exit, output, duration, evidence)``; ``evidence`` is the
    harness call-recorder record for the run (see ``_read_evidence``).

    All paths are resolved to absolute before the subprocess starts: the
    child runs with cwd=workdir, so a relative test-file path would resolve
    against the child's cwd and pytest would exit 4 ("file or directory not
    found") whenever the caller passed a relative runs dir.

    A generated conftest.py (the harness call recorder, review finding 1)
    is installed in the workdir before the run; a stale module_calls.json
    from an earlier run is removed so evidence can never be inherited.
    The conftest loads the ORIGINAL source file under the harness-provided
    import name (review finding 6) — no PYTHONPATH is set, so the analyzed
    module can never shadow the stdlib or site-packages for the child.
    """
    workdir = Path(workdir).resolve()
    source_path = Path(source_path).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    test_file = workdir / "test_repro.py"
    test_file.write_text(test_code, encoding="utf-8")
    stale_log = workdir / "module_calls.json"
    if stale_log.exists():
        stale_log.unlink()
    _write_conftest(workdir, _module_import_name(source_path), source_path)
    env = _child_env()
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
        return proc.returncode, output, time.monotonic() - start, _read_evidence(workdir)
    except subprocess.TimeoutExpired:
        return (
            None,
            f"pytest exceeded its timeout of {timeout}s",
            time.monotonic() - start,
            _read_evidence(workdir),
        )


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
    if not pytest_available():
        return ReproResult(
            test_code="",
            marker=marker,
            status="error",
            attempts=0,
            problems=[
                "pytest is not installed/importable in this environment; the "
                "reproduction test could not run. A run where the test never "
                "executed is an error, never 'unconfirmed'."
            ],
            duration_s=time.monotonic() - start,
        )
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
    pytest_exit, output, duration, evidence = run_repro_test(
        test_code, source_path, workdir=workdir, timeout=timeout
    )
    status, confirmed, problems = _classify_repro(
        pytest_exit, output, invariant_name, evidence
    )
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
        calls=[str(c) for c in evidence.get("calls", [])],
        tampering=[str(t) for t in evidence.get("tampering", [])],
    )
