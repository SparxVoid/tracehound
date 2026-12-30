"""Render runs/<id>/report.md from a RunRecord.

The report is the human-facing verdict: what was modeled, whether each
invariant is grounded in an explicit requirement, what TLC found per
invariant, and whether a harness-executed reproduction plan confirmed a bug
on the original code. It is always written, even when stages failed — a
failed run gets a report that says so.
"""

from __future__ import annotations

import sys

from .pipeline import RunRecord

_VERDICT_LABEL = {
    "confirmed": "CONFIRMED",
    "unconfirmed": "UNCONFIRMED",
    "not_demonstrated": "NOT DEMONSTRATED",
    "observation": "OBSERVATION",
    "none": "NO VIOLATION FOUND",
    "inconclusive": "INCONCLUSIVE",
    "error": "REPRODUCTION ERROR",
    "unknown": "UNKNOWN",
}


def _assumptions_lines(assumptions: list[str] | None) -> list[str]:
    """Environment-event preconditions, printed next to each trace."""
    if not assumptions:
        return []
    lines = ["Environment assumptions (preconditions on environment events):", ""]
    for a in assumptions:
        lines.append(f"- {a}")
    lines.append("")
    return lines


def _fmt_citations(item) -> str:
    if not item.citations:
        return "(none)"
    def one(c) -> str:
        prefix = "R" if c.file == "requirements" else "L"
        return f"{prefix}{c.start_line}" if c.start_line == c.end_line else f"{prefix}{c.start_line}-{prefix}{c.end_line}"
    return ", ".join(one(c) for c in item.citations)


def _trace_table(trace: list[dict]) -> list[str]:
    lines = [
        "| state | step | variables |",
        "|---|---|---|",
    ]
    for s in trace:
        vars_text = ", ".join(f"`{k}` = {v}" for k, v in s["vars"].items()).replace("|", "\\|")
        lines.append(f"| {s['number']} | {s['description']} | {vars_text} |")
    lines.append("")
    return lines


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
    if model.merged:
        lines.append("Merged logically identical invariants:")
        lines.append("")
        for kept, dropped in model.merged.items():
            lines.append(f"- `{kept}` (merged: {', '.join(f'`{d}`' for d in dropped)})")
        lines.append("")
    return "\n".join(lines)


def _grounding_section(record: RunRecord) -> str:
    """Which invariants are grounded in an explicit requirement.

    An invariant without grounding can never be reported as a confirmed
    bug — only as an observation.
    """
    lines = ["## Invariant grounding", ""]
    checks = record.invariant_checks
    if not checks:
        lines.append("_not produced (model stage failed or no invariants)_")
        lines.append("")
        return "\n".join(lines)
    lines.append("An invariant counts as a confirmed bug only when an explicit")
    lines.append("requirement (docstring or requirements file) states it AND an")
    lines.append("adversarial check could not reject that claim. Otherwise it is")
    lines.append("reported as an observation.")
    lines.append("")
    lines.append("| invariant | grounded | verdict | reason |")
    lines.append("|---|---|---|---|")
    for c in checks:
        reason = c.reason.replace("|", "\\|").replace("\n", " ")[:200]
        lines.append(f"| {c.name} | {'yes' if c.grounded else 'no'} | {c.verdict} | {reason} |")
    lines.append("")
    return "\n".join(lines)


_WITNESS_LABELS = {
    "falsifiable": "falsifiable — witness verified by TLC",
    "not_falsified": "NOT established — witness did not falsify",
    "invalid": "NOT established — witness not type-correct",
    "inconclusive": "inconclusive — no valid witness",
    "not_needed": "not needed — invariant violated",
    "not_checked": "not checked — another invariant violated",
}


