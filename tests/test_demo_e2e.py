"""End-to-end demo run: examples/retry_ack.py through the full pipeline.

The LLM replies are scripted (mock server); the TLA+ spec below is checked
by REAL TLC and the reproduction plan is executed by the REAL harness
under REAL pytest against the real demo module. Expected outcome: the known
bug (duplicate send survives ack) is modelled, TLC finds the violation, the
harness runs the plan and the check is false on the original code ->
CONFIRMED.
"""

from __future__ import annotations

import json
from pathlib import Path

from tracehound.cli import main
from mock_llm import MockLLMServer

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DEMO_SOURCE = EXAMPLES / "retry_ack.py"

_lines = DEMO_SOURCE.read_text(encoding="utf-8").splitlines()


def _line_of(fragment: str, start: int = 0) -> int:
    for i in range(start, len(_lines)):
        if fragment in _lines[i]:
            return i + 1  # 1-based
    raise AssertionError(f"fragment not found in demo source: {fragment!r}")


MODEL_JSON = {
    "states": [
        {
            "name": "retries",
            "description": "Global count of delivery attempts.",
            "citations": [{"start_line": _line_of("self.retries = 0"), "end_line": _line_of("self.retries = 0")}],
        },
        {
            "name": "acked",
            "description": "Set of acknowledged message ids.",
            "citations": [{"start_line": _line_of("self.acked = set()"), "end_line": _line_of("self.acked = set()")}],
        },
        {
            "name": "buffer",
            "description": "List of buffered message ids.",
            "citations": [{"start_line": _line_of("self.buffer = []"), "end_line": _line_of("self.buffer = []")}],
        },
    ],
    "events": [
        {
            "name": "send",
            "description": "Buffers a message id for delivery while the retry bound allows.",
            "citations": [
                {"start_line": _line_of("def send"), "end_line": _line_of("if msg_id in self.acked") + 2}
            ],
        },
        {
            "name": "ack",
            "description": "Acknowledges a message id and removes one buffer occurrence.",
            "citations": [
                {"start_line": _line_of("def ack"), "end_line": _line_of("self.buffer.remove(msg_id)") + 1}
            ],
        },
    ],
    "invariants": [
        {
            "name": "acked_not_pending",
            "description": "an acked message must never remain in the buffer",
            "citations": [
                {"start_line": _line_of("An acknowledged message must never remain"), "end_line": _line_of("An acknowledged message must never remain")}
            ],
        },
    ],
    "notes": "",
}

# A bounded TLA+ abstraction of RetryBuffer: message ids {1, 2}, at most
# MAX_RETRIES (3) buffered sends, ack removes one occurrence. The invariant
# is violated by Send(1), Send(1), Ack(1) — the demo's known bug.
SPEC_TLA = """\
---- MODULE Model ----
EXTENDS Integers, FiniteSets, Sequences
MsgIds == {1, 2}
VARIABLE buffer, acked, retries
Init == /\\ buffer = <<>>
        /\\ acked = {}
        /\\ retries = 0
Contains(s, id) == \\E i \\in 1..Len(s) : s[i] = id
RemoveOne(s, id) ==
    IF ~Contains(s, id) THEN s
    ELSE
        LET k == CHOOSE i \\in 1..Len(s) : s[i] = id
        IN SubSeq(s, 1, k - 1) \\o SubSeq(s, k + 1, Len(s))
Send(id) ==
    /\\ id \\notin acked
    /\\ retries' = retries + 1
    /\\ IF retries + 1 <= 3
       THEN buffer' = buffer \\o <<id>>
       ELSE buffer' = buffer
    /\\ acked' = acked
Ack(id) ==
    /\\ acked' = acked \\cup {id}
    /\\ buffer' = RemoveOne(buffer, id)
    /\\ retries' = retries
Next == \\E id \\in MsgIds : ((retries < 3 /\\ Send(id)) \\/ Ack(id))
Spec == Init /\\ [][Next]_<<buffer, acked, retries>>
acked_not_pending == \\A id \\in MsgIds : id \\in acked => ~Contains(buffer, id)
====
"""

CFG = "SPECIFICATION Spec\nINVARIANT acked_not_pending\n"

