"""Eval command: classification, summaries, repeat/disagreement, resume,
failure isolation. Mock server only — nothing here touches eval/set1 or
tunes anything against it.

Fixtures mirror tests/test_pipeline_cli.py (proven shapes): the buggy module
confirms through a violating spec + reproduction plan; the correct module's
spec passes; the zero-invariant module is inconclusive with a single model
call. Module sources are line-number-stable because the model JSON cites
them.
"""

from __future__ import annotations

import hashlib
import json
import re
import socket
import sys
from pathlib import Path

import pytest

from tracehound.cli import main
from mock_llm import MockLLMServer

BUGGY_MOD = '''\
"""Retry counter module.

REQUIREMENT: at most MAX_RETRIES sends succeed.
"""
MAX_RETRIES = 3
_retries = 0


def send():
    global _retries
    _retries += 1
    if _retries <= MAX_RETRIES + 1:
        return True
    return False
'''

NOINV_MOD = '''\
"""Greeter module.

REQUIREMENT: the greeting names the greeter.
"""


def greet(name):
    return f"hello {name}"
'''

MODEL_JSON = {
    "states": [
        {"name": "MAX_RETRIES", "description": "Configured retry bound.",
         "citations": [{"start_line": 5, "end_line": 5}]},
        {"name": "_retries", "description": "Counter of send attempts.",
         "citations": [{"start_line": 6, "end_line": 6}]},
    ],
    "events": [
        {"name": "send", "description": "Attempts a send, incrementing the "
         "retry counter.", "citations": [{"start_line": 9, "end_line": 14}]},
    ],
    # Hostile description on purpose: the summaries must escape it.
    "invariants": [
        {"name": "success_bound",
         "description": "<script>alert('x')</script> at most MAX_RETRIES "
                        "sends succeed",
         "citations": [{"start_line": 3, "end_line": 3}]},
    ],
    "notes": "",
}

