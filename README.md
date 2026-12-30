# Hemolith

Hemolith is a relational and graph database server being designed in
[Blood](https://blood-lang.org/). There is no runnable server yet.

Blood is a new language, and Hemolith is a go at building the best database we
can with it.

Imagine a shipment from one warehouse to another. The shipment is both a row
with a cost and an edge between the warehouses. You can total shipping costs
by warehouse or follow shipments to trace a delivery. Correct a cost either
way and both queries see the same correction.

The goal is one readable query language and one ACID transaction across
tables and graphs. It's meant for everyday app reads and writes and for
following links. Big analytical queries should work, but it won't be tuned for
them.

Hemolith is [MIT licensed](LICENSE).