# The reproduction plan the mock LLM returns: instantiate RetryBuffer, drive
# the known-bug sequence send(a), send(a), ack(a), and check that the acked id
# is no longer buffered. The harness executes it; the trace's first two states
# are labelled 'Next' (no method counterpart -> wildcard) and the third is
# 'Ack' (enforced). Confirmed because the check is false on the original code.
REPRO_PLAN = {
    "setup": {"class": "RetryBuffer", "args": []},
    "steps": [
        {"method": "send", "args": ["a"]},
        {"method": "send", "args": ["a"]},
        {"method": "ack", "args": ["a"]},
    ],
    "check": "'a' not in obj.buffer",
}


def test_demo_end_to_end_confirmed(tmp_path, monkeypatch):
    runs_dir = tmp_path / "runs"
    responses = [
        json.dumps(MODEL_JSON),
        json.dumps({"verdict": "accept",
                    "reason": "the module docstring states the invariant explicitly"}),
        json.dumps({"tla": SPEC_TLA, "cfg": CFG,
                    "assumptions": [
                        "an Ack only arrives for a message that was previously "
                        "sent and is not yet acknowledged (Ack is guarded by the "
                        "buffer state, never spontaneous)",
                    ],
                    # The demo invariant is violated by the known bug, so the
                    # violation stands and the witness gate is moot; this
                    # witness only has to be form-valid.
                    "witnesses": {"acked_not_pending": {
                        "buffer": [], "acked": ["a"], "retries": 4}}}),
        json.dumps(REPRO_PLAN),
        # CONFIRMED requires the confirm-judge's explicit approval: the check
        # must follow from the cited requirement alone.
        json.dumps({"follows": True,
                    "reason": "the check captures exactly the requirement"}),
    ]
    with MockLLMServer(responses=responses) as srv:
        monkeypatch.setenv("TRACEHOUND_BASE_URL", srv.base_url)
        monkeypatch.setenv("TRACEHOUND_MODEL", "mock-model")
        monkeypatch.setenv("TRACEHOUND_API_KEY", "***" + "-key")
        exit_code = main(["run", str(DEMO_SOURCE), "--runs-dir", str(runs_dir)])

    assert exit_code == 0, "pipeline should complete"
    # runs/index.html lives next to the run dirs — count directories only.
    run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]

    record = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    assert record["stages"]["model"]["status"] == "ok"
    assert record["stages"]["spec"]["tlc_status"] == "violation"
    # regression (fix 3): the violated invariant is named, not a bare "Inv"
    assert record["stages"]["spec"]["tlc_invariant"] == "acked_not_pending"
    # findings now carry verification/trace/repro detail too — check the core
    assert record["finding"]["kind"] == "confirmed"
    assert record["finding"]["invariant"] == "acked_not_pending"
    assert record["finding"]["description"] == "an acked message must never remain in the buffer"

    # the counterexample trace ends with the acked message still buffered
    spec_json = json.loads((run_dir / "spec" / "spec.json").read_text(encoding="utf-8"))
    trace = spec_json.get("tlc_trace")
    assert trace, "expected a counterexample trace"
    # regression (fix 2): every traced state carries ALL variable values
    for s in trace:
        assert set(s["vars"]) >= {"buffer", "retries", "acked"}, s

    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "CONFIRMED" in report
    assert "acked_not_pending" in report

    # the harness executed the plan against the real module (no LLM-authored
    # test code): the plan and the runner output are recorded, and the report
    # shows the executed steps and the check in plain text
    repro_dir = run_dir / "repro" / "acked_not_pending"
    assert (repro_dir / "plan.json").is_file()
    assert (repro_dir / "repro_output.txt").is_file()
    assert "reproduction plan" in report
    assert "check: 'a' not in obj.buffer" in report
    # environment-event assumptions are listed next to the trace
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Environment assumptions" in report
    assert "previously sent" in report
    # the demo module itself was not modified by the run
    original = DEMO_SOURCE.read_text(encoding="utf-8")
    assert "BUG: no de-duplication" in original

    # HTML presentation: report.html next to report.md; the index lists the
    # run. Self-contained; the environment assumption reaches the page.
    assert (run_dir / "report.html").is_file()
    html_page = (run_dir / "report.html").read_text(encoding="utf-8")
    assert "acked_not_pending" in html_page
    assert "previously sent" in html_page
    assert "<script" not in html_page
    assert html_page.count("<details>") == 2
    index = (runs_dir / "index.html").read_text(encoding="utf-8")
    assert run_dir.name in index
