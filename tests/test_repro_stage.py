"""Tests for the reproduction stage (counterexample trace -> pytest on real code).

Uses the mock LLM server for test generation and REAL pytest runs against
real (buggy / fixed) Python modules in tmp dirs.
"""

from __future__ import annotations

import json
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

WRONG_IMPORT_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro():\n"
    "    retry_counter.reset()\n"
    "    retry_counter.nonexistent_function()\n"
    '    raise AssertionError("INVARIANT VIOLATED: success_bound - never reached")\n'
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
    exit_code, output, _ = run_repro_test(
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
    assert _classify_repro(1, marker_out, "inv_a") == ("confirmed", True, [])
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
