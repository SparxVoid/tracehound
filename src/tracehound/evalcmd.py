"""Eval command: run every module in a directory, compare with expected.json,
write summary.md + summary.html.

``tracehound eval <dir>`` runs the full pipeline on every top-level ``*.py``
module in ``<dir>`` (sorted), compares each run's verdict with
``<dir>/expected.json`` (per module: ``"buggy"`` or ``"correct"``) and writes
``<dir>/summary.md`` + ``<dir>/summary.html``. Verdict logic is the
pipeline's — this module only classifies and presents; it never changes what
a run concludes.

Classification of one run (expected x pipeline finding kind):

- ``inconclusive`` / ``error`` / unknown kind -> **inconclusive** — never
  counted as correct (André, 2026-12-28), and never as a hit or a miss: no
  valid signal to compare.
- expected ``buggy``: ``confirmed`` -> **hit**, always flagged as a
  **candidate hit** — the check expression is LLM-authored and the summary
  shows it (with the executed steps) next to the classification so a human
  can judge; every other kind -> **miss** (an observation is not grounded —
  per eval/expected.md an honest run may end in observations, but only a
  confirmed finding counts as a hit, and this eval is deliberately strict).
- expected ``correct``: a clean ``none`` -> **correct**; ``confirmed`` ->
  **false alarm**; ``unconfirmed`` or ``observation`` -> **unconfirmed
  signal** — never counted as correct.
- no expected.json entry for the module -> listed, **no expectation**,
  never classified.

Robustness and durability:

- One failing module never stops the rest: every run is wrapped, an
  unexpected exception becomes an error result (inconclusive) and the eval
  continues.
- Results are written as they arrive: summary.md + summary.html are
  re-rendered after every run (and every reused run), so an interrupted eval
  still has a live, partial summary.
- Every run gets its report pages (report.md + report.html) and the runs
  index is regenerated — the shared ``runreports.write_run_reports`` used
  by ``tracehound run`` too — so every summary link resolves.
- ``--repeat N`` runs each module N times; the summary shows disagreement
  between runs (different verdict kinds).
- ``--resume`` skips finished runs: a run directory is reused only when it
  succeeded (empty pipeline error, finding kind other than error/unknown —
  a genuine inconclusive verdict IS reusable) and its ``eval_meta.json``
  matches the current commit, model and module content (sha256). The commit
  resolves from the tracehound source location, never the cwd; an unknown
  commit or modified tracked files under ``src/`` is recorded and blocks
  reuse (the code that produced earlier runs may differ). The meta file is
  written by this module only, so plain ``run`` directories are never
  picked up.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from .config import Config
from .html_report import _CSS, _esc
from .pipeline import RunRecord, run_pipeline
from .runreports import write_run_reports

_TS_FMT = "%Y-%m-%d %H:%M:%S"

_CLASS_ORDER = (
    "hit (candidate)",
    "miss",
    "false alarm",
    "unconfirmed signal",
    "no finding",
    "correct",
    "inconclusive",
    "no expectation",
)

_MD_LEGEND = """\
Classification (per run; totals count every run). On a **buggy** module a
confirmed finding is only a **candidate hit** — its check expression and the
executed steps are shown next to it so a human can judge; every other outcome
is a miss (an observation is not grounded — never a hit). On a **correct**
module a clean `none` is correct; a confirmed finding is a **false alarm**;
an unconfirmed or observation run is an **unconfirmed signal** — never
counted as correct. In **direct** mode a not-demonstrated run on a correct
module is **no finding** — the harness demonstrated nothing; no finding is
NOT a proof that the module is correct. A run that is inconclusive or errored
is **never counted as correct**. Modules without an expected.json entry are
listed but not classified."""


class EvalError(Exception):
    """Usage/input error (bad directory, bad expected.json, bad flags)."""


def _ts() -> str:
    return time.strftime(_TS_FMT)


def _module_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# The tracehound source location: src/tracehound/evalcmd.py -> repo root.
# The commit is resolved from HERE, never from the cwd (review finding 5).
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _git_output(args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _resolve_commit() -> tuple[str, bool]:
    """(short commit, src/ dirty) for the tracehound checkout.

    An unknown commit, or modified tracked files under ``src/``, means the
    code that produced earlier runs may differ: the caller records it and
    must not reuse runs."""
    sha = _git_output(["rev-parse", "--short", "HEAD"])
    dirty = bool(
        _git_output(
            ["status", "--porcelain", "--untracked-files=no", "--", "src/"]
        )
    )
    return sha or "unknown", dirty


def _discover_modules(eval_dir: Path) -> list[Path]:
    modules = sorted(
        p for p in eval_dir.iterdir() if p.is_file() and p.suffix == ".py"
    )
    if not modules:
        raise EvalError(f"no modules (*.py) found in {eval_dir}")
    return modules


def _load_expected(eval_dir: Path) -> dict:
    path = eval_dir / "expected.json"
    if not path.is_file():
        raise EvalError(f"expected.json not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EvalError(f"expected.json is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise EvalError(
            "expected.json must be a JSON object {module: 'buggy'|'correct'}"
        )
    for key, value in data.items():
        if not isinstance(key, str) or value not in ("buggy", "correct"):
            raise EvalError(
                f"expected.json[{key!r}] must be 'buggy' or 'correct', "
                f"got {value!r}"
            )
    return data


def _classify(expected: str | None, kind: str) -> tuple[str, bool]:
    """(classification, candidate) for one run. See the module docstring for
    the full mapping — the rules are: inconclusive/error is never correct;
    confirmed on buggy is only a candidate hit."""
    if kind in ("inconclusive", "error", "unknown"):
        return "inconclusive", False
    if expected == "buggy":
        if kind == "confirmed":
            return "hit", True
        return "miss", False
    if expected == "correct":
        if kind == "none":
            return "correct", False
        if kind == "confirmed":
            return "false alarm", False
        if kind == "not_demonstrated":
            # Direct mode: nothing was demonstrated on a correct module.
            # Its own class — deliberately NOT "correct": a not-demonstrated
            # run is not a proof that the module is correct.
            return "no finding", False
        if kind in ("unconfirmed", "observation"):
            # A bug signal the pipeline itself did not stand behind — its
            # own class, never counted as correct (review finding 3).
            return "unconfirmed signal", False
    return "no expectation", False


def _class_label(classification: str) -> str:
    return "hit (candidate)" if classification == "hit" else classification


def _check_blocks(finding: dict, findings: list) -> list[dict]:
    """One block per finding that carries a reproduction plan: the check
    expression (model-authored — shown for human judgment) and the executed
    steps."""
    blocks = []
    for f in findings or ([finding] if finding else []):
        repro = f.get("repro") or {}
        plan = repro.get("plan")
        if not isinstance(plan, dict):
            continue
        check = plan.get("check")
        if not (isinstance(check, str) and check.strip()):
            continue
        blocks.append({
            "invariant": f.get("invariant"),
            "check": check,
            "steps": [str(s) for s in (repro.get("step_log") or [])],
        })
    return blocks


def _write_eval_meta(
    result: dict, module_path: Path, sha: str, model: str, commit: str,
    mode: str = "tla",
) -> None:
    """Resume identity for one fresh run: mode, commit, model, module content."""
    if result["run_dir"] is None:
        return
    meta = {
        "module": str(module_path),
        "module_sha256": sha,
        "model": model,
        "commit": commit,
        "mode": mode,
        "kind": result["kind"],
        "started_at": result["started_at"],
        "finished_at": result["finished_at"],
    }
    (Path(result["run_dir"]) / "eval_meta.json").write_text(
        json.dumps(meta, indent=2), encoding="utf-8"
    )


def _result_is_reusable(result: dict) -> bool:
    """A result may be recorded for resume only when the run succeeded:
    empty pipeline error and a genuine verdict kind (error/unknown kinds
    are failed runs; a genuine inconclusive verdict IS reusable)."""
    return not result["error"] and result["kind"] not in ("error", "unknown")


def _run_is_reusable(data: dict) -> bool:
    """The pipeline.json twin of _result_is_reusable (resume lookup)."""
    if data.get("error"):
        return False
    finding = data.get("finding") or {}
    return str(finding.get("kind", "unknown")) not in ("error", "unknown")


def _ensure_run_reports(run_dir: Path, runs_dir: Path) -> None:
    """A reused run must still have its report pages — the summary links
    them. Runs created before the eval wrote reports get them rebuilt from
    pipeline.json (sections the record does not persist render as
    'not produced')."""
    if (run_dir / "report.md").is_file() and (
        run_dir / "report.html"
    ).is_file():
        return
    try:
        data = json.loads(
            (run_dir / "pipeline.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return  # no record to rebuild from; leave as is
    record = RunRecord(
        run_id=data.get("run_id") or run_dir.name,
        source_path=data.get("source_path") or "",
        run_dir=run_dir,
        started_at=data.get("started_at") or "",
        finished_at=data.get("finished_at") or "",
        stages=data.get("stages") or {},
        finding=data.get("finding") or {},
        findings=data.get("findings") or [],
        error=data.get("error") or "",
        mode=data.get("mode") or "tla",
    )
    write_run_reports(record, runs_dir)


def _find_resumable(
    runs_dir: Path, sha: str, model: str, commit: str, mode: str = "tla"
) -> list[Path]:
    """Run directories whose eval_meta.json matches (module content, model,
    commit, MODE), that carry a pipeline.json record, and whose run SUCCEEDED
    (empty error, genuine verdict kind) — chronological order. Runs from a
    different mode are never reused (--resume must not mix modes); a meta
    without a mode predates the feature and counts as the default "tla"."""
    matches: list[Path] = []
    if not runs_dir.is_dir():
        return matches
    for d in sorted(runs_dir.iterdir()):
        meta_file = d / "eval_meta.json"
        if not meta_file.is_file() or not (d / "pipeline.json").is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            data = json.loads(
                (d / "pipeline.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            continue
        if not _run_is_reusable(data):
            continue
        if (
            meta.get("module_sha256") == sha
            and meta.get("model") == model
            and meta.get("commit") == commit
            and (meta.get("mode") or "tla") == mode
        ):
            matches.append(d)
    return matches


def _result_from_run_dir(run_dir: Path, expected: str | None) -> dict:
    """Rebuild a result from a finished run's pipeline.json (resume path)."""
    data = json.loads((run_dir / "pipeline.json").read_text(encoding="utf-8"))
    finding = data.get("finding") or {}
    findings = data.get("findings") or []
    kind = str(finding.get("kind", "unknown"))
    cls, candidate = _classify(expected, kind)
    return {
        "kind": kind,
        "classification": cls,
        "candidate": candidate,
        "invariant": finding.get("invariant"),
        "description": str(finding.get("description") or ""),
        "check_blocks": _check_blocks(finding, findings),
        "run_id": run_dir.name,
        "run_dir": run_dir,
        "resumed": True,
        "error": data.get("error") or None,
        "started_at": str(data.get("started_at") or ""),
        "finished_at": str(data.get("finished_at") or ""),
    }


