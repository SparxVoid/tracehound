"""Integration tests: run the real TLC (java + tla2tools.jar) end to end.

These tests invoke the actual toolchain — no mocks. They are the evidence
behind the "verified" status of milestone 2 in PROGRESS.md.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tracehound.tlc import cleanup_tlc_artifacts, resolve_jar, run_tlc

REPO_ROOT = Path(__file__).resolve().parents[1]
JAR = REPO_ROOT / "tools" / "tla2tools.jar"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "tlc"


def _prepare(tmp_path: Path, module: str) -> Path:
    """Copy one fixture spec (module.tla [+ module.cfg]) into tmp_path."""
    for suffix in (".tla", ".cfg"):
        src = FIXTURES / f"{module}{suffix}"
        if src.is_file():
            shutil.copy(src, tmp_path / f"{module}{suffix}")
    return tmp_path


def test_jar_is_vendored():
    assert JAR.is_file(), "tools/tla2tools.jar must be vendored in the repo"


def test_toy_passes(tmp_path):
    _prepare(tmp_path, "Toy")
    result = run_tlc(tmp_path, "Toy", jar=JAR, workdir=tmp_path)
    assert result.status == "pass", result.output[-2000:]
    assert result.exit_code == 0
    assert result.ok


def test_badtoy_violation_with_trace(tmp_path):
    _prepare(tmp_path, "BadToy")
    result = run_tlc(tmp_path, "BadToy", jar=JAR, workdir=tmp_path)
    assert result.status == "violation", result.output[-2000:]
    assert result.exit_code == 12
    assert result.invariant == "Inv"
    assert [s.vars["x"] for s in result.trace] == ["0", "1", "2", "3"]


def test_broken_spec_is_error(tmp_path):
    _prepare(tmp_path, "Broken")
    result = run_tlc(tmp_path, "Broken", jar=JAR, workdir=tmp_path)
    assert result.status == "error"
    assert result.exit_code == 150
    assert any("Parsing or semantic analysis failed" in e for e in result.errors)


def test_missing_cfg_is_error(tmp_path):
    _prepare(tmp_path, "NoCfg")
    result = run_tlc(tmp_path, "NoCfg", jar=JAR, workdir=tmp_path)
    assert result.status == "error"
    assert result.exit_code == 151


def test_timeout_is_reported(tmp_path):
    # Infinite.tla has an unbounded state space; TLC cannot finish.
    _prepare(tmp_path, "Infinite")
    result = run_tlc(tmp_path, "Infinite", jar=JAR, workdir=tmp_path, timeout=5)
    assert result.status == "timeout"
    assert result.duration_s >= 4.5


def test_missing_java_is_error_not_crash(tmp_path):
    _prepare(tmp_path, "Toy")
    result = run_tlc(
        tmp_path, "Toy", jar=JAR, java="tracehound-no-such-java", workdir=tmp_path
    )
    assert result.status == "error"
    assert any("java executable not found" in e for e in result.errors)


def test_artifacts_land_in_workdir_and_cleanup(tmp_path):
    spec_dir = tmp_path / "spec"
    work_dir = tmp_path / "work"
    spec_dir.mkdir()
    work_dir.mkdir()
    _prepare(spec_dir, "BadToy")
    result = run_tlc(spec_dir, "BadToy", jar=JAR, workdir=work_dir)
    assert result.status == "violation"
    # TLC left artifacts in the workdir, not in the spec dir
    ttrace_tla = list(work_dir.glob("*_TTrace_*.tla"))
    assert ttrace_tla, "expected a TTrace .tla artifact in the workdir"
    assert not list(spec_dir.glob("*_TTrace_*"))
    removed = cleanup_tlc_artifacts(work_dir)
    assert removed, "cleanup should remove at least the binary trace/state dir"
    # the .tla trace (useful evidence) is kept
    assert ttrace_tla[0].is_file()
    assert not (work_dir / "states").exists()


def test_resolve_jar_priority(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # so the cwd fallback cannot find the repo jar
    fake = tmp_path / "fake.jar"
    fake.write_bytes(b"")
    monkeypatch.setenv("TRACEHOUND_JAR", str(tmp_path / "env.jar"))
    assert resolve_jar(fake) == fake  # explicit argument wins
    fake2 = tmp_path / "env.jar"
    fake2.write_bytes(b"")
    assert resolve_jar() == fake2  # env var next
    monkeypatch.delenv("TRACEHOUND_JAR")
    with pytest.raises(FileNotFoundError, match="tla2tools.jar not found"):
        resolve_jar(tmp_path / "missing.jar")


def test_multivariable_violation_real_tlc(tmp_path):
    """Regression (real TLC): multi-variable counterexample traces must
    carry every variable's value, not just the first one."""
    _prepare(tmp_path, "MultiToy")
    result = run_tlc(tmp_path, "MultiToy", jar=JAR, workdir=tmp_path)
    assert result.status == "violation"
    assert result.invariant == "Inv"
    assert len(result.trace) == 4
    for state in result.trace:
        assert set(state.vars) == {"x", "y"}, state.vars
    assert result.trace[-1].vars == {"x": "3", "y": "0"}


def test_terminal_state_passes_with_deadlock_check_disabled(tmp_path):
    """A Python object legitimately reaches terminal states (e.g. a
    cancelled order where no further call changes state): this spec has a
    reachable terminal state and a holding invariant. run_tlc disables
    TLC's deadlock checking ('-deadlock', verified against
    tla2tools.jar: 'When -deadlock is specified, DO NOT CHECK FOR
    DEADLOCK'), so TLC must report a pass — not 'Error: Deadlock
    reached', which would waste spec attempts."""
    _prepare(tmp_path, "Terminal")
    result = run_tlc(tmp_path, "Terminal", jar=JAR, workdir=tmp_path)
    assert result.status == "pass", result.output[-2000:]
    assert "Deadlock" not in result.output


def test_terminal_state_with_violated_invariant_still_reports(tmp_path):
    """Disabling deadlock checking must not hide violations: the same
    terminal-state spec with a violated invariant still reports the
    violation with its counterexample trace."""
    _prepare(tmp_path, "TerminalViolating")
    result = run_tlc(tmp_path, "TerminalViolating", jar=JAR, workdir=tmp_path)
    assert result.status == "violation", result.output[-2000:]
    assert result.exit_code == 12
    assert result.invariant == "Inv"
    assert result.trace  # the counterexample trace is still parsed


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