NOINV_MODEL = {
    "states": [
        {"name": "name", "description": "The greeter's name.",
         "citations": [{"start_line": 7, "end_line": 7}]},
    ],
    "events": [
        {"name": "greet", "description": "Greets by name.",
         "citations": [{"start_line": 7, "end_line": 8}]},
    ],
    "invariants": [],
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

REPRO_PLAN = {
    "steps": [
        {"method": "send", "args": [], "result": "r1"},
        {"method": "send", "args": [], "result": "r2"},
        {"method": "send", "args": [], "result": "r3"},
        {"method": "send", "args": [], "result": "r4"},
    ],
    "check": "not (r1 and r2 and r3 and r4)",
}

VERIFY_ACCEPT = json.dumps(
    {"verdict": "accept", "reason": "the docstring states the bound explicitly"}
)

# The confirm-judge's explicit approval (purpose "confirm-judge"): a
# confirmed run needs one more scripted response — CONFIRMED requires the
# judge's approval, so every fixture with a confirmed run scripts it.
JUDGE_APPROVE = json.dumps(
    {"follows": True, "reason": "the check captures exactly the requirement"}
)


def _set_env(monkeypatch, base_url: str) -> None:
    monkeypatch.setenv("TRACEHOUND_BASE_URL", base_url)
    monkeypatch.setenv("TRACEHOUND_MODEL", "mock-model")
    monkeypatch.setenv("TRACEHOUND_API_KEY", "mock-key")


def _eval_dir(tmp_path: Path, modules: dict, expected: dict) -> Path:
    d = tmp_path / "evaldir"
    d.mkdir()
    for name, src in modules.items():
        (d / f"{name}.py").write_text(src, encoding="utf-8")
    (d / "expected.json").write_text(json.dumps(expected), encoding="utf-8")
    return d


def test_eval_classifies_runs_and_writes_summaries(tmp_path, monkeypatch):
    d = _eval_dir(
        tmp_path,
        {
            "buggy_mod": BUGGY_MOD,
            "correct_mod": BUGGY_MOD.replace("MAX_RETRIES + 1", "MAX_RETRIES"),
            "noinv_mod": NOINV_MOD,
        },
        {"buggy_mod": "buggy", "correct_mod": "correct", "noinv_mod": "correct"},
    )
    runs_dir = tmp_path / "runs"
    responses = [
        # buggy_mod: confirmed (violating spec + reproduction)
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
        # correct_mod: spec passes -> no repro call
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": PASSING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 6}}}),
        # noinv_mod: zero invariants -> inconclusive, model call only
        json.dumps(NOINV_MODEL),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["eval", str(d), "--runs-dir", str(runs_dir)])

    assert exit_code == 0
    md = (d / "summary.md").read_text(encoding="utf-8")
    html = (d / "summary.html").read_text(encoding="utf-8")

    # Every module is classified; totals count every run.
    assert "buggy_mod" in md and "correct_mod" in md and "noinv_mod" in md
    assert "hit (candidate): 1" in md
    assert "correct: 1" in md
    # The inconclusive run is NEVER counted as correct (expected "correct").
    assert "inconclusive: 1" in md
    assert "false alarm: 0" in md
    # Candidate hit: check expression and steps shown for human judgment.
    assert "not (r1 and r2 and r3 and r4)" in md
    assert "send()" in md
    # Relative run links resolve from the eval dir to the runs dir.
    assert "../runs/" in md
    # HTML: self-contained and escaped (hostile invariant description).
    assert "<script" not in html
    assert "<link" not in html
    assert "&lt;script&gt;" in html
    assert "candidate hit" in html
    # Resume identity recorded per fresh run. Identify runs by their meta
    # (run dirs sort by uuid, not module) and hash the module file's bytes
    # (write_text translates newlines to CRLF on Windows).
    run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(run_dirs) == 3
    metas = {}
    for p in run_dirs:
        meta = json.loads((p / "eval_meta.json").read_text(encoding="utf-8"))
        metas[Path(meta["module"]).name] = meta
    assert set(metas) == {"buggy_mod.py", "correct_mod.py", "noinv_mod.py"}
    buggy_meta = metas["buggy_mod.py"]
    assert buggy_meta["model"] == "mock-model"
    assert buggy_meta["module_sha256"] == hashlib.sha256(
        (d / "buggy_mod.py").read_bytes()
    ).hexdigest()
    assert buggy_meta["commit"]  # a git sha or "unknown", never empty


def test_eval_repeat_shows_disagreement(tmp_path, monkeypatch):
    d = _eval_dir(tmp_path, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
    responses = [
        # run 1: confirmed
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
        # run 2: none (passing spec)
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": PASSING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 6}}}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(
            ["eval", str(d), "--runs-dir", str(tmp_path / "runs"), "--repeat", "2"]
        )

    assert exit_code == 0
    md = (d / "summary.md").read_text(encoding="utf-8")
    html = (d / "summary.html").read_text(encoding="utf-8")
    assert "Disagreements between runs" in md
    assert "confirmed" in md and "none" in md
    assert "hit (candidate)" in md and "miss" in md
    assert "disagree" in html
    assert len([p for p in (tmp_path / "runs").iterdir() if p.is_dir()]) == 2


def test_eval_failing_module_does_not_stop_the_rest(tmp_path, monkeypatch):
    import tracehound.evalcmd as evalcmd

    d = _eval_dir(
        tmp_path,
        {
            "alpha_mod": BUGGY_MOD,
            "boom_mod": NOINV_MOD,
            "zeta_mod": BUGGY_MOD.replace("MAX_RETRIES + 1", "MAX_RETRIES"),
        },
        {"alpha_mod": "buggy", "boom_mod": "correct", "zeta_mod": "correct"},
    )
    real = evalcmd.run_pipeline
    summaries_before_call: list[str] = []

    def fake(source, config, **kwargs):
        if Path(source).name == "boom_mod.py":
            raise RuntimeError("boom")
        summary = d / "summary.md"
        summaries_before_call.append(
            summary.read_text(encoding="utf-8") if summary.exists() else ""
        )
        return real(source, config, **kwargs)

    monkeypatch.setattr(evalcmd, "run_pipeline", fake)
    responses = [
        # alpha_mod: confirmed
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
        # zeta_mod: spec passes
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": PASSING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 6}}}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        exit_code = main(["eval", str(d), "--runs-dir", str(tmp_path / "runs")])

    # The failing module did not stop the eval.
    assert exit_code == 0
    md = (d / "summary.md").read_text(encoding="utf-8")
    assert "hit (candidate): 1" in md
    assert "correct: 1" in md
    assert "inconclusive: 1" in md  # the errored module is never correct
    assert "boom" in md  # the error is recorded, not hidden
    # Results were written as they arrived: before zeta_mod ran, the summary
    # already contained alpha_mod's result.
    assert len(summaries_before_call) == 2
    assert "alpha_mod" in summaries_before_call[1]


def test_eval_resume_skips_finished_runs(tmp_path, monkeypatch):
    import tracehound.evalcmd as evalcmd

    # Control the commit seam: the test must not depend on the repo's state.
    monkeypatch.setattr(
        evalcmd, "_resolve_commit", lambda: ("testsha", False), raising=False
    )
    d = _eval_dir(tmp_path, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
    runs_dir = tmp_path / "runs"
    responses = [
        # first eval: one run (5 calls: model, verify, spec, repro, judge)
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
        # after the content change, --resume re-runs the module (5 calls)
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(runs_dir)]) == 0
        calls_after_first = len(srv.requests)
        assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 1

        # Same commit, model and module content -> the finished run is
        # reused; nothing re-runs.
        assert main(["eval", str(d), "--runs-dir", str(runs_dir), "--resume"]) == 0
        assert len(srv.requests) == calls_after_first
        assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 1
        md = (d / "summary.md").read_text(encoding="utf-8")
        assert "resumed" in md

        # Changed module content -> resume re-runs the module.
        (d / "buggy_mod.py").write_text(BUGGY_MOD + "\n# touched\n", encoding="utf-8")
        assert main(["eval", str(d), "--runs-dir", str(runs_dir), "--resume"]) == 0
        assert len(srv.requests) == calls_after_first + 5  # 5 calls: model, verify, spec, repro, judge
        assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 2


def test_eval_expected_json_validation(tmp_path, monkeypatch):
    d = tmp_path / "evaldir"
    d.mkdir()
    (d / "mod_x.py").write_text(BUGGY_MOD, encoding="utf-8")

    # missing expected.json
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(tmp_path / "runs")]) == 2
    # invalid value
    (d / "expected.json").write_text(
        json.dumps({"mod_x": "maybe"}), encoding="utf-8"
    )
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(tmp_path / "runs")]) == 2
    # key without a module (typo protection)
    (d / "expected.json").write_text(
        json.dumps({"mod_x": "buggy", "mod_ghost": "correct"}), encoding="utf-8"
    )
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(tmp_path / "runs")]) == 2
    # no modules at all
    d2 = tmp_path / "empty"
    d2.mkdir()
    (d2 / "expected.json").write_text(json.dumps({}), encoding="utf-8")
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d2), "--runs-dir", str(tmp_path / "runs")]) == 2


