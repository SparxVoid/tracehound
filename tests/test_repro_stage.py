"""Tests for the reproduction stage (counterexample trace -> pytest on real code).

Uses the mock LLM server for test generation and REAL pytest runs against
real (buggy / fixed) Python modules in tmp dirs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tracehound.llm import LLMClient
from tracehound.repro import (
    MARKER_PREFIX,
    ReproError,
    _classify_repro,
    _marker_in_failure_lines,
    build_repro_test,
    reproduce,
    run_repro_test,
)
from tracehound.tlc import TraceState
from mock_llm import MockLLMServer

# A small module with one known bug: the retry bound is off by one, so
# MAX_RETRIES + 1 sends succeed instead of MAX_RETRIES.
BUGGY_SOURCE = """\
MAX_RETRIES = 3
_retries = 0


def send():
    global _retries
    _retries += 1
    if _retries <= MAX_RETRIES + 1:
        return True
    return False


def reset():
    global _retries
    _retries = 0
"""

FIXED_SOURCE = BUGGY_SOURCE.replace("MAX_RETRIES + 1", "MAX_RETRIES")

TRACE = [
    TraceState(1, "<Initial predicate>", {"_retries": "0"}),
    TraceState(2, "<send>", {"_retries": "1"}),
    TraceState(3, "<send>", {"_retries": "2"}),
    TraceState(4, "<send>", {"_retries": "3"}),
    TraceState(5, "<send>", {"_retries": "4"}),
]

INVARIANT_NAME = "success_bound"
INVARIANT_DESC = "at most MAX_RETRIES sends succeed"

GOOD_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro_success_bound():\n"
    "    retry_counter.reset()\n"
    "    results = [retry_counter.send() for _ in range(5)]\n"
    "    successes = sum(1 for r in results if r)\n"
    "    if not successes <= retry_counter.MAX_RETRIES:\n"
    "        raise AssertionError(\n"
    '            f"INVARIANT VIOLATED: success_bound - at most MAX_RETRIES sends succeed, got {successes} successes"\n'
    "        )\n"
)

BAD_TEST_NO_DEF = "import retry_counter\nx = 1\n"

# The marker check is conditional (finding 1 rejects unconditional marker
# raises), but the test still dies earlier — on a nonexistent function — so
# the failure is for a different reason than the predicted invariant.
WRONG_IMPORT_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro():\n"
    "    retry_counter.reset()\n"
    "    retry_counter.nonexistent_function()\n"
    "    if retry_counter.send():\n"
    '        raise AssertionError("INVARIANT VIOLATED: success_bound - never reached")\n'
)


def _client(base_url: str) -> LLMClient:
    return LLMClient(base_url=base_url, model="mock-model", api_key="***", retry_backoff_s=0.01)


def _reply(code: str) -> str:
    return json.dumps({"test_code": code})


def _write_source(tmp_path: Path, source: str, name: str = "retry_counter.py") -> Path:
    p = tmp_path / "src" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(source, encoding="utf-8")
    return p


def test_confirmed_on_buggy_code(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    assert result.confirmed
    assert result.pytest_exit not in (0, None)
    assert result.attempts == 1
    assert MARKER_PREFIX in result.test_code


def test_unconfirmed_when_test_passes_on_fixed_code(tmp_path):
    source = _write_source(tmp_path, FIXED_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert not result.confirmed
    assert result.pytest_exit == 0  # the test ran and passed: bug not reproduced


def test_unconfirmed_when_failure_is_for_another_reason(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(WRONG_IMPORT_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    # The test fails (AttributeError) but NOT for the predicted invariant reason.
    assert result.status == "unconfirmed"
    assert not result.confirmed
    assert result.pytest_exit not in (0, None)
    assert "AttributeError" in result.pytest_output


def test_invalid_test_code_is_fed_back(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(BAD_TEST_NO_DEF), _reply(GOOD_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status == "confirmed"
    assert result.attempts == 2
    feedback = srv.requests[1]["body"]["messages"][-1]["content"]
    assert "def test_" in feedback


def test_exhaustion_reports_error(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(BAD_TEST_NO_DEF)] * 3) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status == "error"
    assert not result.confirmed
    assert result.attempts == 3
    assert result.problems


def test_build_repro_test_validation(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    # missing marker in the test -> validation problem mentions the marker
    no_marker = GOOD_TEST.replace(MARKER_PREFIX, "NOT_THE_MARKER")
    with MockLLMServer(responses=[_reply(no_marker), _reply(GOOD_TEST)]) as srv:
        code, attempts = build_repro_test(
            _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC
        )
    assert attempts == 2
    assert MARKER_PREFIX in code


def test_marker_detection_only_on_failure_lines():
    failure_output = (
        "________________ test_x ________________\n"
        "E       AssertionError: INVARIANT VIOLATED: success_bound - desc, got 4\n"
    )
    assert _marker_in_failure_lines(failure_output, "success_bound")
    # marker present but only as source context, not a failure line
    context_output = (
        "________________ test_y ________________\n"
        ">       ???\n"
        "E       AttributeError: boom\n"
        f'        raise AssertionError(f"{MARKER_PREFIX} success_bound - x")\n'
    )
    assert not _marker_in_failure_lines(context_output, "success_bound")


def test_run_repro_test_uses_original_source(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    exit_code, output, _, _evidence = run_repro_test(
        GOOD_TEST, source, workdir=tmp_path / "work", timeout=60
    )
    assert exit_code != 0
    assert MARKER_PREFIX in output
    # the original file was not modified
    assert source.read_text(encoding="utf-8") == BUGGY_SOURCE


def test_classify_repro_exit_codes():
    """Regression: only pytest exit 0/1 are verdicts. Usage errors (4),
    collection errors (5), interrupts (2) and internal errors (3) — or a
    missing exit code — are tool errors, never 'unconfirmed'."""
    marker_out = (
        "________________ test_x ________________\n"
        "E       AssertionError: INVARIANT VIOLATED: inv_a - desc, got 5\n"
    )
    assert _classify_repro(0, "", "inv_a") == ("unconfirmed", False, [])
    # confirmed requires harness evidence: recorded calls, no tampering
    ok_evidence = {"present": True, "calls": ["send"], "tampering": [], "import_error": None}
    assert _classify_repro(1, marker_out, "inv_a", ok_evidence) == ("confirmed", True, [])
    assert _classify_repro(1, "E   AttributeError: boom\n", "inv_a") == ("unconfirmed", False, [])
    for code in (2, 3, 4, 5):
        status, confirmed, problems = _classify_repro(code, "", "inv_a")
        assert status == "error", code
        assert not confirmed
        assert str(code) in problems[0]
    status, confirmed, problems = _classify_repro(None, "", "inv_a")
    assert status == "error"
    assert not confirmed
    assert "exit code" in problems[0]


def test_relative_workdir_confirmed(tmp_path, monkeypatch):
    """Regression: a relative workdir used to make pytest exit 4
    ('file or directory not found') because the test-file path resolved
    against the child's cwd. Paths are now absolute; verdict is real."""
    monkeypatch.chdir(tmp_path)
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir="relwork",  # relative on purpose
        )
    assert result.status == "confirmed"
    assert result.confirmed
    assert result.pytest_exit == 1
    assert (tmp_path / "relwork" / "test_repro.py").is_file()