def _run_one(
    module_path: Path,
    expected: str | None,
    config: Config,
    runs_dir: Path,
    java: str | None,
    jar,
    module_name: str,
    mode: str = "tla",
) -> dict:
    """One pipeline run of one module. An unexpected exception becomes an
    error result (inconclusive) — it never aborts the eval."""
    started = _ts()
    try:
        record = run_pipeline(
            module_path,
            config,
            runs_dir=runs_dir,
            java=java,
            jar=jar,
            module_name=module_name,
            mode=mode,
        )
    except Exception as exc:  # noqa: BLE001 — isolation is the requirement
        return {
            "kind": "error",
            "classification": "inconclusive",
            "candidate": False,
            "invariant": None,
            "description": "",
            "check_blocks": [],
            "run_id": None,
            "run_dir": None,
            "resumed": False,
            "error": f"{type(exc).__name__}: {exc}",
            "started_at": started,
            "finished_at": _ts(),
        }
    # Report pages + the runs index: shared with `tracehound run`
    # (runreports) — the summary links every run's report.html, so the
    # pages must exist (review finding 2).
    write_run_reports(record, runs_dir)
    finding = record.finding or {}
    kind = str(finding.get("kind", "unknown"))
    cls, candidate = _classify(expected, kind)
    return {
        "kind": kind,
        "classification": cls,
        "candidate": candidate,
        "invariant": finding.get("invariant"),
        "description": str(finding.get("description") or ""),
        "check_blocks": _check_blocks(finding, record.findings or []),
        "run_id": record.run_id,
        "run_dir": record.run_dir,
        "resumed": False,
        "error": record.error or None,
        "started_at": started,
        "finished_at": record.finished_at or _ts(),
    }