def _witness_label(w: dict | None) -> str:
    """Short human label for one witness-gate verdict."""
    if not w:
        return "no witness recorded"
    return _WITNESS_LABELS.get(w.get("status"), str(w.get("status", "unknown")))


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
    results = getattr(artifacts, "invariant_results", None) or []
    witnesses = {
        w.get("name"): w
        for w in (getattr(artifacts, "witness_results", None) or [])
    }
    if results:
        lines.append("- TLC runs (one per invariant, so no violation can hide another):")
        lines.append("")
        lines.append("| invariant | TLC status | non-vacuous | falsifiability (witness gate) |")
        lines.append("|---|---|---|---|")
        for r in results:
            status = r["status"]
            if r.get("vacuous"):
                status += " (vacuous — inconclusive)"
            vac = "no" if r.get("vacuous") else ("yes" if status.startswith(("pass", "violation")) else "-")
            lines.append(f"| {r['name']} | {status} | {vac} | {_witness_label(witnesses.get(r['name']))} |")
        lines.append("")
        # "not_checked" is excluded on purpose: the gate was skipped by
        # design (another invariant was violated — the verdict is not
        # "none"), not attempted-and-failed like the statuses below.
        unestablished = [
            w for w in witnesses.values()
            if w.get("status") not in (
                "falsifiable", "not_needed", "not_checked",
            )
        ]
        if unestablished:
            lines.append("**Falsifiability NOT established — a pass would prove nothing:**")
            lines.append("")
            for w in unestablished:
                lines.append(f"- `{w.get('name')}`: {w.get('detail', '')}")
            lines.append("")
    else:
        lines.append(f"- TLC result: **{artifacts.tlc_status}**"
                     + (f" (invariant `{artifacts.tlc_invariant}`)" if artifacts.tlc_invariant else ""))
        lines.append("")
    not_checked = getattr(artifacts, "not_checked", None) or []
    if not_checked:
        lines.append("**Not checked — claims not expressed as safety invariants:**")
        lines.append("")
        for claim in not_checked:
            lines.append(f"- {claim}")
        lines.append("")
    liveness_nv = getattr(artifacts, "liveness_not_verified", None) or []
    if liveness_nv:
        lines.append("**Liveness NOT verified — safety checks only:**")
        lines.append("")
        for name in liveness_nv:
            lines.append(
                f"- `{name}`: checked in the 'done or still pending' safety form "
                "only — the eventual-completion (liveness) claim was NOT verified"
            )
        lines.append("")
    vacuity_reasons = getattr(artifacts, "vacuity_reasons", None) or []
    if vacuity_reasons:
        if getattr(artifacts, "vacuous", False):
            lines.append("**Vacuity — the check is inconclusive, not a verdict:**")
        else:
            lines.append("**Inconclusive — the check produced no verdict:**")
        lines.append("")
        for reason in vacuity_reasons:
            lines.append(f"- {reason}")
        lines.append("")
    if artifacts.tla.strip() or artifacts.cfg.strip():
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
        lines.extend(_trace_table(artifacts.tlc_trace))
        lines.extend(_assumptions_lines(getattr(artifacts, "assumptions", None)))
    return "\n".join(lines)


def _findings_section(record: RunRecord) -> str:
    findings = record.findings or ([record.finding] if record.finding else [])
    lines = ["## Findings", ""]
    if not findings:
        lines.append("_none recorded_")
        lines.append("")
        return "\n".join(lines)
    for f in findings:
        kind = f.get("kind", "unknown")
        label = _VERDICT_LABEL.get(kind, kind.upper())
        inv = f.get("invariant")
        heading = f"### {label}" + (f" — `{inv}`" if inv else "")
        lines.append(heading)
        lines.append("")
        if f.get("description"):
            lines.append(f.get("description"))
            lines.append("")
        verification = f.get("verification")
        if kind == "observation" and verification:
            lines.append(f"- **not grounded** ({verification.get('verdict')}): "
                         f"{verification.get('reason', '')}")
            cited = (verification.get("cited_text") or "").strip()
            if cited:
                lines.append("- cited requirement text:")
                lines.append("")
                lines.append("  ```text")
                for cl in cited.splitlines():
                    lines.append(f"  {cl}")
                lines.append("  ```")
            lines.append("")
            if getattr(record, "mode", "tla") == "direct":
                lines.append("  Reported as an **observation**, never as a confirmed bug:")
                lines.append("  direct mode demonstrates only invariants whose cited")
                lines.append("  requirement was verified; nothing was demonstrated for it.")
            else:
                lines.append("  Reported as an **observation**, never as a confirmed bug:")
                lines.append("  TLC violated the invariant, but no explicit requirement")
                lines.append("  was verified to support it.")
            lines.append("")
        elif kind == "error":
            lines.append(f"- detail: {f.get('detail', 'see stage status')}")
            lines.append("")
        repro = f.get("repro")
        if repro:
            lines.append(f"- reproduction: **{repro['status']}** "
                         f"(attempts: {repro['attempts']}, runner exit: {repro.get('exec_exit')})")
            for p in repro.get("problems", []):
                lines.append(f"  - {p}")
            check_value = repro.get("check_value")
            if check_value is not None:
                lines.append(
                    f"- the harness ran every step and the check evaluated to "
                    f"**{'false' if check_value is False else 'true'}**"
                )
            plan_text = (repro.get("plan_text") or "").strip()
            if plan_text:
                lines.append("- reproduction plan (the harness executed this):")
                lines.append("")
                lines.append("```text")
                for pl in plan_text.splitlines():
                    lines.append(f"  {pl}")
                lines.append("```")
                lines.append("")
            step_log = repro.get("step_log") or []
            if step_log:
                lines.append("- steps the harness executed, in order:")
                lines.append("")
                lines.append("```text")
                for sl in step_log:
                    lines.append(f"  {sl}")
                lines.append("```")
                lines.append("")
            if repro.get("exec_tail"):
                lines.append("runner output (tail):")
                lines.append("")
                lines.append("```")
                lines.extend(repro["exec_tail"])
                lines.append("```")
                lines.append("")
        if f.get("trace"):
            lines.append(f"Counterexample trace for `{inv or 'the invariant'}`:")
            lines.append("")
            lines.extend(_trace_table(f["trace"]))
            lines.extend(_assumptions_lines(
                getattr(record.spec_artifacts, "assumptions", None)
            ))
        reasons = f.get("vacuity_reasons") or f.get("reasons")
        if reasons:
            lines.append("Reasons (the run is inconclusive, not a verdict):")
            lines.append("")
            for reason in reasons:
                lines.append(f"- {reason}")
            lines.append("")
    return "\n".join(lines)


