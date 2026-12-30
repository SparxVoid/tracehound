"""Stage: TLC counterexample trace -> a harness-executed reproduction plan.

The LLM no longer writes Python. It returns ONE JSON object — a *plan* — and
the harness executes it itself against the original module:

    {
      "setup": {"class": "<public class>", "args": [<literals>]},   # optional
      "steps": [{"method": "<public method>", "args": [<arg>], "result": "<opt>"}, ...],
      "check": "<one boolean expression>"
    }

``setup`` instantiates a public class of the module (the instance is bound to
``obj``); when it is omitted ``obj`` is the module itself and the steps call
its public functions. Every ``step`` calls ``obj.<method>(<args>)`` in order —
only PUBLIC methods of the target module can be called, and an argument is
either a literal or ``{"ref": "<name>"}`` for the result of an earlier step.
``check`` is a single boolean expression over the public attributes of ``obj``
and the step results.

The harness enforces the plan before it ever runs:

- ``setup.class`` / ``step.method`` must be public names that exist on the
  target; private (underscore) names are rejected.
- ``step.args`` must be literals or references to earlier step results.
- ``check`` is parsed and evaluated by a small allowlisted evaluator (see
  :func:`eval_check`): comparisons, boolean operators, ``len``/``set``/
  ``all``/``any``, attribute and index reads. No ``eval``, no assignment, no
  other call, no private attribute.
- the steps must follow the action order of the TLC counterexample trace: one
  step per traced action, in the same order.

Execution model: the plan is written to the repro workdir as ``plan.json``
plus a FIXED harness template (``test_repro.py`` — harness code, not LLM
code) that loads the ORIGINAL module under a safe import name (review
finding 6), runs the plan and evaluates the check in a child process with the
minimal allowlisted environment (review finding 2) and a wall-clock timeout.
The child writes ``repro_result.json``; the harness reads it for the verdict.

Confirmation rule: a finding counts as **confirmed** only when the harness ran
EVERY step, the ``check`` evaluated to **false** on the original code, AND an
independent judge call (purpose ``confirm-judge``) explicitly approves the
check: does the false check after exactly the executed steps prove that the
cited requirement was violated? The judge receives the cited requirement text
(the verification's ``cited_text``, QUOTED FROM THE SOURCE — never the
model-written description, the model's own paraphrase, which may drift from
what the source requires), the module-level constants from the source, and
the executed steps — so it can see which messages and values the execution
actually involved (that only one message is sent, that MAX_TRANSMISSIONS is
3). CONFIRMED requires that explicit approval. If the check evaluated to
true, the judge finds the check could be false while the requirement holds,
the judge call fails or times out, its verdict is unusable, or the source
cites no requirement text at all, the finding is **unconfirmed** with the
reason (an intended verdict change). If the plan could not be executed to
completion (import failure, a step raised, the check could not be evaluated,
the runner produced no result, or the plan never passed validation) the run
is an **error** — a run that produced no verdict is never reported as
'unconfirmed' (review finding 3).

What this still cannot prove (documented limitation):

- A WRONG CHECK EXPRESSION (now judged, not eliminated). The harness verifies
  the check's *form* (allowlisted operations, references real state) and
  evaluates it honestly. Before a false check is reported CONFIRMED an
  independent LLM call judges whether the false check after exactly the
  executed steps proves the cited requirement was violated — given the cited
  text, the module constants and the executed steps. A check that overreaches
  (an extra conjunct that could be false while the requirement still holds,
  e.g. ``obj.tries[1] == len(obj.wire)`` after ``send(1)``, or
  ``len(obj.effects) > 100`` on correct code) is reported unconfirmed with
  the judge's reason instead of confirmed. CONFIRMED therefore requires the
  judge's EXPLICIT approval: a judge that cannot run (endpoint failure),
  times out, or returns no usable verdict also leaves the finding
  unconfirmed, with the reason. The judge is itself an LLM, so this REDUCES
  the residual trust surface rather than eliminating it.
- Action-order enforcement is by name where the TLA+ action labels correspond
  to public method names. TLC sometimes labels a state with the enclosing
  action (``Next``) or with a spec-local name that has no method counterpart
  (``Accept`` for ``receive``); such positions degrade to a step-count check
  rather than a name check.
- The module was exercised only in the ways the plan drives it; behaviour the
  trace never produces is unproven, and the analyzed module is trusted source
  (it is executed, in a filtered child process, not sandboxed).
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
from .tlc import TraceState

MAX_REPRO_ATTEMPTS = 3
DEFAULT_REPRO_TIMEOUT_S = 60.0

# Environment variables passed through to the child process that executes the
# plan (review finding 2). The analyzed module's code runs in that child; the
# child gets a minimal allowlisted environment so that secrets in the parent
# environment (TRACEHOUND_API_KEY, cloud credentials, tokens) are never
# inherited by it.
#
# This is NOT a sandbox: the child still has full access to the filesystem,
# the network and the analyzed module. Only trusted source files should be
# analyzed with tracehound.
_CHILD_ENV_ALLOWLIST = frozenset({
    # platform essentials the child interpreter may need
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
    """Build the minimal allowlisted environment for the plan-execution child.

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

    The reproduction stage runs its plan through ``python -m pytest`` (a fixed
    harness template) under the same interpreter, so this mirrors what the
    child can do. A run where the plan never executed is an error, never
    'unconfirmed' (review finding 3), so both the CLI and the repro stage
    check this up front.
    """
    try:
        return importlib.util.find_spec("pytest") is not None
    except (ImportError, ValueError):
        return False


class ReproError(Exception):
    """Raised when the reproduction stage cannot produce a runnable plan."""

    def __init__(self, problems: list[str], attempts: int) -> None:
        self.problems = problems
        self.attempts = attempts
        super().__init__(f"repro generation failed after {attempts} attempts: " + "; ".join(problems))


@dataclass
class ReproResult:
    plan: dict | None
    plan_text: str
    status: str  # confirmed | unconfirmed | error
    confirmed: bool = False
    attempts: int = 0
    problems: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    # Harness execution evidence. check_value is the evaluated check (None when
    # the check never ran); step_log is a human-readable record of the steps
    # the harness actually executed, in order.
    check_value: bool | None = None
    step_log: list[str] = field(default_factory=list)
    exec_exit: int | None = None
    exec_output: str = ""

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "confirmed": self.confirmed,
            "attempts": self.attempts,
            "plan": self.plan,
            "plan_text": self.plan_text,
            "check_value": self.check_value,
            "step_log": self.step_log,
            "problems": self.problems,
            "exec_exit": self.exec_exit,
            "exec_output_tail": self.exec_output[-1500:],
        }


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _is_public_name(name) -> bool:
    """A usable public Python identifier (no leading underscore, not keyword)."""
    return (
        isinstance(name, str)
        and name.isidentifier()
        and not name.startswith("_")
        and not keyword.iskeyword(name)
    )


def _is_ref(value) -> bool:
    """True for a step-result reference argument: exactly {"ref": "<name>"}."""
    return (
        isinstance(value, dict)
        and set(value.keys()) == {"ref"}
        and isinstance(value.get("ref"), str)
    )


def _short_repr(value, limit: int = 120) -> str:
    try:
        r = repr(value)
    except BaseException:  # a pathological __repr__ must not break the run
        r = f"<{type(value).__name__}>"
    if len(r) > limit:
        r = r[:limit] + "..."
    return r


def _format_args(args) -> str:
    """Plain-text rendering of an argument list (references shown by name)."""
    out = []
    for a in args or []:
        out.append(a["ref"] if _is_ref(a) else repr(a))
    return ", ".join(out)


def _normalize_action(name: str) -> str:
    """Normalize a TLA+ action label or Python method name for comparison.

    PascalCase/camelCase labels become snake_case and everything is
    lower-cased, so 'Send'/'send', 'OnAck'/'on_ack' and 'Take'/'take' match.
    """
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = s.replace("-", "_").replace(" ", "_").replace(".", "_")
    return s.lower()


_ACTION_LEAD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)")


def _public_attr_snapshot(obj, limit: int = 40) -> list[str]:
    """Public attributes of obj as 'name = repr' lines.

    The state evidence direct mode sends back to the model after the last
    executed step. Private names and callables are excluded (functions are
    noise; state is what the model needs); values are repr-limited like the
    step log. Harness-generated — never model-authored code.
    """
    out: list[str] = []
    try:
        names = sorted(n for n in dir(obj) if not n.startswith("_"))
    except BaseException:
        return out
    for name in names:
        if len(out) >= limit:
            break
        try:
            value = getattr(obj, name)
        except BaseException:
            continue
        if callable(value):
            continue
        out.append(f"{name} = {_short_repr(value)}")
    return out


def _extract_trace_actions(trace) -> list[str]:
    """The normalized action names of a TLC counterexample trace, in order.

    The initial-predicate state carries no action and is skipped; every other
    state contributes its leading action label ('Send(1) line ...' -> 'send').
    """
    actions: list[str] = []
    for s in trace or []:
        desc = getattr(s, "description", None)
        if desc is None and isinstance(s, dict):
            desc = s.get("description", "")
        desc = (desc or "").strip()
        if not desc or desc.lower().startswith("initial predicate"):
            continue
        m = _ACTION_LEAD_RE.match(desc)
        if m:
            actions.append(_normalize_action(m.group(1)))
    return actions


def _parse_source(source_path):
    try:
        return ast.parse(Path(source_path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return None


def _class_exists(tree, cls_name: str) -> bool:
    return any(
        isinstance(n, ast.ClassDef) and n.name == cls_name and _is_public_name(n.name)
        for n in tree.body
    )


def _class_methods(tree, cls_name: str) -> set[str]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            return {
                sub.name for sub in node.body
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _is_public_name(sub.name)
            }
    return set()


def _module_functions(tree) -> set[str]:
    return {
        n.name for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_public_name(n.name)
    }


def _format_trace(trace: list[TraceState]) -> str:
    if not trace:
        return "(no trace available)"
    lines = []
    for s in trace:
        vars_text = ", ".join(f"{k} = {v}" for k, v in s.vars.items())
        lines.append(f"State {s.number} ({s.description}): {vars_text}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The allowlisted check evaluator (harness code — the LLM never runs code)
# --------------------------------------------------------------------------

_ALLOWED_CHECK_CALLS = frozenset({"len", "set", "all", "any"})


def _apply_cmp(op, left, right):
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, ast.Lt):
        return left < right
    if isinstance(op, ast.LtE):
        return left <= right
    if isinstance(op, ast.Gt):
        return left > right
    if isinstance(op, ast.GtE):
        return left >= right
    if isinstance(op, ast.In):
        return left in right
    if isinstance(op, ast.NotIn):
        return left not in right
    if isinstance(op, ast.Is):
        return left is right
    if isinstance(op, ast.IsNot):
        return left is not right
    raise ValueError("unsupported comparison operator")


def _eval_node(node, env):
    """Evaluate one allowlisted AST node. Anything else raises ValueError."""
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env)
    if isinstance(node, ast.Constant):
        v = node.value
        if v is None or isinstance(v, (bool, int, float, str)):
            return v
        raise ValueError(f"unsupported literal: {type(v).__name__}")
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise ValueError(f"unknown name '{node.id}'")
        return env[node.id]
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise ValueError(f"attribute '{node.attr}' is not public")
        return getattr(_eval_node(node.value, env), node.attr)
    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Slice):
            raise ValueError("slice reads are not allowed; use an index")
        return _eval_node(node.value, env)[_eval_node(node.slice, env)]
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_node(comparator, env)
            if not _apply_cmp(op, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            acc = True
            for v in node.values:
                acc = _eval_node(v, env)
                if not acc:
                    return acc
            return acc
        acc = False
        for v in node.values:
            acc = _eval_node(v, env)
            if acc:
                return acc
        return acc
    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.USub):
            return -operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        raise ValueError("unsupported unary operator")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_CHECK_CALLS:
            fname = node.func.id if isinstance(node.func, ast.Name) else "an expression"
            raise ValueError(f"only len/set/all/any may be called (got {fname})")
        if node.keywords:
            raise ValueError("keyword arguments are not allowed in the check")
        args = [_eval_node(a, env) for a in node.args]
        return {"len": len, "set": set, "all": all, "any": any}[node.func.id](*args)
    if isinstance(node, ast.List):
        return [_eval_node(e, env) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(e, env) for e in node.elts)
    if isinstance(node, ast.Set):
        return {_eval_node(e, env) for e in node.elts}
    if isinstance(node, ast.Dict):
        out = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise ValueError("** unpacking is not allowed in the check")
            out[_eval_node(k, env)] = _eval_node(v, env)
        return out
    raise ValueError(f"unsupported expression in the check: {type(node).__name__}")


def eval_check(expr, env):
    """Parse and evaluate a check expression under the allowlist.

    ``env`` maps the bound names (``obj`` and any step-result names) to values.
    Raises ValueError for any disallowed syntax (assignment/walrus, other
    calls, private attributes, comprehensions, lambdas, ...) — the evaluator
    never falls back to ``eval``.
    """
    if not isinstance(expr, str):
        raise ValueError("check must be a string expression")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"check is not a valid expression: {exc}") from exc
    return _eval_node(tree.body, env)


def validate_check(expr, bound_names: set[str]) -> list[str]:
    """Structural validation of a check expression (problems, not exceptions).

    Mirrors :func:`eval_check`'s allowlist so a bad check is rejected before
    the plan ever runs, with feedback the LLM can act on.
    """
    problems: list[str] = []
    if not isinstance(expr, str) or not expr.strip():
        return ["check must be a non-empty string expression"]
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        return [f"check is not a valid expression: {exc}"]
    referenced: set[str] = set()

    def walk(node):
        if isinstance(node, ast.Expression):
            walk(node.body)
            return
        if isinstance(node, ast.Constant):
            v = node.value
            if not (v is None or isinstance(v, (bool, int, float, str))):
                problems.append(f"unsupported literal in check: {type(v).__name__}")
            return
        if isinstance(node, ast.Name):
            if node.id in bound_names:
                referenced.add(node.id)
            else:
                problems.append(
                    f"check references unknown name '{node.id}' "
                    "(only obj and step results may be referenced)"
                )
            return
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                problems.append(f"check reads non-public attribute '{node.attr}'")
            walk(node.value)
            return
        if isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice):
                problems.append("check uses a slice read; only index reads are allowed")
            walk(node.value)
            walk(node.slice)
            return
        if isinstance(node, ast.Compare):
            walk(node.left)
            for c in node.comparators:
                walk(c)
            return
        if isinstance(node, ast.BoolOp):
            for v in node.values:
                walk(v)
            return
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
                problems.append("unsupported unary operator in check")
            walk(node.operand)
            return
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_CHECK_CALLS:
                problems.append("check may only call len, set, all or any")
            if node.keywords:
                problems.append("check calls must not use keyword arguments")
            for a in node.args:
                walk(a)
            return
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for e in node.elts:
                walk(e)
            return
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if k is None:
                    problems.append("check must not use ** unpacking")
                else:
                    walk(k)
                walk(v)
            return
        problems.append(
            f"unsupported expression in check: {type(node).__name__} "
            "(no assignment, eval, comprehensions, lambdas or other calls)"
        )

    walk(tree)
    if not referenced:
        problems.append(
            "the check must reference obj or at least one step result "
            "(a constant check proves nothing)"
        )
    return problems


# --------------------------------------------------------------------------
# Plan validation
# --------------------------------------------------------------------------

def _validate_action_order(steps: list, trace, method_names: set[str] | None) -> list[str]:
    """The steps must follow the action order of the TLC counterexample trace.

    One step per traced action, in the same order. Where a traced action label
    corresponds to a public method of the target, the step's method must match
    it; a label with no method counterpart (e.g. TLC's enclosing 'Next', or a
    spec-local name) degrades to a step-count check at that position.
    """
    problems: list[str] = []
    actions = _extract_trace_actions(trace)
    step_methods = [
        s["method"] for s in steps
        if isinstance(s, dict) and isinstance(s.get("method"), str)
    ]
    if len(step_methods) != len(actions):
        problems.append(
            f"the plan has {len(step_methods)} step(s) but the TLC counterexample "
            f"trace has {len(actions)} action(s); the steps must follow the trace's "
            "action order one-to-one (add, remove, reorder or skip no action)"
        )
        return problems
    if method_names is None:
        return problems
    norm_methods = {_normalize_action(m) for m in method_names}
    for i, (m, a) in enumerate(zip(step_methods, actions)):
        if a in norm_methods and _normalize_action(m) != a:
            problems.append(
                f"step {i + 1} calls '{m}' but action {i + 1} of the TLC trace is "
                f"'{a}'; the steps must follow the trace's action order"
            )
    return problems


def validate_plan(plan, source_path, trace, *, check_trace_order: bool = True) -> list[str]:
    """Validate an LLM-returned plan against the module source and the trace.

    ``check_trace_order=False`` skips the trace-order rule (used by direct
    mode, where there is no TLC trace); every other rule stays as it is.
    """
    problems: list[str] = []
    if not isinstance(plan, dict):
        return ["the reply must be a JSON object with keys setup, steps and check"]
    extra = set(plan.keys()) - {"setup", "steps", "check"}
    if extra:
        problems.append(
            f"unexpected keys in the plan: {sorted(extra)} "
            "(only setup, steps and check are allowed)"
        )

    tree = _parse_source(source_path)
    setup = plan.get("setup")
    method_names: set[str] | None = None

    if setup is not None:
        if not isinstance(setup, dict):
            problems.append('setup must be an object like {"class": "Name", "args": [...]} (or omitted)')
        else:
            cls = setup.get("class")
            if not _is_public_name(cls):
                problems.append("setup.class must be a public class name of the module")
            elif tree is not None:
                if not _class_exists(tree, cls):
                    problems.append(f"setup.class '{cls}' is not a public class of the module")
                else:
                    method_names = _class_methods(tree, cls)
            args = setup.get("args", [])
            if not isinstance(args, list):
                problems.append("setup.args must be a list of literals")
            else:
                for j, a in enumerate(args):
                    if _is_ref(a):
                        problems.append(f"setup.args[{j}] must be a literal, not a step reference")
    elif tree is not None:
        method_names = _module_functions(tree)

    steps = plan.get("steps")
    if not isinstance(steps, list):
        problems.append("steps must be a list")
        steps = []
    result_names: set[str] = set()
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            problems.append(f'step {i + 1} must be an object like {{"method": ..., "args": [...]}}')
            continue
        method = step.get("method")
        if not _is_public_name(method):
            problems.append(f"step {i + 1}.method must be a public method name (no leading underscore)")
        elif method_names is not None and method not in method_names:
            problems.append(f"step {i + 1}: '{method}' is not a public method of the target")
        args = step.get("args", [])
        if not isinstance(args, list):
            problems.append(f"step {i + 1}.args must be a list")
        else:
            for j, a in enumerate(args):
                if _is_ref(a) and a["ref"] not in result_names:
                    problems.append(
                        f"step {i + 1}.args[{j}] references unknown step result '{a['ref']}'"
                    )
        rname = step.get("result")
        if rname is not None:
            if not _is_public_name(rname):
                problems.append(f"step {i + 1}.result must be a valid name")
            elif rname == "obj" or rname in result_names:
                problems.append(f"step {i + 1}.result name '{rname}' is reserved or duplicate")
            else:
                result_names.add(rname)

    problems.extend(validate_check(plan.get("check"), {"obj"} | result_names))
    if check_trace_order:
        problems.extend(_validate_action_order(steps, trace, method_names))
    return problems


def _normalize_plan(plan: dict) -> dict:
    """Canonicalize a validated plan for execution and storage."""
    setup = plan.get("setup")
    if setup is not None:
        setup = {"class": setup.get("class"), "args": list(setup.get("args") or [])}
    steps = [
        {
            "method": s.get("method"),
            "args": list(s.get("args") or []),
            "result": s.get("result"),
        }
        for s in (plan.get("steps") or [])
    ]
    return {"setup": setup, "steps": steps, "check": plan.get("check")}


def render_plan_text(plan: dict) -> str:
    """Plain-text rendering of a plan (setup / steps / check) for the report."""
    lines: list[str] = []
    setup = plan.get("setup")
    if setup:
        lines.append(f"setup: {setup.get('class')}({_format_args(setup.get('args'))})")
    else:
        lines.append("setup: (none — obj is the module itself)")
    lines.append("steps:")
    steps = plan.get("steps") or []
    if not steps:
        lines.append("  (no steps)")
    for i, s in enumerate(steps, 1):
        line = f"  {i}. {s.get('method')}({_format_args(s.get('args'))})"
        if s.get("result"):
            line += f"  -> {s['result']}"
        lines.append(line)
    lines.append(f"check: {plan.get('check')}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Plan execution (runs in the child process)
# --------------------------------------------------------------------------

def _load_target_module(source_path, import_name: str):
    """Load the ORIGINAL module under the harness-provided safe import name.

    The source directory is APPENDED (never prepended) to sys.path so the
    analyzed module's siblings stay importable without shadowing the stdlib
    or site-packages (review finding 6). Nothing is copied or modified.
    """
    source_dir = str(Path(source_path).resolve().parent)
    if source_dir not in sys.path:
        sys.path.append(source_dir)
    spec = importlib.util.spec_from_file_location(import_name, str(source_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {source_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[import_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _resolve_args(args, results: dict) -> list:
    resolved = []
    for a in args:
        if _is_ref(a):
            name = a["ref"]
            if name not in results:
                raise KeyError(f"unknown step result '{name}'")
            resolved.append(results[name])
        else:
            resolved.append(a)
    return resolved


def execute_plan(plan: dict, source_path, import_name: str) -> dict:
    """Execute a validated plan against the module. Runs in the child process.

    Never raises: returns a result dict. ``status`` is 'ok' only when EVERY
    step ran and the check evaluated; otherwise 'error' with a reason. The
    harness turns this into confirmed / unconfirmed / error.
    """
    result = {
        "status": "error",
        "error": None,
        "steps_completed": 0,
        "steps_total": len(plan.get("steps") or []),
        "check_value": None,
        "step_log": [],
        "public_attributes": [],
    }
    try:
        mod = _load_target_module(source_path, import_name)
    except BaseException as exc:  # never take the runner down with the module
        result["error"] = f"could not load the target module: {type(exc).__name__}: {exc}"
        return result

    setup = plan.get("setup")
    if setup:
        cls_name = setup.get("class")
        cls = getattr(mod, cls_name, None)
        if not isinstance(cls, type):
            result["error"] = f"setup class '{cls_name}' is not a public class of the module"
            return result
        try:
            obj = cls(*_resolve_args(setup.get("args") or [], {}))
        except BaseException as exc:
            result["error"] = f"instantiating {cls_name} failed: {type(exc).__name__}: {exc}"
            return result
    else:
        obj = mod

    def _fail(error: str) -> dict:
        # The snapshot is the state after the last completed step — the
        # concrete evidence direct mode sends back to the model.
        result["error"] = error
        result["public_attributes"] = _public_attr_snapshot(obj)
        return result

    results: dict = {}
    steps = plan.get("steps") or []
    for i, step in enumerate(steps):
        method = step.get("method")
        if not _is_public_name(method) or not hasattr(obj, method):
            return _fail(f"step {i + 1}: '{method}' is not a public method of the target")
        fn = getattr(obj, method)
        if not callable(fn):
            return _fail(f"step {i + 1}: '{method}' is not callable")
        try:
            args = _resolve_args(step.get("args") or [], results)
        except BaseException as exc:
            return _fail(f"step {i + 1}: {exc}")
        try:
            retval = fn(*args)
        except BaseException as exc:
            return _fail(f"step {i + 1} ({method}) raised: {type(exc).__name__}: {exc}")
        result["steps_completed"] = i + 1
        result["step_log"].append(
            f"{i + 1}. {method}({_format_args(step.get('args'))}) -> {_short_repr(retval)}"
        )
        rname = step.get("result")
        if rname:
            results[rname] = retval

    # Every step ran: the snapshot is the state after the last step (it also
    # covers a check-evaluation failure below).
    result["public_attributes"] = _public_attr_snapshot(obj)
    env = {"obj": obj}
    env.update(results)
    try:
        value = eval_check(plan.get("check"), env)
    except BaseException as exc:
        result["error"] = f"check evaluation failed: {type(exc).__name__}: {exc}"
        return result
    result["check_value"] = bool(value)
    result["status"] = "ok"
    return result


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are the reproduction stage of a bug finder. You do NOT write Python code.
You return ONE JSON object — a reproduction plan — that a harness executes for
you against the original module.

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
- The steps MUST follow the action order of the TLC counterexample trace: one
  step per traced action, in the same order. Do not add, remove, reorder or
  skip actions.

check:
- ONE boolean expression, evaluated by the harness over the PUBLIC attributes
  of `obj` and the step results. It must be true when the invariant HOLDS on
  the driven trace and false when the invariant is VIOLATED.
- Allowed: comparisons (== != < <= > >= in, not in, is, is not), boolean
  operators (and, or, not), the functions len, set, all, any, attribute reads
  (obj.attr), and index reads (obj.attr[0]).
- NOT allowed: any other function call, assignment, eval, comprehensions,
  lambdas, or reading private (underscore) attributes.
- The check must reference `obj` or at least one step result.

The harness runs every step and evaluates the check. A finding is CONFIRMED
only when every step ran and the check evaluated to false. You write no code;
return ONLY the JSON object.
"""


