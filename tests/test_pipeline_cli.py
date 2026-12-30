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
from tracehound.config import Config
from tracehound.pipeline import run_pipeline
from tracehound.report import render_report
from mock_llm import MockLLMServer

# Fixture sources carry their requirement in a module docstring: invariants
# must cite an explicit requirement (docstring or requirements file), never
# ordinary code lines. The triple quotes below are written escaped so the
# fixture string stays valid Python.
BUGGY_SOURCE = """\
\"\"\"Retry counter module.

REQUIREMENT: at most MAX_RETRIES sends succeed.
\"\"\"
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

# Adversarial grounding verdict used by the pipeline tests.
VERIFY_ACCEPT = json.dumps(
    {"verdict": "accept", "reason": "the docstring states the bound explicitly"}
)

# Valid model JSON for BUGGY_SOURCE (line numbers verified against the source).
MODEL_JSON = {
    "states": [
        {"name": "MAX_RETRIES", "description": "Configured retry bound.",
         "citations": [{"start_line": 5, "end_line": 5}]},
        {"name": "_retries", "description": "Counter of send attempts.",
         "citations": [{"start_line": 6, "end_line": 6}]},
    ],
    "events": [
        {"name": "send", "description": "Attempts a send, incrementing the retry counter.",
         "citations": [{"start_line": 9, "end_line": 14}]},
        {"name": "reset", "description": "Resets the retry counter.",
         "citations": [{"start_line": 17, "end_line": 19}]},
    ],
    "invariants": [
        {"name": "success_bound", "description": "at most MAX_RETRIES sends succeed",
         "citations": [{"start_line": 3, "end_line": 3}]},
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
success_bound == retries <= 3
====
"""

PASSING_TLA = VIOLATING_TLA.replace("retries <= 3", "retries <= 5")

CFG = "SPECIFICATION Spec\nINVARIANT success_bound\n"

# The reproduction plan the mock LLM returns for the retry_counter module: four
# send() steps (matching the trace's four Send actions) and the invariant check
# "not all four sends succeeded". The harness executes it; confirmed only when
# the check is false on the original code.
REPRO_PLAN = {
    "steps": [
        {"method": "send", "args": [], "result": "r1"},
        {"method": "send", "args": [], "result": "r2"},
        {"method": "send", "args": [], "result": "r3"},
        {"method": "send", "args": [], "result": "r4"},
    ],
    "check": "not (r1 and r2 and r3 and r4)",
}