def _stages_section(record: RunRecord) -> str:
    lines = ["## Stage status", "", "| stage | status | detail |", "|---|---|---|"]
    for name in ("model", "spec", "repro"):
        stage = record.stages.get(name, {"status": "missing"})
        detail = stage.get("status", "")
        if name == "model" and stage.get("verification"):
            grounded = sum(1 for c in stage["verification"].values() if c.get("grounded"))
            detail += f", grounded invariants: {grounded}/{len(stage['verification'])}"
        if name == "spec" and record.spec_artifacts is not None:
            detail += f", tlc: {record.spec_artifacts.tlc_status}, attempts: {record.spec_artifacts.attempts}"
        if name == "spec" and stage.get("reason"):
            detail += f", {stage['reason']}"
        if name == "repro" and stage.get("repro_statuses"):
            detail += f", repro: {', '.join(stage['repro_statuses'])}"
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
        f"- mode: {getattr(record, 'mode', 'tla')}",
        f"- python: {sys.version.split()[0]}",
        "",
        "## Verdict",
        "",
        f"**{label}**",
        "",
    ]
    inv = finding.get("invariant")
    mode = getattr(record, "mode", "tla")
    if kind == "confirmed":
        sections.append(
            f"The invariant `{inv}` is violated on the original code: the harness "
            "executed every step of the reproduction plan and the check evaluated "
            "to false."
        )
    elif kind == "unconfirmed":
        sections.append(
            f"The invariant `{inv}` was **not** confirmed: the harness executed "
            "every step of the reproduction plan and the check evaluated to true "
            "on the original code (see Findings)."
        )
    elif kind == "not_demonstrated":
        sections.append(
            f"The invariant `{inv}` was **not demonstrated**: the harness executed "
            "the proposed call sequence(s) against the original code, and no "
            "execution plus confirm-judge agreement established a violation (see "
            "Findings). This is never \"no violation\" and never proof that the "
            "module is correct."
        )
    elif kind == "observation":
        if mode == "direct":
            sections.append(
                f"The invariant `{inv}` is **not grounded** in an explicit "
                "requirement — direct mode demonstrates only invariants whose "
                "cited requirement was verified; nothing was demonstrated for "
                "it (see Findings)."
            )
        else:
            sections.append(
                f"TLC violated the invariant `{inv}`, but it is **not grounded** in an "
                "explicit requirement — reported as an observation, never as a confirmed "
                "bug (see Findings)."
            )
    elif kind == "none":
        sections.append("TLC model-checked the spec and found no violation of the modeled invariants.")
    elif kind == "inconclusive":
        reasons = finding.get("reasons") or finding.get("vacuity_reasons") or []
        sections.append(
            "The analysis was **inconclusive**: no valid verdict on the "
            "invariants could be produced. This is never reported as \"no "
            "violation\". Reasons:"
        )
        for reason in reasons:
            sections.append(f"- {reason}")
    elif kind == "error":
        sections.append(
            "The reproduction stage could not produce a conclusive reproduction. "
            f"Detail: {finding.get('detail', finding.get('problems', 'see stage status'))}"
        )
    n_findings = len(record.findings or [])
    if n_findings > 1:
        sections.append(f"({n_findings} findings in total — see Findings.)")
    if record.error:
        sections.append("")
        sections.append(f"Pipeline error: {record.error}")
    sections.append("")
    sections.append(_model_section(record))
    sections.append(_grounding_section(record))
    sections.append(_spec_section(record))
    sections.append(_findings_section(record))
    sections.append(_stages_section(record))
    mode = getattr(record, "mode", "tla")
    if mode == "direct":
        preamble = (
            "_Generated by tracehound. Model and reproduction plans are "
            "LLM-produced; every reproduction execution above was executed "
            "for real. "
        )
        confirmation = (
            "A CONFIRMED verdict requires that the harness itself executed every "
            "step of the plan — calling only public methods of the target module — "
            "that the allowlisted check evaluated to false on the original code, "
            "and that the independent confirm-judge approved the check against "
            "the cited requirement. A NOT DEMONSTRATED outcome is never \"no "
            "violation\" and never proof that the module is correct. "
        )
    else:
        preamble = (
            "_Generated by tracehound. Model, spec and reproduction plan are "
            "LLM-produced; every TLC run and every reproduction execution above "
            "was executed for real. "
        )
        confirmation = (
            "A CONFIRMED verdict requires that the harness itself executed every "
            "step of the plan — calling only public methods of the target module, "
            "in the trace's action order — and that the allowlisted check "
            "evaluated to false on the original code. "
        )
    sections.append(
        "---\n"
        + preamble
        + "Invariants are never weakened to make a run pass, and an invariant "
        "is never reported as confirmed without a verified explicit requirement. "
        + confirmation
        + "Even so, this cannot prove that the check expression faithfully "
        "captures the invariant: a wrong check can evaluate to false on correct "
        "code. It also cannot prove that the module was exercised in every "
        "relevant respect — only in the ways the plan drives it._"
    )
    return "\n".join(sections) + "\n"
