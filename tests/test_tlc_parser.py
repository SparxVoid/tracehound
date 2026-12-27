"""Unit tests for the TLC output parser (tracehound.tlc).

The recorded outputs in tests/fixtures/tlc_output/ were produced by real TLC
runs (TLC2 Version 2026.12.26.220436) on the fixtures in tests/fixtures/tlc/;
see PROGRESS.md, milestone 2, for the recording commands.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tracehound.tlc import PASS_MARKER, parse_coverage, parse_tlc_output

FIXTURES = Path(__file__).parent / "fixtures" / "tlc_output"


def _recorded(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


def test_toy_pass_recorded_output():
    result = parse_tlc_output(_recorded("toy_pass.txt"), 0)
    assert result.status == "pass"
    assert result.exit_code == 0
    assert result.ok
    assert result.invariant is None
    assert result.trace == []


def test_badtoy_violation_recorded_output():
    result = parse_tlc_output(_recorded("badtoy_violation.txt"), 12)
    assert result.status == "violation"
    assert not result.ok
    assert result.invariant == "Inv"
    assert len(result.trace) == 4
    first, last = result.trace[0], result.trace[-1]
    assert first.number == 1
    assert first.description == "Initial predicate"
    assert first.vars == {"x": "0"}
    assert last.number == 4
    assert "Next line 5" in last.description
    assert last.vars == {"x": "3"}
    # every intermediate state was captured with its variable values
    assert [s.vars["x"] for s in result.trace] == ["0", "1", "2", "3"]


def test_broken_spec_error_recorded_output():
    result = parse_tlc_output(_recorded("broken_error.txt"), 150)
    assert result.status == "error"
    assert result.invariant is None
    assert result.trace == []
    assert any("Parsing or semantic analysis failed" in e for e in result.errors)
    # the full output (with the detail lines) is preserved for feedback
    assert "Unknown operator: `y'." in result.output


def test_missing_cfg_error_recorded_output():
    result = parse_tlc_output(_recorded("missing_cfg_error.txt"), 151)
    assert result.status == "error"
    assert any("configuration file NoCfg.cfg" in e for e in result.errors)


def test_pass_marker_with_nonzero_exit_is_not_silently_a_pass():
    out = f"TLC2 Version test\n{PASS_MARKER}\n"
    result = parse_tlc_output(out, 1)
    assert result.status == "error"


def test_unrecognized_output_is_error_never_pass():
    result = parse_tlc_output("hello world\n", 0)
    assert result.status == "error"
    assert "unrecognized" in result.errors[0]
    result = parse_tlc_output("hello world\n", 3)
    assert result.status == "error"
    assert "exited with code 3" in result.errors[0]


def test_multiline_record_value_is_joined():
    out = (
        "Error: Invariant Inv is violated.\n"
        "Error: The behavior up to this point is:\n"
        "State 1: <Initial predicate>\n"
        "r = [a |-> 1,\n"
        "     b |-> 2]\n"
        "x = 0\n"
        "\n"
        "State 2: <Next>\n"
        "x = 1\n"
        "\n"
        "2 states generated, 2 distinct states found, 0 states left on queue.\n"
    )
    result = parse_tlc_output(out, 12)
    assert result.status == "violation"
    assert len(result.trace) == 2
    assert result.trace[0].vars["r"] == "[a |-> 1,\n     b |-> 2]"
    assert result.trace[0].vars["x"] == "0"
    assert result.trace[1].vars == {"x": "1"}


def test_violation_without_trace_section_still_reports_invariant():
    out = "Error: Invariant Safety is violated.\n"
    result = parse_tlc_output(out, 12)
    assert result.status == "violation"
    assert result.invariant == "Safety"
    assert result.trace == []


def test_multivariable_violation_vars_parsed():
    """Regression: TLC joins multi-variable states with a '/\\' prefix.

    The parser used to match only 'name = value' lines, so every variable
    of a multi-variable state was silently dropped (empty variables column
    in the report). Recorded from a real TLC run (MultiToy fixture).
    """
    result = parse_tlc_output(_recorded("multivar_violation.txt"), 12)
    assert result.status == "violation"
    assert result.invariant == "Inv"
    assert len(result.trace) == 4
    assert result.trace[0].vars == {"x": "0", "y": "0"}
    assert result.trace[3].vars == {"x": "3", "y": "0"}
    # no state may have an empty variables dict anymore
    assert all(s.vars for s in result.trace)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# --- regression (vacuity): coverage-statistics parsing ------------------------
#
# Fixtures were produced by real TLC runs (TLC2 2026.12.26.220436) with
# "-coverage 1": coverage_full.txt checks a non-vacuous spec (both actions
# change state), coverage_vacuous.txt has a FALSE-guarded action that never
# fires (0:0).

def test_parse_coverage_full_run():
    cov = parse_coverage(_recorded("coverage_full.txt"))
    assert cov is not None
    # action entries are (changed, evaluated): A1 changed state 3 times,
    # A2 twice, the pure-stutter action never (0:6).
    assert cov["actions"]["A1"] == (3, 3)
    assert cov["actions"]["A2"] == (2, 2)
    assert cov["actions"]["Stut"] == (0, 6)
    assert cov["actions"]["Init"] == (1, 1)
    assert "x" in cov["variables"] and "y" in cov["variables"]


def test_parse_coverage_vacuous_run():
    cov = parse_coverage(_recorded("coverage_vacuous.txt"))
    assert cov is not None
    # a FALSE-guarded action never fires and never changes state
    assert cov["actions"]["A2"] == (0, 0)
    assert cov["actions"]["A1"] == (3, 3)


def test_parse_coverage_absent_is_none():
    assert parse_coverage(PASS_MARKER + "\n3 states generated") is None


def test_vacuous_output_classified_pass_but_cov_flags_action():
    """The recorded vacuous run still classifies as a pass by markers — the
    vacuity signal lives in the parsed coverage, not the status."""
    result = parse_tlc_output(_recorded("coverage_vacuous.txt"), 0)
    assert result.status == "pass"
    assert result.coverage is not None
    assert result.coverage["actions"]["A2"][0] == 0