# The confirm-judge's explicit approval (purpose "confirm-judge"): a
# confirmed run needs one more scripted response — CONFIRMED requires the
# judge's approval, so every fixture that ends CONFIRMED scripts it.
JUDGE_APPROVE = json.dumps(
    {"follows": True, "reason": "the check captures exactly the requirement"}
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
    # runs/index.html lives next to the run dirs — count directories only.
    dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(dirs) == 1, f"expected exactly one run dir, got {dirs}"
    return dirs[0]


def test_full_confirmed_run(tmp_path, monkeypatch):
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,  # adversarial grounding check for success_bound
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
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
    # repro lives under repro/<invariant>/ now (one dir per violated invariant)
    assert (run_dir / "repro" / "success_bound" / "test_repro.py").is_file()
    assert (run_dir / "repro" / "success_bound" / "repro_output.txt").is_file()
    # pipeline record
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["model"]["status"] == "ok"
    assert record["stages"]["model"]["verification"]["success_bound"]["grounded"] is True
    assert record["stages"]["spec"]["tlc_status"] == "violation"
    assert record["finding"]["kind"] == "confirmed"
    assert record["finding"]["invariant"] == "success_bound"
    # report
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "CONFIRMED" in report
    assert "success_bound" in report
    assert "Counterexample trace" in report
    # per-call LLM audit trail: purpose labels, durations and token counts
    calls = [
        json.loads(line)
        for line in (run_dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    purposes = {c["purpose"] for c in calls}
    assert {"model", "verify:success_bound", "spec", "repro"} <= purposes
    assert all(c["status"] == "ok" for c in calls)
    assert all(c["duration_s"] >= 0.0 for c in calls)
    assert all(c["total_tokens"] > 0 for c in calls)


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
    responses = [json.dumps(MODEL_JSON), VERIFY_ACCEPT] + ["garbage"] * 5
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
        VERIFY_ACCEPT,
        json.dumps({"tla": PASSING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 6}}}),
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


def test_zero_invariant_run_is_inconclusive(tmp_path, monkeypatch):
    """Regression (review finding 4): a model with zero invariants stops the
    run with INCONCLUSIVE — the spec stage never invents an invariant (no
    LLM call beyond the model stage), and no verdict is ever produced."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    no_inv_model = dict(MODEL_JSON, invariants=[])
    responses = [json.dumps(no_inv_model)]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "inconclusive"
    assert record["stages"]["spec"]["tlc_status"] == "inconclusive"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "INCONCLUSIVE" in report
    assert "NO VIOLATION FOUND" not in report
    # the spec stage never called the LLM: no invariant was fabricated
    calls = [
        json.loads(line)
        for line in (run_dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert {c["purpose"] for c in calls} == {"model"}


# --- regression (review finding 5): falsifiability gate on "none" -----------

ACK_SUBSET_SOURCE = """\
\"\"\"Ack module.

REQUIREMENT: an ack only acknowledges a message that was sent.
\"\"\"
MsgIds = {1, 2}
sent = set()
acked = set()


def send(mid):
    sent.add(mid)


def ack(mid):
    if mid in sent:
        acked.add(mid)
"""

ACK_SUBSET_MODEL = {
    "states": [
        {"name": "sent", "description": "Messages that were sent.",
         "citations": [{"start_line": 6, "end_line": 6}]},
        {"name": "acked", "description": "Messages acknowledged.",
         "citations": [{"start_line": 7, "end_line": 7}]},
    ],
    "events": [
        {"name": "send", "description": "Sends a message id.",
         "citations": [{"start_line": 10, "end_line": 11}]},
        {"name": "ack", "description": "Acknowledges a message id.",
         "citations": [{"start_line": 14, "end_line": 16}]},
    ],
    "invariants": [
        {"name": "ack_subset",
         "description": "an ack only acknowledges a message that was sent",
         "citations": [{"start_line": 3, "end_line": 3}]},
    ],
    "notes": "",
}

# acked \subseteq sent is preserved by the spec (Ack requires id \in sent),
# so TLC passes non-vacuously — but the falsifiability of a set-inclusion
# claim cannot be decided with the available tooling: the run must say so,
# never claim "no violation".
ACK_SUBSET_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE sent, acked
MsgIds == 1 .. 2
Init == /\\ sent = {}
        /\\ acked = {}
Send(id) == /\\ id \\in MsgIds
            /\\ sent' = sent \\cup {id}
            /\\ UNCHANGED acked
Ack(id) == /\\ id \\in sent
           /\\ acked' = acked \\cup {id}
           /\\ UNCHANGED sent
Next == \\E id \\in MsgIds : (Send(id) \\/ Ack(id))
Spec == Init /\\ [][Next]_<<sent, acked>>
ack_subset == acked \\subseteq sent
====
"""


def test_witness_gate_blocks_none_verdict(tmp_path, monkeypatch):
    """Regression (falsifiability gate): a passing check whose invariant has
    NO valid witness — TLC finds no violation from the witness state, across
    all retries — is reported as INCONCLUSIVE with the reason, never as
    'NO VIOLATION FOUND'. (Replaces the old static-classifier test: the
    witness gate is the falsifiability gate now.)"""
    source = _write_source(tmp_path, ACK_SUBSET_SOURCE)
    runs_dir = tmp_path / "runs"
    # acked \subseteq sent HOLDS in the witness state ({} \subseteq {}), so
    # the witness never falsifies the invariant: every retry fails the gate.
    spec_reply = json.dumps({
        "tla": ACK_SUBSET_TLA,
        "cfg": "SPECIFICATION Spec\nINVARIANT ack_subset\n",
        "assumptions": [],
        "witnesses": {"ack_subset": {"sent": [], "acked": []}},
    })
    responses = [json.dumps(ACK_SUBSET_MODEL), VERIFY_ACCEPT] + [spec_reply] * 2
    # Cap the retry budget so the test stays fast (2 spec attempts = 4 TLC
    # runs); the gate behaviour is identical at any budget.
    import tracehound.pipeline as pipeline_mod
    real_build_spec = pipeline_mod.build_spec
    monkeypatch.setattr(
        pipeline_mod, "build_spec",
        lambda client, model, *args, **kw:
            real_build_spec(client, model, *args, max_attempts=2, **kw),
    )
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "inconclusive"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "INCONCLUSIVE" in report
    assert "NO VIOLATION FOUND" not in report
    assert "witness" in report.lower()


def test_unconfirmed_run_on_fixed_code(tmp_path, monkeypatch):
    source = _write_source(tmp_path, FIXED_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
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


def test_readme_does_not_claim_nonexistent_features():
    """Regression (review finding 7): the README must not claim features
    that do not exist — a fixed TLC seed option, or resume-after-restart
    ('work continues from the last completed stage'). Documenting
    nonexistent behavior is a trust defect given the repo's honesty rules."""
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "fixed seed" not in readme
    assert "work continues from the last completed stage" not in readme
    assert "resumed or audited" not in readme


# --- regression (review finding 3): pytest dependency + startup check -------

def test_pytest_declared_as_dependency():
    """Regression (review finding 3): pytest is a declared dependency — the
    reproduction stage executes the generated test with it at runtime."""
    import tomllib

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with pyproject.open("rb") as fh:
        data = tomllib.load(fh)
    deps = [d.strip() for d in data["project"].get("dependencies", [])]
    names = {
        d.split(">=")[0].split("<=")[0].split("[")[0].strip() for d in deps
    }
    assert "pytest" in names


def test_cli_reports_missing_pytest(tmp_path, monkeypatch, capsys):
    """Startup check: without pytest the CLI fails fast with a clear message
    instead of running the pipeline toward a bogus verdict."""
    import tracehound.cli as cli_mod

    source = _write_source(tmp_path, BUGGY_SOURCE)
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        monkeypatch.setattr(cli_mod, "pytest_available", lambda: False, raising=False)
        exit_code = main(["run", str(source), "--runs-dir", str(tmp_path / "runs")])
        assert srv.requests == []
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "pytest is required but not importable" in captured.err


# --- regression (fix 1): relative runs dir ----------------------------------


def test_cli_relative_runs_dir(tmp_path, monkeypatch):
    """A relative --runs-dir used to make the repro pytest exit 4
    ('file or directory not found') because the test-file path resolved
    against the child's cwd. Paths are now absolute; the verdict is real."""
    monkeypatch.chdir(tmp_path)
    source = _write_source(tmp_path, BUGGY_SOURCE)
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        # cwd is tmp_path here, so the repo-relative jar fallback cannot
        # find the jar — pass it explicitly (as a user in another cwd would).
        jar = Path(__file__).resolve().parents[1] / "tools" / "tla2tools.jar"
        exit_code = main(["run", str(source), "--runs-dir", "relruns", "--jar", str(jar)])
    assert exit_code == 0
    run_dirs = [p for p in (tmp_path / "relruns").iterdir() if p.is_dir()]
    assert len(run_dirs) == 1
    record = json.loads((run_dirs[0] / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "confirmed"


# --- regression (fix 3): report names the violated invariant ----------------

COUNTER_SOURCE = """\
\"\"\"Counter module.

REQUIREMENT: the counter value stays >= 0.
REQUIREMENT: the counter value stays <= 2.
\"\"\"
MAX = 4


def bump(state):
    return state + 1
"""

TWO_INV_MODEL = {
    "states": [
        {"name": "counter", "description": "The counter value.",
         "citations": [{"start_line": 9, "end_line": 10}]},
    ],
    "events": [
        {"name": "bump", "description": "Advances the counter by one.",
         "citations": [{"start_line": 9, "end_line": 10}]},
    ],
    "invariants": [
        {"name": "non_negative", "description": "counter >= 0",
         "citations": [{"start_line": 3, "end_line": 3}]},
        {"name": "upper_bound", "description": "counter <= 2",
         "citations": [{"start_line": 4, "end_line": 4}]},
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


def _bump_plan(n: int, check: str) -> dict:
    """A plan driving the stateless ``bump(state)`` function n times, chaining
    each result into the next call. The trace's 'Step' actions have no method
    counterpart (the module method is ``bump``), so the action-order gate
    enforces the step count."""
    steps = [{"method": "bump", "args": [0], "result": "x1"}]
    for i in range(2, n + 1):
        steps.append({"method": "bump", "args": [{"ref": f"x{i - 1}"}], "result": f"x{i}"})
    return {"steps": steps, "check": check}


# upper_bound (counter <= 2) is violated at x = 3: three bump() steps.
REPRO_TWO_INV = _bump_plan(3, "x3 <= 2")


def test_report_names_violated_invariant(tmp_path, monkeypatch):
    """With two named invariants and only the second violated, the report's
    verdict must name 'upper_bound' — not a combined 'Inv', and not the
    invariant that held."""
    source = tmp_path / "counter.py"
    source.write_text(COUNTER_SOURCE, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(TWO_INV_MODEL),
        json.dumps({"merge": []}),  # semantic-merge call: no duplicates
        VERIFY_ACCEPT,  # non_negative
        VERIFY_ACCEPT,  # upper_bound
        json.dumps({"tla": TWO_INV_TLA, "cfg": TWO_INV_CFG, "assumptions": [],
                    "witnesses": {"non_negative": {"x": 4}, "upper_bound": {"x": 4}}}),
        json.dumps(REPRO_TWO_INV),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = next(p for p in runs_dir.iterdir() if p.is_dir())
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["finding"]["kind"] == "confirmed"
    assert record["finding"]["invariant"] == "upper_bound"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    verdict = report.split("## Verdict")[1].split("## Model")[0]
    assert "upper_bound" in verdict
    assert "non_negative" not in verdict


# --- regression (grounding): observation, never confirmed --------------------

UNGROUND_SOURCE = """\
\"\"\"Counter module.

REQUIREMENT: the counter never exceeds 7.
REQUIREMENT: the counter never goes below 0.
\"\"\"
MAX = 9


def bump(state):
    return state + 1
"""

# 'upper_seven' genuinely quotes the first requirement. 'invented' cites the
# SECOND requirement line but claims a different property (<= 5 instead of
# >= 0) — structurally fine, semantically wrong: the adversarial check must
# reject it, and the pipeline must report it as an observation.
MIXED_MODEL = {
    "states": [
        {"name": "counter", "description": "The counter value.",
         "citations": [{"start_line": 9, "end_line": 10}]},
    ],
    "events": [
        {"name": "bump", "description": "Advances the counter by one.",
         "citations": [{"start_line": 9, "end_line": 10}]},
    ],
    "invariants": [
        {"name": "upper_seven", "description": "the counter never exceeds 7",
         "citations": [{"start_line": 3, "end_line": 3}]},
        {"name": "invented", "description": "the counter never exceeds 5",
         "citations": [{"start_line": 4, "end_line": 4}]},
    ],
    "notes": "",
}

MIXED_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x
Init == x = 0
Step == x' = IF x < 9 THEN x + 1 ELSE x
Spec == Init /\\ [][Step]_x
upper_seven == x <= 7
invented == x <= 5
====
"""

MIXED_CFG = "SPECIFICATION Spec\nINVARIANT upper_seven\nINVARIANT invented\n"

# upper_seven (counter <= 7) is violated at x = 8: eight bump() steps.
REPRO_MIXED = _bump_plan(8, "x8 <= 7")

VERIFY_REJECT_INVENTED = json.dumps(
    {"verdict": "reject",
     "reason": "the cited line requires the counter to stay >= 0, not <= 5"}
)


def test_observation_for_ungrounded_invariant(tmp_path, monkeypatch):
    """Precision regression: an invariant whose quoted requirement does not
    state its property (adversarial check rejects it) must be reported as an
    OBSERVATION — never confirmed — even though TLC violated it and a
    reproduction test would fail. The grounded violation is still confirmed."""
    source = tmp_path / "unground_counter.py"
    source.write_text(UNGROUND_SOURCE, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MIXED_MODEL),
        json.dumps({"merge": []}),  # semantic-merge call: no duplicates
        VERIFY_ACCEPT,                 # upper_seven: quote states the property
        VERIFY_REJECT_INVENTED,        # invented: quote does NOT state it
        json.dumps({"tla": MIXED_TLA, "cfg": MIXED_CFG, "assumptions": [],
                    "witnesses": {"upper_seven": {"x": 4}, "invented": {"x": 4}}}),
        json.dumps(REPRO_MIXED),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = next(p for p in runs_dir.iterdir() if p.is_dir())
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    kinds = {f["invariant"]: f["kind"] for f in record["findings"]}
    assert kinds == {"upper_seven": "confirmed", "invented": "observation"}
    # headline = most severe finding
    assert record["finding"]["kind"] == "confirmed"
    # the ungrounded invariant got no reproduction test
    assert (run_dir / "repro" / "upper_seven").is_dir()
    assert not (run_dir / "repro" / "invented").exists()
    # verification detail recorded
    checks = json.loads((run_dir / "invariant_checks.json").read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in checks}
    assert by_name["upper_seven"]["grounded"] is True
    assert by_name["invented"]["grounded"] is False
    assert by_name["invented"]["verdict"] == "rejected"
    # report: observation labelled, rejection reason shown, never CONFIRMED for it
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "OBSERVATION" in report
    assert "invented" in report
    assert "not grounded" in report
    obs = report.split("### OBSERVATION")[1]
    assert "never exceeds 5" in obs or ">= 0" in obs


# --- regression (vacuity): inconclusive, never "no violation" -----------------

# 'Timeout' never changes state and 'y' is never written: the run passes but
# vacuously — the pipeline must report INCONCLUSIVE.
VACUOUS_TLA = """\
---- MODULE Model ----
EXTENDS Integers
VARIABLE x, y
Init == /\\ x = 0
        /\\ y = 0
Send == /\\ x < 3
        /\\ x' = x + 1
        /\\ UNCHANGED y
Timeout == TRUE /\\ UNCHANGED <<x, y>>
Spec == Init /\\ [][Send \\/ Timeout]_<<x, y>>
success_bound == x <= 5
====
"""

VACUOUS_CFG = "SPECIFICATION Spec\nINVARIANT success_bound\n"


def test_inconclusive_run_on_vacuous_spec(tmp_path, monkeypatch):
    """A vacuous pass is reported INCONCLUSIVE — never 'NO VIOLATION
    FOUND' — with the vacuity reasons in the report and pipeline.json."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    spec_reply = json.dumps({"tla": VACUOUS_TLA, "cfg": VACUOUS_CFG, "assumptions": [],
                             "witnesses": {"success_bound": {"x": 4, "y": 4}}})
    responses = [json.dumps(MODEL_JSON), VERIFY_ACCEPT] + [spec_reply] * 5
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["spec"]["tlc_status"] == "inconclusive"
    assert record["stages"]["spec"]["vacuous"] is True
    assert record["finding"]["kind"] == "inconclusive"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "INCONCLUSIVE" in report
    assert "NO VIOLATION FOUND" not in report
    assert "never changed state" in report
    assert "no action ever writes" in report


# --- regression (LLM discipline): total module time budget -------------------


def test_module_time_limit_exceeded_is_inconclusive(tmp_path, monkeypatch):
    """Exceeding the total module time limit stops the run and reports
    INCONCLUSIVE — never a verdict, never 'NO VIOLATION FOUND'."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    # The limit is 0 s: the very first LLM call trips the budget, so the
    # scripted responses are never consumed.
    with MockLLMServer(responses=[json.dumps(MODEL_JSON)] * 10) as srv:
        _set_env(monkeypatch, srv.base_url)
        config = Config.from_env()
        record = run_pipeline(source, config, runs_dir=runs_dir, module_time_limit_s=0.0)
    assert record.finding["kind"] == "inconclusive"
    assert record.stages["model"]["status"] == "budget_exceeded"
    assert record.error == ""  # inconclusive is not a stage error
    # The CLI renders the report from the record; render it the same way.
    report = render_report(record)
    assert "INCONCLUSIVE" in report
    assert "module time limit" in report
    assert "NO VIOLATION FOUND" not in report
    assert srv.requests == []  # the endpoint was never hit
    # the budget stop is recorded in the per-call audit trail
    calls = [
        json.loads(line)
        for line in (record.run_dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert calls and calls[-1]["status"] == "budget"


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
    run_dir = next(p for p in runs_dir.iterdir() if p.is_dir())
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "timed out" in report
    assert "Traceback" not in report
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out


# --- feat/html-report: report.html + runs/index.html --------------------------


def test_cli_writes_html_report_and_index(tmp_path, monkeypatch):
    """Every run writes report.html next to report.md (self-contained, fixed
    section order, the check marked as model-written), and the CLI keeps
    runs/index.html listing all runs with verdict, module and duration."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    html = (run_dir / "report.html").read_text(encoding="utf-8")
    assert "CONFIRMED" in html
    assert "written by the model, read this" in html
    assert "not (r1 and r2 and r3 and r4)" in html  # the check expression
    assert "success_bound" in html
    assert "send()" in html  # the executed steps (timeline)
    assert "<script" not in html
    assert html.count("<details>") == 2  # spec + model, collapsed
    assert "<details open" not in html
    index = (runs_dir / "index.html").read_text(encoding="utf-8")
    assert run_dir.name in index
    assert "retry_counter" in index  # module
    assert "CONFIRMED" in index  # verdict
    import re
    assert re.search(r"\d+h \d+dm|\d+m \d+s|\d+s", index)  # duration


# --- spec diagnostics: every attempt is saved in the run dir ------------------

# Passes structural validation but TLC rejects it: 'y' is not declared.
BROKEN_SPEC_TLA = VIOLATING_TLA.replace(
    "retries' = IF retries < 5 THEN retries + 1 ELSE retries",
    "retries' = y + 1",
)


def test_spec_attempts_saved_in_run_dir(tmp_path, monkeypatch):
    """Regression (spec diagnostics): every spec attempt is saved under
    runs/<id>/spec/attempts/ — the raw .tla/.cfg of each attempt and the
    full TLC output of its runs — including a failed first attempt, next
    to the final spec artifacts."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        # attempt 1: structurally valid but TLC rejects it (undeclared 'y')
        json.dumps({"tla": BROKEN_SPEC_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        # attempt 2: valid, violating — the run continues to the repro
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = _run_dir(runs_dir)
    attempts = run_dir / "spec" / "attempts"
    a1 = attempts / "attempt-01"
    assert (a1 / "Model.tla").read_text(encoding="utf-8") == BROKEN_SPEC_TLA
    assert (a1 / "Model.cfg").read_text(encoding="utf-8") == CFG
    tlc1 = (a1 / "tlc-success_bound.txt").read_text(encoding="utf-8")
    assert tlc1.startswith("TLC2 Version")  # the FULL output, not a fragment
    assert "Error:" in tlc1
    a2 = attempts / "attempt-02"
    assert (a2 / "Model.tla").read_text(encoding="utf-8") == VIOLATING_TLA
    assert (a2 / "tlc-success_bound.txt").is_file()
    # the final spec artifacts are written as before, next to the attempts
    assert (run_dir / "spec" / "Model.tla").read_text(encoding="utf-8") == VIOLATING_TLA
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["spec"]["attempts"] == 2
    assert record["finding"]["kind"] == "confirmed"


def test_failed_spec_stage_saves_attempts_in_run_dir(tmp_path, monkeypatch):
    """Regression (spec diagnostics): when the spec stage FAILS, every
    attempt is still on disk under runs/<id>/spec/attempts/ — the raw
    reply when it was not JSON at all — next to the report that says the
    stage failed."""
    source = _write_source(tmp_path, BUGGY_SOURCE)
    runs_dir = tmp_path / "runs"
    responses = [json.dumps(MODEL_JSON), VERIFY_ACCEPT] + ["garbage"] * 5
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 1
    run_dir = _run_dir(runs_dir)
    attempts = run_dir / "spec" / "attempts"
    for i in range(1, 6):
        d = attempts / f"attempt-{i:02d}"
        assert (d / "reply.txt").read_text(encoding="utf-8") == "garbage"
    # the stage failure is reported as before
    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["spec"]["status"] == "failed"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "spec stage failed" in report


# --- regression (report honesty): not_needed is for violated invariants only --


def test_report_labels_passed_invariant_not_checked(tmp_path, monkeypatch):
    """Regression (report honesty): with two invariants where only one is
    violated, the report's falsifiability column must say 'not checked'
    for the invariant that PASSED its TLC run — never 'not needed —
    invariant violated' (it was not violated; its witness was simply never
    checked). The HTML page carries the same label."""
    source = tmp_path / "counter.py"
    source.write_text(COUNTER_SOURCE, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(TWO_INV_MODEL),
        json.dumps({"merge": []}),  # semantic-merge call: no duplicates
        VERIFY_ACCEPT,  # non_negative
        VERIFY_ACCEPT,  # upper_bound
        json.dumps({"tla": TWO_INV_TLA, "cfg": TWO_INV_CFG, "assumptions": [],
                    "witnesses": {"non_negative": {"x": 4}, "upper_bound": {"x": 4}}}),
        json.dumps(REPRO_TWO_INV),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["run", str(source), "--runs-dir", str(runs_dir)])
    assert exit_code == 0
    run_dir = next(p for p in runs_dir.iterdir() if p.is_dir())
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    lines = report.splitlines()
    passed_rows = [ln for ln in lines if ln.startswith("| non_negative | pass |")]
    assert len(passed_rows) == 1
    assert "not checked" in passed_rows[0]
    assert "not needed" not in passed_rows[0]
    violated_rows = [ln for ln in lines if ln.startswith("| upper_bound | violation |")]
    assert len(violated_rows) == 1
    assert "not needed" in violated_rows[0]
    # the HTML page carries the same corrected label (the spec table row:
    # 4 cells — name, status, vacuity, falsifiability label)
    page = (run_dir / "report.html").read_text(encoding="utf-8")
    html_rows = [
        ln for ln in page.splitlines()
        if "<code>non_negative</code>" in ln and ln.count("<td>") == 4
    ]
    assert len(html_rows) == 1
    assert "not checked" in html_rows[0]
    assert "not needed" not in html_rows[0]
