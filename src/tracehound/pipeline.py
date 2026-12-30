"""Pipeline orchestration: source module -> runs/<id>/ artifacts + report.

Every stage persists its intermediates under ``runs/<id>/`` so runs can be
inspected and audited after the fact. A report is always written,
even when a stage fails — the report then states exactly what failed.

``pipeline.json`` never contains secrets (no API key; only base URL/model
names and stage outcomes).
"""

from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .direct import reproduce_direct
from .llm import BudgetExceeded, LLMError, LLMClient
from .model import (
    ModelValidationError,
    StateModel,
    build_model,
    find_requirements_file,
    verify_invariants,
)
from .repro import ReproError, reproduce
from .spec import SpecValidationError, build_spec

STAGE_MODEL = "model"
STAGE_SPEC = "spec"
STAGE_REPRO = "repro"


def new_run_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


@dataclass
class RunRecord:
    run_id: str
    source_path: str
    run_dir: Path
    started_at: str
    finished_at: str = ""
    stages: dict[str, Any] = field(default_factory=dict)
    finding: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    model: StateModel | None = None
    spec_artifacts: Any = None
    repro_result: Any = None
    invariant_checks: list[Any] = field(default_factory=list)
    error: str = ""
    mode: str = "tla"

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "source_path": self.source_path,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "mode": self.mode,
            "stages": self.stages,
            "finding": self.finding,
            "findings": self.findings,
            "error": self.error,
        }


def _client_for(config: Config, deadline: float | None = None) -> LLMClient:
    kwargs: dict[str, Any] = {
        "base_url": config.base_url,
        "model": config.model,
        "api_key": config.api_key,
        "timeout": config.llm_timeout,
        "max_tokens": config.max_tokens,
    }
    if deadline is not None:
        kwargs["deadline"] = deadline
    return LLMClient(**kwargs)


def _invariant_info(model: StateModel | None, name: str) -> tuple[str, str]:
    """Human-facing name/description for a TLA+ invariant operator name.

    Matches the modeled invariant by raw or sanitized name so the report
    uses the model's vocabulary, not the TLA+ operator's.
    """
    if model is not None:
        sanitized = re.sub(r"\W", "_", name)
        for inv in model.invariants:
            if inv.name == name or re.sub(r"\W", "_", inv.name) == sanitized:
                return inv.name, inv.description
    return name, f"TLA+ invariant {name} from the generated spec"


# "inconclusive" headlines the summary: a run that could not produce a valid
# verdict (vacuous check or exceeded time budget) outranks every other kind.
# "not_demonstrated" is direct mode's negative outcome (nothing was shown) —
# it ranks below confirmed and above the tla-mode kinds; tla runs never
# produce it.
_SUMMARY_ORDER = (
    "inconclusive",
    "confirmed",
    "not_demonstrated",
    "unconfirmed",
    "observation",
    "error",
    "none",
)


def _summary_finding(findings: list[dict]) -> dict:
    """Pick the headline finding: most severe kind first, stable order."""
    for kind in _SUMMARY_ORDER:
        for f in findings:
            if f.get("kind") == kind:
                return f
    return findings[0] if findings else {"kind": "none"}