def _build_user_message(
    source_path: Path,
    numbered: str,
    invariant_name: str,
    invariant_description: str,
    trace: list[TraceState],
) -> str:
    return (
        f"Original module ({source_path.name}):\n\n{numbered}\n\n"
        f"Violated invariant: {invariant_name} - {invariant_description}\n\n"
        "Counterexample trace (TLC states, in order). State 1 is the initial\n"
        "predicate; every later state is one action, and your steps must follow\n"
        "those actions in that order:\n\n"
        f"{_format_trace(trace)}\n\n"
        "Return ONLY the JSON plan object (setup/steps/check). No code, no prose."
    )


def _build_feedback(problems: list[str]) -> str:
    return (
        "Your previous plan was rejected.\n\nProblems:\n"
        + "\n".join(f"- {p}" for p in problems)
        + "\n\nReturn ONLY the corrected JSON plan object."
    )


def build_repro_plan(
    client: LLMClient,
    source_path: str | Path,
    trace: list[TraceState],
    invariant_name: str,
    invariant_description: str,
    *,
    max_attempts: int = MAX_REPRO_ATTEMPTS,
) -> tuple[dict, int]:
    """LLM sub-stage: produce a validated reproduction plan for the trace.

    Returns ``(plan, attempts_used)``. Raises :class:`ReproError` when the
    plan never passes validation.
    """
    source_path = Path(source_path)
    source = source_path.read_text(encoding="utf-8")
    lines = source.splitlines()
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, start=1))
    messages: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": _build_user_message(
                source_path, numbered, invariant_name, invariant_description, trace
            ),
        },
    ]
    problems: list[str] = []
    for attempt in range(1, max_attempts + 1):
        reply = client.chat(messages, temperature=0.0, purpose="repro")
        try:
            payload = extract_json(reply)
        except LLMError as exc:
            problems = [f"reply was not valid JSON: {exc}"]
        else:
            if not isinstance(payload, dict):
                problems = ["reply must be a JSON object with keys setup, steps and check"]
            else:
                problems = validate_plan(payload, source_path, trace)
                if not problems:
                    return _normalize_plan(payload), attempt
        if attempt < max_attempts:
            messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {"role": "user", "content": _build_feedback(problems)},
            ]
    raise ReproError(problems, max_attempts)


