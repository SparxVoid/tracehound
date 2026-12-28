"""HTML presentation tests: escaping, the fixed page order, self-containment,
collapsed spec/model sections, and the runs index. Renderer only — no LLM,
no TLC, no pipeline: the records are built directly."""

from __future__ import annotations

import json
from pathlib import Path

from tracehound.html_report import render_index_html, render_report_html
from tracehound.model import Citation, ModelItem, StateModel
from tracehound.pipeline import RunRecord
from tracehound.spec import SpecArtifacts

HOSTILE = "<script>alert('x')</script>"


def _record(**overrides) -> RunRecord:
    """A minimal confirmed-run record carrying everything the page renders."""
    finding = {
        "kind": "confirmed",
        "invariant": "at_most_once_delivery",
        "description": "a message is delivered at most once",
        "repro": {
            "status": "confirmed",
            "check_value": False,
            "plan": {"check": "len(set(obj.delivered)) == len(obj.delivered)"},
            "step_log": ["1. receive(1) -> True", "2. receive(1) -> False"],
        },
    }
    fields = dict(
        run_id="20261228-090000-aaaaaa",
        source_path=r"C:\dev\exam\mod_f.py",
        run_dir=Path("runs/20261228-090000-aaaaaa"),
        started_at="2026-12-28 09:00:00",
        finished_at="2026-12-28 09:03:55",
        stages={},
        finding=finding,
        findings=[],
        model=StateModel(
            states=[ModelItem(kind="state", name="delivered",
                              description="delivered ids",
                              citations=[Citation(1, 1)])],
            events=[ModelItem(kind="event", name="receive",
                              description="receives an id",
                              citations=[Citation(2, 3)])],
            invariants=[ModelItem(kind="invariant",
                                  name="at_most_once_delivery",
                                  description="a message is delivered at most once",
                                  citations=[Citation(4, 4)])],
        ),
        spec_artifacts=SpecArtifacts(
            module_name="Model",
            tla="---- MODULE Model ----\nX == 1\n====\n",
            cfg="SPECIFICATION Spec\n",
            attempts=1,
            tlc_status="violation",
            assumptions=["acks may be delayed arbitrarily"],
        ),
        error="",
    )
    fields.update(overrides)
    if not fields["findings"]:
        fields["findings"] = [fields["finding"]]
    return RunRecord(**fields)


def test_html_report_escapes_model_and_source_text():
    """Every piece of model and source text is HTML-escaped: nothing an LLM
    or the analyzed source wrote can become markup in the page."""
    record = _record(
        source_path=r"C:\dev\exam\<mod>.py",
        finding={
            "kind": "confirmed",
            "invariant": HOSTILE,
            "description": 'a < b & c > d "quoted" ' + HOSTILE,
            "repro": {
                "status": "confirmed",
                "check_value": False,
                "plan": {"check": "<img src=x onerror=alert(1)>"},
                "step_log": ["1. <b>receive</b> & reset -> True"],
            },
        },
        model=StateModel(
            states=[ModelItem(kind="state", name=HOSTILE,
                              description="d & <d>", citations=[Citation(1, 1)])],
        ),
        spec_artifacts=SpecArtifacts(
            module_name="Model",
            tla="---- MODULE Model ----\n(* " + HOSTILE + " *)\nX == 1\n====\n",
            cfg="SPECIFICATION Spec\n",
            attempts=1,
            assumptions=["ack < sent & > recv"],
        ),
    )
    page = render_report_html(record)
    # no raw markup from the data survived ...
    assert "<script>" not in page
    assert "<img" not in page
    assert "<b>" not in page
    assert "<mod>" not in page
    # ... but the escaped text is all there, readable
    assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "a &lt; b &amp; c &gt; d &quot;quoted&quot;" in page
    assert "1. &lt;b&gt;receive&lt;/b&gt; &amp; reset -&gt; True" in page
    assert "&lt;mod&gt;.py" in page
    assert "ack &lt; sent &amp; &gt; recv" in page
    assert "d &amp; &lt;d&gt;" in page


def test_html_report_page_order_is_fixed():
    """The page order is fixed: verdict and broken promise, the check
    expression (marked as model-written), the executed steps, assumptions,
    then the TLA+ spec and the model (collapsed)."""
    page = render_report_html(_record())
    anchors = [
        "<h2>Verdict</h2>",
        "<h2>Check expression</h2>",
        "written by the model, read this",
        "<h2>Executed steps</h2>",
        "<h2>Assumptions</h2>",
        "<summary>TLA+ spec and TLC check</summary>",
        "<summary>Model",
    ]
    positions = [page.find(a) for a in anchors]
    assert all(p >= 0 for p in positions), f"missing section: {anchors}"
    assert positions == sorted(positions), f"sections out of order: {positions}"


def test_html_report_is_self_contained_and_collapsed():
    """No dependencies, no server, no external resources: no scripts, no
    external references, no URLs. The spec and model are collapsed."""
    page = render_report_html(_record())
    assert "<script" not in page
    assert "<link" not in page
    assert "<img" not in page
    assert "src=" not in page
    assert "http://" not in page
    assert "https://" not in page
    assert "@import" not in page
    assert page.count("<details>") == 2
    assert "<details open" not in page


def test_index_html_lists_runs_with_verdict_module_and_duration(tmp_path):
    runs = tmp_path / "runs"
    d1 = runs / "20261228-090000-aaaaaa"
    d2 = runs / "20261228-080000-bbbbbb"
    d3 = runs / "20261227-070000-cccccc"
    for d in (d1, d2, d3):
        d.mkdir(parents=True)
    (d1 / "report.html").write_text("<html></html>", encoding="utf-8")
    (d2 / "report.md").write_text("# older run\n", encoding="utf-8")
    (d1 / "pipeline.json").write_text(json.dumps({
        "run_id": "20261228-090000-aaaaaa",
        "source_path": r"C:\dev\exam\mod_f.py",
        "started_at": "2026-12-28 09:00:00",
        "finished_at": "2026-12-28 09:03:55",
        "finding": {"kind": "confirmed", "invariant": "at_most_once_delivery"},
        "error": "",
    }), encoding="utf-8")
    (d2 / "pipeline.json").write_text(json.dumps({
        "run_id": "20261228-080000-bbbbbb",
        "source_path": r"C:\dev\exam\<b>mod.py",
        "started_at": "2026-12-28 08:00:00",
        "finished_at": "",
        "finding": {"kind": "none"},
        "error": "",
    }), encoding="utf-8")
    page = render_index_html(runs)
    # newest first (run ids sort chronologically)
    assert page.find("20261228-090000-aaaaaa") < page.find("20261228-080000-bbbbbb")
    assert page.find("20261228-080000-bbbbbb") < page.find("20261227-070000-cccccc")
    # verdict, module, duration
    assert "CONFIRMED" in page
    assert "NO VIOLATION FOUND" in page
    assert "mod_f" in page
    assert "3m 55s" in page
    # a run without pipeline.json still gets a row — verdict unknown,
    # no duration fabricated
    assert "UNKNOWN" in page
    assert "20261227-070000-cccccc" in page
    # links: report.html when present, report.md as the fallback
    assert 'href="20261228-090000-aaaaaa/report.html"' in page
    assert 'href="20261228-080000-bbbbbb/report.md"' in page
    # the module text from the source path is escaped
    assert "&lt;b&gt;mod" in page
    assert "<b>" not in page
    # an incomplete run (no finished_at) shows no duration
    assert "<td>—</td>" in page


def test_index_html_without_runs_dir(tmp_path):
    page = render_index_html(tmp_path / "nope")
    assert "No runs recorded yet." in page