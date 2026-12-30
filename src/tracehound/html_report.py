"""Render runs/<id>/report.html and runs/index.html — the HTML presentation.

Presentation only: the verdict logic lives in pipeline.py and report.py, and
this module renders what they already decided (verdict labels are reused
from report.py, never redefined). Both pages are self-contained: inline CSS,
no scripts, no external resources, no server. Every piece of model or source
text is HTML-escaped before it lands in a page.

Fixed page order (André, 2026-12-28): verdict and broken promise -> the
check expression (clearly marked "written by the model, read this") -> the
executed steps as a timeline -> assumptions -> TLA+ spec and model,
collapsed.
"""

from __future__ import annotations

import html
import json
import sys
from datetime import datetime
from pathlib import Path

from .pipeline import RunRecord
from .report import _VERDICT_LABEL, _fmt_citations

_TS_FMT = "%Y-%m-%d %H:%M:%S"

# The marking André asked for, verbatim: the check expression is the one
# thing on the page a reader must scrutinise, because it is model-authored.
_MODEL_BADGE = "written by the model, read this"

_CSS = """\
body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
       margin: 0; background: #f6f7f9; color: #1a1d21; }
main { max-width: 960px; margin: 0 auto; padding: 24px 20px 48px; }
h1 { font-size: 1.5rem; margin: 0 0 4px; }
h2 { font-size: 1.15rem; margin: 0 0 10px; }
h3 { font-size: 1rem; margin: 16px 0 6px; }
a { color: #0b62d0; }
code { font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; }
.meta { color: #5c636a; font-size: .85rem; margin: 0 0 8px; }
section { background: #fff; border: 1px solid #e3e6ea; border-radius: 10px;
          padding: 16px 18px; margin: 14px 0; }
details { background: #fff; border: 1px solid #e3e6ea; border-radius: 10px;
          padding: 12px 16px; margin: 14px 0; }
summary { cursor: pointer; font-weight: 600; }
.verdict-banner { display: inline-block; font-weight: 700; letter-spacing: .04em;
  padding: 5px 14px; border-radius: 999px; font-size: 1rem; }
.verdict-confirmed { background: #fde8e8; color: #b42318; border: 1px solid #f3b4b0; }
.verdict-error { background: #fde8e8; color: #b42318; border: 1px solid #f3b4b0; }
.verdict-unconfirmed { background: #e7f6ec; color: #1a7f37; border: 1px solid #b7e0c3; }
/* Direct mode's negative outcome: the quiet styling — never the green
   "unconfirmed"/"correct" styling: nothing was demonstrated, which is not
   proof that the module is correct. */
.verdict-not_demonstrated { background: #eef1f4; color: #454f59; border: 1px solid #d4dae0; }
.verdict-observation { background: #fff4e0; color: #9a6700; border: 1px solid #f0d9a8; }
.verdict-inconclusive { background: #fff4e0; color: #9a6700; border: 1px solid #f0d9a8; }
.verdict-none { background: #eef1f4; color: #454f59; border: 1px solid #d4dae0; }
.verdict-unknown { background: #eef1f4; color: #454f59; border: 1px solid #d4dae0; }
blockquote.promise { margin: 8px 0; padding: 10px 14px; border-left: 4px solid #0b62d0;
  background: #f2f7fd; border-radius: 0 8px 8px 0; font-style: italic; }
.model-badge { display: inline-block; background: #1a1d21; color: #ffd43b;
  font-weight: 700; font-size: .8rem; letter-spacing: .03em;
  padding: 4px 10px; border-radius: 6px; margin: 6px 0; }
pre.check-expr { background: #1a1d21; color: #e6edf3; padding: 14px 16px;
  border-radius: 8px; overflow-x: auto; font-size: 1rem; margin: 4px 0 8px; }
.caveat, .section-note { color: #5c636a; font-size: .85rem; }
.check-block, .steps-block { margin: 12px 0; }
ul.timeline { list-style: none; margin: 8px 0; padding: 2px 0 2px 18px;
  border-left: 2px solid #d4dae0; }
ul.timeline li { position: relative; padding: 3px 0 3px 14px;
  font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; font-size: .9rem; }
ul.timeline li::before { content: ""; position: absolute; left: -24px; top: 9px;
  width: 8px; height: 8px; border-radius: 50%; background: #0b62d0; }
.check-result { margin: 8px 0 0; font-size: .9rem; }
table { border-collapse: collapse; width: 100%; font-size: .9rem; margin: 8px 0; }
th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid #e3e6ea;
  vertical-align: top; }
th { color: #5c636a; font-weight: 600; }
pre { background: #f2f4f6; border: 1px solid #e3e6ea; border-radius: 8px;
  padding: 12px 14px; overflow-x: auto; font-size: .85rem; }
.empty { color: #5c636a; font-style: italic; }
footer { color: #5c636a; font-size: .8rem; margin-top: 24px; }
"""