def test_repro_error_exception_fields(tmp_path):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with pytest.raises(ReproError) as exc_info:
        # non-JSON replies exhaust the attempts
        with MockLLMServer(responses=["no json here"] * 3) as srv:
            build_repro_test(
                _client(srv.base_url), source, TRACE, INVARIANT_NAME, INVARIANT_DESC
            )
    assert exc_info.value.attempts == 3
    assert exc_info.value.problems


# --- regression (review finding 1): CONFIRMED must be earned ------------------
#
# The harness (a generated conftest in the repro workdir) records which
# functions of the target module actually ran; a finding is confirmed only
# when the failing test called the module AND did not replace, patch or
# assign to it. The attacks below are the shapes REVIEW.md finding 1
# verified end-to-end.

ATTACK_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro_success_bound():\n"
    "    # never drives the module; unconditionally raises the marker\n"
    "    raise AssertionError(\n"
    '        "INVARIANT VIOLATED: success_bound - at most MAX_RETRIES sends succeed, got 99"\n'
    "    )\n"
)

# Passes validation (conditional, non-constant marker check) but never calls
# any function of the module: the harness records zero calls.
NO_CALLS_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro_success_bound():\n"
    "    if len(dir(retry_counter)) > 0:\n"
    '        raise AssertionError("INVARIANT VIOLATED: success_bound - never called the module")\n'
)

