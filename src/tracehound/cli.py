"""Command-line interface: ``tracehound run <path>`` and
``tracehound eval <dir>``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import Config, ConfigError
from .evalcmd import EvalError, eval_totals, run_eval
from .pipeline import run_pipeline
from .repro import pytest_available
from .runreports import write_run_reports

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
        mode=args.mode,
    )
    # Report pages + the runs index: shared with `eval` (runreports).
    write_run_reports(record, args.runs_dir)
    report_path = record.run_dir / "report.md"
    html_path = record.run_dir / "report.html"
    index_path = Path(args.runs_dir) / "index.html"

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


def _cmd_eval(args: argparse.Namespace) -> int:
    eval_dir = Path(args.dir)
    if not eval_dir.is_dir():
        print(f"tracehound eval: eval dir not found: {eval_dir}", file=sys.stderr)
        return EXIT_USAGE
    if args.repeat < 1:
        print("tracehound eval: --repeat must be >= 1", file=sys.stderr)
        return EXIT_USAGE
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"tracehound eval: configuration error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not pytest_available():
        # The repro stage runs the harness as `python -m pytest`, so the CLI's
        # interpreter must be able to import pytest — a venv without it would
        # produce inconclusive repro stages instead of a verdict.
        print(
            "tracehound eval: pytest is not available in this interpreter "
            f"({sys.executable}); the repro stage needs it. Install it "
            "(pip install pytest) or run tracehound with an interpreter that "
            "has it.",
            file=sys.stderr,
        )
        return EXIT_PIPELINE_FAILED
    java = args.java or config.java
    jar = args.jar or (config.jar if config.jar else None)
    try:
        state = run_eval(
            eval_dir,
            config,
            repeat=args.repeat,
            resume=args.resume,
            runs_dir=args.runs_dir,
            java=java,
            jar=jar,
            module_name=args.module_name,
            mode=args.mode,
        )
    except EvalError as exc:
        print(f"tracehound eval: {exc}", file=sys.stderr)
        return EXIT_USAGE
    counts, disagreements = eval_totals(state)
    runs = sum(len(m["results"]) for m in state["modules"])
    print(f"tracehound eval {state['dir_name']}")
    print(
        f"  modules: {len(state['modules'])} · runs: {runs} · "
        f"repeat: {state['repeat']} · resume: {'yes' if state['resume'] else 'no'}"
    )
    commit_note = ""
    if state["src_dirty"]:
        commit_note = " (src/ modified — runs not reused)"
    elif state["commit"] == "unknown":
        commit_note = " (commit unknown — runs not reused)"
    print(
        f"  commit: {state['commit']}{commit_note} · model: {state['model']}"
    )
    print("  " + " · ".join(f"{label}: {n}" for label, n in counts.items() if n))
    if disagreements:
        print(f"  disagreements: {disagreements} module(s)")
    print(f"  summary: {eval_dir / 'summary.md'}")
    print(f"  html: {eval_dir / 'summary.html'}")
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
    run_p.add_argument(
        "--mode",
        choices=("tla", "direct"),
        default="tla",
        help="'tla' (default): model -> TLA+ -> TLC -> reproduction plan; "
             "'direct': the model proposes a call sequence and check that the "
             "harness executes against the original module (no TLA+/TLC)",
    )
    run_p.add_argument("--java", default=None, help="java executable (default: TRACEHOUND_JAVA or 'java')")
    run_p.add_argument("--jar", default=None, help="tla2tools.jar path (default: TRACEHOUND_JAR or auto)")
    eval_p = sub.add_parser(
        "eval",
        help="run every module in a directory and compare with expected.json",
    )
    eval_p.add_argument("dir", help="directory of modules to evaluate (must contain expected.json)")
    eval_p.add_argument("--repeat", type=int, default=1, help="runs per module; disagreements between runs are shown (default: 1)")
    eval_p.add_argument("--resume", action="store_true", help="skip finished runs (same mode, commit, model and module content)")
    eval_p.add_argument("--runs-dir", default="runs", help="where run directories are written (default: runs)")
    eval_p.add_argument("--module-name", default="Model", help="TLA+ module name (default: Model)")
    eval_p.add_argument(
        "--mode",
        choices=("tla", "direct"),
        default="tla",
        help="'tla' (default): model -> TLA+ -> TLC -> reproduction plan; "
             "'direct': the model proposes a call sequence and check that the "
             "harness executes against the original module (no TLA+/TLC)",
    )
    eval_p.add_argument("--java", default=None, help="java executable (default: TRACEHOUND_JAVA or 'java')")
    eval_p.add_argument("--jar", default=None, help="tla2tools.jar path (default: TRACEHOUND_JAR or auto)")
    args = parser.parse_args(argv)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "eval":
        return _cmd_eval(args)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