# --------------------------------------------------------------------------
# Plan execution harness (parent side)
# --------------------------------------------------------------------------

# Names the harness itself owns in the repro workdir — a target module with
# one of these stems must not be registered under it.
_HARNESS_RESERVED_NAMES = frozenset({"conftest", "test_repro"})


def _module_import_name(source_path: Path) -> str:
    """The module name the harness loads the target under.

    The file stem is used when it is a safe import name: a valid identifier,
    not a keyword, not a stdlib module name (review finding 6: a module named
    types.py must not shadow the stdlib for the whole child process) and not a
    name the harness itself owns in the workdir. Otherwise a stable alias
    (``tracehound_target_<sanitized stem>``) is used: the harness loads the
    ORIGINAL file under that name, so the source is never copied, modified or
    shadowed.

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


# A FIXED harness template — not LLM code, not analyzed-module code. It reads
# the validated plan from plan.json, executes it via execute_plan (which loads
# the ORIGINAL module, calls only its public methods and evaluates the
# allowlisted check), and writes repro_result.json. The harness reads that
# file for the verdict; pytest's exit code is diagnostic only.
_TEST_TEMPLATE = '''\
"""tracehound reproduction runner — generated by the repro stage.

This is a FIXED harness template, not LLM code and not analyzed-module code.
The LLM supplies only the JSON plan in plan.json. This runner loads the
ORIGINAL module, executes the plan (instantiate, call public methods, evaluate
the allowlisted check) via tracehound.repro.execute_plan, and writes the
outcome to repro_result.json.
"""
import json
from pathlib import Path

from tracehound.repro import execute_plan

_SOURCE_PATH = __SOURCE_PATH__
_IMPORT_NAME = __IMPORT_NAME__


def test_repro_plan():
    workdir = Path(__file__).resolve().parent
    plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    result = execute_plan(plan, _SOURCE_PATH, _IMPORT_NAME)
    (workdir / "repro_result.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    # Sanity only: the runner always produces a result dict. The verdict is
    # read from repro_result.json by the harness, not from pytest's exit code.
    assert isinstance(result, dict) and result.get("status") in ("ok", "error")
'''


def _read_result(workdir: Path) -> dict | None:
    log = Path(workdir) / "repro_result.json"
    if not log.is_file():
        return None
    try:
        data = json.loads(log.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def run_repro_plan(
    plan: dict,
    source_path: str | Path,
    *,
    workdir: str | Path,
    timeout: float = DEFAULT_REPRO_TIMEOUT_S,
) -> tuple[dict | None, int | None, str, float]:
    """Execute a validated plan against the original source in a child process.

    Returns ``(result, exit, output, duration)`` where ``result`` is the parsed
    ``repro_result.json`` (None when the runner produced none).

    All paths are resolved to absolute before the subprocess starts: the child
    runs with cwd=workdir. A stale repro_result.json from an earlier run is
    removed so a verdict can never be inherited. The child gets the minimal
    allowlisted environment (review finding 2) and loads the ORIGINAL source
    file under the harness-provided import name (review finding 6).
    """
    workdir = Path(workdir).resolve()
    source_path = Path(source_path).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    import_name = _module_import_name(source_path)
    (workdir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    test_file = workdir / "test_repro.py"
    test_file.write_text(
        _TEST_TEMPLATE.replace("__SOURCE_PATH__", repr(str(source_path)))
        .replace("__IMPORT_NAME__", repr(import_name)),
        encoding="utf-8",
    )
    stale = workdir / "repro_result.json"
    if stale.exists():
        stale.unlink()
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
        exit_code: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        output = f"the reproduction runner exceeded its timeout of {timeout}s"
        exit_code = None
    duration = time.monotonic() - start
    return _read_result(workdir), exit_code, output, duration


def _classify_result(
    result: dict | None, exit_code: int | None, output: str
) -> tuple[str, bool, list[str]]:
    """Apply the confirmation rule to a plan execution.

    CONFIRMED requires that the harness ran every step (status 'ok') and the
    check evaluated to false. A check that evaluated to true is 'unconfirmed'.
    Anything that prevented a verdict — no result, an execution error, an
    unevaluated check — is 'error', never 'unconfirmed' (review finding 3).
    """
    if result is None:
        return "error", False, [
            "the reproduction runner produced no result "
            f"(runner exit code: {exit_code}); a run that produced no verdict is "
            "an error, never 'unconfirmed'"
        ]
    if result.get("status") != "ok":
        return "error", False, [
            str(result.get("error") or "the reproduction plan could not be executed")
        ]
    check_value = result.get("check_value")
    if check_value is None:
        return "error", False, ["the check expression was not evaluated"]
    if check_value is False:
        return "confirmed", True, []
    return "unconfirmed", False, []


# --- confirm-judge: an independent check of check fidelity -------------------
#
# A confirmed finding rests on a false CHECK, which is only sound when the
# check faithfully captures the cited requirement. The check is LLM-authored,
# so before a CONFIRMED is reported an INDEPENDENT LLM call judges whether
# the false check after exactly the executed steps proves the cited
# requirement was violated. This is the gate that closes the "wrong check
# expression" trust surface (module docstring): a check with an extra conjunct
# — false while the requirement still holds — is no longer confirmed on its
# own falsity.
#
# CONFIRMED requires the judge's EXPLICIT approval: rejection, failure,
# timeout or an unusable verdict all leave the finding unconfirmed with the
# reason. A confirmation that could not be independently judged is not a
# confirmation.
#
# The REQUIREMENT the judge receives is the text QUOTED FROM THE SOURCE (the
# verification's cited_text) — never the model-written invariant description,
# which is the model's own paraphrase. When the source cites no requirement
# text there is nothing to judge the check against: the finding is never
# confirmed (without a judge call).
#
# The judge's question is execution-aware: does the false check AFTER EXACTLY
# THE EXECUTED STEPS prove the cited requirement was violated? Alongside the
# cited text and the check it therefore receives the module-level constants
# (the values behind names like MAX_TRANSMISSIONS) and the steps the harness
# ran — without them a valid finding is rejected for lack of context (the
# judge cannot see, e.g., that only one message is involved).

_JUDGE_SYSTEM_PROMPT = """\
You are an independent verifier for a bug-finding tool. The tool reproduces a
violated invariant by running a plan against the original code and evaluating
one CHECK expression; it reports a finding CONFIRMED when the CHECK is false.