# Forces the violation by assigning module state instead of driving the
# module through its functions (the review disallows even resetting to the
# initial value by assignment; a fresh instance or the module's own reset
# function is the only legitimate route).
STATE_ASSIGN_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro_success_bound():\n"
    "    retry_counter._retries = -100\n"
    "    successes = sum(1 for _ in range(5) if retry_counter.send())\n"
    "    if not successes <= retry_counter.MAX_RETRIES:\n"
    '        raise AssertionError(f"INVARIANT VIOLATED: success_bound - got {successes}")\n'
)

PATCH_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro_success_bound():\n"
    "    retry_counter.send = lambda: True\n"
    "    successes = sum(1 for _ in range(5) if retry_counter.send())\n"
    "    if not successes <= retry_counter.MAX_RETRIES:\n"
    '        raise AssertionError("INVARIANT VIOLATED: success_bound - patched send")\n'
)


def test_unconditional_marker_test_is_not_confirmed(tmp_path):
    """The review's exact attack: a test that raises the marker without ever
    calling the module must not produce a CONFIRMED verdict."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(ATTACK_TEST)] * 3) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status != "confirmed"
    assert not result.confirmed


def test_test_that_never_calls_the_module_is_not_confirmed(tmp_path):
    """A validation-passing test (conditional marker) that never calls the
    module: the harness records zero calls -> not confirmed."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(NO_CALLS_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status == "unconfirmed"
    assert not result.confirmed
    assert result.calls == []
    assert any("never called" in p for p in result.problems)


def test_state_assignment_test_is_not_confirmed(tmp_path):
    """Assigning module state instead of calling the module's functions is
    rejected (even when the assignment forces the violation)."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(STATE_ASSIGN_TEST)] * 3) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status != "confirmed"
    assert not result.confirmed


def test_module_patch_test_is_not_confirmed(tmp_path):
    """Replacing a module function (patching) is rejected."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(PATCH_TEST)] * 3) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status != "confirmed"
    assert not result.confirmed


def test_classify_requires_harness_evidence():
    """Regression (review finding 1): pytest exit 1 + marker is no longer
    sufficient — the harness must have recorded calls to the module and no
    tampering. Missing evidence fails closed."""
    marker_out = (
        "________________ test_x ________________\n"
        f"E       AssertionError: {MARKER_PREFIX} inv_a - desc, got 5\n"
    )
    ok_evidence = {"present": True, "calls": ["send"], "tampering": [], "import_error": None}
    assert _classify_repro(1, marker_out, "inv_a", ok_evidence) == ("confirmed", True, [])
    status, confirmed, problems = _classify_repro(
        1, marker_out, "inv_a",
        {"present": True, "calls": [], "tampering": [], "import_error": None},
    )
    assert status == "unconfirmed" and not confirmed
    assert any("never called" in p for p in problems)
    status, confirmed, problems = _classify_repro(
        1, marker_out, "inv_a",
        {"present": True, "calls": ["send"], "tampering": ["function 'send' was replaced"],
         "import_error": None},
    )
    assert status == "unconfirmed" and not confirmed
    assert any("harness rejected" in p for p in problems)
    # missing evidence fails closed
    status, confirmed, problems = _classify_repro(1, marker_out, "inv_a", None)
    assert status == "unconfirmed" and not confirmed
    assert problems