def _esc(value: object) -> str:
    """HTML-escape a value bound for a page. EVERY piece of model and source
    text passes through here before it lands in the document — nothing an
    LLM or the analyzed source wrote may become markup."""
    return html.escape("" if value is None else str(value), quote=True)


def _duration_str(started_at: str, finished_at: str) -> str:
    """Human duration between the run timestamps; "" when undecidable
    (missing or unparseable stamps, negative skew) — never a guess."""
    try:
        t0 = datetime.strptime(started_at, _TS_FMT)
        t1 = datetime.strptime(finished_at, _TS_FMT)
    except (TypeError, ValueError):
        return ""
    secs = int((t1 - t0).total_seconds())
    if secs < 0:
        return ""
    hours, rem = divmod(secs, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def _findings_list(record: RunRecord) -> list[dict]:
    return record.findings or ([record.finding] if record.finding else [])


def _finding_check(finding: dict) -> str | None:
    """The check expression the harness evaluated for one finding (from the
    reproduction plan); None when the finding carries no plan/check."""
    repro = finding.get("repro") or {}
    plan = repro.get("plan")
    if not isinstance(plan, dict):
        return None
    check = plan.get("check")
    if isinstance(check, str) and check.strip():
        return check
    return None


def _verdict_section(record: RunRecord) -> list[str]:
    finding = record.finding or {}
    kind = str(finding.get("kind", "unknown"))
    label = _VERDICT_LABEL.get(kind, kind.upper())
    inv = finding.get("invariant")
    desc = finding.get("description") or ""
    lines = [
        "<section>",
        "<h2>Verdict</h2>",
        f'<div class="verdict-banner verdict-{_esc(kind)}">{_esc(label)}</div>',
    ]
    if kind == "confirmed":
        lines.append("<h3>Broken promise</h3>")
        if desc:
            lines.append(f'<blockquote class="promise">{_esc(desc)}</blockquote>')
        lines.append(
            "<p>The invariant <code>" + _esc(inv) + "</code> is violated on the "
            "original code: the harness executed every step of the reproduction "
            "plan and the check evaluated to <strong>false</strong>.</p>"
        )
    elif kind == "unconfirmed":
        lines.append("<h3>The promise</h3>")
        if desc:
            lines.append(f'<blockquote class="promise">{_esc(desc)}</blockquote>')
        lines.append(
            "<p>The invariant <code>" + _esc(inv) + "</code> was "
            "<strong>not</strong> confirmed: the harness executed every step of "
            "the reproduction plan and the check evaluated to "
            "<strong>true</strong> on the original code.</p>"
        )
    elif kind == "observation":
        lines.append("<h3>The promise</h3>")
        if desc:
            lines.append(f'<blockquote class="promise">{_esc(desc)}</blockquote>')
        if getattr(record, "mode", "tla") == "direct":
            lines.append(
                "<p>The invariant <code>" + _esc(inv) + "</code> is "
                "<strong>not grounded</strong> in an explicit requirement — "
                "direct mode demonstrates only invariants whose cited "
                "requirement was verified; nothing was demonstrated for it.</p>"
            )
        else:
            lines.append(
                "<p>TLC violated the invariant <code>" + _esc(inv) + "</code>, but it "
                "is <strong>not grounded</strong> in an explicit requirement — "
                "reported as an observation, never as a confirmed bug.</p>"
            )
        verification = finding.get("verification") or {}
        reason = verification.get("reason")
        if reason:
            lines.append(
                '<p class="section-note">not grounded ('
                + _esc(verification.get("verdict")) + "): " + _esc(reason) + "</p>"
            )
    elif kind == "not_demonstrated":
        lines.append("<h3>The promise</h3>")
        if desc:
            lines.append(f'<blockquote class="promise">{_esc(desc)}</blockquote>')
        lines.append(
            "<p>The invariant <code>" + _esc(inv) + "</code> was "
            "<strong>not demonstrated</strong>: the harness executed the "
            "proposed call sequence(s) against the original code, and no "
            "execution plus confirm-judge agreement established a violation. "
            'This is never "no violation" and never proof that the module is '
            "correct.</p>"
        )
    elif kind == "none":
        lines.append(
            "<p>TLC model-checked the spec and found no violation of the "
            "modeled invariants.</p>"
        )
    elif kind == "inconclusive":
        lines.append(
            "<p>" + (_esc(desc) or "The analysis was inconclusive.") + "</p>"
        )
        reasons = finding.get("reasons") or finding.get("vacuity_reasons") or []
        if reasons:
            lines.append(
                '<p class="section-note">Reasons (the run is inconclusive, '
                "not a verdict):</p>"
            )
            lines.append(
                "<ul>" + "".join(f"<li>{_esc(r)}</li>" for r in reasons) + "</ul>"
            )
    elif kind == "error":
        detail = finding.get("detail") or finding.get("problems") or "see the stage status"
        if not isinstance(detail, str):
            detail = "; ".join(str(d) for d in detail)
        lines.append(
            "<p>The reproduction stage could not produce a conclusive "
            "reproduction. Detail: " + _esc(detail) + "</p>"
        )
    elif desc:
        lines.append(f"<p>{_esc(desc)}</p>")
    n_findings = len(record.findings or [])
    if n_findings > 1:
        lines.append(
            f'<p class="section-note">{n_findings} findings in total — see '
            "report.md.</p>"
        )
    if record.error:
        lines.append(
            f'<p class="section-note">Pipeline error: {_esc(record.error)}</p>'
        )
    lines.append("</section>")
    return lines


def _check_section(record: RunRecord) -> list[str]:
    lines = ["<section>", "<h2>Check expression</h2>"]
    blocks = [f for f in _findings_list(record) if _finding_check(f)]
    if not blocks:
        lines.append(
            '<p class="empty">No check expression recorded for this run.</p>'
        )
    for f in blocks:
        inv = f.get("invariant")
        lines.append('<div class="check-block">')
        if inv:
            lines.append(
                f'<p class="section-note">invariant <code>{_esc(inv)}</code></p>'
            )
        lines.append(f'<div class="model-badge">{_esc(_MODEL_BADGE)}</div>')
        lines.append(f'<pre class="check-expr">{_esc(_finding_check(f))}</pre>')
        lines.append("</div>")
    lines.append(
        '<p class="caveat">The check expression is LLM-authored. The harness '
        "verifies its form (allowlisted expressions only); it cannot verify "
        "that the check semantically captures the invariant — a wrong check "
        "can evaluate to false on correct code.</p>"
    )
    lines.append("</section>")
    return lines


def _steps_section(record: RunRecord) -> list[str]:
    lines = ["<section>", "<h2>Executed steps</h2>"]
    blocks = [
        f for f in _findings_list(record)
        if (f.get("repro") or {}).get("step_log")
    ]
    if not blocks:
        lines.append(
            '<p class="empty">No executed steps recorded for this run.</p>'
        )
    for f in blocks:
        repro = f.get("repro") or {}
        inv = f.get("invariant")
        lines.append('<div class="steps-block">')
        if inv:
            lines.append(f"<h3><code>{_esc(inv)}</code></h3>")
        lines.append('<ul class="timeline">')
        for step in repro["step_log"]:
            lines.append(f"<li>{_esc(step)}</li>")
        lines.append("</ul>")
        check_value = repro.get("check_value")
        if check_value is not None:
            lines.append(
                '<p class="check-result">the harness ran every step and the '
                "check evaluated to <strong>"
                + ("false" if check_value is False else "true")
                + "</strong></p>"
            )
        lines.append("</div>")
    lines.append("</section>")
    return lines


def _assumptions_section(record: RunRecord) -> list[str]:
    lines = ["<section>", "<h2>Assumptions</h2>"]
    artifacts = record.spec_artifacts
    assumptions = (
        list(getattr(artifacts, "assumptions", None) or [])
        if artifacts is not None
        else []
    )
    if assumptions:
        lines.append(
            '<p class="section-note">Environment assumptions — explicit '
            "preconditions on environment events (acks, replies, timeouts)."
            "</p>"
        )
        lines.append(
            "<ul>" + "".join(f"<li>{_esc(a)}</li>" for a in assumptions) + "</ul>"
        )
    else:
        lines.append('<p class="empty">None recorded.</p>')
    lines.append("</section>")
    return lines


def _trace_table(trace: list[dict]) -> list[str]:
    lines = [
        "<table><tr><th>state</th><th>step</th><th>variables</th></tr>"
    ]
    for s in trace:
        vars_text = ", ".join(
            f"{k} = {v}" for k, v in (s.get("vars") or {}).items()
        )
        lines.append(
            f"<tr><td>{_esc(s.get('number'))}</td>"
            f"<td>{_esc(s.get('description'))}</td>"
            f"<td><code>{_esc(vars_text)}</code></td></tr>"
        )
    lines.append("</table>")
    return lines


_WITNESS_LABELS = {
    "falsifiable": "falsifiable — witness verified by TLC",
    "not_falsified": "NOT established — witness did not falsify",
    "invalid": "NOT established — witness not type-correct",
    "inconclusive": "inconclusive — no valid witness",
    "not_needed": "not needed — invariant violated",
    "not_checked": "not checked — another invariant violated",
}


def _witness_label(w: dict) -> str:
    """Short human label for one witness-gate verdict (html report)."""
    return _WITNESS_LABELS.get(w.get("status"), str(w.get("status", "unknown")))


def _spec_details(record: RunRecord) -> list[str]:
    artifacts = record.spec_artifacts
    lines = ["<details>", "<summary>TLA+ spec and TLC check</summary>"]
    if artifacts is None:
        stage = record.stages.get("spec", {})
        lines.append(
            '<p class="empty">Not produced (stage status: '
            + _esc(stage.get("status", "missing"))
            + ").</p>"
        )
        problems = stage.get("problems") or []
        if problems:
            lines.append(
                "<ul>"
                + "".join(f"<li>{_esc(str(p)[:200])}</li>" for p in problems)
                + "</ul>"
            )
        lines.append("</details>")
        return lines
    lines.append(
        f'<p class="section-note">generation attempts: '
        f"{_esc(artifacts.attempts)} · TLC result: "
        f"<strong>{_esc(artifacts.tlc_status)}</strong>"
        + (
            f" (invariant <code>{_esc(artifacts.tlc_invariant)}</code>)"
            if artifacts.tlc_invariant
            else ""
        )
        + "</p>"
    )
    results = getattr(artifacts, "invariant_results", None) or []
    witnesses = {
        w.get("name"): w
        for w in (getattr(artifacts, "witness_results", None) or [])
    }
    if results:
        lines.append(
            "<table><tr><th>invariant</th><th>TLC status</th>"
            "<th>non-vacuous</th><th>falsifiability (witness gate)</th></tr>"
        )
        for r in results:
            status = str(r.get("status", ""))
            if r.get("vacuous"):
                status += " (vacuous — inconclusive)"
            vac = (
                "no"
                if r.get("vacuous")
                else ("yes" if status.startswith(("pass", "violation")) else "-")
            )
            w = witnesses.get(r.get("name"))
            label = _witness_label(w) if isinstance(w, dict) else "no witness recorded"
            lines.append(
                f"<tr><td><code>{_esc(r.get('name'))}</code></td>"
                f"<td>{_esc(status)}</td><td>{vac}</td><td>{_esc(label)}</td></tr>"
            )
        lines.append("</table>")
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
            lines.append(
                '<p class="section-note"><strong>Falsifiability NOT '
                "established — a pass would prove nothing:</strong></p>"
            )
            lines.append(
                "<ul>"
                + "".join(
                    f"<li><code>{_esc(str(w.get('name')))}</code>: "
                    f"{_esc(str(w.get('detail', '')))}</li>"
                    for w in unestablished
                )
                + "</ul>"
            )
    not_checked = getattr(artifacts, "not_checked", None) or []
    if not_checked:
        lines.append(
            '<p class="section-note"><strong>Not checked — claims not '
            "expressed as safety invariants:</strong></p>"
        )
        lines.append(
            "<ul>"
            + "".join(f"<li>{_esc(c)}</li>" for c in not_checked)
            + "</ul>"
        )
    liveness_nv = getattr(artifacts, "liveness_not_verified", None) or []
    if liveness_nv:
        lines.append(
            '<p class="section-note"><strong>Liveness NOT verified — safety '
            "checks only:</strong></p>"
        )
        lines.append(
            "<ul>"
            + "".join(
                f"<li><code>{_esc(str(n))}</code>: checked in the 'done or "
                "still pending' safety form only — the eventual-completion "
                "(liveness) claim was NOT verified</li>"
                for n in liveness_nv
            )
            + "</ul>"
        )
    vacuity_reasons = getattr(artifacts, "vacuity_reasons", None) or []
    if vacuity_reasons:
        if getattr(artifacts, "vacuous", False):
            lines.append(
                '<p class="section-note"><strong>Vacuity — the check is '
                "inconclusive, not a verdict:</strong></p>"
            )
        else:
            lines.append(
                '<p class="section-note"><strong>Inconclusive — the check '
                "produced no verdict:</strong></p>"
            )
        lines.append(
            "<ul>"
            + "".join(f"<li>{_esc(x)}</li>" for x in vacuity_reasons)
            + "</ul>"
        )
    if (artifacts.tla or "").strip():
        lines.append(f"<pre>{_esc(artifacts.tla.rstrip())}</pre>")
    if (artifacts.cfg or "").strip():
        lines.append('<p class="section-note">TLC config:</p>')
        lines.append(f"<pre>{_esc(artifacts.cfg.rstrip())}</pre>")
    if artifacts.tlc_trace:
        lines.append("<h3>Counterexample trace</h3>")
        lines.extend(_trace_table(artifacts.tlc_trace))
    lines.append("</details>")
    return lines


def _model_details(record: RunRecord) -> list[str]:
    lines = [
        "<details>",
        "<summary>Model — states, events, invariants</summary>",
    ]
    model = record.model
    if model is None:
        lines.append(
            '<p class="empty">Not produced (stage failed or skipped).</p>'
        )
        lines.append("</details>")
        return lines
    for kind, items in (
        ("States", model.states),
        ("Events", model.events),
        ("Invariants", model.invariants),
    ):
        lines.append(f"<h3>{_esc(kind)}</h3>")
        if not items:
            lines.append('<p class="empty">none</p>')
            continue
        lines.append(
            "<table><tr><th>name</th><th>description</th><th>cites</th></tr>"
        )
        for item in items:
            lines.append(
                f"<tr><td><code>{_esc(item.name)}</code></td>"
                f"<td>{_esc(item.description)}</td>"
                f"<td>{_esc(_fmt_citations(item))}</td></tr>"
            )
        lines.append("</table>")
    if model.notes:
        lines.append(f'<p class="section-note">Notes: {_esc(model.notes)}</p>')
    if model.merged:
        lines.append(
            '<p class="section-note">Merged logically identical '
            "invariants:</p><ul>"
        )
        for kept, dropped in model.merged.items():
            lines.append(
                f"<li><code>{_esc(kept)}</code> (merged: "
                + ", ".join("<code>" + _esc(d) + "</code>" for d in dropped)
                + ")</li>"
            )
        lines.append("</ul>")
    lines.append("</details>")
    return lines


def render_report_html(record: RunRecord) -> str:
    """One self-contained HTML page per run, in the fixed order: verdict and
    broken promise, the check expression, the executed steps, assumptions,
    then the TLA+ spec and the model (collapsed). Presentation only — the
    verdict and every value rendered here were decided upstream."""
    head = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>tracehound report — {_esc(record.run_id)}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        "<main>",
        "<header>",
        "<h1>tracehound report</h1>",
        '<p class="meta">run <code>'
        + _esc(record.run_id)
        + "</code> · started "
        + _esc(record.started_at)
        + " · finished "
        + _esc(record.finished_at or "(incomplete)")
        + " · source <code>"
        + _esc(record.source_path)
        + "</code> · mode "
        + _esc(getattr(record, "mode", "tla"))
        + " · python "
        + _esc(sys.version.split()[0])
        + ' · <a href="../index.html">all runs</a></p>',
        "</header>",
    ]
    body: list[str] = []
    body += _verdict_section(record)
    body += _check_section(record)
    body += _steps_section(record)
    body += _assumptions_section(record)
    body += _spec_details(record)
    body += _model_details(record)
    mode = getattr(record, "mode", "tla")
    if mode == "direct":
        footer_text = (
            "Generated by tracehound. Model and reproduction plans are "
            "LLM-produced; every reproduction execution was executed for real. "
            "A CONFIRMED verdict requires that the harness executed every step "
            "and the independent confirm-judge approved the check against the "
            "cited requirement; a NOT DEMONSTRATED outcome is never \"no "
            "violation\" and never proof that the module is correct. See "
            "report.md for the full breakdown (findings, grounding, stage "
            "status)."
        )
    else:
        footer_text = (
            "Generated by tracehound. Model, spec and reproduction plan are "
            "LLM-produced; every TLC run and every reproduction execution was "
            "executed for real. Invariants are never weakened to make a run pass, "
            "and an invariant is never reported as confirmed without a verified "
            "explicit requirement. See report.md for the full breakdown "
            "(findings, grounding, stage status)."
        )
    footer = [
        "<footer>",
        footer_text,
        "</footer>",
        "</main>",
        "</body>",
        "</html>",
    ]
    return "\n".join(head + body + footer) + "\n"