def test_eval_resume_does_not_reuse_failed_runs(tmp_path, monkeypatch):
    """Finding 1: --resume must re-run modules whose previous run failed.

    LLM server down -> the run fails (recorded, eval completes). Server up
    with --resume -> the module must re-run; the failed run is not reusable.
    """
    import tracehound.evalcmd as evalcmd

    # Control the commit seam: the test must not depend on the repo's state.
    monkeypatch.setattr(
        evalcmd, "_resolve_commit", lambda: ("testsha", False), raising=False
    )

    d = _eval_dir(tmp_path, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
    runs_dir = tmp_path / "runs"

    # A dead port: the LLM server is down.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    sock.close()
    monkeypatch.setenv("TRACEHOUND_BASE_URL", dead_url)
    monkeypatch.setenv("TRACEHOUND_MODEL", "mock-model")
    monkeypatch.setenv("TRACEHOUND_API_KEY", "mock-key")

    rc = main(["eval", str(d), "--runs-dir", str(runs_dir)])
    assert rc == 0  # the eval completes; the module's run failed
    assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 1
    md = (d / "summary.md").read_text(encoding="utf-8")
    assert "Run errors" in md  # the failure is recorded, not hidden

    # Server back up: --resume must re-run the module.
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        monkeypatch.setenv("TRACEHOUND_BASE_URL", srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(runs_dir), "--resume"]) == 0
        assert len(srv.requests) == 5  # re-ran: the failed run was NOT reused (5 calls incl. judge)
        assert len([p for p in runs_dir.iterdir() if p.is_dir()]) == 2


