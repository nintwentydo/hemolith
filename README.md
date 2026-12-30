# Hemolith

Hemolith is a relational and graph database server being designed in
[Blood](https://blood-lang.org/). There is no runnable server yet.

Imagine a shipment from one warehouse to another. The shipment is both a row
with a cost and an edge between the warehouses. You can total shipping costs
by warehouse or follow shipments to trace a delivery. Correct a cost either
way and both queries see the same correction.

The goal is one readable query language and one ACID transaction across
tables and graphs. We plan to measure performance separately for short
requests, mixed reads and writes, and large joins and graph searches.

Hemolith is [MIT licensed](LICENSE).
