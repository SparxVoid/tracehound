"""End-to-end pipeline + CLI tests.

The LLM is the mock server; TLC and pytest are real. These tests verify the
full `tracehound run <path>` contract: runs/<id>/ artifacts, report.md,
pipeline.json, exit codes, and the finding verdicts.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tracehound.cli import main
from mock_llm import MockLLMServer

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

# Valid model JSON for BUGGY_SOURCE (line numbers verified against the source).
MODEL_JSON = {
    "states": [
        {"name": "MAX_RETRIES", "description": "Configured retry bound.",
         "citations": [{"start_line": 1, "end_line": 1}]},
        {"name": "_retries", "description": "Counter of send attempts.",
         "citations": [{"start_line": 2, "end_line": 2}]},
    ],
    "events": [
        {"name": "send", "description": "Attempts a send, incrementing the retry counter.",
         "citations": [{"start_line": 5, "end_line": 10}]},
        {"name": "reset", "description": "Resets the retry counter.",
         "citations": [{"start_line": 13, "end_line": 15}]},
    ],
    "invariants": [
        {"name": "success_bound", "description": "at most MAX_RETRIES sends succeed",
         "citations": [{"start_line": 8, "end_line": 10}]},
    ],
    "notes": "",
}

VIOLATING_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE retries
Init == retries = 0
Send == retries' = IF retries < 5 THEN retries + 1 ELSE retries
Next == Send
Spec == Init /\\ [][Next]_retries
success_bound == retries <= 2
====
"""

PASSING_TLA = VIOLATING_TLA.replace("retries <= 2", "retries <= 5")

CFG = "SPECIFICATION Spec\nINVARIANT success_bound\n"

REPRO_TEST = (
    "import retry_counter\n"
    "\n"
    "\n"
    "def test_repro_success_bound():\n"
    "    retry_counter.reset()\n"
    "    results = [retry_counter.send() for _ in range(5)]\n"
    "    successes = sum(1 for r in results if r)\n"
    "    if not successes <= retry_counter.MAX_RETRIES:\n"
    "        raise AssertionError(\n"
    '            f"INVARIANT VIOLATED: success_bound - at most MAX_RETRIES sends succeed, got {successes}"\n'
    "        )\n"
)


def _write_source(tmp_path: Path, source: str) -> Path:
    p = tmp_path / "retry_counter.py"
    p.write_text(source, encoding="utf-8")
    return p


def _set_env(monkeypatch, base_url: str) -> None:
    monkeypatch.setenv("TRACEHOUND_BASE_URL", base_url)
    monkeypatch.setenv("TRACEHOUND_MODEL", "mock-model")
    monkeypatch.setenv("TRACEHOUND_API_KEY", "***" + "-key")


def _run_dir(runs_dir: Path) -> Path:
    dirs = list(runs_dir.iterdir())
    assert len(dirs) == 1, f"expected exactly one run dir, got {dirs}"
    return dirs[0]


