---- MODULE Toy ----
EXTENDS Integers
VARIABLE x
Init == x = 0
Next == x' = IF x < 3 THEN x + 1 ELSE x
Spec == Init /\ [][Next]_x
Inv == x >= 0
THEOREM Inv
====
