"""Shared run-artifact writing: report.md + report.html per run, plus the
runs index. ``tracehound run`` and ``tracehound eval`` both use it — the
eval summary links every run's report.html, so those files must exist."""

from __future__ import annotations

from pathlib import Path

from .html_report import render_index_html, render_report_html
from .pipeline import RunRecord
from .report import render_report


def write_run_reports(record: RunRecord, runs_dir: str | Path) -> None:
    """Write report.md + report.html into the run directory and regenerate
    runs/index.html (after this run's page exists — the index links it)."""
    (record.run_dir / "report.md").write_text(
        render_report(record), encoding="utf-8"
    )
    (record.run_dir / "report.html").write_text(
        render_report_html(record), encoding="utf-8"
    )
    index_path = Path(runs_dir) / "index.html"
    index_path.write_text(render_index_html(Path(runs_dir)), encoding="utf-8")