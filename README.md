# tracehound

A small bug finder for concurrent and stateful code.

`tracehound` reads a small Python module, builds a formal model of its
states, events and invariants, translates that model into a TLA+
specification, model-checks it with TLC, and — when TLC finds a violation —
generates a pytest that reproduces the counterexample against the *real*
Python code. The result is a report that states exactly what was checked,
what was found, and whether the finding is confirmed.

## Pipeline

```
source module ──▶ state/event model ──▶ TLA+ spec ──▶ TLC ──▶ reproduction test ──▶ report
  (Python)        (LLM, with line       (LLM, TLC     (tla2tools   (LLM, pytest      (runs/<id>/
                   citations)            errors fed     .jar)        run against       report.md)
                                         back, ≤5                        the real
                                         attempts)                       code)
```

Every stage persists its intermediate result under `runs/<id>/`, so a run can
be inspected or audited after the fact, and so each LLM call stays
small and focused on one job.

### Stages

1. **Model** (`tracehound.model`): the source module is sent to the LLM with
   a focused prompt. It returns a JSON model: the state variables, the events
   (transitions), and candidate invariants — each item citing the source
   lines it was derived from. The cited lines are verified to exist; a model
   with fabricated citations is rejected and re-asked.
2. **Spec** (`tracehound.spec`): the model is translated to a TLA+ module +
   TLC config. The spec is checked with TLC; syntax/semantic errors are fed
   back to the LLM together with TLC's error output, up to 5 attempts.
   Invariants are never dropped or weakened to make a run pass — only genuine
   spec bugs are fixed.
3. **Check** (`tracehound.tlc`): TLC runs in an isolated workdir with a hard
   timeout. Output is parsed into one of: `pass`, `violation` (with the
   counterexample trace), `error` (spec/tool problem) or `timeout`.
4. **Reproduce** (`tracehound.repro`): on a violation, the counterexample
   trace is sent to the LLM, which writes a pytest that drives the real
   Python code toward the violating event sequence. The test is run against
   the *original* source.
5. **Report** (`tracehound.report`): `runs/<id>/report.md` summarizes the
   model, the spec, the TLC result, the reproduction test and its verdict.

### Finding status

A finding is **confirmed** only if the generated reproduction test *fails on
the original code* for the *predicted reason* (the invariant the spec
expected to hold). If the test fails for a different reason, passes, or the
sequence cannot be reproduced, the finding is labeled **unconfirmed** — and
the report says so. Nothing is ever softened to manufacture a confirmation.

Grounding comes first: every invariant must quote an explicit requirement
from the source — a docstring line or the module's requirements file — and a
separate adversarial LLM check tries to *reject* the claim that the quote
states the property. An invariant whose grounding is missing or rejected is
reported as an **observation**: TLC violated it, but no verified requirement
supports it — it is never labeled confirmed. Each invariant is model-checked
in its own TLC run, so one violation cannot hide another, and requirements
about completed operations are guarded so they are not checked in
intermediate states between steps.

A "pass" is only a verdict when the model check was **non-vacuous**: TLC
runs with coverage statistics, and every action must be able to fire and
change state and every variable must change somewhere. A vacuous check is
reported as **inconclusive** — never as "no violation" — and the reason is
fed back to the modeler. Invariants quantifying over an always-empty set
fail validation. A model with **zero invariants** stops with
**inconclusive**: the spec stage never invents an invariant to have
something to check. Every invariant must also be able to be **false** in
some state: provable tautologies ("x = x", "x <= x") are rejected at
validation, and a passing check on an invariant whose falsifiability
cannot be decided is reported as **inconclusive** with the reason — never
as "no violation". The spec stage lists the **environment assumptions**
(explicit preconditions on acks, replies, timeouts) next to each
counterexample trace, and logically identical invariants are merged before
modeling, so one property is never reported twice.

Specs also model **value flow** explicitly: when one method returns a value
that another accepts (e.g. an ack consuming a message id), the pending
values are modeled as an explicit set — the accepting action only fires
with values actually returned earlier and still pending, and a stale or
delayed value stays pending until consumed.