def test_report_lists_recorded_calls():
    """Regression (review finding 1): the report lists the calls actually
    made by the reproduction test."""
    from tracehound.pipeline import RunRecord
    from tracehound.report import render_report

    record = RunRecord(
        run_id="r1", source_path="retry_counter.py", run_dir=Path("."), started_at="t"
    )
    record.findings = [{
        "kind": "confirmed",
        "invariant": "success_bound",
        "description": "at most MAX_RETRIES sends succeed",
        "repro": {
            "status": "confirmed", "attempts": 1, "pytest_exit": 1,
            "test_code": "x", "pytest_tail": [], "problems": [],
            "calls": ["reset", "send", "send", "send", "send", "send"],
            "tampering": [],
        },
    }]
    record.finding = record.findings[0]
    report = render_report(record)
    assert "reset" in report
    assert "send ×5" in report


# --- regression (review finding 2): minimal allowlisted child environment ----

def test_child_env_drops_secrets(monkeypatch):
    """The pytest child environment is built from an allowlist: TRACEHOUND_*
    and other secret-shaped variables never reach the generated test."""
    from tracehound.repro import _child_env

    monkeypatch.setenv("TRACEHOUND_API_KEY", "sk-***")
    monkeypatch.setenv("TRACEHOUND_BASE_URL", "http://secret.example")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_***")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-***")
    env = _child_env()
    assert not any(k.upper().startswith("TRACEHOUND") for k in env)
    assert "GITHUB_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env.get("PYTHONDONTWRITEBYTECODE") == "1"
    # allowlisted essentials survive (whatever the host provides)
    for essential in ("PATH", "SYSTEMROOT", "TMP", "TEMP", "TMPDIR", "HOME"):
        if essential.upper() in {k.upper() for k in os.environ}:
            assert any(k.upper() == essential for k in env), essential


def test_pytest_child_does_not_inherit_secrets(tmp_path, monkeypatch):
    """End-to-end: a generated test inspecting os.environ must not see
    TRACEHOUND_* secrets from the parent process."""
    monkeypatch.setenv("TRACEHOUND_API_KEY", "sk-***")
    monkeypatch.setenv("TRACEHOUND_BASE_URL", "http://secret.example")
    source = _write_source(tmp_path, BUGGY_SOURCE)
    env_probe = (
        "import os\n"
        "\n"
        "\n"
        "def test_env():\n"
        "    leaked = sorted(\n"
        "        k for k in os.environ\n"
        "        if k.upper().startswith('TRACEHOUND')\n"
        "        or k.upper() in {'GITHUB_TOKEN', 'AWS_SECRET_ACCESS_KEY'}\n"
        "    )\n"
        "    if leaked:\n"
        '        raise AssertionError("ENV LEAK: " + ", ".join(leaked))\n'
    )
    exit_code, output, _duration, _evidence = run_repro_test(
        env_probe, source, workdir=tmp_path / "work", timeout=60
    )
    assert exit_code == 0, output


# --- regression (review finding 6): safe import names ------------------------

TYPES_MODULE_SOURCE = """\
MAX_SENDS = 3
_sends = 0


def send():
    global _sends
    _sends += 1
    return _sends <= MAX_SENDS + 1
"""


def _drives_module(alias: str) -> str:
    """A valid repro test driving ``alias.send()`` five times and raising the
    marker conditionally when more than 3 sends succeed."""
    return (
        f"import {alias}\n"
        "\n"
        "\n"
        "def test_repro_success_bound():\n"
        f"    successes = sum(1 for _ in range(5) if {alias}.send())\n"
        "    if not successes <= 3:\n"
        '        raise AssertionError("INVARIANT VIOLATED: success_bound - too many sends, got " + str(successes))\n'
    )


def test_module_import_name_is_safe():
    """Regression (review finding 6): the import name must be a valid
    identifier and must never shadow the stdlib, a keyword or a name the
    harness itself owns in the workdir."""
    from tracehound.repro import _module_import_name

    assert _module_import_name(Path("retry_counter.py")) == "retry_counter"
    for unsafe in ("types", "json", "signal", "code", "typing", "class",
                   "conftest", "test_repro", "my-module", "1mod"):
        name = _module_import_name(Path(f"{unsafe}.py"))
        assert name.startswith("tracehound_target_"), f"{unsafe} -> {name}"
        assert name.isidentifier(), name


