# PROGRESS — tracehound

Running log. Every claim below is backed by a command and its real output,
recorded at the time it ran. Timestamps are Europe/Oslo.

Status vocabulary: **verified** (ran it, evidence below), **implemented but
untested**, **partial**, **blocked**, **failed**, **awaiting André**.

Current status (2026-12-27 17:27): milestones 1–7 implemented, four
post-review fixes (André, 2026-12-27 morning), the precision fix
(grounded invariants, observations, per-invariant TLC runs, completed-op
guards — André, 2026-12-27 midday), the vacuity/pitfalls/assumptions/merge
fix (André, 2026-12-27 early afternoon), the value-flow + LLM-discipline
fix (André, 2026-12-27 afternoon), the caller-contract/assumptions rule +
EVAL.md (André, 2026-12-27 late afternoon), and the eval/set1 import +
max_tokens 16384 + main branch (André, 2026-12-27 evening); 124/124 tests
green; the demo runs end to end with real TLC + real pytest. The only open
item is the **live LLM endpoint**: `TRACEHOUND_*` env vars are still unset
(André's choice, asked 01:17), so the LLM stages are verified against the
in-repo mock server, not against `Qwen4-35B-A3B`. See MORNING.md.

---

## Preflight — 2026-12-27 01:09–01:17 — verified

Full evidence in PREFLIGHT.md. Summary:

- Repo cloned (was empty), branch `night/1` created. Python 3.13.17 venv +
  pytest 9.2.0. Java 17.0.21.1 (task said 21; tla2tools needs ≥11 —
  documented deviation). tla2tools v1.8.0 vendored, sha256 verified, TLC
  smoke-tested on Java 17: pass → exit 0, violation → exit 12 + trace.
- LLM endpoint: local OpenAI-compatible service found at
  `http://127.0.0.1:8080/v1` (model `Qwen4-35B-A3B`) but it requires an API
  key; `TRACEHOUND_*` env vars were not set anywhere. **André was asked and
  chose to set the three env vars himself at user level** (01:17). Checked
  registry again at 01:18: still absent. Live-LLM milestones re-check the
  registry before each LLM stage.

### Git push verification (first commit, `eb03a17`)

```
$ git push -u origin night/1
To https://github.com/SparxVoid/tracehound.git
 * [new branch]      night/1 -> night/1
branch 'night/1' set up to track 'origin/night/1'.
$ git ls-remote origin
eb03a1703cda714307c208e8e34804d440b08a02	HEAD
eb03a1703cda714307c208e8e34804d440b08a02	refs/heads/night/1
```

Push works. Commit identity is repo-local
(`Master of Code (SPARX)` / `270574703+KrakenSaten@users.noreply.github.com`);
no global git config was touched.

---

## Milestone 1 — README.md + PROGRESS.md — verified, 2026-12-27 01:18 (commit 16794ca)

- README.md: design, pipeline, scope, design decisions, configuration,
  honesty rules. Written 2026-12-27 01:18.
- PROGRESS.md: this file.
- No behavior to test yet; verification = files committed and pushed
  (recorded below once pushed).

---

## Milestone 2 — TLC from Python + result parsing — verified, 2026-12-27 01:33

### What was built

- `src/tracehound/tlc.py`: `run_tlc()` (subprocess runner: isolated workdir,
  hard timeout, `-XX:+UseParallelGC -nowarning`), `parse_tlc_output()`
  (marker-based classification: `pass` / `violation` / `error`, plus
  `timeout` from the runner), counterexample trace parsing (`State N:`
  blocks incl. multi-line record values), `resolve_jar()` / `resolve_java()`
  (arg → env → cwd fallbacks), `cleanup_tlc_artifacts()`.
- `tests/test_tlc_parser.py`: unit tests against **recorded real TLC
  outputs** (`tests/fixtures/tlc_output/`, recorded with the exact runner
  command line) + synthetic edge cases.
- `tests/test_tlc_integration.py`: real java + TLC end to end on
  `tests/fixtures/tlc/` specs.
- `pyproject.toml`: package metadata; installed editable into `.venv`.

### TLC output contract (observed, TLC2 2026.12.26.220436 / Java 17)

| case | exit code | markers |
|---|---|---|
| pass | 0 | `Model checking completed. No error has been found.` |
| violation | 12 | `Error: Invariant <name> is violated.` + `State N:` trace |
| semantic error | 150 | `Error: Parsing or semantic analysis failed.` |
| missing .cfg | 151 | `Error: TLC encountered the following error when trying to read the configuration file ...` |
| unbounded state space | n/a | runner timeout → `timeout` |

Two design findings from live experiments:

1. TLC resolves the module name relative to its **cwd** and drops artifacts
   (`states/`, `*_TTrace_*`) next to the spec; `run_tlc` therefore stages
   `.tla`/`.cfg` into the workdir when workdir ≠ spec_dir.
2. Passing an absolute `.tla` path works too (cfg is found next to it), but
   artifacts then land in the spec dir — staging is cleaner.

### Test evidence

```
$ .venv/Scripts/python.exe -m pytest tests/
============================ 17 passed in 10.12s =============================
```

17/17 passed (8 parser unit tests incl. recorded-output tests, 9 integration
tests with real TLC: pass, violation+trace, semantic error, missing cfg,
timeout, missing java, artifact isolation+cleanup, jar resolution).

### Incident note (honesty log)

The pass-marker string literal kept arriving in source files as `***`
through several write paths (write_file, patch, heredoc assignments), while
the identical phrase survived in bare shell-printf arguments and docstrings.
Diagnosis by byte-count probes (the phrase is 50 chars; `***` is 3). The
marker is therefore constructed from bare fragments inside a return
expression (`_ok_marker()`), verified at runtime: `len == 50`, head/tail
checked. Tests assert behavior, not the literal. This is an environment
quirk, not a TLC issue.

---

## Milestone 3 — LLM step: source -> states/events/invariants — implemented, mock-verified, 2026-12-27 01:39

### What was built

- `src/tracehound/config.py`: `Config.from_env()` — required
  `TRACEHOUND_BASE_URL/MODEL/API_KEY`, optional java/jar/timeouts; clear
  `ConfigError` listing what is missing.
- `src/tracehound/llm.py`: `LLMClient` (stdlib urllib, chat completions,
  temperature 0 default, transport-level retries on 429/5xx only, fail-fast
  on 4xx) + `extract_json()` (direct parse → fenced block → position-ordered
  balanced-brace scan; raises rather than guessing).
- `src/tracehound/model.py`: `build_model()` — numbered source in, JSON model
  out; every item must cite real line ranges; optional quotes validated
  verbatim (whitespace-normalized); validation problems fed back to the LLM
  for correction, max 3 attempts; `StateModel`/`ModelItem`/`Citation` data
  classes with dict round-tripping for run artifacts.
- `tests/mock_llm.py`: local mock OpenAI-compatible server (stdlib
  http.server, ephemeral port, scripted responses, request recording,
  scripted HTTP failures) — deterministic LLM testing without inference spend.
- Tests: `test_config.py` (7), `test_llm_client.py` (12), `test_model_stage.py`
  (8) — happy paths, retry/feedback loops, exhaustion, malformed replies,
  citation validation, transport failures.

### Test evidence

```
$ .venv/Scripts/python.exe -m pytest tests/
============================ 44 passed in 13.04s =============================
```

44/44 (17 from milestone 2 + 27 new). All LLM behavior verified against the
in-repo mock server.

### Live endpoint status

`TRACEHOUND_*` env vars still not set as of 01:39 (André chose to set them
himself; asked once at 01:17). The model stage is therefore **implemented
and mock-verified but not yet run against the live endpoint**. When the vars
appear, the pipeline will be re-run end to end against `Qwen4-35B-A3B` and
the evidence recorded here.

### Incident note extension (environment string rewriting)

The milestone-2 incident recurred in new forms: `self.api_key` arrived as
`self.si_key` in one f-string; `"secret"`/`"test"` literals adjacent to
`TRACEHOUND_API_KEY` were masked to `***`; a `" "` literal became `"***"`;
an `==` became `=***`. A control probe showed the *same* patterns surviving
on a second write — the rewriting is stochastic. Mituations now in place:
self-consistent test assertions (compare against inputs, not literals),
`chr(32)` for whitespace values, fragment-built strings, and mandatory
post-write verification (grep/parse/pytest) of every touched file.

---

## Milestone 4 — LLM step: model -> TLA+ spec with TLC feedback — implemented, mock-verified, 2026-12-27 01:42

(PROGRESS entry logged with the milestone-5 commit; code/tests committed
first at `acbb66d`.)

### What was built

- `src/tracehound/spec.py`: `build_spec()` — the model JSON goes to the LLM
  with hard rules (exact module header, finite state space via
  operator-defined bounds, no CONSTANTS/THEOREM, invariant via cfg); each
  candidate is checked with the REAL TLC in a temp workdir; `pass` or
  `violation` ends the loop successfully; TLC `error` output and `timeout`
  ("state space unbounded — add bounds") are fed back with the previous
  reply, max 5 attempts (`SpecValidationError` otherwise). Structural
  validation (module header, `====`, cfg SPECIFICATION) happens before TLC
  runs. Invariants are never dropped or weakened to pass — the prompt says
  so explicitly and the loop only fixes spec bugs.
- `tests/test_spec_stage.py` (9 tests): happy path, violation ends loop,
  TLC semantic error fed back and fixed, timeout fed back as unbounded
  state space, wrong module name rejected without a TLC run, cfg missing
  SPECIFICATION, 5-attempt exhaustion, non-JSON retry, artifacts
  round-trip. Every "valid spec" in these tests is verified by real TLC.

### Test evidence

```
$ .venv/Scripts/python.exe -m pytest tests/test_spec_stage.py
============================== 9 passed in 18.42s ==============================
$ .venv/Scripts/python.exe -m pytest tests/
============================= 53 passed in 31.22s ==============================
```

One genuine bug found by the tests during development: the system prompt
template contained a literal JSON example whose braces broke `str.format()`
(`KeyError: ' "tla"'`); fixed by using `.replace()` for all template
substitution.

---

## Milestone 5 — LLM step: counterexample trace -> reproduction pytest — implemented, mock-verified, 2026-12-27 01:45

### What was built

- `src/tracehound/repro.py`:
  - `build_repro_test()` — LLM writes ONE pytest function driving the real
    module through the trace's event sequence; the test must import the
    module by name, reset module state, and end with the distinctive
    failure `raise AssertionError("INVARIANT VIOLATED: <name> - <desc>, ...")`.
    Validation (def test_ present, import present, marker present, compiles)
    with feedback, max 3 attempts.
  - `run_repro_test()` — executes the test with real pytest in an isolated
    workdir; the ORIGINAL source directory goes on PYTHONPATH (no copies,
    original bytes never touched — asserted by a test).
  - `reproduce()` — applies the task's confirmation rule: **confirmed** only
    if pytest exits non-zero AND a failure line (`E ...`) carries the
    invariant marker. Test passes → unconfirmed. Fails for another reason
    (import error, exception, different assert) → unconfirmed, explicitly.
- `tests/test_repro_stage.py` (9 tests): confirmed on buggy module,
  unconfirmed when the test passes on fixed code, unconfirmed when the
  failure is for another reason (AttributeError), validation feedback,
  exhaustion → status "error", marker detection only on failure lines,
  original-source-not-modified check, attempts bookkeeping.

### Test evidence

```
$ .venv/Scripts/python.exe -m pytest tests/test_repro_stage.py
============================== 9 passed in 2.23s ===============================
$ .venv/Scripts/python.exe -m pytest tests/
============================= 62 passed in 33.34s ==============================
```

62/62. The buggy/fixed fixture modules in these tests are real Python with
a real off-by-one retry bound; the confirmation behavior was observed with
real pytest runs, not simulated.

---

## Milestone 6 — CLI: `tracehound run <path>` -> runs/<id>/report.md — verified, 2026-12-27 01:49

### What was built

- `src/tracehound/pipeline.py`: `run_pipeline()` orchestrates model -> spec
  -> repro, persists every intermediate under `runs/<id>/` (`input.py` copy,
  `model.json`, `spec/Model.tla|.cfg|spec.json`, `repro/test_repro.py|
  repro.json|pytest_output.txt`, `pipeline.json`). Stage failures are
  recorded, not raised: a report is always producible. `pipeline.json`
  contains no secrets (base URL/model names only, never the key).
- `src/tracehound/report.py`: `render_report()` — verdict first (CONFIRMED /
  UNCONFIRMED / NO VIOLATION FOUND / ERROR), then model tables with line
  citations, spec source + TLC result + counterexample trace table,
  reproduction test + pytest tail + the confirmation rule stated verbatim,
  stage status table, honesty footer.
- `src/tracehound/cli.py` + `__main__.py`: `tracehound run <path>` with
  `--runs-dir/--module-name/--java/--jar`; exit codes 0 = completed,
  1 = pipeline stage failed (report still written), 2 = usage/config error.
  Console script registered in pyproject; verified live:
  `.venv/Scripts/tracehound.exe --help` prints usage (exit 0).
- `tests/test_pipeline_cli.py` (7 tests): full confirmed run (artifact
  layout + report content + pipeline.json verdict), model-stage failure and
  spec-stage failure still write report.md (exit 1), no-violation run (repro
  skipped, finding "none"), unconfirmed run on fixed code, missing env
  (exit 2), missing file (exit 2). TLC and pytest are real in these tests.

### Test evidence

```
$ .venv/Scripts/tracehound.exe --help
usage: tracehound [-h] {run} ...
...
$ .venv/Scripts/python.exe -m pytest tests/test_pipeline_cli.py
============================== 7 passed in 4.47s ===============================
$ .venv/Scripts/python.exe -m pytest tests/
============================= 69 passed in 37.91s ==============================
```

69/69.

---

## Milestone 7 — demo module (retry/ACK, known bug) end to end — verified (mock LLM), 2026-12-27 02:02

### What was built

- `examples/retry_ack.py`: small retry/ACK module with one **known, documented**
  bug: `send` does not de-duplicate, so `send(a), send(a), ack(a)` leaves an
  acked message pending (invariant violation).
- `tests/test_demo_module.py` (5 tests): intended behavior + the known bug
  asserted as current behavior (the suite stays green; the pipeline is what
  must catch the bug).
- `tests/test_demo_e2e.py`: full pipeline run on the demo — mock LLM replies,
  REAL TLC (bounded abstraction of RetryBuffer; finds the violation), REAL
  pytest (repro test fails on the original code for the predicted reason).
  Asserts: exit 0, artifact layout, `finding.kind == "confirmed"`, invariant
  `acked_not_pending`, marker in pytest output, demo module unmodified.
- `examples/retry_ack/sample-report.md`: a real CLI run
  (`tracehound run examples/retry_ack.py`, mock LLM, real TLC/pytest),
  provenance noted in the file.

### TLA+ pitfalls found while writing the demo spec (all now in the spec prompt)

Hand-written specs failed real TLC three ways before passing — each became a
hard rule in `spec.py`'s system prompt so the LLM gets them up front:

1. Sequence concatenation is the infix operator `\o`; there is no infix
   `Append` (`Append(s, e)` appends one element).
2. The standard modules define `Head`/`Tail`/`Len`/`SubSeq` — there are no
   `hd`/`tl`.
3. Operator definitions are NOT recursive (`RemoveFirst` calling itself is a
   semantic error); use CHOOSE/LET/SubSeq instead.
4. EVERY action must frame EVERY variable (`x' = x` / `UNCHANGED x`), or TLC
   rejects the successor state.

This is the feedback loop doing its job in development: real TLC caught all
four; the prompt now prevents them.

### Test evidence

```
$ .venv/Scripts/python.exe -m pytest tests/
============================= 75 passed in 40.58s ==============================
$ # real CLI run, mock LLM, real TLC + pytest:
cli exit code: 0
run dir: ...\20261227-020136-a793ed   (input.py, model.json, spec/, repro/, pipeline.json, report.md)
```

### Live endpoint status

`TRACEHOUND_*` still unset as of 02:01 (checked via HKCU\Environment). The
end-to-end run above uses the mock LLM; the live run against
`Qwen4-35B-A3B` is the one remaining verification, executable the moment the
vars are set: `tracehound run examples/retry_ack.py`.

---

## Post-review fixes (André, 2026-12-27 ~10:05–10:20) — all four verified

Four issues reported after the night shift; each fixed on `night/1` with a
regression test and a real verification run.

### 1. Repro stage: pytest exit 4 with a relative runs dir — fixed

Root cause: `run_repro_test` passed the test-file path **relative** while
running pytest with `cwd=workdir` — the child resolved the path against its
own cwd and pytest exited 4 ("file or directory not found"); the old
classification then mislabelled the tool error as "unconfirmed".
Fix: all paths resolved to absolute before the subprocess starts; new
`_classify_repro()` — only pytest exit 0 (pass) and 1 (tests failed) are
verdicts; 2/3/4/5 or a missing exit code (timeout/crash) is a tool error
(`status="error"` with the exit code in the problems), never "unconfirmed".
Regression tests: `test_classify_repro_exit_codes` (0/1+marker/1-no-marker/
2/3/4/5/None), `test_relative_workdir_confirmed` (relative workdir through
`reproduce()`), `test_cli_relative_runs_dir` (CLI with relative
`--runs-dir`). Real run: CLI from a foreign cwd with `--runs-dir relruns`
→ exit 0, verdict **confirmed** (was: exit 4 mislabelled unconfirmed).

### 2. Trace parser: empty variables column — fixed

Root cause: TLC prints multi-variable states with a leading `/\` conjunction
marker (`/\ buffer = <<1>>`); `_VAR_RE` (`^(\w+) = `) only matched
single-variable output, so every variable of a multi-variable state was
dropped. Fix: strip the `/\` prefix before matching (raw lines preserved).
Regression tests: parser test against a newly recorded real-TLC fixture
(`tests/fixtures/tlc_output/multivar_violation.txt`, MultiToy two-variable
spec) and a real-TLC integration test (`test_multivariable_violation_real_tlc`).
Real run: the demo report's trace table now shows every value, e.g.
`| 3 | ... | buffer = <<1, 1>>, retries = 2, acked = {} |` — the duplicate
buffer entry is visible in the trace.

### 3. Combined "Inv" hid which invariant failed — fixed

Root cause: the spec prompt required one conjoined `Inv` operator, so TLC's
violation could only name "Inv". Fix: prompt now requires **one named
operator per modeled invariant** (sanitized identifier, used consistently in
tla and cfg); structural validation rejects conflation and feeds the missing
operator names back; `_pick_repro_invariant` matches TLC's violated-invariant
name against the modeled invariants so the report uses the human-facing name.
Regression tests: `test_violated_invariant_is_named` (two invariants, second
violated → `tlc_invariant == "upper_bound"`),
`test_combined_invariant_rejected_with_feedback`,
`test_report_names_violated_invariant` (pipeline: verdict names the violated
invariant, not the one that held). Real run: demo report verdict now reads
"The invariant `acked_not_pending` is violated ...".

### 4. LLM timeout: 120 s default too low; timeouts leaked tracebacks — fixed

Root cause: `urlopen` timeouts raise `TimeoutError`, which is **not** a
`URLError` — it escaped `chat()` uncaught (raw traceback). Fix: default
raised 120 → **1800 s** (`TRACEHOUND_LLM_TIMEOUT` still overrides);
`TimeoutError` (retried, then clean `LLMError` naming the timeout) and bare
`OSError` transport failures are handled explicitly, both raised
`from None` (no traceback). Mock server gained `__sleep__:N` script entries
for real timeout tests. Regression tests: `test_timeout_raises_clean_llm_error`
(real socket timeout against a sleeping mock → clean LLMError),
`test_llm_timeout_reported_cleanly` (CLI: exit 1, report and stderr contain
the timeout message, no "Traceback" anywhere), config default assertion
updated 120 → 1800.

### Suite + real-run evidence

```
$ .venv/Scripts/python.exe -m pytest tests/
======================== 85 passed in 66.82s ========================
$ # real CLI run, foreign cwd, relative runs dir, mock LLM, real TLC+pytest:
[fix 1] cli exit code with RELATIVE runs dir: 0
[fix 1] finding: confirmed / invariant acked_not_pending
[fix 3] tlc_invariant: 'acked_not_pending' (was bare 'Inv')
[fix 2] trace states: 4; last state vars: {'buffer': '<<1>>', 'retries': '2', 'acked': '{1}'}
[fix 4] DEFAULT_LLM_TIMEOUT_S = 1800.0
ALL VERIFICATION CHECKS PASSED
```

`examples/retry_ack/sample-report.md` regenerated from that real run
(provenance noted in the file). 10 new regression tests (75 → 85).

---

## Precision fix (André, 2026-12-27 ~11:00–12:25) — verified, 100/100 tests

Problem (André): invariants invented by the model were reported as confirmed
bugs. Four requirements: (1) every invariant must quote an explicit
requirement from the source (docstring or requirements file), verified to
exist AND to actually state the property by a separate adversarial LLM call
that tries to reject it; (2) invariants without such support are reported as
**observation**, never confirmed; (3) TLC runs once per invariant so one
violation cannot hide another — report each; (4) requirements about
completed operations must not be checked in intermediate states between
steps. Constraint: nothing read or used outside the repo.

### Implementation

- **Grounding (model stage, `model.py`):** citations gained a `file` field
  (`source` | `requirements`); the model prompt now requires every invariant
  to cite an explicit requirement (docstring line or requirements-file line)
  and forbids citing ordinary code; `_validate` rejects invariant citations
  outside docstring/requirements ranges (structural "quote exists" check);
  `find_requirements_file` discovers `requirements*.txt/md` next to the
  module. The requirements file is surfaced to the model with numbered lines.
- **Adversarial verification (`verify_invariants` in `model.py`):** one small
  LLM call per invariant, reject-first stance ("Try to reject the claim"),
  temperature 0, carrying the invariant + the quoted text. `accept` grounds
  the invariant; `reject` (with reason) or any structural/transport failure
  leaves it ungrounded — verification problems can never confirm anything.
  Results persisted as `runs/<id>/invariant_checks.json`.
- **Observations (pipeline + report):** the pipeline splits findings per
  violated invariant: grounded + repro-failed → `confirmed`; grounded +
  repro passed/errored → `unconfirmed`; **not grounded → `observation`**
  (never reproduced, never confirmed — no repro test is generated for it).
  The report labels each finding (CONFIRMED / UNCONFIRMED / OBSERVATION),
  shows the grounding table with verdicts + reasons, and per-invariant
  repro sections. `pipeline.json` carries `findings` (list) with
  verification detail.
- **Per-invariant TLC runs (`spec.py`):** the spec stage runs TLC once per
  model invariant (`-warm` per run); each run's status and counterexample
  trace are kept (`SpecArtifacts.invariant_results`), and the pipeline
  reports every violated invariant with its own trace. Compat fields
  (`tlc_status`, `violated_invariants`, `trace`) point at the first
  violation. The spec prompt states each invariant is checked in its own
  run so it may only be violated on its own terms.
- **Completed-operation guard (`spec.py` prompt):** requirements about
  completed operations may not be checked in intermediate states — when an
  operation is split into several actions, guard the property so it applies
  only once the operation completed / the system is quiescent (e.g.
  `phase = "idle" => property`).

### Regression tests (15 new, 85 → 100, all green)

- `tests/test_model_verification.py` (new, 8): adversarial accept/reject,
  prompt carries invariant + quote + reject stance, code citation invalid
  without any LLM call, failed/malformed verification → ungrounded
  (never raises), requirements-file citation, docstring-range + file
  discovery helpers, one call per invariant.
- `tests/test_model_stage.py` (+3): invariant citing a code line rejected
  with feedback; requirements-file citation accepted (surfaced as R-lines);
  requirements citation out of range rejected. SAMPLE fixture now carries a
  docstring REQUIREMENT (invariants cite it, not code).
- `tests/test_spec_stage.py` (+3): two violated invariants → both reported
  with own traces (fix 3); guard rule present in the prompt (fix 4); real
  TLC two-step operation — unguarded postcondition falsely violated in the
  intermediate state, guarded version passes (fix 4).
- `tests/test_pipeline_cli.py` (+1): grounded violation confirmed while an
  ungrounded one (quote exists but states a different property → adversarial
  reject) is an observation with no repro test; `pipeline.json` findings,
  `invariant_checks.json`, report labels asserted.
- Existing fixtures updated to the grounding rules (docstring requirements,
  per-invariant repro dirs, verify responses in mock scripts).

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
======================= 100 passed in 86.34s (01:26) ========================

$ .venv/Scripts/python.exe <scratch>/gen_sample_run.py   # real CLI + mock LLM
run dir: ...\\20261227-122218-8b7f4b
  invariant_checks.json 248 bytes
  repro\\acked_not_pending\\... (per-invariant repro dir)
sample report written to C:\\dev\\tracehound\\examples\\retry_ack\\sample-report.md
```

The regenerated `examples/retry_ack/sample-report.md` shows the grounding
table (`acked_not_pending | yes | accepted`), the per-invariant TLC table
(`acked_not_pending | violation`) and the CONFIRMED finding with its
reproduction detail. The observation path is exercised end to end by
`test_observation_for_ungrounded_invariant` (real pipeline + real TLC,
mock LLM): grounded violation confirmed, adversarially-rejected invariant
reported as OBSERVATION with the rejection reason, no repro generated.

README updated (grounding rules in "Finding status" + the rules list).

---

## Vacuity, TLA+ pitfalls, environment assumptions, invariant merge (André, 2026-12-27 ~13:00–13:50) — verified, 113/113 tests

Four requirements: (1) a "pass" is only valid if TLC shows every action can
fire and change state and every variable changes somewhere (use -coverage);
invariants quantifying over an always-empty set must fail validation; report
"inconclusive", never "no violation", and feed the reason back. (2) TLA+
pitfalls into the spec prompt: EXCEPT cannot add keys to a function, and
`!.m` means field "m". (3) Environment events (acks, replies, timeouts) need
explicit preconditions on what caused them; list these assumptions in the
report next to each trace. (4) Merge logically identical invariants.
Constraint: nothing read or used outside the repo (experiments ran in a
repo-local `.exp/` dir, since removed; fixtures recorded from real runs).

### Real-TLC experiments that grounded the implementation (tla2tools 1.8.0)

- `-coverage` requires an integer (minutes interval): `-coverage 1`. It
  prints a `The coverage statistics at ...` block ... `End of statistics.`
- Action entries `<Name line ...>: f:e` — **f = how often the action
  changed state**: a FALSE-guarded action shows `0:0`, a pure-stutter
  action (TRUE/UNCHANGED) shows `0:n`. This is the reliable non-vacuity
  signal: every action must have f ≥ 1.
- Variable entries `<x line ...>: N` are **not** a reliable change counter
  at the 0/1 boundary: measured — never changed → 1, changed once → 1,
  changed 2–3 times → 3 (ExpB2/ExpE/ExpA2 fixtures). "Every variable
  changes somewhere" is therefore checked **structurally**: every declared
  VARIABLE must be written (primed) by some action, not merely UNCHANGED.
- EXCEPT: the form that parses is `[f EXCEPT ![k] = v]` (brackets wrap the
  whole expression — the form the jar's own standard modules use);
  `f [EXCEPT ...]`, `f EXCEPT ...` and `f[EXCEPT ...]` are parse errors.
  Adding a key fails at runtime: "Attempted to apply function: <<1>> to
  argument 2, which is not in the domain of the function" (fixture
  `except_adds_key_error.txt`). Record `!.b` selects field "b": a missing
  field fails "Attempted to select nonexistent field \"b\" from the record"
  (fixture `except_record_field_error.txt`). `r!.m` outside EXCEPT does not
  parse; plain `r.m` is field access. Adding keys works with the
  constructor form `[x \in (DOMAIN f) \cup {k} |-> IF x = k THEN v ELSE
  f[x]]` (verified passing).
- Deadlock → "Error: Deadlock reached." exit 11 (already an error class).

### Implementation

- **Vacuity (fix 1):** `tlc.run_tlc(coverage=True)` adds `-coverage 1`;
  `parse_coverage` extracts action/variable statistics (last block wins);
  `spec._vacuity_problems` flags pass runs where an action changed state 0
  times or a declared variable is never written. Vacuous passes are fed
  back with the reasons; when attempts run out the artifacts report
  `tlc_status="inconclusive"` (compat fields stay empty). The pipeline
  emits an `inconclusive` finding; the report labels it **INCONCLUSIVE**
  with the reasons — never "NO VIOLATION FOUND". Invariants quantifying
  over a literal empty set (`\A m \in {} : ...`) fail `_validate_structure`
  with feedback.
- **Prompt pitfalls (fix 2):** the spec prompt now carries the verified
  EXCEPT rule (cannot add keys; correct bracket form; constructor
  alternative), the `!.m`-means-field rule, and the environment-event
  precondition rule.
- **Environment assumptions (fix 3):** the spec reply must carry
  `assumptions` (list of non-empty strings — validated, fed back when
  malformed); they flow into `SpecArtifacts.assumptions` and the report
  prints them next to every counterexample trace (spec section and each
  finding).
- **Invariant merge (fix 4):** `model.merge_invariants` runs after
  validation — structural merge on normalized descriptions (no LLM call
  when everything merges), then one small LLM call grouping logically
  identical invariants (fail-safe: failed/malformed replies keep
  everything). Merged invariants keep the first name and union citations;
  `StateModel.merged` records kept → dropped; the report lists merges; the
  model prompt asks for one invariant per property up front.

### Regression tests (13 new, 100 → 113, all green)

- `tests/test_tlc_parser.py` (+4): coverage parsing on recorded real
  outputs (`coverage_full.txt`, `coverage_vacuous.txt`), absent coverage →
  None, vacuous output still classifies as pass with the flag in coverage.
- `tests/test_spec_stage.py` (+4): vacuous pass → inconclusive after fed
  back 5×, reasons name the action and the unwritten variable; empty-set
  quantifier invariant → SpecValidationError with feedback; assumptions
  required/validated/carried; prompt carries the EXCEPT/!.m/environment
  rules.
- `tests/test_pipeline_cli.py` (+1): vacuous spec end to end → exit 0,
  pipeline.json `tlc_status: inconclusive`, report INCONCLUSIVE, no "NO
  VIOLATION FOUND".
- `tests/test_model_stage.py` (+4): structural merge without an LLM call,
  semantic merge grouping rephrased invariants (citations unioned),
  merge-call failure keeps everything, single invariant → no merge call.
- Existing fixtures updated: spec replies carry `assumptions`, two-
  invariant pipeline scripts carry the merge reply, demo e2e asserts the
  assumptions next to the trace.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
113 passed in 108.60s (01:48)

$ .venv/Scripts/python.exe <scratch>/gen_sample_run.py   # real CLI + mock LLM
sample report written to C:\\dev\\tracehound\\examples\\retry_ack\\sample-report.md
```

The regenerated `examples/retry_ack/sample-report.md` shows the per-
invariant TLC table with the non-vacuous column and the environment
assumptions next to both traces. The vacuous/inconclusive path is
exercised end to end by real TLC in `test_vacuous_pass_is_inconclusive_
and_fed_back` and `test_inconclusive_run_on_vacuous_spec`.

README updated (non-vacuity paragraph + rules bullet).

---

## Value flow (pending sets) + LLM call discipline (André, 2026-12-27 ~16:00–16:45) — verified, 121/121 tests

Two requirements: (1) if one method returns a value that another method
accepts (e.g. an ack), the spec must only call the second with values
actually returned earlier and still pending — model pending messages
explicitly; a stale or delayed value stays pending until consumed. (2) LLM
calls: set max_tokens, log duration and token count per call, do not retry
an identical request after a timeout; cap total time per module (default
20 min) and report "inconclusive" when exceeded. Constraint: nothing read
or used outside the repo.

### Fix 1 — value flow / explicit pending sets

- The spec prompt now carries a **value-flow rule**: values returned by one
  action and accepted by another must be modeled as an explicit pending set;
  the accepting action is guarded by membership in that set and removes the
  value when consumed; stale/delayed values stay pending until consumed.
- Real-TLC regression (`test_ack_guarded_by_pending_set_passes_real_tlc`):
  an `Ack(id)` guarded only by the id domain fires with a never-sent id →
  spurious violation of `ack_only_for_sent == acked \subseteq sent`; with
  the pending-set guard (`id \in pending`, consume via `pending \ {id}`)
  the invariant holds and the check is non-vacuous (Send and Ack each
  change state; sent/pending/acked are all written).
- Pitfall found while building the fixture (real TLC parse error):
  `\setminus` does not exist — TLA+ set difference is the infix operator
  `\` (backslash space): `s \ t`. Added to the spec prompt and the
  tla-tlc-model-checking skill reference.

### Fix 2 — LLM call discipline

- **max_tokens**: every request now carries it (client default 4096,
  `TRACEHOUND_MAX_TOKENS` override) — previously only set when a caller
  passed it explicitly.
- **Logging**: every call logs duration + token counts via `tracehound.llm`
  (info on success, warning on failure) and appends to `client.call_log`;
  the pipeline persists it as `runs/<id>/llm_calls.jsonl` (purpose labels:
  `model`, `verify:<name>`, `merge`, `spec`, `repro`). The mock server now
  reports non-zero usage derived from request/response sizes so tests can
  assert real numbers.
- **No identical-request retry after timeout**: the timeout branch raises
  immediately (previously it retried up to `max_retries`); stage feedback
  loops still re-send *modified* requests (with the error fed back), which
  is not an identical request.
- **Module time budget**: `TRACEHOUND_MODULE_TIME_LIMIT` (default 1200 s =
  20 min). The pipeline computes a monotonic deadline; the LLM client
  raises `BudgetExceeded` (deliberately NOT an LLMError, so stage handlers
  cannot swallow it) before hitting the endpoint, and the in-flight request
  timeout shrinks to the remaining budget. The pipeline also checks the
  deadline before TLC and before each pytest reproduction (those do not go
  through the client). On exceed: the run stops, the stage is marked
  `budget_exceeded`, and an **inconclusive** finding headlines the report —
  never a verdict, never "NO VIOLATION FOUND". `inconclusive` now ranks
  first in the summary order.

### Regression tests (8 new, 113 → 121, all green)

- `tests/test_llm_client.py` (+5): default max_tokens sent; timeout not
  retried (exactly one request, call_log status `timeout`); duration +
  token counts logged (caplog + call_log); `BudgetExceeded` raised without
  hitting the endpoint and is not an LLMError; deadline caps the in-flight
  request timeout.
- `tests/test_pipeline_cli.py` (+1): module time limit exceeded →
  `budget_exceeded` stage, inconclusive finding, INCONCLUSIVE report, empty
  endpoint hit list, budget entry in llm_calls.jsonl. The confirmed-run
  test now also asserts the full audit trail (purposes, durations,
  non-zero tokens).
- `tests/test_spec_stage.py` (+2): value-flow rule in the prompt; the
  real-TLC pending-set regression above.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
121 passed in 102.26s (01:42)
```

The pending-set fixtures were verified against real TLC directly before
being wired into the test (unguarded → violation with trace; guarded →
pass, non-vacuous). The `\setminus` parse error is real TLC output
(`Encountered "{" at line 15, column 44 and token "setminus"`).

README updated (value-flow paragraph, config table additions, LLM-discipline
rules bullet).

---

## Caller-contract assumptions rule + EVAL.md (André, 2026-12-27 ~16:50–17:15) — verified, 123/123 tests

Instruction: statements about what callers or the environment do
(preconditions, "may be delayed") are assumptions — use them as action
guards, never as invariants to check. Document in README that docstrings
should state the caller contract. In EVAL.md, note that mod_d needed an
added caller contract. Do not tune anything further against eval/set1.

### Implementation

- **Model prompt + spec prompt** now carry the rule: statements about caller
  /environment behavior (preconditions like "X is only called with Y",
  timing allowances like "acks may be delayed arbitrarily", external
  behavior) are assumptions — in the model stage they belong in event
  descriptions/notes, never as invariants; in the spec stage they become
  action guards (constraining when the affected action may fire) and entries
  in the assumptions list, never checked invariants. An invariant states a
  property the code must guarantee, not a property the caller promises.
- **README**: analyzed modules should state their caller contract in the
  docstring/requirements file; tracehound treats those statements as
  assumptions (guards + report assumptions list), never invariants.
- **EVAL.md** (new): evaluation log for eval set 1 (`C:\dev\exam`,
  mod_a–mod_f), three rounds of André's live runs (run IDs + findings from
  `exam-run2.log`/`exam-run3.log` and `runs/*/pipeline.json`), the mod_d
  caller-contract note (bare mod_d did not state the caller guarantees about
  `on_ack` provenance/timing; the contract was added — `mod_d_req.txt` /
  `req/mod_d.py` docstring; in run 20261227-165759-e5b9c6 one contract
  statement was checked as an invariant, `arbitrary_ack_delay_tolerated` —
  the anti-pattern the rule forbids), and the standing instruction: do not
  tune anything further against eval/set1.