def run_eval(
    eval_dir: str | Path,
    config: Config,
    *,
    repeat: int = 1,
    resume: bool = False,
    runs_dir: str | Path = "runs",
    java: str | None = None,
    jar=None,
    module_name: str = "Model",
    mode: str = "tla",
) -> dict:
    """Run the eval; returns the summary state. Summaries (md + html) are
    re-rendered into <eval_dir> after every run/reuse, so results exist as
    they arrive. ``mode`` selects the pipeline path ("tla" or "direct"); the
    mode is recorded in eval_meta.json and the summaries, and --resume never
    mixes runs from different modes."""
    eval_dir = Path(eval_dir).resolve()
    if not eval_dir.is_dir():
        raise EvalError(f"eval dir not found: {eval_dir}")
    if repeat < 1:
        raise EvalError("--repeat must be >= 1")
    if mode not in ("tla", "direct"):
        raise EvalError(f"unknown mode: {mode!r} (expected 'tla' or 'direct')")
    modules = _discover_modules(eval_dir)
    expected = _load_expected(eval_dir)
    names = {m.stem for m in modules}
    extra = sorted(set(expected) - names)
    if extra:
        raise EvalError(
            "expected.json keys without modules: " + ", ".join(extra)
        )
    commit, src_dirty = _resolve_commit()
    # Unknown commit or modified src/ -> runs are recorded but never reused
    # (review finding 5).
    reuse_allowed = commit != "unknown" and not src_dirty
    resume_blocked = ""
    if resume and not reuse_allowed:
        resume_blocked = (
            "tracked files under src/ are modified"
            if src_dirty
            else "the tracehound commit is unknown"
        )
    runs_dir = Path(runs_dir).resolve()
    state = {
        "eval_dir": str(eval_dir),
        "dir_name": eval_dir.name,
        "expected_path": str(eval_dir / "expected.json"),
        "expected": expected,
        "model": config.model,
        "commit": commit,
        "src_dirty": src_dirty,
        "reuse_allowed": reuse_allowed,
        "resume_blocked": resume_blocked,
        "repeat": repeat,
        "resume": resume,
        "mode": mode,
        "started_at": _ts(),
        "finished_at": "",
        "modules": [],
    }

    def _flush() -> None:
        (eval_dir / "summary.md").write_text(
            render_summary_md(state), encoding="utf-8"
        )
        (eval_dir / "summary.html").write_text(
            render_summary_html(state), encoding="utf-8"
        )

    for module_path in modules:
        name = module_path.stem
        exp = expected.get(name)
        entry = {
            "module": name,
            "expected": exp,
            "module_path": str(module_path),
            "results": [],
        }
        state["modules"].append(entry)
        try:
            sha = _module_sha256(module_path)
            reusable = (
                _find_resumable(runs_dir, sha, config.model, commit, mode)
                if (resume and reuse_allowed)
                else []
            )
            for d in reusable[: min(repeat, len(reusable))]:
                try:
                    result = _result_from_run_dir(d, exp)
                except (OSError, ValueError):
                    break  # corrupt record: run fresh instead
                # A reused run must still carry its linked report pages.
                _ensure_run_reports(Path(result["run_dir"]), runs_dir)
                entry["results"].append(result)
                _flush()
            meta_commit = commit + ("+dirty" if src_dirty else "")
            for _ in range(repeat - len(entry["results"])):
                result = _run_one(
                    module_path, exp, config, runs_dir, java, jar, module_name,
                    mode,
                )
                # Failed runs are never recorded for resume (finding 1).
                if _result_is_reusable(result):
                    _write_eval_meta(
                        result, module_path, sha, config.model, meta_commit,
                        mode,
                    )
                entry["results"].append(result)
                _flush()
        except Exception as exc:  # noqa: BLE001 — isolation is the requirement
            entry["results"].append({
                "kind": "error",
                "classification": "inconclusive",
                "candidate": False,
                "invariant": None,
                "description": "",
                "check_blocks": [],
                "run_id": None,
                "run_dir": None,
                "resumed": False,
                "error": f"{type(exc).__name__}: {exc}",
                "started_at": "",
                "finished_at": _ts(),
            })
        _flush()
    state["finished_at"] = _ts()
    _flush()
    return state


