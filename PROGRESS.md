# PROGRESS — tracehound

Running log. Every claim below is backed by a command and its real output,
recorded at the time it ran. Timestamps are Europe/Oslo.

Status vocabulary: **verified** (ran it, evidence below), **implemented but
untested**, **partial**, **blocked**, **failed**, **awaiting André**.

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

## Milestone 1 — README.md + PROGRESS.md — implemented, commit pending

- README.md: design, pipeline, scope, design decisions, configuration,
  honesty rules. Written 2026-12-27 01:20.
- PROGRESS.md: this file.
- No behavior to test yet; verification = files committed and pushed
  (recorded below once pushed).

---

## Milestone 2 — TLC from Python + result parsing — verified, 2026-12-27 01:35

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