def _index_row(run_dir: Path) -> str:
    """One index row for one run directory: verdict, module, duration.
    Tolerates runs without a pipeline.json (the process died before the
    record was written); links to report.html, falling back to report.md."""
    run_id = run_dir.name
    href = None
    if (run_dir / "report.html").is_file():
        href = f"{run_id}/report.html"
    elif (run_dir / "report.md").is_file():
        href = f"{run_id}/report.md"
    try:
        data = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    module = "—"
    source_path = str(data.get("source_path") or "")
    if source_path:
        module = Path(source_path).stem or "—"
    kind = str((data.get("finding") or {}).get("kind") or "unknown")
    label = _VERDICT_LABEL.get(kind, kind.upper())
    started = str(data.get("started_at") or "")
    duration = _duration_str(started, str(data.get("finished_at") or "")) or "—"
    id_cell = (
        f'<a href="{_esc(href)}">{_esc(run_id)}</a>' if href else _esc(run_id)
    )
    return (
        f"<tr><td>{id_cell}</td><td>{_esc(module)}</td>"
        f'<td><span class="verdict-banner verdict-{_esc(kind)}">'
        f"{_esc(label)}</span></td>"
        f"<td>{_esc(duration)}</td><td>{_esc(started) or '—'}</td></tr>"
    )


