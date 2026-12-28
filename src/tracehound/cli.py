"""Command-line interface: ``tracehound run <path>``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import Config, ConfigError
from .html_report import render_index_html, render_report_html
from .pipeline import run_pipeline
from .report import render_report
from .repro import pytest_available

EXIT_OK = 0
EXIT_PIPELINE_FAILED = 1
EXIT_USAGE = 2


def _cmd_run(args: argparse.Namespace) -> int:
    source = Path(args.path)
    if not source.is_file():
        print(f"tracehound: source file not found: {source}", file=sys.stderr)
        return EXIT_USAGE
    if source.suffix != ".py":
        print(f"tracehound: v1 targets Python modules only (.py): {source}", file=sys.stderr)
        return EXIT_USAGE
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"tracehound: configuration error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not pytest_available():
        # Review finding 3: the reproduction stage executes its plan through
        # a pytest-run harness template; without pytest every repro run
        # would be a bogus verdict. Fail fast instead.
        print(
            "tracehound: pytest is required but not importable — the "
            "reproduction stage cannot run. Install pytest (it is a declared "
            "dependency of tracehound).",
            file=sys.stderr,
        )
        return EXIT_PIPELINE_FAILED

    java = args.java or config.java
    jar = args.jar or (config.jar if config.jar else None)
    record = run_pipeline(
        source,
        config,
        runs_dir=args.runs_dir,
        java=java,
        jar=jar,
        module_name=args.module_name,
    )
    report_path = record.run_dir / "report.md"
    report_path.write_text(render_report(record), encoding="utf-8")
    # The HTML presentation: report.html next to report.md, and the runs
    # index regenerated AFTER this run's page exists (the index links it).
    html_path = record.run_dir / "report.html"
    html_path.write_text(render_report_html(record), encoding="utf-8")
    index_path = Path(args.runs_dir) / "index.html"
    index_path.write_text(render_index_html(Path(args.runs_dir)), encoding="utf-8")

    findings = record.findings or ([record.finding] if record.finding else [])
    summary = ", ".join(
        f"{f.get('kind')}:{f.get('invariant')}" if f.get("invariant") else str(f.get("kind", "unknown"))
        for f in findings
    )
    print(f"tracehound run {record.run_id}")
    print(f"  source: {record.source_path}")
    print(f"  stages: " + ", ".join(f"{k}={v.get('status')}" for k, v in record.stages.items()))
    print(f"  finding: {summary or 'unknown'}")
    print(f"  report: {report_path}")
    print(f"  html: {html_path}")
    print(f"  index: {index_path}")
    if record.error:
        print(f"  error: {record.error}", file=sys.stderr)
        return EXIT_PIPELINE_FAILED
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tracehound",
        description="Bug finder for concurrent and stateful code: "
        "model -> TLA+ -> TLC -> reproduction plan -> report.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="run the pipeline on a Python module")
    run_p.add_argument("path", help="path to the Python module to analyze")
    run_p.add_argument("--runs-dir", default="runs", help="where run directories are written (default: runs)")
    run_p.add_argument("--module-name", default="Model", help="TLA+ module name (default: Model)")
    run_p.add_argument("--java", default=None, help="java executable (default: TRACEHOUND_JAVA or 'java')")
    run_p.add_argument("--jar", default=None, help="tla2tools.jar path (default: TRACEHOUND_JAR or auto)")
    args = parser.parse_args(argv)
    if args.command == "run":
        return _cmd_run(args)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
