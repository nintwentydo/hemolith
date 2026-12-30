# Hemolith

Hemolith is a relational and graph database server being designed in
[Blood](https://blood-lang.org/). There is no runnable server yet.

It's an experiment. Blood is new and changes a lot, and part of the point is to
see how far it gets. Expect things to break.

Imagine a shipment from one warehouse to another. The shipment is both a row
with a cost and an edge between the warehouses. You can total shipping costs
by warehouse or follow shipments to trace a delivery. Correct a cost either
way and both queries see the same correction.

The goal is one readable query language and one ACID transaction across
tables and graphs. It's meant for everyday app reads and writes and for
following links. Big analytical queries should work, but it won't be tuned for
them.

Hemolith is [MIT licensed](LICENSE).