def eval_totals(state: dict) -> tuple[dict, int]:
    """(counts per classification across all runs, modules with run
    disagreement). Totals count every run — repeats are data points."""
    counts = {label: 0 for label in _CLASS_ORDER}
    disagreements = 0
    for m in state["modules"]:
        for r in m["results"]:
            label = _class_label(r["classification"])
            counts[label] = counts.get(label, 0) + 1
        if len(m["results"]) > 1 and len({r["kind"] for r in m["results"]}) > 1:
            disagreements += 1
    return counts, disagreements


def _md_run_link(state: dict, r: dict) -> str:
    if r["run_dir"] is None:
        return "(no run dir)"
    rel = os.path.relpath(
        Path(r["run_dir"]), Path(state["eval_dir"])
    ).replace(os.sep, "/")
    return f"[{r['run_id']}]({rel}/report.html)"


def _md_cell(text: str) -> str:
    return str(text).replace("|", "\\|")


def render_summary_md(state: dict) -> str:
    counts, disagreements = eval_totals(state)
    lines = [
        f"# tracehound eval — {state['dir_name']}",
        "",
        f"- eval dir: `{state['eval_dir']}`",
        f"- started: {state['started_at']} · finished: "
        f"{state['finished_at'] or '(in progress)'}",
        f"- model: {state['model']} · commit: {state['commit']} · "
        f"mode: {state.get('mode', 'tla')} · "
        f"repeat: {state['repeat']} · resume: "
        + ("yes" if state["resume"] else "no")
        + (
            f" (blocked: {state['resume_blocked']})"
            if state.get("resume_blocked")
            else ""
        ),
        f"- expected: `{state['expected_path']}` "
        f"({len(state['expected'])} entries)",
    ]
    if state.get("src_dirty"):
        lines.append(
            "- NOTE: tracked files under src/ are modified — runs are "
            "recorded but never reused."
        )
    elif state["commit"] == "unknown":
        lines.append(
            "- NOTE: the tracehound commit is unknown — runs are recorded "
            "but never reused."
        )
    lines += [
        "",
        _MD_LEGEND,
        "",
        "## Totals (per run)",
        "",
    ]
    for label, n in counts.items():
        lines.append(f"- {label}: {n}")
    if disagreements:
        lines.append(
            f"- modules with disagreement between runs: {disagreements}"
        )
    lines += [
        "",
        "## Results",
        "",
        "| module | expected | run | verdict | classification | resumed |",
        "|---|---|---|---|---|---|",
    ]
    for m in state["modules"]:
        for i, r in enumerate(m["results"]):
            lines.append(
                f"| {_md_cell(m['module']) if i == 0 else ''} "
                f"| {(m['expected'] or '—') if i == 0 else ''} "
                f"| {_md_run_link(state, r)} "
                f"| {_md_cell(r['kind'])} "
                f"| {_md_cell(_class_label(r['classification']))} "
                f"| {'yes' if r['resumed'] else '—'} |"
            )
    # Judge-the-check section: candidate hits AND false alarms show their
    # check expression and executed steps — a human judges both (finding 4).
    cand: list[str] = []
    for m in state["modules"]:
        for r in m["results"]:
            if not (r["candidate"] or r["classification"] == "false alarm"):
                continue
            cand.append(
                f"### {m['module']} — run `{r['run_id'] or '(unknown)'}` "
                f"({r['kind']})"
            )
            if not r["check_blocks"]:
                cand += ["", "(no check expression recorded)", ""]
            for b in r["check_blocks"]:
                inv = (
                    f" — invariant `{b['invariant']}`" if b["invariant"] else ""
                )
                cand += [
                    "",
                    f"check{inv} (written by the model):",
                    "",
                    "```text",
                    b["check"],
                    "```",
                    "",
                ]
                if b["steps"]:
                    cand += ["steps the harness executed:", "", "```text"]
                    cand += b["steps"]
                    cand += ["```", ""]
    if cand:
        lines += [
            "",
            "## Judge the check — candidate hits and false alarms",
            "",
        ] + cand
    # Disagreements between runs.
    dis: list[str] = []
    for m in state["modules"]:
        if len(m["results"]) > 1 and len({r["kind"] for r in m["results"]}) > 1:
            listing = "; ".join(
                f"{r['kind']} → {_class_label(r['classification'])}"
                for r in m["results"]
            )
            dis += [
                f"### {m['module']}",
                "",
                f"runs: {listing} — the runs disagree; judge each run above.",
                "",
            ]
    if dis:
        lines += ["## Disagreements between runs", ""] + dis
    errs = [
        (m["module"], r)
        for m in state["modules"]
        for r in m["results"]
        if r["error"]
    ]
    if errs:
        lines += ["## Run errors", ""]
        for mod, r in errs:
            lines.append(
                f"- {mod} (run `{r['run_id'] or '(unknown)'}`): {r['error']}"
            )
        lines.append("")
    lines += [
        "---",
        "_Generated by tracehound eval. Verdict logic is the pipeline's — "
        "this summary only classifies and presents. Run reports: the links "
        "in the table above._",
    ]
    return "\n".join(lines) + "\n"


