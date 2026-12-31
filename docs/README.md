# The Hemolith guide

Hemolith is a database server where tables and graphs are the same data. A shipment is a row with a cost. It's also the link between two warehouses. Change it one way and both see the change.

You talk to it over HTTP, in one query language for both.

> **Hemolith is new, and there's no release yet.** The way it keeps files on the disk can change from one version to the next, and a newer version doesn't have to open an older one's files. [An export](server.md#an-export) moves your data to it.
>
> **Never keep your only copy of anything in it.** It has [known faults](differences.md#known-faults), and the worst can lose a whole database if its disk keeps failing.

<!-- data: shipments -->

One question about rows. What has Sydney sent, and what did it cost?

```sql
select number, destination.name, cost
from Shipment
where origin.name = 'Sydney'
order by number
```

| number | name | cost |
| --- | --- | --- |
| 1 | Melbourne | 500 |
| 2 | Melbourne | 500 |
| 3 | Brisbane | 700 |

And one about the graph, from the same rows. What's the cheapest way from Sydney to Adelaide?

```sql
select list(name from nodes) as places, list(number from edges) as shipments, sum(cost from edges) as cost
from cheapest(Shipment, cost)
where start.name = 'Sydney' and end.name = 'Adelaide'
order by first.number
```

| places | shipments | cost |
| --- | --- | --- |
| ["Sydney", "Melbourne", "Adelaide"] | [1, 4] | 1600 |
| ["Sydney", "Melbourne", "Adelaide"] | [2, 4] | 1600 |

## Where to go

| Page | What's in it |
| --- | --- |
| [Start here](start.md) | Build it, set it up, and go through the shipments example. |
| [The whole language on one page](language.md) | For someone who's written queries before, or an AI that's about to write one |
| [Tables and links](tables.md) | Field types, references, links, and the rules a table can have |
| [Asking questions](queries.md) | Filters, totals, related rows and routes |
| [Changing data](changes.md) | Adding, changing and deleting, and sending a change again safely |
| [Changing the structure](structure.md) | What you can change about a table after it's made |
| [Users and roles](users.md) | Who can log in, and what they can do |
| [The command-line tool](tool.md) | Sending requests by hand or from a script |
| [The HTTP interface](http.md) | Requests, answers, types and limits, for writing a client |
| [Error codes](errors.md) | Every code, and what to do about it |
| [Running a server](server.md) | Settings, memory, disks, crashes, backups, and other computers |
| [What it doesn't do](differences.md) | What's missing, and what's different from Postgres and Neo4j |

There's also [a client library for Blood](../hemolith/client/README.md).

To work on Hemolith's own code, start with [the map](../hemolith/README.md).

## About the examples

A block like the ones above is the text of a request, and the table under it is the answer. The examples on a page go in order, and each one sees what the ones before it changed.

[Start here](start.md) and [the command-line tool](tool.md) make their own small databases. [Tables and links](tables.md) builds one from nothing. The other pages use a bigger one, with five warehouses, six shipments and three inspections. To try those yourself:

1. Make a new database for the page, so that one page's changes don't get in another's way.
2. Send it the text of [shipments.txt](checks/shipments.txt). It's in parts, with `---` between them. Send every part, each as a request of its own.

`docs/checks/guide.py` runs them against a real server, and compares the answers with what's on the page. It skips a few, such as the ones that need another computer.
