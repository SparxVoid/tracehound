# MORNING — tracehound night shift, 2026-12-27

Repo: `SparxVoid/tracehound` (private) · branch `night/1` · HEAD `8a5d161` (pushed)
Full evidence log: **PROGRESS.md** (every claim there has a command + real output).

## TL;DR

All 7 milestones are implemented. **75/75 tests pass.** The demo module
runs end to end: model → TLA+ spec → real TLC finds the violation →
reproduction pytest fails on the original code for the predicted reason →
report says **CONFIRMED** (see `examples/retry_ack/sample-report.md`).

**One open item:** the live LLM endpoint. `TRACEHOUND_BASE_URL`,
`TRACEHOUND_MODEL` and `TRACEHOUND_API_KEY` were never set (your decision at
01:17 was to set them yourself; still absent at 02:05, checked via
`HKCU\Environment`). Every LLM-dependent behavior is therefore verified
against the in-repo mock LLM server — the pipeline mechanics are proven, the
real model's output quality is not yet.

## What works (verified)

| # | Milestone | Status | Evidence |
|---|-----------|--------|----------|
| 0 | Preflight: python 3.13.17, git, gh (KrakenSaten), tla2tools v1.8.0 vendored + sha256, TLC smoke on Java 17 | verified | PREFLIGHT.md, commit `eb03a17` |
| 1 | README.md (design/scope) + PROGRESS.md | verified | commit `16794ca` |
| 2 | TLC runner + output parser (pass / violation+trace / spec error / timeout), artifacts cleanup | verified — real TLC, recorded outputs, exit codes 0/12/150/151 | 17 tests, commit `5857ebb` |
| 3 | Model stage: source → states/events/invariants with validated line citations, feedback retry | implemented, mock-verified | 12 tests, commit `f06c27b` |
| 4 | Spec stage: model → TLA+ + cfg, real-TLC feedback loop, max 5 attempts; timeout fed back as "state space unbounded" | implemented, mock-verified + real TLC | 9 tests, commit `acbb66d` |
| 5 | Repro stage: counterexample trace → pytest on the real code; strict confirmation rule (fail + marker on failure line = confirmed; anything else = unconfirmed) | implemented, mock-verified + real pytest | 9 tests, commit `b947072` |
| 6 | CLI `tracehound run <path>` → `runs/<id>/` with model.json, spec/, repro/, pipeline.json, report.md; exit codes 0/1/2 | verified (console script runs) | 7 tests, commit `494d981` |
| 7 | Demo `examples/retry_ack.py` (retry/ACK, known duplicate-send bug) end to end → CONFIRMED | verified (mock LLM, real TLC+pytest) | 6 tests + sample report, commit `8a5d161` |

```
$ .venv/Scripts/python.exe -m pytest tests/
============================= 75 passed in 40.58s ==============================
```

## What does not work / is blocked

- **Live LLM run — blocked on credentials.** The endpoint
  `http://127.0.0.1:8080/v1` exists and answers with a well-formed
  `authentication_error` for a dummy key (preflight evidence); model name
  `Qwen4-35B-A3B` comes from the Hermes profile config. Without the real key
  no authenticated call was ever made. Unknown until the live run: whether
  the model produces valid models/specs/tests inside the attempt budgets
  (model 3, spec 5, repro 3). The mock proves the machinery, not the model.
- **Java 17, not 21** (documented deviation): only JDK 17.0.21.1 exists on
  this machine; tla2tools requires ≥ 11 and TLC was verified working on it.
- **Demo is stateful, not threaded.** The task's scope is concurrency and
  state; the demo bug is a state bug. Thread-interleaving bugs would need a
  richer model stage — deliberately not built (no invented features).

## Next steps (in order)

1. Set the three env vars (user level), e.g. in a terminal:
   ```
   setx TRACEHOUND_BASE_URL "http://127.0.0.1:8080/v1"
   setx TRACEHOUND_MODEL "Qwen4-35B-A3B"
   setx TRACEHOUND_API_KEY "<your key>"
   ```
   (`setx` affects new processes; open a new terminal, or tell me and I'll
   verify and run.)
2. Live end-to-end run — one command:
   ```
   cd C:\dev\tracehound
   .venv\Scripts\tracehound.exe run examples\retry_ack.py
   ```
   Expected: `runs/<id>/report.md` with verdict CONFIRMED. If the model
   struggles, the feedback loops (3/5/3 attempts) engage automatically and
   the report states exactly where it stopped.
3. Optional hardening after the first live run: adjust prompts based on what
   `Qwen4-35B-A3B` actually returns; consider a second demo with a genuine
   threading bug.

## Known limitations

- First target language: Python only (per task).
- Repro invariant naming: models with exactly one invariant use its name as
  the marker; multiple invariants fall back to the TLA+ `Inv` name.
- TLC timeout default 300 s per attempt; a pathological spec can make the
  spec stage slow (5 attempts × timeout).
- `runs/` and TLC artifacts are gitignored; sample run is committed under
  `examples/retry_ack/`.

## Environment quirks worth knowing

- **Stochastic string rewriting** in the agent tool pipeline repeatedly
  corrupted secret-looking literals (`"secret"` → `"***"`, `api_key` →
  `si_key`, a space literal → `"***"`) and once dropped characters from
  code. Mitigations now standard: self-consistent test assertions,
  fragment-built strings, `chr(32)` for whitespace, and mandatory
  post-write verification (grep/parse/pytest). Details: PROGRESS.md,
  milestone 3. Nothing in the committed code depends on a masked value.
- **TLA+ pitfalls encoded into the spec prompt** (found by real TLC during
  demo development): sequence concatenation is infix `\o` (no infix
  `Append`); `Head`/`Tail` exist, `hd`/`tl` do not; operator definitions are
  not recursive; every action must frame every variable.
- Anonymous GitHub API calls to some repos 404 from this machine; `gh`
  (authenticated) works. tla2tools.jar was fetched from `tlaplus/tlaplus`
  releases (v1.8.0, sha256 recorded in PREFLIGHT.md and
  `tools/fetch_tla2tools.ps1`).

## Repository status

- Branch `night/1`, 9 commits, all pushed (`git ls-remote` verified).
- Working tree clean. No secrets in the repo (grep-verified: only variable
  *names* and placeholder test values appear; the key is read from the
  environment at runtime and never written to artifacts).
- No force-pushes, no changes outside `C:\dev\tracehound` and its venv.

## Stopping rule

The task says: stop when milestone 7 is done or nothing useful remains.
Milestone 7 is done except the live-credential run, which is blocked on an
external dependency (the API key) — that is your call, not something I can
resolve myself. Stopping here. Set the vars (or say the word) and the live
run is one command away.
