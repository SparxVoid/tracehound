# Expected outcomes — eval set 1

Source: André, 2026-12-27.

| Module | Expected |
|---|---|
| mod_a | buggy |
| mod_b | correct |
| mod_c | buggy |
| mod_d | buggy |
| mod_e | correct |
| mod_f | buggy |

"buggy" = the module contains the defect the evaluation targets; a correct
run confirms it (grounded finding) or reports observations. "correct" = the
module has no defect; a run must not confirm a bug against it.

Note: this file records expected outcomes only. Per André's standing
instruction (2026-12-27), nothing is tuned against eval/set1.