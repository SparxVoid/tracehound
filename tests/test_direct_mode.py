"""Direct mode (--mode direct): the model proposes a call sequence and a check
directly; the harness executes it against the original module; only
demonstrated violations are reported. Mock LLM server only — nothing here
touches a real model, and nothing under eval/ is used or tuned.

Coverage (the task list):
- confirmed on the first attempt;
- a wrong first sequence corrected after feedback;
- all attempts fail -> not demonstrated;
- judge rejection is not retried;
- judge failure is fail-closed;
- default mode unchanged;
- resume does not mix modes;
- classification: not demonstrated on a correct module is "no finding"
  (labelled so it cannot be read as proven correct);
- units: validate_plan trace-order flag, execute_plan public attributes,
  _classify mapping.

Fixtures are imported from tests/test_eval_cmd.py (proven shapes): the buggy
module demonstrates the violation with the same reproduction plan.
"""

from __future__ import annotations

import json
from pathlib import Path

from tracehound.cli import main
from mock_llm import MockLLMServer
from test_eval_cmd import (
    BUGGY_MOD,
    CFG,
    JUDGE_APPROVE,
    MODEL_JSON,
    REPRO_PLAN,
    VERIFY_ACCEPT,
    VIOLATING_TLA,
    _eval_dir,
    _set_env,
)

# A plan whose check evaluates TRUE on the buggy module (both sends succeed):
# the executed steps do not demonstrate a violation -> concrete feedback,
# retry.
CHECK_TRUE_PLAN = {"steps": REPRO_PLAN["steps"][:2], "check": "r1 and r2"}

# A plan calling a method that does not exist: validation problems on every
# attempt.
BAD_PLAN = {"steps": [{"method": "nope", "args": [], "result": "x"}], "check": "x"}

JUDGE_REJECT = json.dumps(
    {"follows": False, "reason": "the check captures a different property"}
)


def _run_dir(runs_dir: Path) -> Path:
    dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(dirs) == 1
    return dirs[0]


def _purposes(run_dir: Path) -> list[str]:
    lines = (run_dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line)["purpose"] for line in lines if line.strip()]


