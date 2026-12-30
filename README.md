# tracehound

A small bug finder for concurrent and stateful code.

`tracehound` reads a small Python module, builds a formal model of its
states, events and invariants, translates that model into a TLA+
specification, model-checks it with TLC, and — when TLC finds a violation —
produces a reproduction *plan* (JSON) that the harness itself executes
against the *real* Python code. The result is a report that states exactly
what was checked, what was found, and whether the finding is confirmed.

## Pipeline

```
source module ──▶ state/event model ──▶ TLA+ spec ──▶ TLC ──▶ reproduction plan ──▶ report
  (Python)        (LLM, with line       (LLM, TLC     (tla2tools   (LLM plan,       (runs/<id>/
                   citations)            errors fed     .jar)        harness-run      report.md)
                                         back, ≤5                        against the
                                         attempts)                       real code)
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
   trace is sent to the LLM, which returns a JSON reproduction *plan* — it
   writes no Python. The plan names a class to instantiate (or the module
   itself), an ordered list of calls to its **public** methods (arguments are
   literals or earlier step results), and one boolean **check** expression.
   The harness validates the plan (public methods only, steps following the
   trace's action order, an allowlisted check), then executes it itself
   against the *original* source in an isolated child process and evaluates
   the check with a small allowlisted evaluator — no `eval`, no assignment,
   no other calls.
5. **Report** (`tracehound.report`, `tracehound.html_report`):
   `runs/<id>/report.md` summarizes the model, the spec, the TLC result, the
   reproduction plan and its verdict. Every run also gets
   `runs/<id>/report.html` — self-contained (inline CSS, no scripts, no
   external resources, no server), ordered verdict → check expression →
   executed steps → assumptions → spec and model (collapsed) — and
   `runs/index.html` lists every run with verdict, module and duration.

### Finding status

A finding is **confirmed** only if the harness itself ran *every* step of the
reproduction plan and the check expression evaluated to **false** on the
*original* code — i.e. the plan drove the module through the trace's action
order and the predicted invariant was violated. If the check evaluated to
true, or a step could not run, or the plan never passed validation, the
finding is labeled **unconfirmed** or an **error** — never a manufactured
confirmation. What this still cannot prove: the check expression is
LLM-authored, so a *wrong* check (one that does not faithfully capture the
invariant) can evaluate to false on correct code; and the module is exercised
only in the ways the plan drives it.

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
fail validation. An integer constant in the spec that shares a name with a
module-level constant in the source — names compared ignoring case and
underscores — must carry the source's value, and quantifying over a braced
range ("{a .. b}" — the range is already a set, so the braces make a set
containing a set) fails validation the same way.
A model with **zero invariants** stops with
**inconclusive**: the spec stage never invents an invariant to have
something to check. Every invariant must also be able to be **false** in
some state, and that is now demonstrated, not classified statically: for
every invariant the spec must carry a **witness** — a complete,
type-correct assignment of every declared variable in which the invariant
is FALSE — which the harness verifies with **TLC as an initial state**. A
violation from the witness state makes the invariant falsifiable; a
witness that does not falsify (or is not type-correct) is fed back for a
retry, and when the retries are exhausted the run is reported
**inconclusive** with the reason — never as "no violation". Type
correctness is enforced against the spec's own **TypeOK** well-formedness
predicate where one is defined (a witness outside the declared domains is
rejected, not counted as falsifying); sequences/tuples and integer-domain
functions use reserved witness wrappers (`{"__seq__": [...]}`,
`{"__fun__": [[k, v], ...]}`) because a plain JSON array is always a set.
The witness state is selected through a generated `WitnessInit` and the
TLC cfg (`INIT`/`NEXT` fields) — the spec's `Init` body is never edited.
Provable tautologies ("x = x", "x <= x") are still rejected at validation,
and a violated invariant needs no witness (the violation proves
falsifiability).

**"Eventually" claims are not safety invariants.** An invariant derived
from an "eventually X" requirement (marker words: eventually, eventual,
liveness, someday, at some point — lexical detection is bypassable, so the
report is explicit about what was not checked) must be expressed in the
safety form "done or still pending" (a disjunction — at any state, each
work item is done or still pending), or listed under **not checked**; the
harness never accepts a requirement that work be complete in an arbitrary
state. A safety-form invariant is checked as a **safety property only** —
the report states that liveness (eventual completion) was **not verified**.
The report lists the not-checked claims next to the results.

The spec stage lists the **environment assumptions**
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
  `urllib`, no vendor SDK) plus `pytest` — the reproduction stage runs its
  plan through a pytest-executed harness template, so it is a declared
  dependency and is checked at startup (a run where the plan never executed
  is an *error*, never *unconfirmed*). TLC is invoked as a subprocess
  (`java -cp tla2tools.jar tlc2.TLC ...`); the jar is vendored under `tools/`
  with a pinned sha256 and a fetch script.
- **TLC output is the contract.** The parser keys on TLC's stable output
  markers (`Model checking completed. No error has been found.`,
  `Error: Invariant <name> is violated.`, `Error: The behavior up to this
  point is:` + `State N:` blocks) and on exit codes (0 = pass, 12 =
  violation observed in testing). Anything unrecognized is an `error`, never
  silently a pass.
- **Isolated TLC workdir.** TLC drops artifacts (`states/`, `*_TTrace_*`)
  next to the spec; it therefore always runs with its cwd inside
  `runs/<id>/tlc/`, and those artifacts are cleaned up.
- **Minimal child-process environment.** The plan-execution child runs with
  an allowlisted minimal environment: `TRACEHOUND_*` variables and every
  non-allowlisted variable are stripped, so parent-process secrets never
  reach the analyzed module's code. The child imports the original module
  under a safe name (it can never shadow the stdlib) and may call only its
  public methods. This is **not a sandbox** — the child still has full
  filesystem and network access — so only trusted source files should be
  analyzed.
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
- `pytest` ≥ 7 (declared dependency; the reproduction stage runs its plan
  through a pytest-executed harness template and checks pytest at startup)

## Usage

```
tracehound run <path-to-python-module> [--mode tla|direct]
```

writes `runs/<id>/report.md`, `runs/<id>/report.html` and `runs/index.html`
plus all intermediates. See PROGRESS.md for the actual verified behavior of
each milestone.

`--mode` selects the path (default `tla`):

- `tla`: model -> TLA+ -> TLC -> a reproduction plan that follows the TLC
  trace -> execution -> confirm-judge.
- `direct`: skips TLA+/TLC. The model stage (with citation grounding) still
  runs; for every accepted (grounded) invariant the model proposes a call
  sequence and a check in the same plan format, and the harness executes it
  against the original module — at most 3 attempts per invariant, sending
  the concrete result back (validation problems, or the executed step log
  and the public attributes after the last step). A false check goes to the
  confirm-judge unchanged and fail-closed; its verdict is final. CONFIRMED
  requires execution AND judge to agree; everything else is **not
  demonstrated** — never "no violation", never proof that the module is
  correct. The executed steps themselves must demonstrate the violation: a
  state that only makes a later violation possible is not enough.

### Evaluating a directory of modules

```
tracehound eval <dir> [--repeat N] [--resume] [--mode tla|direct]
```

runs the full pipeline on every top-level `*.py` module in `<dir>` (sorted),
compares each verdict with `<dir>/expected.json`
(`{"mod_x": "buggy" | "correct", ...}`) and writes `<dir>/summary.md` +
`<dir>/summary.html`. Classification per run: a confirmed finding on a buggy
module is only a **candidate hit** — its check expression and the executed
steps are shown next to it so a human can judge (false alarms show theirs
too); inconclusive or errored runs are never counted as correct. On a
correct module a clean `none` is correct; a confirmed finding is a false
alarm; unconfirmed/observation runs are an "unconfirmed signal" — never
counted as correct. `--repeat N` runs each module N times and shows
disagreement between runs; `--resume` skips finished runs with the same
mode, commit, model and module content (failed runs are never reused; an
unknown commit or modified `src/` blocks reuse; runs from a different mode
are never reused). The mode is recorded in `eval_meta.json` and the
summaries. In direct mode a not-demonstrated run on a correct module is
classified **no finding** — the harness demonstrated nothing, which is NOT
a proof that the module is correct. One failing module never stops the
rest — results are written as they arrive. Verdict logic is the pipeline's;
the eval only classifies and presents. `eval/set1/expected.json` records
the expectations from `eval/expected.md` (mod_d as it is, without the
caller contract).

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
                     (expected.md, expected.json), evaluation log (EVAL.md)
tools/               tla2tools.jar + fetch script + preflight smoke specs
runs/                generated run artifacts (gitignored)
```

## Honesty rules

These are engineering rules for the tool and for its development log:

- Never claim something works unless it was run; the command and the real
  output go into PROGRESS.md.
- Never weaken or delete a test or an invariant just to make a run pass.
- A finding counts as confirmed only if the harness itself ran every step of
  the reproduction plan and its check evaluated to false on the original
  code; otherwise it is labeled *unconfirmed* or an *error*.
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
