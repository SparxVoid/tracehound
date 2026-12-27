"""Render runs/<id>/report.md from a RunRecord.

The report is the human-facing verdict: what was modeled, what TLC found,
whether the reproduction test confirmed the bug on the original code, and
exactly how each claim was produced. It is always written, even when stages
failed — a failed run gets a report that says so.
"""

from __future__ import annotations

import sys

from .pipeline import RunRecord

_VERDICT_LABEL = {
    "confirmed": "CONFIRMED",
    "unconfirmed": "UNCONFIRMED",
    "none": "NO VIOLATION FOUND",
    "error": "REPRODUCTION ERROR",
    "unknown": "UNKNOWN",
}


def _fmt_citations(item) -> str:
    if not item.citations:
        return "(none)"
    return ", ".join(
        f"L{c.start_line}-L{c.end_line}" if c.start_line != c.end_line else f"L{c.start_line}"
        for c in item.citations
    )


def _model_section(record: RunRecord) -> str:
    model = record.model
    if model is None:
        return "## Model\n\n_not produced (stage failed or skipped)_\n"
    lines = ["## Model", ""]
    for kind, items in (
        ("States", model.states),
        ("Events", model.events),
        ("Invariants", model.invariants),
    ):
        lines.append(f"### {kind}")
        lines.append("")
        if not items:
            lines.append("_none_")
            lines.append("")
            continue
        lines.append("| name | description | cites |")
        lines.append("|---|---|---|")
        for item in items:
            desc = item.description.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {item.name} | {desc} | {_fmt_citations(item)} |")
        lines.append("")
    if model.notes:
        lines.append(f"_Notes: {model.notes}_")
        lines.append("")
    return "\n".join(lines)


def _spec_section(record: RunRecord) -> str:
    stage = record.stages.get("spec", {})
    artifacts = record.spec_artifacts
    lines = ["## TLA+ spec and TLC check", ""]
    if artifacts is None:
        lines.append(f"_not produced (stage status: {stage.get('status', 'missing')})_")
        if stage.get("problems"):
            lines.append("")
            for p in stage["problems"]:
                lines.append(f"- {p}")
        lines.append("")
        return "\n".join(lines)
    lines.append(f"- generation attempts: {artifacts.attempts}")
    lines.append(f"- TLC result: **{artifacts.tlc_status}**"
                 + (f" (invariant `{artifacts.tlc_invariant}`)" if artifacts.tlc_invariant else ""))
    lines.append("")
    lines.append("```tla")
    lines.append(artifacts.tla.rstrip())
    lines.append("```")
    lines.append("")
    lines.append("TLC config:")
    lines.append("")
    lines.append("```")
    lines.append(artifacts.cfg.rstrip())
    lines.append("```")
    lines.append("")
    if artifacts.tlc_trace:
        lines.append("### Counterexample trace")
        lines.append("")
        lines.append("| state | step | variables |")
        lines.append("|---|---|---|")
        for s in artifacts.tlc_trace:
            vars_text = ", ".join(f"`{k}` = {v}" for k, v in s["vars"].items()).replace("|", "\\|")
            lines.append(f"| {s['number']} | {s['description']} | {vars_text} |")
        lines.append("")
    return "\n".join(lines)


def _repro_section(record: RunRecord) -> str:
    stage = record.stages.get("repro", {})
    result = record.repro_result
    lines = ["## Reproduction test", ""]
    if stage.get("status") == "skipped":
        lines.append("_skipped — TLC found no violation, so there is nothing to reproduce._")
        lines.append("")
        return "\n".join(lines)
    if result is None:
        lines.append(f"_not produced (stage status: {stage.get('status', 'missing')})_")
        for p in stage.get("problems", []):
            lines.append(f"- {p}")
        lines.append("")
        return "\n".join(lines)
    lines.append(f"- status: **{result.status}** (attempts: {result.attempts})")
    lines.append(f"- pytest exit code: {result.pytest_exit}")
    lines.append("")
    lines.append("Confirmation rule: a finding counts only if the test fails on the")
    lines.append("original code for the predicted reason — pytest exits non-zero AND a")
    lines.append("failure line carries the invariant marker. Anything else is unconfirmed.")
    lines.append("")
    lines.append("```python")
    lines.append(result.test_code.rstrip())
    lines.append("```")
    lines.append("")
    if result.pytest_output:
        tail = result.pytest_output.strip().splitlines()[-25:]
        lines.append("pytest output (tail):")
        lines.append("")
        lines.append("```")
        lines.extend(tail)
        lines.append("```")
        lines.append("")
    return "\n".join(lines)


def _stages_section(record: RunRecord) -> str:
    lines = ["## Stage status", "", "| stage | status | detail |", "|---|---|---|"]
    for name in ("model", "spec", "repro"):
        stage = record.stages.get(name, {"status": "missing"})
        detail = stage.get("status", "")
        if name == "spec" and record.spec_artifacts is not None:
            detail += f", tlc: {record.spec_artifacts.tlc_status}, attempts: {record.spec_artifacts.attempts}"
        if name == "repro" and record.repro_result is not None:
            detail += f", verdict: {record.repro_result.status}"
        if stage.get("problems"):
            detail += ", problems: " + "; ".join(str(p)[:120] for p in stage["problems"][:3])
        lines.append(f"| {name} | {stage.get('status', 'missing')} | {detail} |")
    lines.append("")
    return "\n".join(lines)


def render_report(record: RunRecord) -> str:
    finding = record.finding or {}
    kind = finding.get("kind", "unknown")
    label = _VERDICT_LABEL.get(kind, kind.upper())
    sections = [
        "# tracehound report",
        "",
        f"- run: `{record.run_id}`",
        f"- started: {record.started_at}",
        f"- finished: {record.finished_at or '(incomplete)'}",
        f"- source: `{record.source_path}`",
        f"- python: {sys.version.split()[0]}",
        "",
        "## Verdict",
        "",
        f"**{label}**",
        "",
    ]
    if kind == "confirmed":
        sections.append(
            f"The invariant `{finding.get('invariant')}` is violated on the original code: "
            "the generated reproduction test fails for the predicted reason."
        )
    elif kind == "unconfirmed":
        sections.append(
            f"The invariant `{finding.get('invariant')}` was **not** confirmed: the "
            "reproduction test did not fail on the original code for the predicted reason "
            "(see the reproduction section)."
        )
    elif kind == "none":
        sections.append("TLC model-checked the spec and found no violation of the modeled invariants.")
    elif kind == "error":
        sections.append(
            "The reproduction stage could not produce a conclusive test. "
            f"Detail: {finding.get('detail', finding.get('problems', 'see stage status'))}"
        )
    if record.error:
        sections.append("")
        sections.append(f"Pipeline error: {record.error}")
    sections.append("")
    sections.append(_model_section(record))
    sections.append(_spec_section(record))
    sections.append(_repro_section(record))
    sections.append(_stages_section(record))
    sections.append(
        "---\n"
        "_Generated by tracehound. Model, spec and test code are LLM-produced; "
        "every TLC run and pytest run above was executed for real. "
        "Invariants are never weakened to make a run pass._"
    )
    return "\n".join(sections) + "\n"