A confirmation is sound only when the false CHECK genuinely proves the cited
REQUIREMENT was violated. You are given:

- the REQUIREMENT — the requirement text quoted from the source (what the
  code must actually satisfy), never a paraphrase;
- MODULE CONSTANTS from the source — named bounds and their values (e.g.
  MAX_TRANSMISSIONS = 3), so a literal in the check can be resolved against
  the requirement;
- EXECUTED STEPS — exactly what the harness ran, in order, with their results;
- the CHECK expression (Python) that evaluated to FALSE after those steps.

Decide: does the false check after exactly these steps prove that the cited
requirement was violated? The check must capture the requirement in this
execution context. A check that could still be false while the requirement
holds does NOT prove the violation — e.g. it demands more than the requirement
imposes, or one of its conjuncts is unrelated to the requirement — and the
finding must NOT be confirmed on that check.

Judge ONLY this. Do not re-execute anything and do not demand more evidence
than the context you were given.

Reply with ONLY this JSON object:
  {"follows": true,  "reason": "<short explanation>"}
when the false check after exactly these steps proves the requirement was
violated, or
  {"follows": false, "reason": "<short explanation>"}
when it does not (the check demands more than the requirement, or could be
false while the requirement holds).
"""


def _module_constants(source_path) -> list[str]:
    """Module-level constant assignments, rendered as 'NAME = value' lines.

    Plain public UPPER_CASE module-level assignments (e.g.
    ``MAX_TRANSMISSIONS = 3``) — the named bounds a check's literals must be
    resolved against. Private names, mutable state, tuple unpacking and
    non-Name targets are excluded. An unreadable/unparseable source yields
    [] — the judge then sees '(none found)' and must still explicitly
    approve for a confirmation.
    """
    path = Path(source_path)
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, ValueError):
        return []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            if node.value is None:
                continue
            targets, value = [node.target], node.value
        else:
            continue
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        name = targets[0].id
        if not name.isidentifier() or name.startswith("_") or not name.isupper():
            continue
        segment = ast.get_source_segment(source, value)
        if segment is None:
            try:
                segment = ast.unparse(value)
            except Exception:  # a pathological expression must not break the run
                continue
        out.append(f"{name} = {' '.join(segment.split())}")
    return out


def _executed_steps_text(plan: dict, result: dict) -> str:
    """The steps exactly as the harness ran them (setup line + step log).

    The judge must see which calls, with which arguments, in which order and
    with what results — without this it cannot tell, e.g., that only one
    message is involved in the execution.
    """
    lines: list[str] = []
    setup = plan.get("setup") if isinstance(plan, dict) else None
    if setup:
        lines.append(f"setup: {setup.get('class')}({_format_args(setup.get('args'))})")
    lines.extend(str(s) for s in (result.get("step_log") or []))
    if not lines:
        return "(no steps executed)"
    return "\n".join(lines)


def _build_judge_user_message(
    invariant_name: str,
    cited_text: str,
    check: str,
    executed_steps: str,
    module_constants: list[str],
) -> str:
    constants_text = "\n".join(module_constants) if module_constants else "(none found)"
    return (
        f"REQUIREMENT ({invariant_name}, quoted from the source): {cited_text}\n\n"
        f"MODULE CONSTANTS (from the source):\n{constants_text}\n\n"
        f"EXECUTED STEPS (in order, against the original code):\n{executed_steps}\n\n"
        f"CHECK: {check}\n"
        "The check evaluated to FALSE after exactly these steps.\n\n"
        "Does the false check after exactly these steps prove that the cited "
        "REQUIREMENT was violated? A check that could be false while the "
        "requirement still holds does NOT prove it. Reply with ONLY the "
        'JSON object {"follows": true|false, "reason": "..."}.'
    )


def _judge_check_fidelity(
    client: LLMClient,
    invariant_name: str,
    cited_text: str,
    check: str,
    executed_steps: str,
    module_constants: list[str],
) -> tuple[bool, str | None]:
    """Independent LLM call: does the CHECK being false after exactly the
    executed steps prove the cited REQUIREMENT was violated? The REQUIREMENT
    is the text QUOTED FROM THE SOURCE (``cited_text``) — never the
    model-written invariant description. Alongside it the judge receives the
    module constants (the values behind names like MAX_TRANSMISSIONS) and the
    steps the harness ran, so a valid finding is not rejected for lack of
    execution context.

    Returns ``(follows, reason)``. A finding is confirmed ONLY on the judge's
    explicit ``follows: true`` approval. Every other outcome — the judge
    rejects the check, the call fails, times out, or the reply carries no
    usable verdict — returns ``(False, reason)`` so the caller reports the
    finding unconfirmed with that reason: a confirmation that could not be
    independently judged is not a confirmation.

    ``BudgetExceeded`` (the module time limit) is deliberately NOT caught:
    it is a hard stop that propagates to the pipeline, which reports the run
    as inconclusive.
    """
    messages = [
        {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": _build_judge_user_message(
                invariant_name, cited_text, check, executed_steps, module_constants
            ),
        },
    ]
    try:
        reply = client.chat(messages, temperature=0.0, purpose="confirm-judge")
    except LLMError as exc:
        # The judge could not run (endpoint failure, timeout, retries
        # exhausted): no approval was given -> not confirmed.
        detail = " ".join(str(exc).split())
        if len(detail) > 200:
            detail = detail[:200] + "..."
        return False, f"the confirm-judge could not run: {detail}"
    try:
        payload = extract_json(reply)
    except LLMError:
        return False, "the confirm-judge returned an unparseable answer"
    if not isinstance(payload, dict):
        return False, "the confirm-judge returned an unparseable answer"
    follows = payload.get("follows")
    # A JSON boolean is the norm; tolerate the string forms a model may emit.
    if follows is True or (
        isinstance(follows, str) and follows.strip().lower() in {"true", "yes"}
    ):
        return True, None
    if follows is False or (
        isinstance(follows, str) and follows.strip().lower() in {"false", "no"}
    ):
        reason = payload.get("reason")
        reason = str(reason).strip() if reason is not None else ""
        return False, reason or "the check demands more than the cited requirement"
    return False, "the confirm-judge returned no usable verdict"


def reproduce(
    client: LLMClient,
    source_path: str | Path,
    trace: list[TraceState],
    invariant_name: str,
    invariant_description: str,
    *,
    cited_text: str,
    workdir: str | Path,
    max_attempts: int = MAX_REPRO_ATTEMPTS,
    timeout: float = DEFAULT_REPRO_TIMEOUT_S,
) -> ReproResult:
    """Full repro stage: build the plan, run it against the original code,
    and apply the confirmation rule.

    ``invariant_description`` is the model-written description — it drives
    plan construction only. ``cited_text`` is the requirement text QUOTED
    FROM THE SOURCE (the verification's cited_text): it is the REQUIREMENT
    the confirm-judge judges the check against, and when nothing is cited
    from the source the finding is never confirmed (there is nothing to
    judge the check against).
    """
    start = time.monotonic()
    if not pytest_available():
        return ReproResult(
            plan=None,
            plan_text="",
            status="error",
            attempts=0,
            problems=[
                "pytest is not installed/importable in this environment; the "
                "reproduction runner could not run. A run where the plan never "
                "executed is an error, never 'unconfirmed'."
            ],
            duration_s=time.monotonic() - start,
        )
    try:
        plan, attempts_used = build_repro_plan(
            client,
            source_path,
            trace,
            invariant_name,
            invariant_description,
            max_attempts=max_attempts,
        )
    except ReproError as exc:
        return ReproResult(
            plan=None,
            plan_text="",
            status="error",
            attempts=exc.attempts,
            problems=exc.problems,
            duration_s=time.monotonic() - start,
        )
    plan_text = render_plan_text(plan)
    result, exit_code, output, duration = run_repro_plan(
        plan, source_path, workdir=workdir, timeout=timeout
    )
    status, confirmed, problems = _classify_result(result, exit_code, output)
    # A confirmed finding rests on a false check; before reporting it, an
    # independent LLM call judges whether the false check AFTER EXACTLY THE
    # EXECUTED STEPS proves the cited requirement was violated. The
    # REQUIREMENT is the text QUOTED FROM THE SOURCE (cited_text) — never the
    # model-written description; the judge also receives the module constants
    # and the executed steps as execution context. CONFIRMED requires the
    # judge's EXPLICIT approval: if the check demands more than the
    # requirement, or the judge call fails, times out, or returns no usable
    # verdict, the finding is unconfirmed with the reason (this verdict
    # change is intended). With nothing cited from the source there is
    # nothing to judge the check against: never confirmed, no judge call.
    if status == "confirmed":
        cited = cited_text.strip()
        if not cited:
            status = "unconfirmed"
            confirmed = False
            problems = [
                "the verification cites no requirement text from the source, "
                "so the check cannot be judged against the requirement — "
                "CONFIRMED requires the judge's explicit approval"
            ]
        else:
            follows, reason = _judge_check_fidelity(
                client,
                invariant_name,
                cited,
                str(plan.get("check") or ""),
                _executed_steps_text(plan, result or {}),
                _module_constants(source_path),
            )
            if not follows:
                status = "unconfirmed"
                confirmed = False
                problems = [reason]
    result = result or {}
    return ReproResult(
        plan=plan,
        plan_text=plan_text,
        status=status,
        confirmed=confirmed,
        attempts=attempts_used,
        problems=problems,
        duration_s=time.monotonic() - start,
        check_value=result.get("check_value"),
        step_log=[str(s) for s in result.get("step_log", [])],
        exec_exit=exit_code,
        exec_output=output,
    )