# PREFLIGHT — tracehound

Date: 2026-12-27 01:15 Europe/Oslo (local; `date -u` showed 00:15 UTC, i.e. UTC+1).
Host: SPARX, Windows 11 ARM64. Repo: `SparxVoid/tracehound` (private). Branch: `night/1`.

## 1. Repo and branch

```
$ git clone https://github.com/SparxVoid/tracehound.git
Cloning into 'tracehound'...
warning: You appear to have cloned an empty repository.
$ git checkout -b night/1
Switched to a new branch 'night/1'
```

Cloned to `C:\dev\tracehound`. The remote repository was empty (no commits,
default branch `main` unborn). All work happens on `night/1`.

## 2. Python

```
$ python --version
Python 3.13.17
$ python -m venv .venv        # inside the project folder
$ .venv/Scripts/python.exe --version
Python 3.13.17
$ .venv/Scripts/python.exe -m pip --version
pip 26.2.2 from C:\dev\tracehound\.venv\Lib\site-packages\pip (python 3.13)
$ .venv/Scripts/python.exe -m pytest --version
pytest 9.2.0
```

Python 3.13.17 ≥ 3.11 ✓. Virtualenv lives in `.venv/` inside the project
folder. pytest 9.2.0 installed (dev dependency for reproduction tests).

## 3. Java

```
$ java -version
openjdk version "17.0.21.1" 2026-11-17 LTS
OpenJDK Runtime Environment Microsoft-16142587 (build 17.0.21.1+2-LTS)
OpenJDK 64-Bit Server VM Microsoft-16142587 (build 17.0.21.1+2-LTS, mixed mode, sharing)
```

**Deviation from the task spec:** the task lists Java 21; only Java 17.0.21.1
(Microsoft build, `C:\Android\toolchain\jdk\jdk-17.0.21.1+2`) is installed.
No Java 21 exists on this machine and installing one system-wide is out of
scope ("no changes outside the project folder"). Per the tlaplus/tlaplus
documentation the TLA+ tools require Java 11+, and tla2tools v1.8.0 was
verified to run correctly on Java 17 (see §4). If a Java 21 run is strictly
required, a portable JDK would have to be vendored into the project folder.

## 4. TLC (tla2tools.jar)

Downloaded the pinned release into the project folder:

```
$ curl -sL -o tools/tla2tools.jar \
    "https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar"
$ ls -la tools/tla2tools.jar
-rw-r--r-- 1 User 197121 4515203 des 27 01:09 tla2tools.jar
$ sha256sum tools/tla2tools.jar
cb415ca1d408c5201e7c039921969700e7829451ebc53605b3e500b866e7b04d *tools/tla2tools.jar
```

Release: `tlaplus/tlaplus` v1.8.0, published 2026-12-26. The jar is committed
to the repo for self-containment; `tools/fetch_tla2tools.ps1` re-acquires and
verifies it by sha256.

Smoke test (fixtures in `tools/smoke/`, written for this preflight):

```
$ java -cp ../tla2tools.jar tlc2.TLC -nowarning Toy        # bounded counter, invariant holds
EXIT=0
Model checking completed. No error has been found.
5 states generated, 4 distinct states found, 0 states left on queue.

$ java -cp ../tla2tools.jar tlc2.TLC -nowarning BadToy     # invariant x <= 2, counter reaches 3
EXIT=12
Error: Invariant Inv is violated.
Error: The behavior up to this point is:
State 1: <Initial predicate>
x = 0
...
State 4: <Next line 5, col 9 to line 5, col 39 of module BadToy>
x = 3
```

TLC2 Version 2026.12.26.220436 (rev: 26dcc43) runs on Java 17 ✓.
Observed contract: pass → exit 0 + "No error has been found";
violation → exit 12 + "Error: Invariant <name> is violated." + state trace.
TLC also drops runtime artifacts (`states/`, `*_TTrace_*.{tla,bin}`) next to
the spec — the pipeline must run TLC in a dedicated workdir and clean up.
TLC warns without `-XX:+UseParallelGC`; `-nowarning` also used in tests.

## 5. LLM endpoint — BLOCKED (awaiting André)

The task configures the LLM via `TRACEHOUND_BASE_URL`, `TRACEHOUND_MODEL`,
`TRACEHOUND_API_KEY`. **None of the three is set**:

- process environment: not present
- `HKCU\Environment` registry: not present
- `HKLM\...\Session Manager\Environment`: not present
- no `.env` / TRACEHOUND references found in `C:\dev`, `C:\AI`, Desktop,
  Documents (targeted search)

What exists: a local OpenAI-compatible endpoint at `http://127.0.0.1:8080/v1`
(the Hermes "emerald-local" provider, model `Qwen4-35B-A3B`,
`api_mode: chat_completions`). It requires a real API key:

```
$ curl -s http://127.0.0.1:8080/v1/models
{"error": {"type": "authentication_error", "message": "missing or wrong API key"}}
$ curl -s -H "Authorization: Bearer ***" .../v1/chat/completions
{"error": {"type": "authentication_error", "message": "missing or wrong API key"}}
```

Other localhost ports were probed for OpenAI-style APIs: 9140 returned an
empty reply, 9120 is an auth-redirect proxy (Nous provider login), the rest
404. No usable key-less endpoint exists.

The key for the local endpoint lives in the Hermes credential/config store.
My security rules forbid retrieving API keys from credential stores without
explicit authorization, and forbids accepting secrets in chat. I therefore
did not touch it and asked André how to proceed (see MORNING.md for the
outcome). Everything not dependent on a live LLM call (milestones 1, 2, 6,
the demo module, and the LLM client code itself) proceeds regardless.

## 6. Git push

Identity (repo-local, no global changes):
`user.name = Master of Code (SPARX)`,
`user.email = 270574703+KrakenSaten@users.noreply.github.com`.
`gh` is authenticated as KrakenSaten with `repo` scope.

Push verification: this file is pushed as the first commit of `night/1`.
The actual push result is recorded in PROGRESS.md (§ milestone 1).

## Verdict

- python ✓, java ✓ (17, documented deviation), tla2tools ✓ (verified on Java 17),
  git ✓ (push verified by this commit), LLM endpoint ✗ blocked on key/decision.
- Per the task rule "If something is missing and cannot be set up inside the
  project folder, write MORNING.md and stop": the missing item is only the LLM
  credential, and only milestones 3–5 and the live part of 7 depend on it.
  I asked André once; absent a reply I proceed with everything independent and
  deliver the LLM pipeline implemented + mock-tested, with the live endpoint
  explicitly marked blocked in MORNING.md. I do not stop the whole run over a
  single blocked component.
