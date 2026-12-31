# Hemolith

Hemolith is a relational and graph database server, written in
[Blood](https://blood-lang.org/). It's new, and there's no release yet. You can
build it and try it: [the guide](docs/README.md) shows how.

Don't keep anything in it that you can't lose. A newer version doesn't have to
open the files of an older one.

Blood is a new language, and Hemolith is a go at building the best database we
can with it.

Imagine a shipment from one warehouse to another. The shipment is both a row
with a cost and an edge between the warehouses. You can total shipping costs
by warehouse or follow shipments to trace a delivery. Correct a cost either
way and both queries see the same correction.

There's one readable query language and one ACID transaction across tables and
graphs. [The whole language is on one page](docs/language.md). Hemolith is meant
for everyday app reads and writes and for following links. Big analytical
queries work, but it isn't tuned for them. [What it doesn't do](docs/differences.md)
has the rest.

To work on the code, start with [the map](hemolith/README.md).

Hemolith is [MIT licensed](LICENSE).