def test_eval_summary_links_all_exist(tmp_path, monkeypatch):
    """Finding 2: every run link in the summary must resolve to an
    existing report page (eval writes report.md/report.html + the index)."""
    d = _eval_dir(
        tmp_path,
        {
            "buggy_mod": BUGGY_MOD,
            "correct_mod": BUGGY_MOD.replace("MAX_RETRIES + 1", "MAX_RETRIES"),
        },
        {"buggy_mod": "buggy", "correct_mod": "correct"},
    )
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": PASSING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 6}}}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(runs_dir)]) == 0

    md = (d / "summary.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)]+/report\.html)\)", md)
    assert len(links) == 2
    for rel in links:
        target = (d / rel).resolve()
        assert target.is_file(), f"dead link: {rel}"
        assert (target.parent / "report.md").is_file(), f"no report.md: {rel}"
    # The runs index exists and lists both runs.
    index = runs_dir / "index.html"
    assert index.is_file()
    index_text = index.read_text(encoding="utf-8")
    for link in links:
        run_id = Path(link).parent.name
        assert run_id in index_text


def test_eval_resume_recreates_missing_report_pages(tmp_path, monkeypatch):
    """Finding 2 (resume edge): a reused run whose report pages are missing
    (created before the eval wrote reports) gets them rebuilt from
    pipeline.json, so the summary link is never dead."""
    import tracehound.evalcmd as evalcmd

    monkeypatch.setattr(
        evalcmd, "_resolve_commit", lambda: ("testsha", False), raising=False
    )
    d = _eval_dir(tmp_path, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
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
        assert main(["eval", str(d), "--runs-dir", str(runs_dir)]) == 0
    run_dir = next(p for p in runs_dir.iterdir() if p.is_dir())
    assert (run_dir / "report.md").is_file()
    # Simulate a run created before the eval wrote reports.
    (run_dir / "report.md").unlink()
    (run_dir / "report.html").unlink()
    # --resume reuses the run (no LLM calls) and rebuilds the linked pages.
    with MockLLMServer(responses=[]) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(runs_dir), "--resume"]) == 0
        assert len(srv.requests) == 0  # the finished run was reused
    assert (run_dir / "report.md").is_file()
    assert (run_dir / "report.html").is_file()
    md = (d / "summary.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)]+/report\.html)\)", md)
    assert links
    for rel in links:
        assert (d / rel).resolve().is_file(), f"dead link: {rel}"


def test_eval_correct_module_unconfirmed_is_unconfirmed_signal(
    tmp_path, monkeypatch
):
    """Finding 3: on a correct module, unconfirmed/observation runs form
    their own class — never counted as correct."""
    correct = BUGGY_MOD.replace("MAX_RETRIES + 1", "MAX_RETRIES")
    d = _eval_dir(tmp_path, {"correct_mod": correct}, {"correct_mod": "correct"})
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        # the check evaluates TRUE -> unconfirmed (TLC violation, repro
        # disproves it on the original code)
        json.dumps({"steps": REPRO_PLAN["steps"], "check": "r1"}),
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(tmp_path / "runs")]) == 0
    md = (d / "summary.md").read_text(encoding="utf-8")
    assert "unconfirmed signal: 1" in md
    assert "correct: 0" in md  # never counted as correct
    assert "false alarm: 0" in md