def test_full_confirmed_run(tmp_path, monkeypatch):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG}),
        json.dumps({"test_code": REPRO_TEST}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    # artifacts
    assert (run_dir / "input.py").read_text(encoding="utf-8") == BUGGY_SOURCE
    model = json.loads((run_dir / "model.json").read_text(encoding="utf-8"))
    assert [i["name"] for i in model["invariants"]] == ["success_bound"]
    assert (run_dir / "spec" / "Model.tla").read_text(encoding="utf-8") == VIOLATING_TLA
    assert (run_dir / "spec" / "Model.cfg").read_text(encoding="utf-8") == CFG
    assert (run_dir / "repro" / "test_repro.py").is_file()
    assert (run_dir / "repro" / "pytest_output.txt").is_file()
    # pipeline record
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["model"]["status"] == "ok"
    assert record["stages"]["spec"]["tlc_status"] == "violation"
    assert record["finding"]["kind"] == "confirmed"
    assert record["finding"]["invariant"] == "success_bound"
    # report
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "CONFIRMED" in report
    assert "success_bound" in report
    assert "Counterexample trace" in report


def test_model_stage_failure_still_writes_report(tmp_path, monkeypatch):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    with MockLLMServer(responses=["garbage"] * 3) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 1
    run_dir = _run_dir(runs_dir)
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Pipeline error" in report
    assert "model stage failed" in report
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["model"]["status"] == "failed"


def test_spec_stage_failure_still_writes_report(tmp_path, monkeypatch):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [json.dumps(MODEL_JSON)] + ["garbage"] * 5
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 1
    run_dir = _run_dir(runs_dir)
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "spec stage failed" in report
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["spec"]["status"] == "failed"


def test_no_violation_run(tmp_path, monkeypatch):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        json.dumps({"tla": PASSING_TLA, "cfg": CFG}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["spec"]["tlc_status"] == "pass"
    assert record["stages"]["repro"]["status"] == "skipped"
    assert record["finding"]["kind"] == "none"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "NO VIOLATION FOUND" in report
    assert not (run_dir / "repro").exists()


def test_unconfirmed_run_on_fixed_code(tmp_path, monkeypatch):
    source = _write_source(tmp_path, FIXED_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG}),
        json.dumps({"test_code": REPRO_TEST}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "unconfirmed"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "UNCONFIRMED" in report


def test_cli_missing_env(tmp_path, monkeypatch):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    for var in ("TRACEHOUND_BASE_URL", "TRACEHOUND_MODEL", "TRACEHOUND_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    exit_code = main(["run", str(source), "--runs-dir", str(tmp_path / "runs")])
    assert exit_code == 2


def test_cli_missing_file(tmp_path, monkeypatch):
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(tmp_path / "nope.py"), "--runs-dir", str(tmp_path / "runs")])
    assert exit_code == 2


# --- regression (fix 1): relative runs dir ----------------------------------


def test_cli_relative_runs_dir(tmp_path, monkeypatch):
    """A relative --runs-dir used to make the repro pytest exit 4
    ('file or directory not found') because the test-file path resolved
    against the child's cwd. Paths are now absolute; the verdict is real."""
    monkeypatch.chdir(tmp_path)
    source = _write_source(tmp_path, BUGGY_SOURCE)
    responses = [
        json.dumps(MODEL_JSON),
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG}),
        json.dumps({"test_code": REPRO_TEST}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        # cwd is tmp_path here, so the repo-relative jar fallback cannot
        # find the jar — pass it explicitly (as a user in another cwd would).
        jar = Path(__file__).resolve().parents[1] / "tools" / "tla2tools.jar"
        exit_code = main(["run", str(source), "--runs-dir", "relruns", "--jar", str(jar)])
    assert exit_code == 0
    run_dirs = list((tmp_path / "relruns").iterdir())
    assert len(run_dirs) == 1
    record = json.loads((run_dirs[0] / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "confirmed"


# --- regression (fix 3): report names the violated invariant ----------------

COUNTER_SOURCE = """\
MAX = 4


def bump(state):
    \"\"\"Advance the counter by one.\"\"\"
    return state + 1
"""

TWO_INV_MODEL = {
    "states": [
        {"name": "counter", "description": "The counter value.",
         "citations": [{"start_line": 5, "end_line": 6}]},
    ],
    "events": [
        {"name": "bump", "description": "Advances the counter by one.",
         "citations": [{"start_line": 5, "end_line": 6}]},
    ],
    "invariants": [
        {"name": "non_negative", "description": "counter >= 0",
         "citations": [{"start_line": 6, "end_line": 6}]},
        {"name": "upper_bound", "description": "counter <= 2",
         "citations": [{"start_line": 6, "end_line": 6}]},
    ],
    "notes": "",
}

TWO_INV_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x
Init == x = 0
Step == x' = IF x < 3 THEN x + 1 ELSE x
Spec == Init /\\ [][Step]_x
non_negative == x >= 0
upper_bound == x <= 2
====
"""

TWO_INV_CFG = "SPECIFICATION Spec\nINVARIANT non_negative\nINVARIANT upper_bound\n"

REPRO_TWO_INV = (
    "import counter\n"
    "\n"
    "\n"
    "def test_repro_upper_bound():\n"
    "    x = 0\n"
    "    for _ in range(4):\n"
    "        x = counter.bump(x)\n"
    "    if not x <= 2:\n"
    "        raise AssertionError(\n"
    '            f"INVARIANT VIOLATED: upper_bound - counter <= 2, got {x}"\n'
    "        )\n"
)


def test_report_names_violated_invariant(tmp_path, monkeypatch):
    """With two named invariants and only the second violated, the report's
    verdict must name 'upper_bound' — not a combined 'Inv', and not the
    invariant that held."""
    source = tmp_path / "counter.py"
    source.write_text(COUNTER_SOURCE, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(TWO_INV_MODEL),
        json.dumps({"tla": TWO_INV_TLA, "cfg": TWO_INV_CFG}),
        json.dumps({"test_code": REPRO_TWO_INV}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = next(runs_dir.iterdir())
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "confirmed"
    assert record["finding"]["invariant"] == "upper_bound"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    verdict = report.split("## Verdict")[1].split("## Model")[0]
    assert "upper_bound" in verdict
    assert "non_negative" not in verdict


# --- regression (fix 4): LLM timeouts reported cleanly -----------------------


def test_llm_timeout_reported_cleanly(tmp_path, monkeypatch, capsys):
    """An LLM timeout must surface as a clean error in the report and CLI
    output — never a raw traceback — and exit 1 (stage failed)."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    # three attempts (default max_retries=2), each timing out on the sleep
    with MockLLMServer(responses=["__sleep__:2"] * 3) as srv:
        _set_env(monkeypatch, srv.base_url)
        monkeypatch.setenv("TRACEHOUND_LLM_TIMEOUT", "0.3")
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 1
    run_dir = next(runs_dir.iterdir())
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "timed out" in report
    assert "Traceback" not in report
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out