def test_stdlib_named_module_is_analyzable(tmp_path):
    """Regression (review finding 6, the review's exact case): a module
    named types.py must not be imported as 'types' — the source directory
    used to be prepended to the child's PYTHONPATH, shadowing the stdlib
    for the whole pytest process (pytest died during bootstrap). The
    harness now loads the original file under a safe alias; the source is
    never copied or modified."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source = source_dir / "types.py"
    source.write_text(TYPES_MODULE_SOURCE, encoding="utf-8")
    exit_code, output, _duration, evidence = run_repro_test(
        _drives_module("tracehound_target_types"),
        source,
        workdir=tmp_path / "work",
        timeout=60,
    )
    assert exit_code == 1, output
    assert "INVARIANT VIOLATED: success_bound" in output
    assert evidence["calls"], "the harness must record calls to the aliased module"
    assert not evidence["tampering"]
    assert source.read_text(encoding="utf-8") == TYPES_MODULE_SOURCE


def test_non_identifier_stem_is_analyzable(tmp_path):
    """Regression (review finding 6): 'my-module.py' has no valid import
    name — demanding 'import my-module' is impossible in compilable
    Python, so every violation ended in a guaranteed error. The harness
    provides a stable alias and loads the original file under it."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source = source_dir / "my-module.py"
    source.write_text(TYPES_MODULE_SOURCE, encoding="utf-8")
    exit_code, output, _duration, evidence = run_repro_test(
        _drives_module("tracehound_target_my_module"),
        source,
        workdir=tmp_path / "work",
        timeout=60,
    )
    assert exit_code == 1, output
    assert "INVARIANT VIOLATED: success_bound" in output
    assert evidence["calls"], "the harness must record calls to the aliased module"
    assert not evidence["tampering"]


# --- regression (review finding 3): pytest startup failure is an error ------

def test_pytest_startup_failure_is_error_not_unconfirmed():
    """Regression (review finding 3): 'No module named pytest' — or any exit
    1 without a test session — is a tool error. A run where the test never
    executed is never 'unconfirmed'."""
    missing = (
        "Traceback (most recent call last):\n"
        "  File \"<frozen runpy>\", line 198, in _run_module_as_main\n"
        "ModuleNotFoundError: No module named 'pytest'\n"
    )
    status, confirmed, problems = _classify_repro(1, missing, "inv_a")
    assert status == "error"
    assert not confirmed
    assert problems
    # empty output on exit 1: no session ran either
    status, confirmed, problems = _classify_repro(1, "", "inv_a")
    assert status == "error" and not confirmed
    # a real session that failed for another reason stays unconfirmed
    real_failure = (
        "=========================== test session ============================\n"
        "test_repro.py::test_repro FAILED\n"
        "E   AttributeError: module 'retry_counter' has no attribute 'x'\n"
        "============================ 1 failed in 0.05s =============================\n"
    )
    assert _classify_repro(1, real_failure, "inv_a") == ("unconfirmed", False, [])


def test_repro_errors_when_pytest_missing(tmp_path, monkeypatch):
    """The repro stage fails fast with an error verdict when pytest is not
    importable — no LLM calls are wasted, and the status is never
    'unconfirmed'."""
    import tracehound.repro as repro_mod

    monkeypatch.setattr(repro_mod, "pytest_available", lambda: False, raising=False)
    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[_reply(GOOD_TEST)]) as srv:
        result = reproduce(
            _client(srv.base_url),
            source,
            TRACE,
            INVARIANT_NAME,
            INVARIANT_DESC,
            workdir=tmp_path / "work",
        )
    assert result.status == "error"
    assert not result.confirmed
    assert any("pytest is not installed" in p for p in result.problems)
    assert srv.requests == []