_EVAL_CSS = """\
.eval-hit { background: #fff4e0; color: #9a6700; border: 1px solid #f0d9a8; }
.eval-miss { background: #fde8e8; color: #b42318; border: 1px solid #f3b4b0; }
.eval-false-alarm { background: #fde8e8; color: #b42318; border: 1px solid #f3b4b0; }
.eval-unconfirmed-signal { background: #e7f0fb; color: #1f5fa8; border: 1px solid #bcd4f0; }
.eval-correct { background: #e7f6ec; color: #1a7f37; border: 1px solid #b7e0c3; }
.eval-inconclusive { background: #eef1f4; color: #454f59; border: 1px solid #d4dae0; }
.eval-noexpect { background: #eef1f4; color: #454f59; border: 1px solid #d4dae0; }
.candidate-badge { display: inline-block; background: #1a1d21; color: #ffd43b;
  font-weight: 700; font-size: .8rem; letter-spacing: .03em;
  padding: 4px 10px; border-radius: 6px; margin: 6px 0; }
.resumed-tag { color: #5c636a; font-size: .8rem; }
.disagree-strip { background: #fff4e0; border: 1px solid #f0d9a8;
  color: #9a6700; border-radius: 8px; padding: 8px 12px; font-size: .9rem;
  margin: 8px 0; }
.run-row { margin: 10px 0; }
.eval-desc { color: #5c636a; font-size: .9rem; }
/* The expected label is a statement about the module, not a verdict —
   deliberately a quiet outline so it never reads as a classification. */
.eval-exp { background: #fff; color: #5c636a; border: 1px solid #d4dae0;
  font-weight: 600; }
"""

