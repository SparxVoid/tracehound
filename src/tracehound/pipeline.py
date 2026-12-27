"""Pipeline orchestration: source module -> runs/<id>/ artifacts + report.

Every stage persists its intermediates under ``runs/<id>/`` so runs can be
inspected, audited and resumed after a restart. A report is always written,
even when a stage fails — the report then states exactly what failed.

``pipeline.json`` never contains secrets (no API key; only base URL/model
names and stage outcomes).
"""

from __future__ import annotations

import json
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .llm import LLMError, LLMClient
from .model import ModelValidationError, StateModel, build_model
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
    model: StateModel | None = None
    spec_artifacts: Any = None
    repro_result: Any = None
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "source_path": self.source_path,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stages": self.stages,
            "finding": self.finding,
            "error": self.error,
        }


def _client_for(config: Config) -> LLMClient:
    kwargs: dict[str, Any] = {
        "base_url": config.base_url,
        "model": config.model,
        "api_key": config.api_key,
        "timeout": config.llm_timeout,
    }
    return LLMClient(**kwargs)


def _pick_repro_invariant(model: StateModel | None, tlc_invariant: str | None) -> tuple[str, str]:
    """Choose the invariant name/description the reproduction test targets.

    TLC reports the name of the violated invariant operator; match it
    against the modeled invariants first so the report uses the human-facing
    name and description. Fall back to the single modeled invariant, then
    to the raw TLA+ name.
    """
    if model is not None:
        if tlc_invariant:
            for inv in model.invariants:
                if inv.name == tlc_invariant:
                    return inv.name, inv.description
        if len(model.invariants) == 1:
            inv = model.invariants[0]
            return inv.name, inv.description
    name = tlc_invariant or "Invariant"
    return name, f"TLA+ invariant {name} from the generated spec"


def run_pipeline(
    source_path: str | Path,
    config: Config,
    *,
    runs_dir: str | Path = "runs",
    java: str | None = None,
    jar: str | Path | None = None,
    module_name: str = "Model",
) -> RunRecord:
    """Run the full tracehound pipeline; always returns a RunRecord.

    Stage failures are recorded, not raised: the caller always gets a run
    directory with a report that states what happened.
    """
    source_path = Path(source_path).resolve()
    run_id = new_run_id()
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    record = RunRecord(
        run_id=run_id,
        source_path=str(source_path),
        run_dir=run_dir,
        started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )

    # Keep a byte-identical copy of the input for the record.
    shutil.copy2(source_path, run_dir / "input.py")

    client = _client_for(config)

    # --- Stage 1: model ---------------------------------------------------
    stage: dict[str, Any] = {"status": "failed"}
    record.stages[STAGE_MODEL] = stage
    try:
        source_text = source_path.read_text(encoding="utf-8")
        model = build_model(client, source_text, source_path.name)
        record.model = model
        (run_dir / "model.json").write_text(
            json.dumps(model.to_dict(), indent=2), encoding="utf-8"
        )
        stage.update(status="ok", states=len(model.states), events=len(model.events),
                     invariants=len(model.invariants))
    except (ModelValidationError, LLMError) as exc:
        stage.update(problems=getattr(exc, "problems", [str(exc)]))
        record.error = f"model stage failed: {exc}"
        _finish(record)
        return record

    # --- Stage 2: spec ----------------------------------------------------
    stage = {"status": "failed"}
    record.stages[STAGE_SPEC] = stage
    try:
        artifacts = build_spec(
            client,
            record.model,
            module_name,
            tlc_timeout=config.tlc_timeout,
            jar=jar,
            java=java,
        )
        record.spec_artifacts = artifacts
        spec_dir = run_dir / "spec"
        spec_dir.mkdir(exist_ok=True)
        (spec_dir / f"{module_name}.tla").write_text(artifacts.tla, encoding="utf-8")
        (spec_dir / f"{module_name}.cfg").write_text(artifacts.cfg, encoding="utf-8")
        (spec_dir / "spec.json").write_text(
            json.dumps(artifacts.to_dict(), indent=2), encoding="utf-8"
        )
        stage.update(
            status="ok",
            attempts=artifacts.attempts,
            tlc_status=artifacts.tlc_status,
            tlc_invariant=artifacts.tlc_invariant,
        )
    except (SpecValidationError, LLMError) as exc:
        stage.update(problems=getattr(exc, "problems", [str(exc)]))
        record.error = f"spec stage failed: {exc}"
        _finish(record)
        return record

    # --- Stage 3: reproduce (only on a violation) --------------------------
    stage = {"status": "skipped"}
    record.stages[STAGE_REPRO] = stage
    if artifacts.tlc_status == "violation":
        inv_name, inv_desc = _pick_repro_invariant(record.model, artifacts.tlc_invariant)
        repro_dir = run_dir / "repro"
        repro_dir.mkdir(exist_ok=True)
        try:
            result = reproduce(
                client,
                source_path,
                [
                    _TraceStateLike(s) for s in artifacts.tlc_trace
                ],
                inv_name,
                inv_desc,
                workdir=repro_dir,
            )
            record.repro_result = result
            (repro_dir / "test_repro.py").write_text(result.test_code, encoding="utf-8")
            (repro_dir / "repro.json").write_text(
                json.dumps(result.to_dict(), indent=2), encoding="utf-8"
            )
            if result.pytest_output:
                (repro_dir / "pytest_output.txt").write_text(result.pytest_output, encoding="utf-8")
            stage.update(status="ok", repro_status=result.status, confirmed=result.confirmed,
                         attempts=result.attempts, problems=result.problems)
            record.finding = {
                "kind": result.status,  # confirmed | unconfirmed | error
                "invariant": inv_name,
                "description": inv_desc,
            }
        except (ReproError, LLMError) as exc:
            stage.update(status="error", problems=getattr(exc, "problems", [str(exc)]))
            record.finding = {
                "kind": "error",
                "invariant": inv_name,
                "description": inv_desc,
                "detail": str(exc),
            }
    else:
        record.finding = {
            "kind": "none",
            "invariant": None,
            "description": "TLC found no violation of the modeled invariants.",
        }

    _finish(record)
    return record


def _TraceStateLike(d: dict) -> Any:
    """Convert a serialized trace dict back to a TraceState."""
    from .tlc import TraceState

    return TraceState(number=d["number"], description=d["description"], vars=dict(d["vars"]))


def _finish(record: RunRecord) -> None:
    record.finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
    (record.run_dir / "pipeline.json").write_text(
        json.dumps(record.to_dict(), indent=2), encoding="utf-8"
    )