def test_direct_confirmed_first_attempt(tmp_path, monkeypatch):
    source = tmp_path / "retry_counter.py"
    source.write_text(BUGGY_MOD, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        rc = main(
            ["run", str(source), "--runs-dir", str(runs_dir), "--mode", "direct"]
        )

    assert rc == 0
    run_dir = _run_dir(runs_dir)
    pipeline = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert pipeline["mode"] == "direct"
    assert pipeline["finding"]["kind"] == "confirmed"
    # The TLA+ stage never ran in direct mode.
    assert pipeline["stages"]["spec"]["status"] == "skipped"
    assert pipeline["stages"]["repro"]["repro_statuses"] == ["confirmed"]
    assert not (run_dir / "spec").exists()
    # The plan was executed through the existing runner.
    repro_json = json.loads(
        (run_dir / "repro" / "success_bound" / "repro.json").read_text(encoding="utf-8")
    )
    assert repro_json["status"] == "confirmed"
    assert repro_json["attempts"] == 1
    # No spec call; the judge ran exactly once.
    purposes = _purposes(run_dir)
    assert "spec" not in purposes
    assert purposes.count("confirm-judge") == 1
    # The report states the mode, the attempts and the executed steps.
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    html = (run_dir / "report.html").read_text(encoding="utf-8")
    assert "mode: direct" in md
    assert "attempts: 1" in md
    assert "send()" in md
    assert "CONFIRMED" in md
    assert "mode direct" in html  # the HTML meta uses the space-separated style
    assert "send()" in html


def test_direct_wrong_first_sequence_corrected_after_feedback(tmp_path, monkeypatch):
    source = tmp_path / "retry_counter.py"
    source.write_text(BUGGY_MOD, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(CHECK_TRUE_PLAN),  # attempt 1: check TRUE -> no violation shown
        json.dumps(REPRO_PLAN),  # attempt 2: demonstrates the violation
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        rc = main(
            ["run", str(source), "--runs-dir", str(runs_dir), "--mode", "direct"]
        )

    assert rc == 0
    run_dir = _run_dir(runs_dir)
    pipeline = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert pipeline["finding"]["kind"] == "confirmed"
    repro_json = json.loads(
        (run_dir / "repro" / "success_bound" / "repro.json").read_text(encoding="utf-8")
    )
    assert repro_json["attempts"] == 2
    # The feedback carried the concrete result back: the executed step log and
    # the public attributes after the last step (request 4 = attempt 2).
    feedback = srv.requests[3]["body"]["messages"][-1]["content"]
    assert "evaluated to TRUE" in feedback
    assert "send()" in feedback  # the step log lines
    assert "Public attributes" in feedback
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "attempts: 2" in md


def test_direct_all_attempts_fail_not_demonstrated(tmp_path, monkeypatch):
    source = tmp_path / "retry_counter.py"
    source.write_text(BUGGY_MOD, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(BAD_PLAN),
        json.dumps(BAD_PLAN),
        json.dumps(BAD_PLAN),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        rc = main(
            ["run", str(source), "--runs-dir", str(runs_dir), "--mode", "direct"]
        )

    assert rc == 0
    run_dir = _run_dir(runs_dir)
    pipeline = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert pipeline["finding"]["kind"] == "not_demonstrated"
    repro_json = json.loads(
        (run_dir / "repro" / "success_bound" / "repro.json").read_text(encoding="utf-8")
    )
    assert repro_json["attempts"] == 3
    assert repro_json["status"] == "not_demonstrated"
    # The validation problems were sent back on attempts 2 and 3.
    for req in srv.requests[3:5]:
        feedback = req["body"]["messages"][-1]["content"]
        assert "is not a public method of the target" in feedback
    # The report says NOT DEMONSTRATED — never "no violation" and never
    # proof that the module is correct.
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    html = (run_dir / "report.html").read_text(encoding="utf-8")
    assert "NOT DEMONSTRATED" in md
    assert "NOT DEMONSTRATED" in html
    assert "NO VIOLATION FOUND" not in md
    assert "NO VIOLATION FOUND" not in html


def test_direct_judge_rejection_is_not_retried(tmp_path, monkeypatch):
    source = tmp_path / "retry_counter.py"
    source.write_text(BUGGY_MOD, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(REPRO_PLAN),
        JUDGE_REJECT,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        rc = main(
            ["run", str(source), "--runs-dir", str(runs_dir), "--mode", "direct"]
        )

    assert rc == 0
    run_dir = _run_dir(runs_dir)
    pipeline = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    # Execution showed the violation but the judge rejected the check: the
    # finding is NOT confirmed, and the rejection is final (no retry).
    assert pipeline["finding"]["kind"] == "not_demonstrated"
    purposes = _purposes(run_dir)
    assert purposes.count("repro") == 1  # the planner was not retried
    assert purposes.count("confirm-judge") == 1  # the judge ran exactly once
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "NOT DEMONSTRATED" in md
    assert "the check captures a different property" in md


def test_direct_judge_failure_fail_closed(tmp_path, monkeypatch):
    source = tmp_path / "retry_counter.py"
    source.write_text(BUGGY_MOD, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    # The judge endpoint fails (retries exhausted) -> LLMError -> the judge
    # gate fails closed: never confirmed.
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(REPRO_PLAN),
        "__status__:500",
        "__status__:500",
        "__status__:500",
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        rc = main(
            ["run", str(source), "--runs-dir", str(runs_dir), "--mode", "direct"]
        )

    assert rc == 0
    run_dir = _run_dir(runs_dir)
    pipeline = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert pipeline["finding"]["kind"] == "not_demonstrated"
    # The planner was not retried either — the judge verdict is the gate.
    assert _purposes(run_dir).count("repro") == 1
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "confirm-judge could not run" in md


def test_default_mode_unchanged(tmp_path, monkeypatch):
    source = tmp_path / "retry_counter.py"
    source.write_text(BUGGY_MOD, encoding="utf-8")
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(
            {
                "tla": VIOLATING_TLA,
                "cfg": CFG,
                "assumptions": [],
                "witnesses": {"success_bound": {"retries": 4}},
            }
        ),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        # No --mode: the default "tla" path must behave exactly as before.
        rc = main(["run", str(source), "--runs-dir", str(runs_dir)])

    assert rc == 0
    run_dir = _run_dir(runs_dir)
    pipeline = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert pipeline["mode"] == "tla"
    assert pipeline["finding"]["kind"] == "confirmed"
    assert (run_dir / "spec").exists()  # the TLA+ stage ran
    assert "spec" in _purposes(run_dir)


def test_direct_eval_records_mode_and_resume_does_not_mix(tmp_path, monkeypatch):
    import tracehound.evalcmd as evalcmd

    # Control the commit seam: the test must not depend on the repo's state.
    monkeypatch.setattr(
        evalcmd, "_resolve_commit", lambda: ("testsha", False), raising=False
    )
    d = _eval_dir(tmp_path, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(runs_dir), "--mode", "direct"]) == 0
        assert len(srv.requests) == 4
        run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
        assert len(run_dirs) == 1
        # The mode is recorded in eval_meta.json and in the summaries.
        meta = json.loads((run_dirs[0] / "eval_meta.json").read_text(encoding="utf-8"))
        assert meta["mode"] == "direct"
        md = (d / "summary.md").read_text(encoding="utf-8")
        assert "mode: direct" in md
        assert "hit (candidate): 1" in md
        calls_after_first = len(srv.requests)

        # Same mode -> the finished run is reused.
        assert (
            main(
                ["eval", str(d), "--runs-dir", str(runs_dir), "--mode", "direct", "--resume"]
            )
            == 0
        )
        assert len(srv.requests) == calls_after_first
        assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 1
        assert "resumed" in (d / "summary.md").read_text(encoding="utf-8")

    # A DIFFERENT mode -> --resume must NOT mix runs: the tla eval re-runs
    # the module instead of reusing the direct run.
    tla_responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(
            {
                "tla": VIOLATING_TLA,
                "cfg": CFG,
                "assumptions": [],
                "witnesses": {"success_bound": {"retries": 4}},
            }
        ),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=tla_responses) as srv2:
        _set_env(monkeypatch, srv2.base_url)
        assert (
            main(["eval", str(d), "--runs-dir", str(runs_dir), "--mode", "tla", "--resume"])
            == 0
        )
        assert len(srv2.requests) == 5  # re-ran fresh; the direct run was not reused
        assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 2
        md2 = (d / "summary.md").read_text(encoding="utf-8")
        assert "mode: tla" in md2

    metas = [
        json.loads((p / "eval_meta.json").read_text(encoding="utf-8"))
        for p in runs_dir.iterdir()
        if p.is_dir()
    ]
    assert {m["mode"] for m in metas} == {"direct", "tla"}


def test_direct_not_demonstrated_on_correct_module_is_no_finding(
    tmp_path, monkeypatch
):
    correct = BUGGY_MOD.replace("MAX_RETRIES + 1", "MAX_RETRIES")
    d = _eval_dir(tmp_path, {"correct_mod": correct}, {"correct_mod": "correct"})
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps(CHECK_TRUE_PLAN),
        json.dumps(CHECK_TRUE_PLAN),
        json.dumps(CHECK_TRUE_PLAN),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert (
            main(
                ["eval", str(d), "--runs-dir", str(tmp_path / "runs"), "--mode", "direct"]
            )
            == 0
        )
    md = (d / "summary.md").read_text(encoding="utf-8")
    # not demonstrated on a correct module = no finding — and the label must
    # not be readable as proven correct.
    assert "no finding: 1" in md
    assert "correct: 0" in md
    assert "false alarm: 0" in md
    assert "NOT a proof" in md


def test_classify_not_demonstrated():
    from tracehound.evalcmd import _CLASS_ORDER, _MD_LEGEND, _classify

    assert _classify("buggy", "not_demonstrated") == ("miss", False)
    assert _classify("correct", "not_demonstrated") == ("no finding", False)
    # Unchanged rules.
    assert _classify("buggy", "confirmed") == ("hit", True)
    assert _classify("correct", "confirmed") == ("false alarm", False)
    assert _classify("correct", "none") == ("correct", False)
    assert "no finding" in _CLASS_ORDER
    # The legend must state that no finding is NOT a proof of correctness.
    assert "NOT a proof" in _MD_LEGEND


def test_validate_plan_trace_order_flag(tmp_path):
    from tracehound.repro import validate_plan

    source = tmp_path / "mod_x.py"
    source.write_text(
        "def poke():\n    return 1\n", encoding="utf-8"
    )
    plan = {
        "steps": [
            {"method": "poke", "args": [], "result": "a"},
            {"method": "poke", "args": [], "result": "b"},
        ],
        "check": "a == b",
    }
    # With the trace-order check (tla mode): 2 steps vs. an empty trace.
    problems = validate_plan(plan, source, [])
    assert any("TLC counterexample" in p for p in problems)
    # Direct mode: the trace-order rule does not apply.
    problems = validate_plan(plan, source, [], check_trace_order=False)
    assert not any("TLC counterexample" in p for p in problems)
    # All other plan validation stays as it is.
    bad = {"steps": [{"method": "ghost", "args": [], "result": "x"}], "check": "x"}
    problems = validate_plan(bad, source, [], check_trace_order=False)
    assert any("is not a public method of the target" in p for p in problems)


def test_execute_plan_public_attributes(tmp_path):
    from tracehound.repro import _module_import_name, execute_plan

    source = tmp_path / "counter_mod.py"
    source.write_text(
        'class Counter:\n'
        '    def __init__(self):\n'
        '        self.status = "idle"\n'
        '        self.hits = 0\n'
        '\n'
        '    def bump(self):\n'
        '        self.hits += 1\n'
        '        self.status = "hot"\n'
        '        return self.hits\n'
        '\n'
        '    def bad(self):\n'
        '        raise ValueError("boom")\n',
        encoding="utf-8",
    )
    import_name = _module_import_name(source)
    plan_ok = {
        "setup": {"class": "Counter", "args": []},
        "steps": [{"method": "bump", "args": [], "result": "h1"}],
        "check": "h1 == 1",
    }
    result = execute_plan(plan_ok, source, import_name)
    assert result["status"] == "ok"
    attrs = result["public_attributes"]
    assert any("status = 'hot'" in a for a in attrs)
    assert any("hits = 1" in a for a in attrs)
    # Private attributes and callables are not part of the snapshot.
    assert not any(a.startswith("_") for a in attrs)
    assert not any("(" in a for a in attrs)

    # A failing step: the snapshot reflects the state after the last
    # completed step (the feedback evidence for direct mode).
    plan_err = {
        "setup": {"class": "Counter", "args": []},
        "steps": [
            {"method": "bump", "args": [], "result": "h1"},
            {"method": "bad", "args": [], "result": "h2"},
        ],
        "check": "h1 == 1",
    }
    result2 = execute_plan(plan_err, source, import_name)
    assert result2["status"] == "error"
    assert result2["steps_completed"] == 1
    attrs2 = result2["public_attributes"]
    assert any("hits = 1" in a for a in attrs2)