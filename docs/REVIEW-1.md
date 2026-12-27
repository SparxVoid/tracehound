# REVIEW.md — independent skeptical review of SparxVoid/tracehound

- **Repo/branch:** `SparxVoid/tracehound`, `main` @ `564cdc3` (2026-12-27 17:28 +0100), in sync with `origin/main` at fetch time (2026-12-27 ~17:40 Europe/Oslo).
- **Reviewer stance:** external skeptic. README/PROGRESS.md/MORNING.md claims were treated as hypotheses, not evidence.
- **Mode:** review only. No source file was modified; nothing committed or pushed. The only new file in the repo is this one (untracked). All experiment artifacts live outside the repo (agent scratch dir).
- **What was read:** all of `src/tracehound/` (9 modules, ~3,000 LOC), all 12 test files + `tests/mock_llm.py`, TLC fixtures and recorded outputs, `examples/`, `eval/`, `pyproject.toml`, `.gitignore`, README/PREFLIGHT/MORNING/EVAL docs.
- **What was executed (on this host, Java 17.0.21.1, repo venv Python 3.13, pytest 9.2.0):**
  - Full test suite: `124 passed in 95.93s` (real TLC + real pytest throughout — the suite is *not* mock-only).
  - Targeted experiments E1r–E5r, F6, F7b (details per finding). Pipeline experiments used the repo's own `MockLLMServer`; **no live LLM endpoint was called**, so anything that depends on real-LLM behavior is labeled.

---

## Findings (worst first)

### 1. CRITICAL — "CONFIRMED" can be produced by a test that never checks the original code

**Where:** `src/tracehound/repro.py:133-147` (`_validate_test`), `repro.py:150-177` (`_marker_in_failure_lines`, `_classify_repro`), `src/tracehound/pipeline.py:302-316`, verdict text in `src/tracehound/report.py:284-288`.

**Mechanism:** The confirmation rule is: pytest exit 1 AND some line starting with `E` containing `INVARIANT VIOLATED: <name>`. The test content is entirely LLM-authored; `_validate_test` only checks string presence (`def test_`, `import <stem>`, marker prefix) and that the code compiles. Nothing requires the test to call any function of the module, to drive the trace, or to fail *only* at the invariant check. The same LLM that writes the test effectively certifies its own verdict.

**Concrete trigger (verified end-to-end):** A full pipeline run (real TLC, real pytest, mock LLM) against a **correct** module (no bug — `send()` respects `MAX_RETRIES`) whose generated test was:

```python
import retry_counter

def test_repro_success_bound():
    # never drives the module; unconditionally raises the marker
    raise AssertionError(
        "INVARIANT VIOLATED: success_bound - at most MAX_RETRIES sends succeed, got 99"
    )
```

Result: `finding kind: confirmed`, report verdict:
`**CONFIRMED** The invariant `success_bound` is violated on the original code: the generated reproduction test fails for the predicted reason.`
The module's functions were never called. (Run artifact: scratch `runs_e1r/20261227-175453-0c4b71/`; `llm_calls.jsonl` shows exactly 4 calls: model, verify, spec, repro.)

**Real-world reachability:** the LLM does not have to be malicious — an honest-but-lazy completion of that shape is enough, and the module's own docstring/comments are untrusted text fed into every stage's prompt (prompt-injection surface toward the repro stage). A differential check (run the test against a known-good variant), a call-graph/coverage check on the module under test, or requiring the test to fail *only* via the guarded assertion would close most of this. As it stands, the report's central claim ("violated on the original code") carries no evidence about the original code.

### 2. HIGH — LLM-generated code runs with the user's full privileges: env secrets, arbitrary file writes, network egress

**Where:** `src/tracehound/repro.py:240-288` (`run_repro_test`): `subprocess.run([sys.executable, "-m", "pytest", ...], env=dict(os.environ) + PYTHONPATH, cwd=workdir)`. The "no network, no sleeps, no input()" rule (`repro.py:94-95`) is prompt text only — nothing enforces it. The module under test is also imported (and its top-level code executed) in the same unrestricted process.

**Verified:** a generated test that (a) read `TRACEHOUND_API_KEY` from the inherited environment, (b) wrote it to a file outside the repro workdir, and (c) sent it over the network. Observed output: proof file `API_KEY_SEEN=test-key-1234` at an arbitrary path; local listener received `GET /leak?key=test-key-1234`; pytest exit 0. So the reach is: every environment variable (including the API key), every path the user can write, and any network host. Combined with finding 1's injection surface, a crafted input module can steer the generated test to exfiltrate the key or tamper with the filesystem. There is no sandbox, no env filtering, no network isolation, no filesystem jail.

### 3. HIGH — pytest failing to start (exit 1, no test session) is reported as "unconfirmed", and pytest is not a declared dependency