# Display label -> CSS class (labels contain spaces/parentheses that must
# never leak into a class attribute).
_CLASS_CSS = {
    "hit (candidate)": "eval-hit",
    "miss": "eval-miss",
    "false alarm": "eval-false-alarm",
    "unconfirmed signal": "eval-unconfirmed-signal",
    # Deliberately the quiet inconclusive styling — never the green
    # "correct" styling: no finding is not a proof of correctness.
    "no finding": "eval-inconclusive",
    "correct": "eval-correct",
    "inconclusive": "eval-inconclusive",
    "no expectation": "eval-noexpect",
}


def _html_run_link(state: dict, r: dict) -> str:
    if r["run_dir"] is None:
        return '<span class="resumed-tag">no run dir</span>'
    rel = os.path.relpath(
        Path(r["run_dir"]), Path(state["eval_dir"])
    ).replace(os.sep, "/")
    return f'<a href="{_esc(rel)}/report.html">{_esc(r["run_id"])}</a>'


def render_summary_html(state: dict) -> str:
    counts, disagreements = eval_totals(state)
    head = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>tracehound eval — {_esc(state['dir_name'])}</title>",
        f"<style>{_CSS}{_EVAL_CSS}</style>",
        "</head>",
        "<body>",
        "<main>",
        "<header>",
        f"<h1>tracehound eval — {_esc(state['dir_name'])}</h1>",
        '<p class="meta">model ' + _esc(state["model"])
        + " · commit " + _esc(state["commit"])
        + " · mode " + _esc(state.get("mode", "tla"))
        + " · repeat " + _esc(state["repeat"])
        + " · resume " + ("yes" if state["resume"] else "no")
        + (
            " (blocked: " + _esc(state["resume_blocked"]) + ")"
            if state.get("resume_blocked")
            else ""
        )
        + " · started " + _esc(state["started_at"])
        + " · finished " + _esc(state["finished_at"] or "(in progress)")
        + " · expected " + _esc(state["expected_path"]) + "</p>",
        "</header>",
    ]
    if state.get("src_dirty"):
        head.append(
            '<p class="disagree-strip">NOTE: tracked files under src/ are '
            "modified — runs are recorded but never reused.</p>"
        )
    elif state["commit"] == "unknown":
        head.append(
            '<p class="disagree-strip">NOTE: the tracehound commit is '
            "unknown — runs are recorded but never reused.</p>"
        )
    body: list[str] = ["<section>", "<h2>Totals (per run)</h2>", "<p>"]
    body.append(
        " · ".join(
            f'<span class="verdict-banner {_CLASS_CSS[label]}">'
            f"{_esc(label)}: {n}</span>"
            for label, n in counts.items()
        )
    )
    body.append("</p>")
    if disagreements:
        body.append(
            f'<p class="disagree-strip">{disagreements} module(s) with '
            "disagreement between runs.</p>"
        )
    body.append("</section>")
    for m in state["modules"]:
        body.append("<section>")
        exp_label = m["expected"] or "no expectation"
        body.append(
            "<h3>" + _esc(m["module"])
            + ' <span class="verdict-banner eval-exp">expected: '
            + _esc(exp_label) + "</span></h3>"
        )
        descs = [r["description"] for r in m["results"] if r["description"]]
        if descs:
            body.append(f'<p class="eval-desc">{_esc(descs[0])}</p>')
        kinds = {r["kind"] for r in m["results"]}
        if len(m["results"]) > 1 and len(kinds) > 1:
            body.append(
                '<p class="disagree-strip">the runs disagree: '
                + _esc(", ".join(sorted(kinds))) + "</p>"
            )
        for r in m["results"]:
            cls_label = _class_label(r["classification"])
            body.append('<p class="run-row">')
            body.append(
                '<span class="verdict-banner '
                + _CLASS_CSS.get(cls_label, "eval-inconclusive")
                + '">' + _esc(cls_label) + "</span> "
            )
            body.append(
                "verdict: " + _esc(r["kind"])
                + (" <span class='resumed-tag'>(resumed)</span>" if r["resumed"] else "")
                + " · " + _html_run_link(state, r)
            )
            if r["error"]:
                body.append(
                    ' <span class="eval-desc">error: '
                    + _esc(r["error"][:200]) + "</span>"
                )
            body.append("</p>")
            if r["candidate"] or r["classification"] == "false alarm":
                badge = (
                    "candidate hit — judge the check"
                    if r["candidate"]
                    else "false alarm — judge the check"
                )
                body.append(f'<div class="candidate-badge">{badge}</div>')
                if not r["check_blocks"]:
                    body.append(
                        '<p class="eval-desc">no check expression recorded'
                        "</p>"
                    )
                for b in r["check_blocks"]:
                    if b["invariant"]:
                        body.append(
                            '<p class="section-note">invariant <code>'
                            + _esc(b["invariant"]) + "</code></p>"
                        )
                    body.append(
                        f'<pre class="check-expr">{_esc(b["check"])}</pre>'
                    )
                    if b["steps"]:
                        body.append('<ul class="timeline">')
                        body.extend(f"<li>{_esc(s)}</li>" for s in b["steps"])
                        body.append("</ul>")
        body.append("</section>")
    footer = [
        "<footer>",
        "Classification: a confirmed finding on a buggy module is only a "
        "candidate hit — the check expression and the executed steps are "
        "shown next to it so a human can judge; false alarms show theirs "
        "too. On a correct module a confirmed finding is a false alarm; "
        "unconfirmed or observation runs are an unconfirmed signal — never "
        "counted as correct. In direct mode a not-demonstrated run on a "
        "correct module is <strong>no finding</strong> — the harness "
        "demonstrated nothing, and that is NOT a proof that the module is "
        "correct. A run that is inconclusive or errored is "
        "never counted as correct. Verdict logic is the pipeline's; this "
        "summary only classifies and presents.",
        "</footer>",
        "</main>",
        "</body>",
        "</html>",
    ]
    return "\n".join(head + body + footer) + "\n"