# EVAL.md — tracehound evaluation log

Evaluation runs against the exam modules in `C:\dev\exam` (eval set 1:
mod_a–mod_f). All runs were executed by André against the live local
endpoint (`http://127.0.0.1:8080/v1`, Qwen4-35B-A3B) on 2026-12-27
(Europe/Oslo); run artifacts live in `runs/<id>/` at the repo root
(gitignored), console summaries in `exam-run2.log` / `exam-run3.log` (repo
root). The set-1 modules were copied into `eval/set1/` on 2026-12-27
(approved exception to the repo-only rule); expected outcomes are in
`eval/expected.md`. Bare `mod_d` needed an added caller contract — see the
note below.

Results varied between rounds (LLM nondeterminism across runs); each round
is recorded as run, not as ground truth.

## Round 1 (12:30–13:03)

| Module | Run | Finding |
|---|---|---|
| mod_a | 20261227-123012-55f345 | confirmed: effect_at_most_once, crash_preserves_exactly_once |
| mod_b | 20261227-123406-d31c3a | none |
| mod_c | 20261227-124222-854be8 | none |
| mod_d | 20261227-124831-dae474 | confirmed: confirmed_implies_peer_acked, confirmation_requires_receipt |
| mod_e | 20261227-125506-8f6c91 | none |
| mod_f | 20261227-130333-50042f | confirmed: at_most_once_delivery |

## Round 2 (13:55–14:47)

| Module | Run | Finding |
|---|---|---|
| mod_a | 20261227-135554-d8e7c5 | confirmed: at_most_once_effect |
| mod_b | 20261227-141440-121ba8 | none |
| mod_c | 20261227-142023-48a3a6 | confirmed: transmission_bound |
| mod_d | 20261227-142614-837455 | confirmed: confirmed_implies_peer_acked |
| mod_e | 20261227-143445-52358f | none |
| mod_f | 20261227-144716-644349 | spec stage failed: LLM request timed out after 1800 s |

## Round 3 (16:48–16:57)

| Module | Run | Finding |
|---|---|---|
| mod_d | 20261227-164818-6491e3 | confirmed: confirmed_implies_peer_acked |
| mod_f | 20261227-165140-8e2d1a | confirmed: at_most_once_delivery |
| req/mod_d.py (caller contract added) | 20261227-165759-e5b9c6 | confirmed: confirmed_implies_peer_acked, arbitrary_ack_delay_tolerated; ack_slot_provenance passed |

## mod_d needed an added caller contract

The bare mod_d docstring states only the requirement: "A message is reported
as confirmed only if the peer acknowledged that message." It did not state
what the caller guarantees about `on_ack` — that it is only called with a
slot previously returned by `peer_receive`, and that acks may be delayed
arbitrarily. Without that contract the analysis has to guess environment
behavior (ack provenance and timing).

The contract was added (`C:\dev\exam\mod_d_req.txt`; the
`C:\dev\exam\req\mod_d.py` docstring):

> on_ack(slot) is only called with a slot previously returned by
> peer_receive. Acks may be delayed arbitrarily.

Both statements are caller/environment assumptions. Per the prompt rule
added 2026-12-27, they must be used as **action guards** (constraining when
`on_ack` may fire) and listed in the report's assumptions — never checked
as invariants. In run 20261227-165759-e5b9c6 one of them was checked as an
invariant (`arbitrary_ack_delay_tolerated`): exactly the anti-pattern the
rule forbids. An invariant states a property the code must guarantee, not a
property the caller or environment promises.

## fix/spec-pitfalls: live-eval status (André, 2026-12-28)

- Last live round: mod_a, mod_d (with the caller contract) and mod_f
  confirmed; mod_c unconfirmed because the spec changed MAX_TRANSMISSIONS
  from 3 to 2.
- The fix in 93e162c (case/underscore-insensitive constant comparison) has
  not been run against the live model.
- A renamed constant (for example Limit) is still not detected (by design:
  bounds under a genuinely different name stay free).
- mod_b and mod_e have not been run since the repro redesign.

## Standing instruction (André, 2026-12-27)

**Do not tune anything further against eval/set1.** The rules derived from
these runs are general (prompt rules, README caller-contract guidance);
set1 results are recorded here as evidence, not as a tuning target.