def run_pipeline(
    source_path: str | Path,
    config: Config,
    *,
    runs_dir: str | Path = "runs",
    java: str | None = None,
    jar: str | Path | None = None,
    module_name: str = "Model",
    module_time_limit_s: float | None = None,
    mode: str = "tla",
) -> RunRecord:
    """Run the full tracehound pipeline; always returns a RunRecord.

    Stage failures are recorded, not raised: the caller always gets a run
    directory with a report that states what happened.

    ``mode`` selects the path: ``"tla"`` (default) builds a TLA+ spec, runs
    TLC and reproduces the violating trace; ``"direct"`` skips TLA+/TLC —
    the model proposes a call sequence and a check per accepted invariant,
    the harness executes it against the original module, and only
    demonstrated violations are reported.

    ``module_time_limit_s`` caps the total wall-clock time for this module
    (default: ``config.module_time_limit``, 20 minutes). Exceeding it
    stops the run and reports an *inconclusive* finding — never a verdict.
    """
    if mode not in ("tla", "direct"):
        raise ValueError(f"unknown mode: {mode!r} (expected 'tla' or 'direct')")
    source_path = Path(source_path).resolve()
    run_id = new_run_id()
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    record = RunRecord(
        run_id=run_id,
        source_path=str(source_path),
        run_dir=run_dir,
        started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        mode=mode,
    )

    # Keep a byte-identical copy of the input for the record.
    shutil.copy2(source_path, run_dir / "input.py")

    limit = config.module_time_limit if module_time_limit_s is None else module_time_limit_s
    deadline = time.monotonic() + limit
    client = _client_for(config, deadline=deadline)

    def _budget_stop(stage: dict[str, Any]) -> RunRecord:
        """The total module time limit was exceeded: inconclusive, never a
        verdict. Partial findings (if any) are kept; the inconclusive
        finding headlines the summary."""
        stage.update(status="budget_exceeded")
        finding = {
            "kind": "inconclusive",
            "invariant": None,
            "description": (
                f"The run exceeded the total module time limit ({limit:g} s); "
                "the analysis is inconclusive — this is not a verdict on the "
                "invariants."
            ),
            "reasons": [f"total module time limit of {limit:g} s exceeded"],
        }
        record.findings = list(record.findings) + [finding]
        record.finding = _summary_finding(record.findings)
        _finish(record, client)
        return record

    # --- Stage 1: model ---------------------------------------------------
    stage: dict[str, Any] = {"status": "failed"}
    record.stages[STAGE_MODEL] = stage
    try:
        source_text = source_path.read_text(encoding="utf-8")
        req_path = find_requirements_file(source_path.parent)
        requirements_text = req_path.read_text(encoding="utf-8") if req_path else None
        requirements_name = req_path.name if req_path else "REQUIREMENTS"
        model = build_model(
            client,
            source_text,
            source_path.name,
            requirements_text=requirements_text,
            requirements_name=requirements_name,
        )
        record.model = model
        (run_dir / "model.json").write_text(
            json.dumps(model.to_dict(), indent=2), encoding="utf-8"
        )
        # Grounding verification: an invariant may only be reported as a
        # confirmed bug when an explicit requirement (docstring or the
        # requirements file) supports it — checked structurally and by a
        # separate adversarial LLM call. Failures here never raise: an
        # unverifiable invariant simply stays ungrounded (observation).
        checks = verify_invariants(client, model, source_text, requirements_text)
        record.invariant_checks = checks
        (run_dir / "invariant_checks.json").write_text(
            json.dumps([c.to_dict() for c in checks], indent=2), encoding="utf-8"
        )
        stage.update(
            status="ok",
            states=len(model.states),
            events=len(model.events),
            invariants=len(model.invariants),
            merged_invariants=model.merged,
            verification={c.name: c.to_dict() for c in checks},
        )
    except BudgetExceeded:
        return _budget_stop(stage)
    except (ModelValidationError, LLMError) as exc:
        stage.update(problems=getattr(exc, "problems", [str(exc)]))
        record.error = f"model stage failed: {exc}"
        _finish(record, client)
        return record

    # --- Stage 2: spec ----------------------------------------------------
    stage = {"status": "failed"}
    record.stages[STAGE_SPEC] = stage
    if mode == "direct":
        # Direct mode does not use TLA+/TLC at all: stage 1's model output
        # goes straight to the direct reproduction path (stage 3).
        stage.update(status="skipped", reason="direct mode does not use TLA+/TLC")
    else:
        # TLC runs do not go through the LLM client, so check the budget here.
        if time.monotonic() > deadline:
            return _budget_stop(stage)
        try:
            artifacts = build_spec(
                client,
                record.model,
                module_name,
                tlc_timeout=config.tlc_timeout,
                jar=jar,
                java=java,
                source_text=source_text,
                # Diagnostics: every attempt is persisted under the run dir,
                # next to the final spec artifacts — also when the stage fails.
                attempts_dir=run_dir / "spec" / "attempts",
            )
            record.spec_artifacts = artifacts
            spec_dir = run_dir / "spec"
            spec_dir.mkdir(exist_ok=True)
            (spec_dir / f"{module_name}.tla").write_text(artifacts.tla, encoding="utf-8")
            (spec_dir / f"{module_name}.cfg").write_text(artifacts.cfg, encoding="utf-8")
            (spec_dir / "spec.json").write_text(
                json.dumps(artifacts.to_dict(), indent=2), encoding="utf-8"
            )
            stage_update: dict[str, Any] = {
                "status": "ok",
                "attempts": artifacts.attempts,
                "tlc_status": artifacts.tlc_status,
                "tlc_invariant": artifacts.tlc_invariant,
            }
            if artifacts.vacuous:
                stage_update["vacuous"] = True
                stage_update["vacuity_reasons"] = artifacts.vacuity_reasons
            stage.update(stage_update)
        except BudgetExceeded:
            return _budget_stop(stage)
        except (SpecValidationError, LLMError) as exc:
            stage.update(problems=getattr(exc, "problems", [str(exc)]))
            record.error = f"spec stage failed: {exc}"
            _finish(record, client)
            return record

    # --- Stage 3: findings (one per accepted invariant / violation) -----------
    # tla mode: each invariant was checked in its own TLC run, so every
    # violation is reported on its own terms. A grounded violation gets a
    # reproduction plan (confirmed only when the harness ran every step and
    # the check was false); an ungrounded one is an observation, never a
    # confirmed bug.
    # direct mode: there is no TLC — for each accepted (grounded) invariant
    # the model proposes a call sequence and a check, the harness executes it
    # against the original module, and only demonstrated violations are
    # reported. Confirmed requires execution AND judge to agree; everything
    # else is not_demonstrated — never "no violation", never proof of
    # correctness.
    stage = {"status": "skipped"}
    record.stages[STAGE_REPRO] = stage
    checks_by_name: dict[str, Any] = {}
    for check in record.invariant_checks:
        checks_by_name[check.name] = check
        checks_by_name.setdefault(re.sub(r"\W", "_", check.name), check)
    findings: list[dict[str, Any]] = []
    repro_statuses: list[str] = []
    # Assign early so a budget stop mid-loop keeps the partial findings.
    record.findings = findings

    if mode == "direct":
        for inv in record.model.invariants:
            check = checks_by_name.get(inv.name) or checks_by_name.get(
                re.sub(r"\W", "_", inv.name)
            )
            if check is not None and check.grounded:
                # pytest runs do not go through the LLM client, so check the
                # budget before each reproduction.
                if time.monotonic() > deadline:
                    return _budget_stop(stage)
                repro_dir = run_dir / "repro" / re.sub(r"\W", "_", inv.name)
                repro_dir.mkdir(parents=True, exist_ok=True)
                try:
                    result = reproduce_direct(
                        client,
                        source_path,
                        inv.name,
                        inv.description,
                        cited_text=check.cited_text,
                        workdir=repro_dir,
                    )
                    if record.repro_result is None:
                        record.repro_result = result
                    (repro_dir / "repro.json").write_text(
                        json.dumps(result.to_dict(), indent=2), encoding="utf-8"
                    )
                    if result.exec_output:
                        (repro_dir / "repro_output.txt").write_text(
                            result.exec_output, encoding="utf-8"
                        )
                    repro_statuses.append(result.status)
                    findings.append({
                        "kind": result.status,  # confirmed | not_demonstrated
                        "invariant": inv.name,
                        "description": inv.description,
                        "verification": check.to_dict(),
                        "repro": {
                            "status": result.status,
                            "attempts": result.attempts,
                            "plan": result.plan,
                            "plan_text": result.plan_text,
                            "check_value": result.check_value,
                            "step_log": result.step_log,
                            "exec_exit": result.exec_exit,
                            "exec_tail": (result.exec_output or "").strip().splitlines()[-25:],
                            "problems": result.problems,
                        },
                    })
                except BudgetExceeded:
                    return _budget_stop(stage)
                except (ReproError, LLMError) as exc:
                    repro_statuses.append("error")
                    findings.append({
                        "kind": "error",
                        "invariant": inv.name,
                        "description": inv.description,
                        "verification": check.to_dict(),
                        "detail": str(exc),
                    })
            else:
                # Not accepted: direct mode demonstrates only invariants whose
                # cited requirement was verified — an ungrounded invariant is
                # an observation, never a demonstrated violation.
                findings.append({
                    "kind": "observation",
                    "invariant": inv.name,
                    "description": inv.description,
                    "verification": check.to_dict() if check is not None else {
                        "name": inv.name,
                        "grounded": False,
                        "verdict": "unavailable",
                        "reason": "invariant was not verified against an explicit requirement",
                        "cited_text": "",
                    },
                })
        if not findings:
            # Nothing was modeled: direct mode never reports "no violation".
            findings = [{
                "kind": "inconclusive",
                "invariant": None,
                "description": (
                    "Direct mode produced no verdict: the model stage modeled "
                    "no invariants, so there was nothing to demonstrate — this "
                    "is never 'no violation' and never proof that the module "
                    "is correct."
                ),
            }]
    else:
        violations = [r for r in artifacts.invariant_results if r["status"] == "violation"]
        for v in violations:
            inv_name, inv_desc = _invariant_info(record.model, v["name"] or "")
            check = checks_by_name.get(v["name"] or "") or checks_by_name.get(v.get("invariant") or "")
            if check is not None and check.grounded:
                # pytest runs do not go through the LLM client, so check the
                # budget before each reproduction.
                if time.monotonic() > deadline:
                    return _budget_stop(stage)
                repro_dir = run_dir / "repro" / re.sub(r"\W", "_", inv_name)
                repro_dir.mkdir(parents=True, exist_ok=True)
                try:
                    result = reproduce(
                        client,
                        source_path,
                        [_TraceStateLike(s) for s in v["trace"]],
                        inv_name,
                        inv_desc,
                        cited_text=check.cited_text,
                        workdir=repro_dir,
                    )
                    if record.repro_result is None:
                        record.repro_result = result
                    (repro_dir / "repro.json").write_text(
                        json.dumps(result.to_dict(), indent=2), encoding="utf-8"
                    )
                    if result.exec_output:
                        (repro_dir / "repro_output.txt").write_text(
                            result.exec_output, encoding="utf-8"
                        )
                    repro_statuses.append(result.status)
                    findings.append({
                        "kind": result.status,  # confirmed | unconfirmed | error
                        "invariant": inv_name,
                        "description": inv_desc,
                        "verification": check.to_dict(),
                        "trace": v["trace"],
                        "repro": {
                            "status": result.status,
                            "attempts": result.attempts,
                            "plan": result.plan,
                            "plan_text": result.plan_text,
                            "check_value": result.check_value,
                            "step_log": result.step_log,
                            "exec_exit": result.exec_exit,
                            "exec_tail": (result.exec_output or "").strip().splitlines()[-25:],
                            "problems": result.problems,
                        },
                    })
                except BudgetExceeded:
                    return _budget_stop(stage)
                except (ReproError, LLMError) as exc:
                    repro_statuses.append("error")
                    findings.append({
                        "kind": "error",
                        "invariant": inv_name,
                        "description": inv_desc,
                        "verification": check.to_dict(),
                        "trace": v["trace"],
                        "detail": str(exc),
                    })
            else:
                findings.append({
                    "kind": "observation",
                    "invariant": inv_name,
                    "description": inv_desc,
                    "trace": v["trace"],
                    "verification": check.to_dict() if check is not None else {
                        "name": inv_name,
                        "grounded": False,
                        "verdict": "unavailable",
                        "reason": "invariant was not verified against an explicit requirement",
                        "cited_text": "",
                    },
                })
        if not violations:
            if artifacts.tlc_status == "inconclusive":
                # No valid verdict could be produced (vacuity, zero invariants,
                # ...): report inconclusive, never "no violation".
                if artifacts.vacuous:
                    description = (
                        "The model check was inconclusive: TLC did not complete a "
                        "non-vacuous check, so no verdict on the invariants is valid."
                    )
                else:
                    description = (
                        "The model check was inconclusive: no valid verdict on the "
                        "invariants could be produced — this is never 'no violation'."
                    )
                findings = [{
                    "kind": "inconclusive",
                    "invariant": None,
                    "description": description,
                    "vacuity_reasons": artifacts.vacuity_reasons,
                }]
            else:
                # Review finding 5 + the falsifiability gate: a "none" verdict
                # additionally requires that every checked invariant was
                # demonstrated falsifiable — a TLC-verified witness (a state in
                # which the invariant is FALSE) exists for it. Tautologies never
                # reach here (validation rejects them); when no valid witness
                # survived the retries, say so — never "no violation".
                witness_by_name = {
                    w.get("name"): w for w in (artifacts.witness_results or [])
                }
                undecided: list[str] = []
                for r in artifacts.invariant_results:
                    fname = r.get("name")
                    if not fname:
                        continue
                    w = witness_by_name.get(fname)
                    if w is None:
                        undecided.append(
                            f"could not establish that invariant '{fname}' can be "
                            "false in some type-correct state — no witness was "
                            "verified for it"
                        )
                    elif w.get("status") != "falsifiable":
                        undecided.append(
                            f"could not establish that invariant '{fname}' can be "
                            f"false: {w.get('detail', 'no valid witness')}"
                        )
                if undecided:
                    findings = [{
                        "kind": "inconclusive",
                        "invariant": None,
                        "description": (
                            "The model check was inconclusive: no valid verdict on "
                            "the invariants could be produced — this is never 'no "
                            "violation'."
                        ),
                        "vacuity_reasons": undecided,
                    }]
                else:
                    findings = [{
                        "kind": "none",
                        "invariant": None,
                        "description": "TLC found no violation of the modeled invariants.",
                    }]
    if repro_statuses:
        stage.update(
            status="ok" if "error" not in repro_statuses else "error",
            repro_statuses=repro_statuses,
            confirmed=any(f["kind"] == "confirmed" for f in findings),
            observations=sum(1 for f in findings if f["kind"] == "observation"),
        )
    record.findings = findings
    record.finding = _summary_finding(findings)

    _finish(record, client)
    return record


def _TraceStateLike(d: dict) -> Any:
    """Convert a serialized trace dict back to a TraceState."""
    from .tlc import TraceState

    return TraceState(number=d["number"], description=d["description"], vars=dict(d["vars"]))


def _finish(record: RunRecord, client: LLMClient | None = None) -> None:
    record.finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
    if client is not None:
        # Per-call LLM audit trail: purpose, duration, token counts, status.
        lines = [json.dumps(entry) for entry in client.call_log]
        (record.run_dir / "llm_calls.jsonl").write_text(
            "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
        )
    (record.run_dir / "pipeline.json").write_text(
        json.dumps(record.to_dict(), indent=2), encoding="utf-8"
    )
