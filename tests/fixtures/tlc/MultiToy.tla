---- MODULE MultiToy ----
EXTENDS Integers
VARIABLE x, y
Init == /\ x = 0
        /\ y = 0
Step == /\ x' = IF x < 3 THEN x + 1 ELSE x
        /\ y' = y
Spec == Init /\ [][Step]_<<x, y>>
Inv == x + y <= 2
====
