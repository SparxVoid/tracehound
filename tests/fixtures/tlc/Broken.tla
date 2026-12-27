---- MODULE Broken ----
EXTENDS Integers
VARIABLE x
Init == x = 0
Next == x' = y + 1
Spec == Init /\ [][Next]_x
Inv == x >= 0
====