Analyzed modules should state their **caller contract** in the docstring (or
requirements file): what callers and the environment guarantee —
preconditions ("X is only called with Y"), timing allowances ("acks may be
delayed arbitrarily"), external behavior. Tracehound treats those statements
as **assumptions**: they become action guards (and entries in the report's
assumptions list), never invariants to check — an invariant states a
property the code must guarantee, not a property the caller promises.
Without a stated contract, the modeler has to guess environment behavior.
See eval/EVAL.md for an evaluation in which a module needed an added caller
contract.

## Scope

- **In scope (v1):** Python modules with explicit state — small to medium
  size (hundreds of lines), concurrency primitives (`threading`, locks,
  queues), retry/ACK/protocol logic, state machines. The demo target is a
  retry/ACK module with a known bug.
- **Out of scope:** whole-program verification, arbitrary languages,
  performance or security auditing, distributed-systems reasoning beyond
  what a single-process model can express, automatic fixing of source code
  (tracehound finds and reproduces bugs; it does not patch them).

## Design decisions

- **Few dependencies.** Runtime uses the Python standard library (HTTP via
  `urllib`, no vendor SDK) plus `pytest` — the reproduction stage executes
  the generated test with it, so it is a declared dependency and is checked
  at startup (a run where the test never executed is an *error*, never
  *unconfirmed*). TLC is invoked as a subprocess (`java -cp tla2tools.jar
  tlc2.TLC ...`); the jar is vendored under `tools/` with a pinned sha256
  and a fetch script.
- **TLC output is the contract.** The parser keys on TLC's stable output
  markers (`Model checking completed. No error has been found.`,
  `Error: Invariant <name> is violated.`, `Error: The behavior up to this
  point is:` + `State N:` blocks) and on exit codes (0 = pass, 12 =
  violation observed in testing). Anything unrecognized is an `error`, never
  silently a pass.
- **Isolated TLC workdir.** TLC drops artifacts (`states/`, `*_TTrace_*`)
  next to the spec; it therefore always runs with its cwd inside
  `runs/<id>/tlc/`, and those artifacts are cleaned up.
- **Minimal child-process environment.** The generated pytest runs with an
  allowlisted minimal environment: `TRACEHOUND_*` variables and every
  non-allowlisted variable are stripped, so parent-process secrets never
  reach the LLM-written test code. This is **not a sandbox** — the child
  still has full filesystem and network access — so only trusted source
  files should be analyzed.
- **Determinism where possible.** TLC runs are not seeded by tracehound
  (TLC picks a random seed); the model/spec/repro stages are LLM-based and
  inherently non-deterministic, which is why every intermediate artifact is
  persisted and every verdict is re-derivable from the recorded spec and
  trace.
- **Run records, not resume.** `runs/<id>/pipeline.json` records stage
  status for inspection; runs are **not** resumable — a new run re-runs
  every stage from scratch. (Read PROGRESS.md before continuing after a
  restart, per the honesty rules below.)

## Configuration

OpenAI-compatible endpoint via environment variables:

| Variable | Meaning | Example |
|---|---|---|
| `TRACEHOUND_BASE_URL` | API base URL | `http://127.0.0.1:8080/v1` |
| `TRACEHOUND_MODEL` | Model name | `Qwen4-35B-A3B` |
| `TRACEHOUND_API_KEY` | API key (never commit it) | — |

Optional: `TRACEHOUND_JAVA` (java executable, default `java`),
`TRACEHOUND_JAR` (tla2tools.jar path, default `tools/tla2tools.jar`
relative to the repo), `TRACEHOUND_TLC_TIMEOUT` (seconds, default 300),
`TRACEHOUND_LLM_TIMEOUT` (per-call seconds, default 1800),
`TRACEHOUND_MAX_TOKENS` (sent with every LLM call, default 16384),
`TRACEHOUND_MODULE_TIME_LIMIT` (total seconds per module, default 1200 =
20 min; exceeding it reports *inconclusive*, never a verdict).

## Requirements

- Python ≥ 3.11 (developed and verified on 3.13.17)
- Java ≥ 11 (verified on Microsoft OpenJDK 17.0.21.1; the task spec
  mentions Java 21 — see PREFLIGHT.md for the documented deviation)
- `tools/tla2tools.jar` — vendored, tlaplus v1.8.0,
  sha256 `cb415ca1d408c5201e7c039921969700e7829451ebc53605b3e500b866e7b04d`
- `pytest` ≥ 7 (declared dependency; the reproduction stage runs the
  generated test with it and checks it at startup)

## Usage

```
tracehound run <path-to-python-module>
```

writes `runs/<id>/report.md` plus all intermediates. See PROGRESS.md for
the actual verified behavior of each milestone.

## Repository layout

```
README.md            this file
PREFLIGHT.md         environment verification evidence
PROGRESS.md          milestone log with real commands and outputs
pyproject.toml       package metadata, console script `tracehound`
src/tracehound/      the pipeline (cli, config, llm, model, spec, tlc,
                     repro, report, pipeline)
tests/               unit + integration tests, TLC fixtures, mock LLM server
examples/            demo modules (retry/ACK with a known bug)
eval/                eval set 1 modules (eval/set1/), expected outcomes
                     (expected.md), evaluation log (EVAL.md)
tools/               tla2tools.jar + fetch script + preflight smoke specs
runs/                generated run artifacts (gitignored)
```

## Honesty rules

These are engineering rules for the tool and for its development log:

- Never claim something works unless it was run; the command and the real
  output go into PROGRESS.md.
- Never weaken or delete a test or an invariant just to make a run pass.
- A finding counts only if its reproduction test fails on the original code
  for the predicted reason; otherwise it is labeled *unconfirmed*.
- An invariant is confirmed only when an explicit requirement (docstring or
  requirements file) states it and an adversarial check cannot reject that;
  otherwise it is reported as an *observation*, never confirmed.
- A vacuous model check (an action never changes state, a variable never
  changes) is reported as *inconclusive*, never as "no violation".
- Every LLM call sends `max_tokens` and logs its duration and token counts
  (`runs/<id>/llm_calls.jsonl`); an identical request is never retried
  after a timeout; the total time per module is capped (default 20 min) —
  exceeding it reports *inconclusive*, never a verdict.
- Keep each LLM call small and focused; persist intermediates; read
  PROGRESS.md before continuing after a restart.
- After 3 distinct failed attempts at one problem, record it and move on to
  work that does not depend on it.
