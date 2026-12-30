---- MODULE TerminalViolating ----
EXTENDS Integers
VARIABLE phase
Init == phase = "running"
Next ==
    /\ phase = "running"
    /\ phase' = "done"
Spec == Init /\ [][Next]_phase
Inv == phase = "running"
====