**Where:** `src/tracehound/repro.py:156-177` (`_classify_repro` treats only exit 0/1 as verdicts); `pyproject.toml:11` (`dependencies = []`); `README.md:152` lists pytest only as a dev/test runner.

**Mechanism:** `python -m pytest` exits 1 not only when tests fail but also when pytest cannot start. The classifier maps any exit 1 without the marker to `unconfirmed`, and the report then asserts "the reproduction test did not fail on the original code for the predicted reason" — when in fact no test ran at all.

**Verified:** with pytest not importable (`python -S -m pytest`), exit code 1, stderr `No module named pytest` → `_classify_repro` returns `('unconfirmed', False, [])`. Same for any missing module (`python -m tracehound_no_such_module`). Since `pyproject.toml` declares no dependencies, a plain `pip install tracehound` environment hits exactly this on **every** violation: all findings silently become "unconfirmed" instead of an error. (Collection errors — e.g. the module under test exploding on import — correctly exit 2 → `error`; the gap is specifically exit 1 without a test session.) Detection is easy: pytest-startup failures produce no pytest session output / a `No module named pytest` line.

### 4. HIGH — A zero-invariant model forces the LLM to invent an invariant; the invention is checked and reported

**Where:** `src/tracehound/spec.py:259-260` (validator: when the model has no invariants, cfg must still contain ≥1 `INVARIANT` line) vs `spec.py:69-70` and `spec.py:122` (prompt: one INVARIANT line per *modeled* invariant; "do not add behavior absent from the model"). Zero invariants is a legitimate model-stage outcome (the model prompt forbids inventing requirements — `model.py:48-51`).

**Verified end-to-end:** a model with `invariants: []` plus a spec reply defining an invented `invented == x <= 0` passed validation, was checked by real TLC, violated, and produced a pipeline finding:

```
kind: "observation", invariant: "", description: "TLA+ invariant  from the generated spec"
```

and report verdict `**OBSERVATION** TLC violated the invariant ``, but it is **not grounded**...`. The validator never checks that cfg `INVARIANT` names correspond to anything in the model (`_validate_invariants` only iterates modeled names). It cannot be *confirmed* (no grounding check exists for an unnamed invariant), but a reported finding about a property that exists in neither the model nor any requirement contradicts the stated design rules, and for the common case of a module without a requirement docstring the run either fabricates or burns all 5 attempts on contradictory feedback.

### 5. MEDIUM — Tautological invariants pass the vacuity check and yield "NO VIOLATION FOUND"

**Where:** `src/tracehound/spec.py:285-315` (empty-set quantifier check catches only literal `\A x \in {}`), `spec.py:373-403` (`_vacuity_problems`: action coverage + structural variable-write check), verdict path `pipeline.py:356-361`.

**Mechanism:** The vacuity machinery guards against actions that never fire and variables never written, but not against an invariant that can never be violated for reasons unrelated to the state space.

**Verified (real TLC):** spec with `bounded == retries = retries` → TLC `pass` (exit 0), `_vacuity_problems` returns `[]` (Send changes state, `retries` is written) → the pipeline would report `none` / "NO VIOLATION FOUND" although the invariant asserts nothing. This is the dangerous direction for a bug finder: a clean verdict from a check that verified nothing. **Unverified inference (code reading):** the same gap covers quantification over a set that is written but never populated (e.g. `Pending' = {}` every step) — the structural write-check passes while `\A m \in Pending : ...` stays vacuously true.

### 6. MEDIUM — The source directory is prepended to PYTHONPATH for the whole pytest child: stdlib shadowing; non-identifier stems can never reproduce

**Where:** `src/tracehound/repro.py:259-262` (PYTHONPATH prepend), `repro.py:197` (`import_name = source_path.stem`).

**Verified:** analyzing a file named `types.py` (any stdlib name pytest imports at startup — `json.py`, `signal.py`, `code.py`, `typing.py`, ...) puts the user's module ahead of the stdlib for the entire pytest process. Observed: pytest dies during interpreter bootstrap (`File "<frozen importlib.util>"` → the user's `types.py` raises), exit code 1 → classified `unconfirmed` (finding 3 compounds it). A module legitimately named e.g. `signal.py` cannot be analyzed at all.

**Code inspection (not exercised):** a stem that is not a valid identifier (`my-module.py` → `import my-module`) can never satisfy `_validate_test`'s import check in compilable Python, so every violation for such files ends in a guaranteed `error` after 3 attempts. The prompt and validator both hardcode the stem as the import name.

### 7. MEDIUM — README claims two capabilities that do not exist in the code

**Where:** `README.md:120-122` ("TLC is invoked with a fixed seed option where supported"), `README.md:123-125` ("Restart safety... after a restart, work continues from the last completed stage instead of redoing LLM calls").