def test_eval_false_alarm_shows_check_and_steps(tmp_path, monkeypatch):
    """Finding 4: false alarms show their check expression and steps too."""
    correct = BUGGY_MOD.replace("MAX_RETRIES + 1", "MAX_RETRIES")
    d = _eval_dir(tmp_path, {"correct_mod": correct}, {"correct_mod": "correct"})
    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        # The TLC trace has 4 actions, so the plan needs 4 steps. On the
        # CORRECT code send 4 fails, so this check evaluates FALSE ->
        # confirmed on a correct module -> false alarm (the wrong-check
        # scenario the repro docstring warns about).
        json.dumps({"steps": REPRO_PLAN["steps"], "check": "r4"}),
        JUDGE_APPROVE,
    ]
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d), "--runs-dir", str(tmp_path / "runs")]) == 0
    md = (d / "summary.md").read_text(encoding="utf-8")
    html = (d / "summary.html").read_text(encoding="utf-8")
    assert "false alarm: 1" in md
    assert "Judge the check" in md
    assert "```text\nr4\n```" in md  # the check itself is shown
    assert "send()" in md
    assert "false alarm — judge the check" in html


def test_eval_commit_resolved_from_source_not_cwd(tmp_path, monkeypatch):
    """Finding 5: the commit resolves from the tracehound source location,
    not the cwd — chdir'd into a foreign directory it still resolves."""
    import tracehound.evalcmd as evalcmd

    monkeypatch.chdir(tmp_path)
    sha, _dirty = evalcmd._resolve_commit()
    assert sha != "unknown"
    assert len(sha) >= 7


def test_eval_resume_blocked_when_src_dirty_or_commit_unknown(
    tmp_path, monkeypatch
):
    """Finding 5: dirty src/ or an unknown commit is recorded, and
    --resume must not reuse runs."""
    import tracehound.evalcmd as evalcmd

    responses = [
        json.dumps(MODEL_JSON),
        VERIFY_ACCEPT,
        json.dumps({"tla": VIOLATING_TLA, "cfg": CFG, "assumptions": [],
                    "witnesses": {"success_bound": {"retries": 4}}}),
        json.dumps(REPRO_PLAN),
        JUDGE_APPROVE,
    ] * 2  # two fresh runs if reuse is blocked

    # Phase 1: tracked files under src/ modified.
    monkeypatch.setattr(evalcmd, "_resolve_commit", lambda: ("testsha", True))
    p1 = tmp_path / "p1"
    p1.mkdir()
    d1 = _eval_dir(p1, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d1), "--runs-dir", str(p1 / "runs")]) == 0
        assert main(
            ["eval", str(d1), "--runs-dir", str(p1 / "runs"), "--resume"]
        ) == 0
        assert len(srv.requests) == 10  # reuse blocked: both evals ran fresh (5 calls each)
    md = (d1 / "summary.md").read_text(encoding="utf-8")
    assert "never reused" in md
    assert "blocked" in md

    # Phase 2: unknown commit.
    monkeypatch.setattr(evalcmd, "_resolve_commit", lambda: ("unknown", False))
    p2 = tmp_path / "p2"
    p2.mkdir()
    d2 = _eval_dir(p2, {"buggy_mod": BUGGY_MOD}, {"buggy_mod": "buggy"})
    with MockLLMServer(responses=responses) as srv:
        _set_env(monkeypatch, srv.base_url)
        assert main(["eval", str(d2), "--runs-dir", str(p2 / "runs")]) == 0
        assert main(
            ["eval", str(d2), "--runs-dir", str(p2 / "runs"), "--resume"]
        ) == 0
        assert len(srv.requests) == 10  # reuse blocked again (5 calls per run)
    md2 = (d2 / "summary.md").read_text(encoding="utf-8")
    assert "never reused" in md2
    assert "blocked" in md2