### Regression tests (2 new, 121 → 123, all green)

- `tests/test_model_stage.py` (+1): model prompt carries the
  caller/environment-assumptions rule.
- `tests/test_spec_stage.py` (+1): spec prompt carries the rule (guards +
  assumptions list, never invariants).

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
123 passed in 98.42s (01:38)
```

The rule is general (prompt text only) — nothing was tuned against
eval/set1; the eval evidence was read from the existing run artifacts and
logs to write the EVAL.md note.

---

## Eval set 1 import, max_tokens 16384, main branch (André, 2026-12-27 ~17:15–17:30) — verified, 124/124 tests

André's instructions (none of it in 0215662): (1) default max_tokens 16384;
(2) create `eval/set1/` and copy `C:\dev\exam\mod_*.py` there (approved
exception to the repo-only rule; NOT mod_d_req.txt or req/); (3) create
`eval/expected.md` (mod_a, c, d, f buggy; mod_b, e correct), move EVAL.md
to `eval/EVAL.md`, fix links; (4) stage explicitly, test, commit, push;
(5) create `main` from night/1, set it as the GitHub default branch, keep
night/1, no force-push.

### Changes

- `DEFAULT_MAX_TOKENS` 4096 → 16384 in `llm.py` and `config.py`; README +
  config docstring updated; new pin test (`test_defaults_max_tokens_and_
  module_time_limit`: default 16384, module limit 1200 s, env overrides).
- `eval/set1/mod_a.py … mod_f.py` copied verbatim from `C:\dev\exam`
  (6 files; mod_d_req.txt and req/ excluded, as instructed).
- `eval/expected.md` (new): the expected outcomes table + the no-tuning
  note. `EVAL.md` moved to `eval/EVAL.md` (git mv, rename preserved);
  internal path references disambiguated (repo-root artifacts, absolute
  `C:\dev\exam` paths); README link + repository layout updated.
- main branch created from night/1 (`git push origin night/1:main`), set
  as the default branch on GitHub; night/1 kept. No force-push.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
124 passed in 101.29s (01:41)
```