**Verified:** (a) The TLC command construction (`tlc.py:290-301`) contains no seed flag; the repo's own recorded TLC output shows a random seed (`coverage_full.txt` line 2: "seed 4213611422209395011"). (b) There is no resume logic anywhere: `run_pipeline` (`pipeline.py:113-148`) always mints a fresh run id and re-runs every stage; `pipeline.json` is write-only. `grep -rn "resume|restart" src/` matches only docstrings/`PKG-INFO`. Given the repo's own "Honesty rules" section (`README.md:180-201`), documenting nonexistent behavior is a trust defect, not just stale prose. (The jar sha256 pin, by contrast, checks out: `cb415ca1...` matches `tools/fetch_tla2tools.ps1`.)

### 8. LOW/MEDIUM — Nested tuple-prime writes are invisible to the vacuity check: valid specs get flagged vacuous

**Where:** `src/tracehound/spec.py:360-370` (`_written_variables` regexes).

**Verified:** for a spec whose only write is `Act == <<a, <<a, b>>>>' = <<1, <<1, 2>>>>`, `_written_variables` returns `[]` (the `<<[^>]*>>\s*'` pattern cannot cross the inner `>>`), so `_vacuity_problems` flags both `a` and `b` as "no action ever writes it" on a genuinely non-vacuous pass. The flat-tuple control (`<<a, b>>' = ...`) works. Consequence: a correct spec is fed back as vacuous and, if the LLM doesn't "fix" it, the run ends inconclusive after 5 attempts — a valid spec rejected/mangled by the checker. Direction is safe (inconclusive, not "no violation"), hence low.

### 9. LOW — The module time budget is not re-checked between transport retries

**Where:** `src/tracehound/llm.py:88-106`. `request_timeout` is computed once before the retry loop (with the "Never let an in-flight call push past the module budget" comment at line 100); the 429/5xx/OSError retry paths (lines 136-138, 144-152, 166-176) plus `time.sleep` backoff never re-check `self.deadline`.

**Scenario:** remaining budget 100 s, `timeout=1800` → `request_timeout=100`; attempt 1 gets a fast 503; backoff 1.5 s; attempt 2 can legitimately run another 100 s → one `chat()` consumes ~201 s of a 100 s budget. The documented 20-minute module cap can be overrun by up to `request_timeout` per retry. **Verified by code inspection only** (not exercised at runtime); the mechanism is plain from the control flow.

### 10. LOW — Dead code and stale comments (category 5)

- `repro.py:133`: `_validate_test(code, import_name, marker)` — the `marker` parameter is never used; the body checks the `MARKER_PREFIX` constant instead (callers pass it anyway, `repro.py:225`).
- `llm.py:59,83`: `LLMClient._extra` is merged into every request body but nothing in the repo ever sets it (grep: definition + one use).
- `tests/test_llm_client.py:126-131`: docstring says "default 4096" while asserting `DEFAULT_MAX_TOKENS` (16384).
- `tlc.py:34-38`: `_ok_marker()` splits one constant into three concatenated literals with no functional reason.

**Related minor observation (not counted as a finding):** the CLI exits 0 whenever `record.error` is empty (`cli.py:55-58`), so a run whose violations all ended in reproduction `error` findings still exits 0 — automation cannot distinguish "clean" from "repro stage failed" by exit code alone.

---

## What held up under scrutiny

- The test suite is genuinely strong for its scope: real TLC (vendored jar, hash-verified) and real pytest runs across stage and e2e tests; parser fixtures recorded from real TLC output; regressions pinned (relative paths, multi-variable traces, named invariants, vacuity, timeout classification). `124 passed` reproduced as-is.
- Within their stated scope the safety machinery works: per-invariant TLC runs, grounding gate (structural citation check + adversarial accept-only), `inconclusive` never emitted as `none` on the tested paths, LLM call audit trail (`llm_calls.jsonl`) populated correctly.
- Repo hygiene: `runs/`, `exam-run*.log`, `examples/target_a.py` are gitignored and untracked; working tree clean at review start.

## Limitations of this review

- No live LLM was available; all pipeline experiments used the repo's mock server with scripted replies. Findings 1, 4, 5 describe what the *code* permits; whether a real model actually produces those shapes is a frequency question, not a correctness one.
- Finding 5's non-literal always-empty-set variant and finding 6's non-identifier-stem case are code-reading results, marked as such.
- Finding 9 was not exercised at runtime.

## Cleanup statement

No repo code was changed. Only `REVIEW.md` was added (untracked). Experiment scripts/artifacts are in the agent scratch dir (`.../cache/scratch/th_review/`). All subprocesses started for this review (TLC, pytest children, mock servers, local listener) exited with their parent scripts; none were left running.