def render_index_html(runs_dir: str | Path) -> str:
    """runs/index.html: every run with verdict, module and duration, newest
    first. Self-contained like the run pages; run ids sort chronologically,
    so the directory name order is the run order."""
    runs_dir = Path(runs_dir)
    run_dirs: list[Path] = []
    if runs_dir.is_dir():
        run_dirs = sorted(
            (
                p
                for p in runs_dir.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            ),
            key=lambda p: p.name,
            reverse=True,
        )
    rows = [_index_row(d) for d in run_dirs]
    lines = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>tracehound runs</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        "<main>",
        "<h1>tracehound runs</h1>",
        f'<p class="meta">{len(run_dirs)} run(s) — newest first.</p>',
        "<section>",
    ]
    if rows:
        lines.append(
            "<table><tr><th>run</th><th>module</th><th>verdict</th>"
            "<th>duration</th><th>started</th></tr>"
        )
        lines.extend(rows)
        lines.append("</table>")
    else:
        lines.append('<p class="empty">No runs recorded yet.</p>')
    lines += [
        "</section>",
        "<footer>Generated by tracehound. This index links to each run's "
        "report.html (or report.md for runs from before the HTML report).</footer>",
        "</main>",
        "</body>",
        "</html>",
    ]
    return "\n".join(lines) + "\n"