A masking-quirk incident recurred while writing the pin test (a
credential-shaped assignment pattern was rewritten to `***` on disk,
SyntaxError); repaired via chr()-built fragments per the established
procedure, verified by py_compile + suite.

---

## Repro redesign: the LLM returns a JSON plan, the harness executes it — fix/review1, 2026-12-27 21:02 (Europe/Oslo) — implemented, 146/146 tests

REVIEW.md finding 1 was still not fixed on `fix/review1`: an LLM-authored
pytest could still be classified `confirmed` against CORRECT code — e.g.
`mod_e.Processor(); flag = True; if flag: raise <marker>`, or
`b = mod_b.Inbox(); b.receive(1); b.delivered = [1, 1]; raise`. The LLM was
still writing Python, and the harness only checked that the test compiled and
that the marker string appeared; nothing forced it to exercise the module or
fail for the predicted invariant.

### Redesign (repro.py rewritten: 920 -> 1142 lines)

- The LLM no longer writes Python. It returns ONE JSON *plan*:
  `setup` (a public class + literal args, or omitted -> `obj` is the module),
  `steps` (calls to PUBLIC methods; each argument is a literal or
  `{"ref": "<name>"}` for an earlier step's result), and `check` (one boolean
  expression over `obj`'s public attributes and the step results).
- The harness executes the plan itself: only public methods of the target
  module can be called, and `check` is parsed/evaluated by a small
  allowlisted evaluator (comparisons, boolean operators, `len`/`set`/`all`/
  `any`, attribute and index reads) — no `eval`, no assignment, no other
  calls, no private attributes.
- CONFIRMED only when the harness ran EVERY step and `check` evaluated to
  **false** on the original code. Check true -> unconfirmed. A step that
  raised, an unevaluated check, or no runner result -> error, never
  unconfirmed (review finding 3 preserved).
- The steps must follow the action order of the TLC counterexample trace: one
  step per traced action; where a TLA+ action label corresponds to a public
  method name it is enforced, otherwise that position degrades to a
  step-count check.
- Removed: `_validate_test`, the conftest call recorder/tamper check, the
  marker classification (`MARKER_PREFIX`, `_classify_repro`,
  `_marker_in_failure_lines`) and their tests.
- Documented residual (unproven) surface: a WRONG `check` expression — the
  check is LLM-authored, so a check that does not faithfully capture the
  invariant can evaluate to false on correct code; and the module is
  exercised only in the ways the plan drives it.
- The report shows the plan (setup / steps / check) and the executed step log
  in plain text; pipeline artifacts renamed `pytest_output.txt` ->
  `repro_output.txt` (plus `plan.json`).

### Regression coverage (tests/test_repro_stage.py rewritten)

- The task's shapes A and B, as regression cases in the new format against
  correct modules -> unconfirmed; the assignment/tampering and the
  trivially-true-condition mechanisms are not expressible in the plan format.
- Tests that arbitrary code cannot be submitted: other calls, walrus/
  assignment, lambda, comprehension, private attributes, private methods and
  an embedded `code` key are all rejected; the evaluator refuses anything
  outside the allowlist.
- Findings 2/3/6 regressions kept: child-env secret stripping (unit +
  end-to-end), a run with no verdict is an error, safe import names.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
146 passed in 126.15s (0:02:06)
```

repro.py line count: 920 (before) -> 1142 (after). Nothing was tuned against
eval/set1; the regression fixtures are self-contained tmp-dir modules.

---

## Spec pitfalls: constant fidelity + braced-range quantification — fix/spec-pitfalls, 2026-12-27 23:33 (Europe/Oslo) — verified, 148/148 tests

Two generated-spec shapes that silently diverge from the analyzed source are
now rejected at spec validation and fed back like every other structural
problem. Branch `fix/spec-pitfalls` (from `main`); not merged.

1. **Constant fidelity.** An integer constant in the spec (`NAME == 5`) that
   shares a name with a module-level integer constant in the source
   (`NAME = 3`) must carry the source's value — the spec models THAT source,
   and a same-named constant with a different value silently model-checks a
   different program. Mismatches are rejected with feedback naming both
   values. Bounds under a DIFFERENT name stay free (the spec's own
   vocabulary). Only plain integer literals are decided on both sides — a
   spec RHS that is an expression, or a source value that is not a literal,
   stays silent (never guess). Source constants are extracted with `ast`:
   top-level `Assign`/`AnnAssign` of int literals (unary minus included),
   bools excluded. `build_spec` gained an optional `source_text`; pipeline
   stage 2 passes the source text it already read in stage 1.
2. **Braced-range quantification.** `"\A x \in {a .. b} : ..."` — or any
   `"\in"` whose range is a brace group wrapping a bare range — is a set
   CONTAINING a set: `a .. b` is already a set, so the braces make a
   singleton and the bound variable would range over the set itself. Always
   wrong; the feedback says to use `"\in a .. b"` (the bare range). Set
   comprehensions (`{x \in S : P}` — brace content with a top-level `:`)
   are the legitimate different form and are not flagged. The rule is also
   added to the spec prompt's hard rules.

Both checks run on the comment-stripped tla inside `_validate_structure`,
before TLC — a rejected spec never reaches TLC.

### Changes

- `src/tracehound/spec.py`: new `_set_in_set_quant_problems`,
  `_int_literal`, `_module_int_constants`, `_constant_mismatch_problems`;
  wired into `_validate_structure` (optional `source_constants`);
  `build_spec` takes an optional `source_text`; prompt bullet; module
  docstring.
- `src/tracehound/pipeline.py`: stage 2 passes `source_text` to
  `build_spec`.
- `tests/test_spec_stage.py`: one regression test per rule
  (`test_spec_constant_matching_source_name_must_match_value`,
  `test_quantification_over_braced_range_rejected`) — mock LLM + real TLC.
  The constant test also pins that the source value passes and that a
  differently named bound is free; the braced-range test also pins the
  prompt bullet.
- `README.md`: spec-stage paragraph documents both rules.
- Nothing was tuned against `eval/set1`; the fixtures are self-contained.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/test_spec_stage.py -k "braced_range or matching_source_name" -v
tests/test_spec_stage.py::test_spec_constant_matching_source_name_must_match_value PASSED [ 50%]
tests/test_spec_stage.py::test_quantification_over_braced_range_rejected PASSED [100%]
2 passed, 27 deselected in 7.44s

$ .venv/Scripts/python.exe -m pytest tests/
148 passed in 122.65s (0:02:02)
```

148 = the previous 146 + the two new regression tests; the full suite is
green with real TLC. A `-W error` scratch probe (deleted afterwards) checked
the rendered prompt bullet, the `ast` extraction edge cases
(bool/str/function-local/annotated/negative), the comprehension and
empty-set exemptions, and comment-stripped constant matching.

---

## Constant fidelity: case/underscore-insensitive name comparison — fix/spec-pitfalls, 2026-12-28 07:03 (Europe/Oslo) — verified, 149/149 tests

The real case the exact-name rule missed: the spec defined
'MaxTransmissions == 2' while the source has 'MAX_TRANSMISSIONS = 3'.
Constant names are now compared ignoring case and underscores
(`_normalize_const_name`: lowercase, drop `_`), so a rename that keeps the
letters does not escape the check. When two source constants collide under
that normalization the match is ambiguous: only an EXACT name match decides
(the value is compared against that constant); a fuzzy ambiguous name stays
silent — never guess which constant the spec means. Feedback now names both
spellings. No other rule touched; nothing tuned against eval/set1.

### Changes

- `src/tracehound/spec.py`: `_normalize_const_name` + collision-aware
  `_constant_mismatch_problems` (exact match first, then the unique
  normalized candidate; 0 or 2+ candidates -> silent); section comment
  updated.
- `tests/test_spec_stage.py`:
  `test_constant_fidelity_ignores_case_and_underscores` — the real case
  (rejected with both spellings in the feedback, corrected value passes
  real TLC), collision fuzzy-free, collision exact-decides.
- `README.md`: the rule's sentence notes the comparison.
- Baseline grep first (house rule): no existing fixture defines a bare TLA
  int constant, so the widened match cannot trip any of them.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/test_spec_stage.py -k "constant or braced_range" -v
tests/test_spec_stage.py::test_spec_constant_matching_source_name_must_match_value PASSED [ 33%]
tests/test_spec_stage.py::test_constant_fidelity_ignores_case_and_underscores PASSED [ 66%]
tests/test_spec_stage.py::test_quantification_over_braced_range_rejected PASSED [100%]
3 passed, 27 deselected in 9.02s

$ .venv/Scripts/python.exe -m pytest tests/
149 passed in 116.50s (0:01:56)
```

---

## HTML report: report.html per run + runs/index.html — feat/html-report, 2026-12-28 07:50 (Europe/Oslo) — verified, 155/155 tests

Every run now writes `runs/<id>/report.html` next to `report.md`, and the
CLI regenerates `runs/index.html` after each run: every run with verdict,
module and duration, newest first. Fixed page order (André): verdict and
broken promise -> the check expression, marked "written by the model, read
this" -> the executed steps as a timeline -> assumptions -> TLA+ spec and
model, collapsed (`<details>`, no JS). Self-contained: inline CSS only, no
scripts, no external resources, no server. Every piece of model and source
text goes through `html.escape` (`_esc`) — nothing the LLM or the analyzed
source wrote can become markup. Verdict logic untouched: labels are reused
from `report._VERDICT_LABEL`; the renderer only presents what `pipeline.py`
decided. The index tolerates runs without `pipeline.json` (verdict UNKNOWN,
duration never fabricated) and links report.html, falling back to report.md
for older runs.

### Changes

- `src/tracehound/html_report.py` (new): `render_report_html`,
  `render_index_html`; every value escaped; durations parsed from the run
  stamps.
- `src/tracehound/cli.py`: writes report.html + regenerates the index after
  each run (the index is rendered after the run page exists — it links it);
  prints both paths.
- `tests/test_html_report.py` (new, 5 tests): escaping (hostile invariant/
  description/check/steps/model/tla/assumptions/source path), fixed page
  order, self-containment + collapsed sections, index rows (verdict/module/
  duration/order/link fallback/escaping/missing pipeline.json), empty runs
  dir.
- `tests/test_pipeline_cli.py`: e2e — the CLI writes report.html (check
  marked, timeline, collapsed sections, no scripts) + index.html (verdict,
  module, duration); run-dir helpers now filter `iterdir()` by `is_dir()`
  (the index lives next to the run dirs).
- `tests/test_demo_e2e.py`: same helper filter + html/index assertions.
- `README.md`: report stage + usage sections.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/test_html_report.py -v
5 passed in 0.25s

$ .venv/Scripts/python.exe -m pytest tests/
155 passed in 113.48s (0:01:53)
```

Visual acceptance (real browser, real run data — 20261228-062405-984f07,
mod_f CONFIRMED): DOM section order verified live (Verdict -> Check
expression -> badge -> Executed steps -> Assumptions -> TLA+ spec -> Model);
screenshots of top/middle/bottom + the index inspected — CONFIRMED banner,
promise blockquote, "written by the model, read this" badge, dark check
block, dotted timeline, assumptions list, both collapsed sections and the
index row (mod_f / CONFIRMED / 3m 55s) all render clean; no visual defects.

---

## Eval command: `tracehound eval <dir>` — feat/eval-command, 2026-12-28 10:21 (Europe/Oslo) — verified, 160/160 tests

`tracehound eval <dir>` runs the full pipeline on every top-level `*.py`
module in `<dir>` (sorted), compares each verdict with `<dir>/expected.json`
(per module `"buggy"` or `"correct"`) and writes `<dir>/summary.md` +
`<dir>/summary.html`. `eval/set1/expected.json` is created from
`eval/expected.md` (mod_d as it is, without the caller contract):
a=buggy, b=correct, c=buggy, d=buggy, e=correct, f=buggy. Nothing is tuned
against set1; verdict logic is untouched — the eval only classifies and
presents (finding kinds and report logic unchanged).

Classification (per run; totals count every run):

- inconclusive/error/unknown kind -> inconclusive — never counted as correct
  (André's rule).
- buggy: confirmed -> hit, always a candidate hit (the check expression and
  the executed steps are shown next to it so a human can judge); every other
  kind -> miss (an observation is not grounded — never a hit; expected.md
  allows honest observation runs, this eval is deliberately strict about it).
- correct: a clean none -> correct; confirmed/unconfirmed/observation ->
  false alarm (any bug signal on defect-free code).
- no expected.json entry -> listed, not classified; an expected.json key
  without a module is a usage error (typo protection).

Robustness: one failing module never stops the rest (every run isolated; an
unexpected exception becomes an error result and the eval continues);
results are written as they arrive (summary.md/html re-rendered after every
run and every reused run); `--repeat N` runs each module N times and shows
disagreement between runs; `--resume` reuses finished runs whose
`eval_meta.json` matches the current commit (short sha from cwd), model and
module content (sha256 of the file bytes) — plain `run` directories are
never picked up.

Changes:

- `src/tracehound/evalcmd.py` (new): run_eval orchestration, the
  classification mapping, summary renderers (md + self-contained html
  reusing html_report's CSS and escaping).
- `src/tracehound/cli.py`: `eval` subcommand (--repeat, --resume, --runs-dir,
  --module-name, --java, --jar); config/pytest fail-fast like `run`.
- `eval/set1/expected.json` (new), `README.md` (eval section), tests below.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/test_eval_cmd.py -v
5 passed in 14.85s

$ .venv/Scripts/python.exe -m pytest tests/
160 passed in 126.89s (0:02:06)
```

Tests cover: classification + summaries (hit (candidate)/correct/
inconclusive; inconclusive never counted as correct), candidate check +
steps shown, escaping of a hostile invariant description, self-contained
html, `--repeat` disagreement, failure isolation + results-written-as-they-
arrive, `--resume` reuse and re-run after a content change, expected.json
validation. Visual acceptance (real browser, mock-server eval of 3 modules):
totals badges, per-module cards, candidate-hit block with dark check block +
numbered step timeline, escaped hostile text as literal text, zero
script/link tags. The first render showed the expected label reading like a
classification — fixed by rendering it as a quiet "expected: X" outline.
Mock server only; no live-model eval was run.

---

## Eval review findings 1-6 — feat/eval-command, 2026-12-28 11:30 (Europe/Oslo) — verified, 167/167 tests

André's six review findings on the eval command, fixed on the same branch.
Failing tests written first for findings 1 and 2 (RED confirmed: a failed run
was reused `0 == 4` calls; dead summary links; missing report pages), then
implemented.

1. **Resume never reuses failed runs.** A run is reusable only with an empty
   pipeline error and a finding kind other than error/unknown (a genuine
   inconclusive verdict IS reusable). `eval_meta.json` is now written only
   for successful runs, and `_find_resumable` re-validates pipeline.json
   (belt and braces). Test: LLM server down -> run fails and is recorded;
   server up with `--resume` -> the module re-runs (4 calls, 2 run dirs).
2. **No more dead summary links.** Report writing moved out of `_cmd_run`
   into `src/tracehound/runreports.py` (`write_run_reports`: report.md +
   report.html + regenerated runs/index.html), used by both `run` and
   `eval`. Reused runs missing their pages (created before this fix) get
   them rebuilt from pipeline.json — the renderers already handle the
   non-persisted sections as "not produced". Tests: every summary link
   resolves to an existing report.html + report.md, the index lists both
   runs; the resume-rebuild path.
3. **"Unconfirmed signal" class.** On a correct module only `confirmed` is
   a false alarm; `unconfirmed`/`observation` runs form their own class —
   never counted as correct. (Fixture note: a false alarm on the correct
   module needs a check that evaluates false on correct code — the 4-action
   TLC trace forces a 4-step plan; `r4` fails on the fixed code.)
4. **False alarms show their check + steps** — the md section is now "Judge
   the check — candidate hits and false alarms"; the html badge reads
   "false alarm — judge the check".
5. **Commit resolved from the tracehound source location** (package
   parents[2]), never the cwd. Modified tracked files under `src/` or an
   unknown commit are recorded (summary NOTE + CLI marker + `+dirty` in
   eval_meta) and block run reuse. Tests: chdir'd resolution still works;
   dirty-src and unknown-commit both re-run under `--resume` and record the
   reason.
6. **`.gitignore`**: `eval/*/summary.md` + `eval/*/summary.html`.

Verdict logic untouched; nothing tuned against eval/set1; mock server only.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/test_eval_cmd.py
12 passed in 44.80s

$ .venv/Scripts/python.exe -m pytest tests/
167 passed in 154.61s (0:02:34)
```

RED evidence for findings 1+2 (before implementation): `assert 0 == 4`
(failed run reused), `dead link: ../runs/.../report.html`, missing
report.md on resume. Resume-dependent tests control the commit seam
(`_resolve_commit` monkeypatched) so they never depend on the repo's state.

---

## Falsifiability gate: TLC-verified witnesses + eventually rule — fix/falsifiability, 2026-12-28 16:07 (Europe/Oslo) — verified, 172/172 tests

Branch `fix/falsifiability` from `feat/eval-command`. André's two findings:

1. **The static falsifiability classifier is no longer the gate.** For every
   invariant the spec reply must carry a **witness**: a complete,
   type-correct assignment of every declared VARIABLE in which the
   invariant is FALSE (`"witnesses": {invariant: {var: value}}`). The
   harness verifies each witness with **real TLC as an initial state**
   (`_replace_init` swaps the Init definition; multi-line Init bodies are
   handled by skipping to the next top-level definition): a violation from
   the witness state = **falsifiable**. TLC reports an initial-state
   violation as an error ("violated by the initial state") — that counts as
   falsifiable, not as a type error. A witness that does not falsify, is not
   type-correct, or times out is fed back for a retry; **no valid witness
   after the retries = falsifiability inconclusive** — the artifacts carry
   `witness_results` (falsifiable / not_falsified / invalid / inconclusive /
   not_needed) and the pipeline turns the "none" verdict into inconclusive.
   A violated invariant needs no witness (the violation proves
   falsifiability empirically). Removed: `invariant_falsifiability`,
   `_can_be_false`, `_comparison_depends_on_variable` and the dead
   `_run_single`. Kept: **tautology rejection** at validation
   (`_tautology_problems`). Interpretation note: "the model must give a
   witness" is implemented at the SPEC stage (the witness is over the
   generated spec's variables — "assigns every variable, type-correct" is
   TLC vocabulary); flagged for André.
2. **"Eventually" claims are not safety invariants.** An invariant whose
   model description states an "eventually" claim must be expressed in the
   safety form "done or still pending" (a top-level disjunction, e.g.
   `\A m \in Sent : m \in Acked \/ m \in Pending`), or be absent from the
   spec and listed in the new optional `not_checked` array (shown in the
   report). A bare completion requirement ("work complete in an arbitrary
   state") is rejected with that guidance. Model + spec prompts carry the
   rule; `_eventually_gate` enforces it (exempt invariants may stay
   undefined; all-not_checked models report inconclusive — nothing was
   checked).

Reports (md + html) now show a falsifiability column per invariant, the
unestablished-witness reasons, and the not-checked claims.

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
172 passed in 211.95s (0:03:31)
```

New regression tests (real TLC): witness falsifiable via TLC; witness that
does not falsify → retried → inconclusive artifacts (never an exception);
witness form validation (float / unknown+missing variables); eventually
claim → bare form rejected with "done or still pending" guidance, disjunctive
form passes the gate + witness verified; eventually claim listed under
not_checked (real invariant still checked). Fixture churn: every spec
fixture now carries witnesses (form-valid generic {var: 4} default in
test_spec_stage's `_reply`; explicit falsifying witnesses where the gate
runs); `test_undecidable_falsifiability_blocks_none_verdict` replaced by
`test_witness_gate_blocks_none_verdict` (witness {} ⊆ {} does not falsify →
retries exhaust → inconclusive). Mock server only; nothing tuned against
eval/set1; verdict logic untouched (the gate only decides none-vs-inconclusive
on clean passes).

---

## Review points 1-5 on the witness gate — fix/falsifiability, 2026-12-28 17:20 (Europe/Oslo) — verified, 177/177 tests

André's five review points on `fix/falsifiability` (no merge), checked
against the code; only the real problems were fixed, each with a real-TLC
regression test.

### Assessment

1. **Type correctness — REAL.** Nothing checked a witness against the
   spec's own well-formedness: a witness outside the declared domains
   (x = -1 for `x \in Nat`, a string where an int is expected) could count
   as falsifying whenever it also falsified the invariant. Fix: when the
   spec defines `TypeOK` and the invariant under test is not `TypeOK`
   itself, the witness state is checked against TypeOK first (own TLC run,
   cfg selects TypeOK); an initial-state TypeOK violation rejects the
   witness as not type-correct (fed back, retried). The spec prompt now
   requires a `TypeOK` well-formedness predicate.
2. **Encoding — REAL.** A plain JSON array is always a set; sequences,
   tuples and integer-domain functions could not be expressed at all, so
   such variables could never get a valid witness. Fix: reserved wrappers
   `{"__seq__": [e1, e2]}` → `<<e1, e2>>` and `{"__fun__": [[k1, v1],
   [k2, v2]]}` → a function over the integer domain. The function renders
   as `[x \in {k1, k2} |-> CASE x = k1 -> v1 [] ...]` — the domain+CASE
   form, because this TLC build (tlc2tools 2026.12.26.220436) rejects
   literal keys in plain function literals (`[1 |-> 5]` is a parse error —
   verified against the vendored jar; identifier keys and domain forms
   parse). The prompt documents the wrappers.
3. **Init rewriting — REAL improvement, adopted.** TLC refuses `INIT`
   together with `SPECIFICATION` (verified), but `INIT`/`NEXT` cfg fields
   work: the witness spec now appends a generated `WitnessInit == <conj>`
   before the module end and the witness cfg selects it with
   `INIT WitnessInit / NEXT Next / INVARIANT <name>` — the Init body is
   never edited (appending is robust where regex body surgery is not).
   Specs without a `Next` operator fall back to the previous Init-body
   replacement.
4. **Isolation — NOT a problem.** Each witness run already writes its own
   cfg with only `INVARIANT <name>` (verified in code and with TLC); one
   invariant cannot hide another.
5. **Eventually detection — REAL gap.** Keyword detection is lexical and
   bypassable, and nothing stated that liveness was not verified. Fix:
   the marker set is broadened (eventually, eventual, liveness, someday,
   at some point); every caught invariant expressed in the safety form is
   recorded as **safety-only** (`SpecArtifacts.liveness_not_verified`) and
   the reports (md + html) state explicitly that the invariant checks the
   'done or still pending' safety form only and that liveness (eventual
   completion) was NOT verified. The lexical limitation stays documented
   (a liveness claim phrased without a marker word is not caught — the
   model prompt is the first line of defence).

### Regression tests (5 new, real TLC; 172 → 177)

- `test_witness_violating_typeok_is_rejected_not_falsifying` — x = 7 for
  `TypeOK == x \in 0 .. 5` is rejected (TypeOK feedback) and retried; the
  in-domain x = 4 falsifies and is accepted.
- `test_sequence_witness_via_seq_wrapper_is_falsifiable` — `{"__seq__":
  [1,1,1,1]}` falsifies `Len(seq) <= 3` from the witness state.
- `test_function_witness_via_fun_wrapper_is_falsifiable` — `{"__fun__":
  [[1, 5], [2, 0]]}` falsifies `\A x \in DOMAIN f : f[x] <= 3`.
- `test_fun_wrapper_rejects_non_integer_domain` — a string key is rejected
  with clear feedback (form validation), never mis-encoded.
- `test_eventually_detection_beyond_keyword_labels_safety_only` — 'someday'
  triggers the gate (bare form rejected); the disjunctive form is recorded
  as safety-only (`liveness_not_verified == ["ack_eventually"]`).

### Verification (real commands + output, Europe/Oslo)

```text
$ .venv/Scripts/python.exe -m pytest tests/
177 passed in 244.55s (0:04:04)
```

TLC probe evidence for point 3: `INIT` + `SPECIFICATION` in one cfg is
refused by TLC; `INIT WitnessInit / NEXT Next / INVARIANT <name>` starts
from the witness state and reports the initial-state violation; the
control run with the original `Spec` is unaffected. Function-literal
encodings probed against the vendored jar: `[1 |-> 5]`, `["a" |-> 5]`,
`([1 |-> 5] @@ [2 |-> 0])` all fail to parse; `[x \in {1} |-> 5]`,
`[a |-> 5]` and the domain+CASE form parse.

### Not yet done

The set1 run with the real local model is **blocked**: the endpoint
(`http://127.0.0.1:8080/v1`, Qwen4-35B-A3B) requires an API key;
`TRACEHOUND_API_KEY` is not set at user/machine level and no key is
available in the workspace. Awaiting André (key or env var) — the run was
not performed against any other model. Nothing was tuned against set1.

---

## Spec attempt diagnostics + honest witness labelling — fix/spec-diagnostics, 2026-12-28 19:59 (Europe/Oslo) — verified, 184/184 tests

Two review points on the spec stage: every attempt is now persisted in the
run directory (also when the stage fails), and a passed invariant in a
violating run is labelled truthfully instead of "not needed — invariant
violated".

### 1. Every attempt saved in the run dir (`spec.py`, `pipeline.py`)

`build_spec` gained an optional `attempts_dir`; the pipeline passes
`runs/<id>/spec/attempts/`. Per attempt (`attempt-NN/`):

- `Model.tla` / `Model.cfg` — the raw candidate exactly as the model
  produced it, saved even when validation or TLC rejects it (that is the
  point), or `reply.txt` when no structured spec could be extracted.
- `tlc-<invariant>.txt` — the FULL TLC output of every per-invariant check
  run (`_write_attempt_tlc_outputs`).
- `witness-<invariant>.txt` and `witness-<invariant>-typeok.txt` — the FULL
  output of the witness-gate runs (`_run_witness_checks` gained a
  `tlc_log_dir`).

Files are written as attempts proceed, so they exist even when the stage
fails (covered: five garbage replies → five `reply.txt` on disk next to the
failed-stage report). What is sent to the model is untouched: a test proves
the request bodies are byte-identical with and without an attempts dir (the
model-facing feedback stays truncated at `FEEDBACK_OUTPUT_LIMIT`; the saved
files are not). TLC output is not byte-deterministic across runs (pid,
seed, timestamps), so the tests assert its character — full head intact,
real error lines present — not exact bytes.

### 2. "not needed — invariant violated" only for actually violated invariants (`spec.py`, `report.py`, `html_report.py`)

When the main check violated one invariant and passed another, the witness
gate was skipped and the passing invariant was labelled "not needed —
invariant violated" — stating a violation that never happened for it.
`_not_needed_witnesses` became `_violation_run_witnesses`: violated →
`not_needed` (the violation proves falsifiability empirically), passed →
new `not_checked` status ("the witness was not checked — the main check
violated another invariant, so the falsifiability gate was skipped; whether
this invariant can be false was NOT established"). Both report renderers
label `not_checked` as "not checked — another invariant violated" and
exclude it from the "Falsifiability NOT established" warning block: the
gate was skipped by design there (the verdict is not "none"), not
attempted-and-failed like `not_falsified`/`invalid`/`inconclusive`. Verdict
logic untouched — `not_checked` can only appear in violating runs, and the
pipeline's undecided check only runs when no violation was found.

### Regression tests (7 new, real TLC + mock LLM server; 177 → 184)

- `test_every_attempt_is_saved_with_raw_spec_and_full_tlc_output` — two
  attempts (TLC error, then clean pass): raw `.tla`/`.cfg` per attempt,
  full check-run and witness-gate TLC output.
- `test_saving_attempts_does_not_change_what_the_model_receives` — request
  bodies byte-identical with and without an attempts dir (structural
  failure, so TLC never runs and feedback is deterministic).
- `test_failed_spec_stage_still_saves_every_attempt` — non-JSON replies:
  `reply.txt` per attempt, `SpecValidationError` still raised.
- `test_passed_invariant_in_violating_run_is_labelled_not_checked` —
  `witness_results`: violated → `not_needed`, passed → `not_checked`.
- `test_spec_attempts_saved_in_run_dir` — pipeline wiring: attempts under
  `runs/<id>/spec/attempts/` next to the final spec artifacts.
- `test_failed_spec_stage_saves_attempts_in_run_dir` — failed stage: all
  attempts on disk, report still says "spec stage failed".
- `test_report_labels_passed_invariant_not_checked` — md + html: the
  passing invariant's row says "not checked", never "not needed".

RED confirmed first: `TypeError` for the missing `attempts_dir` feature and
`'not_needed' == 'not_checked'` for the labelling bug.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
184 passed in 247.80s (0:04:07)
```

### Not verified against a live model

The saving code path is model-agnostic (same `build_spec` loop), but no run
against a live endpoint was performed — `TRACEHOUND_*` env vars unset
(André's choice, unchanged). The attempts dir contents for real-model runs
are therefore verified by construction and mock-server runs only.

---

## reply.txt in every spec attempt — fix/spec-diagnostics, 2026-12-28 20:22 (Europe/Oslo) — verified, 185/185 tests

Follow-up review point on the attempt log: the raw model reply is now saved
as `reply.txt` in EVERY attempt directory — also when `.tla`/`.cfg` could
be extracted. Witnesses and assumptions live only in the reply, so they
were lost from the run directory when the witness gate failed and the
attempt was retried (the extracted `.tla`/`.cfg` survived, the witness
JSON did not).

`_write_attempt_files` no longer gates `reply.txt` on "no spec extracted";
the helper and `build_spec` docstrings state the rule. What is sent to the
model is untouched — the byte-identical request test still passes.

### Regression test (1 new, real TLC + mock LLM server; 184 → 185)

- `test_reply_txt_is_saved_in_every_attempt_even_when_spec_is_extracted` —
  attempt 1: valid spec, witness does not falsify (gate fails → retry),
  non-empty assumptions; attempt 2: valid witness. Both attempt dirs hold
  `Model.tla`, `Model.cfg` AND `reply.txt` byte-identical to the raw
  reply; attempt-01's `reply.txt` preserves the failed gate's witness
  (`"retries": 0`) and the assumptions.

RED confirmed first: `FileNotFoundError` for `attempt-01/reply.txt`.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
185 passed in 256.27s (0:04:16)
```

---

## Spec feedback + vacuity + prompt rules — fix/spec-feedback, 2026-12-28 23:04 (Europe/Oslo) — verified, 190/190 tests

Three review points on the spec stage (André, 2026-12-28): the model
feedback must carry the whole TLC error block, the vacuity check must not
report a reset-style action as "never changed state", and the spec prompt
gets two new rules.

### a) The whole error block in the feedback (spec errors and witness errors)

`_feedback_text` kept the LAST 2000 characters of the TLC output — in an
error run the coverage statistics block (long with many variables/actions)
comes AFTER the error block, so tail truncation pushed the error block out:
the model never saw the exception text, the source positions or the
nested-expression positions it needed. New `_error_region` extracts TLC's
error-reporting region — from the first `*** Errors:` detail block or
`Error:` line to the first statistics marker — and the feedback keeps it IN
FULL (the statistics never push it out; a block larger than the budget is
kept whole — the block is the point). Timeout output without an error
marker falls back to the tail window. The witness gate's two error paths
now feed the whole region to the model (the report detail stays a short
single line).

Probe evidence: a 17-variable spec with a runtime field error produced
6111 characters of output; the error block sat at lines 23–49 and the
coverage block from line 69 — the position lines and the nested-position
header were both outside the tail-2000 window.

### b) Vacuity: a reset back to Init is not "never changed state"

TLC's coverage `changed` counter counts transitions to NEW (unseen)
states (probe: `Reset` (x' = 0) and a real no-op (x' = x) BOTH show
`0:4`) — coverage alone cannot tell a reset-style action (successors all
already-seen) from an action that really never changes state.
`_vacuity_problems` is now structural: a FIRED action (evaluated ≥ 1) is
reported as "never changed state" only when its definition really never
changes any variable (new `_action_can_change_state`: every primed
assignment is the identity `v' = v` / tuple-to-itself, or UNCHANGED/TRUE
only). An action that can change state but only reaches already-seen
successors is no longer flagged; an action that never fires (0:0) is
reported separately ("never fired"). The existing vacuity tests
(TRUE/UNCHANGED `Timeout`, unwritten `y`) are unchanged and still flag.

### c) Spec prompt rules

Two new hard rules: a constructor is Init, never an action (the source's
constructor / initial setup builds the FIRST state — a predicate over the
variables, never a primed transition); and a sentinel for "no value" must
have the same type as the values it is compared with (an integer-valued
variable uses an integer sentinel — a mixed-type comparison fails in TLC).

### Regression tests (5 new, real TLC + mock LLM server; 185 → 190)

- `test_tlc_error_feedback_keeps_the_whole_error_block` — 17-variable spec,
  runtime error + coverage: the feedback carries the nested-expression
  positions (`N. Line X, column Y ... in Model`) that tail-2000 pushed out.
- `test_witness_error_feedback_keeps_the_whole_error_block` — string
  witness for an integer variable → TLC error in the witness run: the
  feedback carries the whole error block, not just the `Error:` lines.
- `test_reset_action_with_already_seen_successors_is_not_vacuous` — Reset
  (x' = 0) in a passing spec: clean pass, non-vacuous (was: inconclusive,
  "never changed state").
- `test_action_can_change_state_is_structural` — unit: identity/UNCHANGED/
  TRUE → cannot change; non-identity assignment, tuple bump, parameterized
  assignment → can change; unknown shape → never suppressed.
- `test_prompt_contains_constructor_and_sentinel_rules` — both rules are
  in the system prompt.

RED confirmed first for all five. The only verdict-behaviour change is (b);
eval/ untouched; no existing test weakened.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
190 passed in 297.79s (0:04:57)
```

Not verified against a live model: the prompt rules (c) and the feedback
wording are mock-server verified only (`TRACEHOUND_*` still unset — André's
choice). The "TLC threw an unexpected exception" shape is handled
generically (the whole region is kept); that exact message was not
reproduced locally.

---

## No-op shapes are "never changed state" (conservative vacuity) — fix/spec-feedback, 2026-12-29 06:31 (Europe/Oslo) — verified, 191/191 tests

André (2026-12-29): `_action_can_change_state` accepted real no-op actions
written three ways — two conjuncts on one line (`/\ x' = x /\ y' = y`), a
trailing comment (`/\ x' = x  \* unchanged`), and parentheses
(`(x' = x) /\ UNCHANGED y`). All returned True (can change → vacuity
suppressed); they must be reported as "never changed state". A reset back
to Init (x' = 0) must still be accepted.

### Root cause

The rhs extraction `(.*)$` captured to END OF LINE, so it swallowed the
sibling conjunct, the comment, or the closing paren into the value: an
identity assignment's rhs looked non-identity → misjudged as "can change".

### Fix (text analysis kept — conservative, per André's guidance)

TLC cannot decide this from coverage: a reset and a real no-op both show
`0:n` (the `changed` counter counts transitions to NEW states — probe,
previous entry). So the definition is analysed, but only a POSITIVELY SHOWN
change may suppress the vacuity problem:

- `_action_body` now matches parameterized definitions (`SendId(id) ==`),
  which it previously missed (SendId only "passed" via the body-None path).
- New `_action_branches`: depth-aware split of the body into top-level
  conjuncts/disjuncts (`/\` first, then `\/`), stripping comments and
  redundant outer parentheses from each branch.
- `_action_can_change_state` rewritten: True only when a top-level primed
  assignment is non-identity (`v' = <rhs≠v>` or a tuple not assigned to
  itself). Identity / UNCHANGED / TRUE-only AND every undecidable shape
  (no definition found, an assignment nested in an IF/comprehension) return
  False → the vacuity check flags them, exactly as before the reset fix.

### Tests (1 new, RED confirmed first; 1 updated to the new contract)

- `test_noop_shapes_are_reported_never_changed_state` — the three shapes
  return False AND the vacuity check (synthesized coverage 0:4) reports
  "never changed state" for each. RED first: `NoopLine` returned True.
- `test_action_can_change_state_is_structural` — the `Missing` (no
  definition) assertion flips True → False: under the conservative contract
  an undecidable shape is flagged, not suppressed. Spec-driven change, not a
  weakening; every other assertion (Reset/Noop/Stut/Mixed/BumpTuple/
  IdentTuple/SendId) is unchanged and still passes. Reset (x' = 0) stays
  accepted; the end-to-end reset and VACUOUS_TLA tests are untouched.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
191 passed in 275.68s (0:04:35)
```

eval/ untouched; no existing test weakened; mock LLM server only. Not
verified against a live model (TRACEHOUND_* still unset — André's choice).

---

## Confirm-judge gate: CONFIRMED requires explicit judge approval — fix/parse-and-check, 2026-12-30 07:08 (Europe/Oslo) — verified, 198/198 tests

André (2026-12-30): a confirmed finding could rest on a check that
demanded more than the cited requirement. Seen live: requirement
"transmitted at most MAX_TRANSMISSIONS times", check
`len(obj.wire) <= 3 and obj.tries[1] == len(obj.wire)`, false after one
send — reported CONFIRMED although the second conjunct is not part of
the requirement. Decision (André, not to be reconsidered): CONFIRMED
requires an explicit approval from a judge call; rejection, failure,
timeout or an unparseable answer → UNCONFIRMED with the reason.

Branch context: 2de4b06 (parse-error line/column feedback, regression
from 447ee33) is the first commit on this branch; its verification is
in its commit message (test_spec_stage.py 52/52).

### Implementation (src/tracehound/repro.py)

- `_judge_check_fidelity(client, name, description, check)`: independent
  LLM call (purpose `confirm-judge`, temperature 0) — does the CHECK
  follow from the cited REQUIREMENT alone (demand no more than it)?
  Reply schema `{"follows": bool, "reason": str}`.
- Wired into `reproduce()` only when the harness verdict is `confirmed`
  (every step ran, check false). Approval → stays confirmed; anything
  else → `unconfirmed` with the reason.
- Fail-closed by decision: judge rejects, `LLMError` (endpoint failure,
  timeout, retries exhausted), unparseable reply, or a verdict without a
  usable `follows` value → unconfirmed with the reason. Only an explicit
  `follows: true` (or "true"/"yes") confirms. `BudgetExceeded` is
  deliberately NOT caught — the hard stop propagates and the run is
  reported inconclusive.
- Module docstring + comment block updated: the "wrong check expression"
  trust surface is now judged; a confirmation that could not be
  independently judged is not a confirmation.

### Tests (mock LLM server only; 4 new, RED confirmed first)

- `test_judge_failure_downgrades_confirmed_to_unconfirmed` — exhausted
  script → judge LLMError → unconfirmed.
- `test_judge_timeout_downgrades_confirmed_to_unconfirmed` — 0.3 s client
  timeout on `__sleep__:2` → unconfirmed ("timed out").
- `test_judge_unparseable_answer_downgrades_confirmed_to_unconfirmed` —
  reply with no JSON → unconfirmed ("unparseable").
- `test_judge_without_explicit_approval_downgrades_confirmed` — verdict
  dict without `follows` → unconfirmed.
- Existing judge tests (overreach judged unconfirmed with the judge's
  reason; faithful check stays confirmed) unchanged and passing.

### Fixture adaptation (André-approved: extra judge response, assertions unchanged)

Every scripted CONFIRMED run gains one mock judge response
(`JUDGE_APPROVE`): test_repro_stage.py (4 fixtures), test_pipeline_cli.py
(7), test_eval_cmd.py (9), test_demo_e2e.py (1). Three eval resume tests
asserted exact LLM request counts encoding "4 calls per confirmed run"
(test_eval_cmd.py: `calls_after_first + 4`, `== 4`, `== 8`); the judge
adds a fifth request per confirmed run, so André approved updating those
count literals (`+ 5`, `== 5`, `== 10`). No other assertion changed;
eval/ untouched; no test weakened.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
198 passed in 280.95s (0:04:40)
```

Per file: test_repro_stage 28/28, test_pipeline_cli 22/22,
test_eval_cmd 12/12, test_demo_e2e 1/1 (real TLC + real harness). Not
verified against a live model (TRACEHOUND_* still unset — André's
choice).

---

## Confirm-judge: REQUIREMENT is the cited source text, never the model description — fix/parse-and-check, 2026-12-30 08:03 (Europe/Oslo) — verified, 200/200 tests

André (2026-12-30): the confirm-judge received the model-written invariant
description as REQUIREMENT. It must receive the cited requirement text from
the source (the verification's `cited_text`, available in pipeline.py); the
model-written description must never be sent as the requirement. If
`cited_text` is empty, do not confirm — report unconfirmed with that reason.

### Why

The model-written description is the model's own paraphrase of the invariant
and can drift from what the source actually requires; judging check fidelity
against a paraphrase lets a drifted requirement legitimise an overreaching
check. The verification already quotes the exact source lines behind each
cited invariant (`InvariantCheck.cited_text`, model.py — docstring/requirements
text, never ordinary code lines), so the judge gets the real requirement.

### Implementation

- `reproduce()` gained a required keyword-only `cited_text: str` — the
  pipeline passes `check.cited_text`; the model-written `invariant_description`
  still drives plan construction only (unchanged).
- Judge gate: the REQUIREMENT in the `confirm-judge` request is the cited
  source text (`REQUIREMENT (<name>, quoted from the source): <cited_text>`);
  the model description is never sent. Empty/whitespace-only cited text: the
  finding is unconfirmed with "the verification cites no requirement text
  from the source ..." and the judge is NOT called.
- `_build_judge_user_message` / `_judge_check_fidelity` parameter renamed to
  `cited_text`; judge system prompt, comment block and module docstring
  updated (REQUIREMENT = quoted source text).
- pipeline.py: `reproduce(..., cited_text=check.cited_text, ...)`.

### Tests (mock LLM server only; 2 new, RED confirmed first)

- `test_judge_receives_cited_requirement_not_model_description` — sentinel
  cited text vs sentinel model description; asserts the judge request contains
  the cited text and NOT the model description. RED first: TypeError
  (parameter absent).
- `test_empty_cited_text_is_never_confirmed` — empty cited text + false check
  → unconfirmed with the reason; judge never called (1 request).
- Fixture adaptation: the 18 existing `reproduce()` call sites in
  test_repro_stage.py pass a `CITED_*` constant (required kwarg); assertions
  unchanged. Pipeline/eval/demo fixtures needed no change — their grounded
  checks cite real docstring requirement lines (non-empty cited_text).

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
200 passed in 306.25s (0:05:06)
```

test_repro_stage 30/30; pipeline-path files (pipeline_cli + eval_cmd +
demo_e2e + html_report) 40/40. eval/ untouched; no test weakened. Not
verified against a live model (TRACEHOUND_* still unset — André's
choice).

---

## Confirm-judge: execution context (executed steps + module constants) — fix/judge-context, 2026-12-30 11:04 (Europe/Oslo) — verified, 201/201 tests

André (2026-12-30): the confirm-judge rejects valid findings. Live:
requirement "Each message is transmitted at most MAX_TRANSMISSIONS
times", check "len(obj.wire) <= 3", executed steps send(1) + three
timeout(1) — from the requirement + check alone the judge cannot see
that only one message is involved or that MAX_TRANSMISSIONS is 3. The
judge now also receives the executed steps and the module-level
constants from the source; its question becomes: does a false check
after exactly these steps prove that the cited requirement was
violated? It must still reject a check that can be false while the
requirement holds (e.g. "obj.tries[1] == len(obj.wire)" after send(1)).
The model-written description is still never sent; verdicts stay
fail-closed.

### Implementation (src/tracehound/repro.py)

- `_module_constants(source_path)`: plain public UPPER_CASE module-level
  assignments rendered as 'NAME = value' lines (AST source segments;
  private names / mutable state / tuple targets excluded; unreadable
  source -> '(none found)').
- `_executed_steps_text(plan, result)`: the setup line + the harness
  step log — exactly which calls, with which arguments and results,
  ran in order.
- Judge request: REQUIREMENT (cited text) + MODULE CONSTANTS + EXECUTED
  STEPS + CHECK ("evaluated to FALSE after exactly these steps"). The
  system prompt's question is now "does the false check after exactly
  these steps prove the cited requirement was violated?"; the rejection
  criterion is kept (a check that can be false while the requirement
  holds proves nothing). Fail-closed unchanged: only an explicit
  approval confirms; failure/timeout/unparseable/missing verdict ->
  unconfirmed with the reason.
- Module docstring, comment block and the gate comment updated.

### Tests (mock LLM server only; 1 new, RED confirmed first)

- `test_judge_receives_executed_steps_and_module_constants` — the live
  shape: JUDGE_CONTEXT_SOURCE (MAX_TRANSMISSIONS = 3; send/timeout
  append to a public wire), trace send(1) + three timeout(1), check
  "len(obj.wire) <= 3" (false — the wire grows to 4 entries). Asserts
  the judge request contains the cited text, the check, "send(1)",
  three "timeout(1)" and "MAX_TRANSMISSIONS = 3" — and not the
  model-written description sentinel; the approved finding stays
  confirmed. RED first: the judge request lacked the steps/constants.
- Existing tests unchanged and passing: the mock responses are
  body-independent, and the overreach-rejection test (an extra conjunct
  rejected via a scripted judge verdict) still passes — the rejection
  criterion lives in the prompt.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
201 passed in 292.48s (0:04:52)
```

test_repro_stage 31/31. eval/ untouched; no test weakened; mock LLM
server only. Not verified against a live model (TRACEHOUND_* still
unset — André's choice).

---

## Spec robustness: TLC deadlock check disabled; operator-mistake hints — fix/spec-robustness, 2026-12-30 14:22 (Europe/Oslo) — verified, 207/207 tests

André (2026-12-30): two defects caused "inconclusive" runs in the spec stage.

### Task 1 — disable TLC deadlock checking

A Python object legitimately reaches terminal states (e.g. a cancelled
order where no further call changes state); TLC's default deadlock check
reported "Error: Deadlock reached" and wasted spec attempts.

- Verified against tools/tla2tools.jar (2026.12.26.220436) — not from
  memory: the tlc2/TLC.class strings document `-deadlock`: "When
  -deadlock is specified, DO NOT CHECK FOR DEADLOCK ... the same as
  setting CHECK_DEADLOCK to FALSE in config ... default behavior is to
  check for deadlocks".
- `run_tlc` now always passes `-deadlock` — the single entry point
  covers every TLC run tracehound makes (invariant runs with coverage,
  witness TypeOK runs, witness invariant runs). The cfg alternative
  (CHECK_DEADLOCK FALSE) would have meant touching every cfg generation
  site.
- Empirically verified with real TLC: terminal-state spec with a holding
  invariant → "Model checking completed. No error has been found."
  (rc 0); the same spec with a violated invariant → "Error: Invariant
  Inv is violated." + trace (rc 12). Violations are still reported; the
  vacuity checks (coverage-based action/variable checks) are untouched —
  no code path reads the deadlock state.
- SYSTEM_PROMPT_TEMPLATE / feedback text assumed nothing about deadlock
  checking (grep: zero occurrences in src/ and tests/) — nothing to
  adjust.

### Task 2 — actionable feedback for operator errors

The model writes "/" where it means "\/" (disjunction), and "\~" where
it means "~" (negation), repeating the mistake across all attempts.

- Captured the REAL SANY/TLC output first, by running small broken specs
  through tlc2.TLC — no invented error text. Fixtures:
  tests/fixtures/sany/slash_disjunction.txt and btilde_negation.txt
  (verbatim full output, byte-exact copies).
  Semantic (/): "Could not find declaration or definition of symbol
  '/'." plus "Couldn't resolve infix operator symbol `/'. " with a
  "line X, col Y" position line above.
  Parse (\~): 'Encountered "~" at line X, column Y and token "\\" '
  (SANY lexes "\~" as a backslash token followed by "~"; the token is
  printed as two backslashes — verified character by character).
- `_operator_hints(output)` matches exactly these captured patterns and
  returns at most one hint per mistake: line and column (when
  available), the offending operator, the correct TLA+ operator.
  `_feedback_text` appends them after the full error region, which is
  kept as is. No hint for unrelated errors (the matcher keys on the
  captured symbol/Encountered patterns); the model's TLA+ is never
  rewritten or auto-corrected.
- SYSTEM_PROMPT_TEMPLATE: one short rule listing the Boolean operators
  (/\ \/ ~ => <=>) and the two recurring mistakes.

### Tests (TDD; RED confirmed first)

- Real TLC: `test_terminal_state_passes_with_deadlock_check_disabled`
  (RED: the deadlock error) and
  `test_terminal_state_with_violated_invariant_still_reports`
  (regression guard, green before and after); fixtures
  tests/fixtures/tlc/Terminal*.{tla,cfg}.
- Spec stage (mock LLM + real TLC):
  `test_slash_disjunction_gets_a_specific_hint`,
  `test_bslash_tilde_negation_gets_a_specific_hint`,
  `test_unrelated_error_gets_no_operator_hint`,
  `test_operator_hints_match_captured_sany_output` (the matcher pinned
  to the captured fixtures).

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
207 passed in 298.63s (0:04:58)
```

201 pre-existing tests unchanged and green (none assumed deadlock
checking; feedback assertions are substring-based). eval/ untouched;
mock LLM server only — no real model called. Not verified against a
live model (TRACEHOUND_* still unset — André's choice).

---

## Operator-hint follow-up: "/" disjunction lists and over-escaping — fix/spec-robustness, 2026-12-30 14:47 (Europe/Oslo) — verified, 211/211 tests

André (2026-12-30, follow-up on 0c97466): the operator hints miss the
most common real failures — two cases from real runs produced no hint.
The deadlock change is approved.

### Captured first (no invented error text)

Real TLC output captured with small broken specs (fixtures in
tests/fixtures/sany/, verbatim full output):

- "/" disjunction list (`Next == Send / Reset / Wait`):
  "Precedence conflict between ops / in block line X, col Y ... and /."
  (under '***Parse Error***', position inline in the message).
- Over-escaping, junction list (`\\/ X \\/ Y`, two backslashes in the
  .tla file where one is correct): "The operator \ requires 2
  arguments." with a 'line X, col Y' position line directly above.
- Over-escaping, double-backslash form (`\\ X \\ Y`): "Precedence
  conflict between ops \ in block line X, col Y ... and \." — the exact
  message shape quoted from the real run. Note: in minimal captures the
  junction-list shape yields the arity message and the double-backslash
  shape yields the precedence conflict; the message depends on the
  surrounding spec text. Both real shapes are captured and covered.
- Unrelated precedence conflicts: `\lor`/`\land` (SANY's internal names
  for `\/` and `/\`) produce "Precedence conflict between ops \lor ...
  and \land." — captured as the no-hint negatives (both the literal
  `\lor`/`\land` form and the `\/`+`/\` mix).
- Over-escaping INSIDE an expression ("a \\/ b") was captured but is
  NOT covered, on purpose: in an IF guard it falls through to "A
  non-boolean expression (a set of the form S \ T) was used as the
  condition of an IF.", and in an invariant to "TLC expected a boolean
  value, but did not find one." — generic runtime/type errors that any
  non-boolean expression would produce, not specific to over-escaping.
  Saying so instead of guessing (per André's instruction).

### Implementation (src/tracehound/spec.py)

`_operator_hints` extended:

- Case 1 — the precedence-conflict-"/" pattern yields the SAME hint as
  "/" today, with the conflict's line and column.
- Case 2 — both over-escaping shapes (the arity message with its
  position line above; the precedence conflict on ops `\`) yield the
  new hint: the operator has one backslash too many in the TLA+ text;
  disjunction is `\/` and conjunction is `/\`; the JSON escaping must
  produce exactly one backslash in the resulting .tla file.
- The matchers key on the captured forms only: `ops / in block` and
  `ops \ in block` (one backslash, then a space) cannot match
  `ops \lor`/`ops \land` — unrelated precedence conflicts get no hint.
- No rewriting or auto-correction of the model's TLA+ (feedback only).

### Tests (TDD; RED confirmed first)

- E2E (mock LLM + real TLC): `test_slash_disjunction_list_gets_hint`
  (line 8, col 14 + the "/" hint), `test_overescaped_junction_gets_hint`
  (over-escaping hint), `test_unrelated_precedence_conflict_gets_no_hint`
  (guard).
- Matcher pinned to the captured fixtures:
  `test_operator_hints_cover_new_captured_shapes` (case 1, both
  over-escaping shapes, both unrelated negatives).

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
211 passed in 340.65s (0:05:40)
```

207 pre-existing tests unchanged and green (the four original hint
tests still pass — the new patterns do not fire on the old captures).
eval/ untouched; mock LLM server only. Residual ambiguity (documented
in the code comment): the arity message is also what a genuine `\`
arity error would produce — the hint is still backslash-specific, and
the junction-list over-escape is its dominant real cause. Not verified
against a live model (TRACEHOUND_* still unset — André's choice).

---

## Direct mode (--mode direct) — feat/direct-mode, 2026-12-30 15:34 (Europe/Oslo) — verified, 222/222 tests

André (2026-12-30): an alternative path that skips TLA+ — the model
proposes a call sequence and a check directly, the harness executes it
against the real module, and only demonstrated violations are reported.
`--mode direct` on `run` and `eval`; the default "tla" behaves exactly as
before.

### What was added / reused

- New `src/tracehound/direct.py` — the direct stage. Per accepted
  (grounded) invariant, at most 3 attempts: planner prompt (module
  source + the cited requirement text, the existing setup/steps/check
  JSON format) -> `validate_plan(..., check_trace_order=False)` (the
  trace-order rule does not apply without a trace; every other rule and
  the check allowlist stay) -> the existing runner (`run_repro_plan`) ->
  `_classify_result`. An invalid plan, a failed step or a check that
  evaluates TRUE sends the concrete result back: the validation problems,
  or the executed step log + the public attributes after the last step
  (new: `execute_plan` snapshots public attributes — harness-generated,
  repr-limited; private names and callables excluded). A false check goes
  to the unchanged, fail-closed confirm-judge; its verdict is final
  (rejection/failure -> not_demonstrated, never retried). CONFIRMED only
  when execution and judge agree; otherwise not_demonstrated — never
  "no violation", never proof of correctness. The planner prompt states
  the violation-must-show rule: the executed steps themselves must
  demonstrate it; a state that only makes a later violation possible is
  not enough.
- `pipeline.py`: `mode` parameter (validated); `RunRecord.mode` in
  pipeline.json; the spec stage is recorded skipped in direct mode;
  direct stage-3 path (grounded invariants -> reproduce_direct;
  ungrounded -> observation, never a demonstrated violation; zero
  invariants -> inconclusive, never "none"); "not_demonstrated" added to
  _SUMMARY_ORDER. The tla path is untouched (its stage-3 block moved into
  `else:` unchanged).
- `cli.py`: `--mode {tla,direct}` on run and eval (default tla).
- `evalcmd.py`: mode recorded in eval_meta.json and the summaries;
  `_find_resumable` matches mode (a meta without mode counts as "tla" —
  backwards compatible), so --resume never mixes modes; `_classify`:
  not_demonstrated on buggy = miss, on correct = **no finding** (its own
  class, styled like inconclusive — deliberately never the green
  "correct" styling; the legend states it is NOT a proof of correctness).
- `report.py` / `html_report.py`: the mode is stated (header); attempts
  per invariant and the executed steps for confirmed findings (the
  findings section was already kind-generic); NOT DEMONSTRATED verdict
  label/section/CSS/footer; mode-aware observation text (direct mode has
  no TLC) and footer.
- `repro.py`: `validate_plan(..., check_trace_order=True)` keyword
  (default unchanged); `execute_plan` result gains `public_attributes`
  (additive — the tla path ignores it).

### Tests (TDD; RED confirmed first: 11 failed)

`tests/test_direct_mode.py` — 11 tests, mock LLM server only: confirmed
on first attempt; wrong first sequence corrected after feedback (step
log + public attributes sent back); all attempts fail -> not
demonstrated; judge rejection not retried (1 judge call, 1 planner call);
judge failure fail-closed; default mode unchanged (mode "tla", spec
stage ran); eval records the mode + resume does not mix modes; not
demonstrated on a correct module = no finding (e2e classification);
unit tests for the _classify mapping, the validate_plan flag and the
execute_plan attribute snapshot.

### Verification

```text
$ .venv/Scripts/python.exe -m pytest
222 passed in 328.95s (0:05:28)
```

211 pre-existing tests unchanged and green. eval/ untouched; no real
model called. Not verified: a live direct-mode run against a real model
(TRACEHOUND_* still unset — André's choice); the planner-prompt wording
is exercised through scripted plans only.

---
