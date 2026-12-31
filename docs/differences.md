# What it doesn't do

Hemolith is made for everyday reading and writing in apps, and for following links. This page says what isn't there, so you can find out before you start.

> There's no release yet. A newer version doesn't have to open an older one's files, and there's no export yet to move the data with. Never keep your only copy of anything in Hemolith.

<!-- data: shipments -->

## Known faults

These are wrong or untried in Hemolith today. The first four are about losing data, so keep a copy of everything somewhere else.

| What can go wrong | What to do |
| --- | --- |
| **A database can be lost for good if its disk keeps failing.** One can also refuse to open ever again if the server is killed again and again while it opens it. | After a disk error, [copy the folder](server.md#backups) to another disk before you start the server again. Keep your last good copy as well. |
| **If the server is killed, and then the end of a database's log files is overwritten, the last changes can be gone and nothing says so.** The same goes if a disk failed, and the server couldn't close a database properly. Then its last line says which one, and it ends with 1. If it ended with 0, this can't happen to any database that was open. | Never change the files in the data folder. |
| **`hemolith setup` can replace files of yours,** if they're in a folder called `users` and have the names `data.new`, `log0` or `log1`. | Give it a new folder. If the first setup is stopped partway, start again with another new one. |
| **Nobody has cut the power to a real computer yet.** Power cuts have only been tried with a pretend disk. | Don't count on it. |
| If a disk stops answering and gives no error, requests that need it wait until it's back, whatever their time limit. If it's the disk with the server's own folder, and that happens while the server starts, no database can be used until then. If a disk stops answering just as a new database on it gets its name, nobody can make or remove databases or change users until it's back. | Check the disk. Then [find out what became of them](changes.md#if-you-dont-hear-back). |
| While a lot is being saved, other changes can wait for minutes. | [Give each request more time](changes.md#adding-a-lot-of-rows), or try [a bigger log](server.md#a-bigger-log). |
| If the server's clock was far ahead and is put right, new changes can get `write_id_too_old` until it catches up. | Check the clocks. Never leave out the `write_id` to get around it. |
| Checking a very big request can take hundreds of MB that `memory_mb` doesn't count. | [Leave room for it](server.md#memory). |
| A route can take many times longer to find if the same request changed something first. | Ask in a request of its own, if it doesn't matter that others can change something in between. |
| A long read goes on after its client has left. | Wait for its time limit, or [stop the server](server.md#the-commands). |
| With more than 32 lists inside each other, you get the wrong code: `broken_answer`, or `reply_too_big` if the request has a `write_id`. | Use fewer lists. Trying again doesn't help. |
| Two `enum` fields with the same choices can't always be compared, if one of them once had a choice taken out of the middle. You get `type_mismatch`. | [Give the choices a name](structure.md#enum-types-with-a-name), and use it for both fields. |

## Not there yet

| What | What to do for now |
| --- | --- |
| Exports, and copying a database while the server runs | [Stop the server and copy its folder](server.md#backups). |
| Adding an index or a rule to a table with rows, and most changes to a field's type there | [Plan them before you add data](structure.md). |
| Printing the structure | Keep your structure commands in a file. |
| Client libraries for other languages than Blood | [Use HTTP](http.md). |
| Searching in text, and comparing vectors | Use something else beside it. |
| Matching part of a text (`like`) | Save what you want to search by in a field of its own. |
| Functions for text, dates and rounding | Do it in your app. To group by day, save the day in a `date` field of its own. |
| Adding and subtracting dates and times | Save the end as well as the start, and compare them. |
| Another value in place of a missing one (`coalesce`) | Select both, and choose in your app. |
| Running totals and ranks (`over`) | Add them up in your app. A rank is one more than the number of rows that come before. |
| Naming the table in an `update` or `delete` with `as`, such as to swap a value between two rows | Read both values, and send them back in one request. Test the old values in each `where`, and use `one`. |
| Reading any field but `id` through a reference that can point at several tables | [Ask from the other side](tables.md#pointing-at-several-tables). |
| Leaving out links before a search for a route | Nothing yet. `where` only picks from the finished routes. |
| Seeing how a query will run (`explain`) | Nothing yet |

## Not planned for the first release

- **More than one computer.** One server runs on one machine. There are no copies that follow along.
- **SQL or Cypher.** There's one language for tables and routes, and it's neither of those.
- **Transactions that stay open over several requests.** A transaction is one request, which can have thousands of steps.
- **Permissions on single rows or fields.** Which person sees which row is up to your app.
- **Big analytical queries.** They work, but nothing is tuned for them.
- **Files.** Keep photos and videos somewhere else, and save where they are. One value can be up to 1 MB.

## If you know Postgres

Much of the language will look familiar. These are the differences that you'll notice first.

| In Postgres | In Hemolith |
| --- | --- |
| `join` | Follow a reference with a dot, or use `exists`, `count`, `sum` and `list` on related rows. |
| `select *` | Name the fields. |
| A column can be empty unless it's `not null`. | A field needs a value unless it's `optional`. |
| `insert into t (a, b) values (1, 2)` | `insert into T set a = 1, b = 2`, one row at a time |
| `serial` or `uuid` keys that you declare | Every row has an `id` without asking. |
| Names in small letters unless quoted | Names match exactly, capitals too. |
| `sum` of no rows is null. | It's 0. |
| `numeric` rounds to fit its scale. | A decimal that doesn't fit is refused. |
| `5 / 2` is `2`. | It's `2.5`, and `1 / 3` is refused. |
| Missing values come first with `desc`. | They always come last. |
| `update t set a = 1` changes every row. | It's refused until you write `where true`. |
| `begin … commit` | Everything in one request, with `;` between |
| `with recursive` | `paths`, `reachable`, `shortest` and `cheapest` |
| Roles can be inside roles. | A user has roles, and a role has permissions. That's all. |

Here's a join with a group, and the same question in Hemolith. How much has each warehouse sent, with zero for the ones that sent nothing?

<!-- not run: this one is SQL -->
```text
select w.name, coalesce(sum(s.cost), 0) as sent
from warehouse w left join shipment s on s.origin = w.id
group by w.id, w.name
order by sent desc, w.name
```

```sql
select name, sum(cost from departures) as sent
from Warehouse
order by sent desc, name
```

| name | sent |
| --- | --- |
| Adelaide | 1700 |
| Sydney | 1700 |
| Brisbane | 1300 |
| Melbourne | 1100 |
| Perth | 0 |

## If you know Neo4j

| In Neo4j | In Hemolith |
| --- | --- |
| Nodes and relationships are two kinds of thing. | Both are tables. A relationship is a row in a table that names its two ends. |
| A relationship joins two nodes. | A row can have as many references as you like, and other rows can point at it. |
| Labels and properties appear when you use them. | You declare tables and fields first. |
| `match (a)-[s:SHIPMENT]->(b)` | `from Shipment`, with `origin` and `destination` |
| `match p = (a)-[:SHIPMENT*2]->(b)` | `from paths(Shipment, 2)` |
| `*1..3`, any number of steps in a range | One number of steps for each `paths`. `reachable` goes any distance. |
| A path can mix kinds of relationship. | A route follows one table. |
| `shortestPath` gives one route. | `shortest` gives every route that ties. For one route, name both places and add `limit 1`. |
| `collect(x)` leaves out nulls. | `list(x from …)` keeps missing values, unless you add `where x is not null`. |
| `detach delete` | The reference says what happens: refuse, delete too, or clear. |

Where do Sydney's shipments go in two steps?

<!-- not run: this one is Cypher -->
```text
match (a:Warehouse {name: 'Sydney'})-[:SHIPMENT*2]->(b:Warehouse)
return distinct b.name
```

```sql
select distinct end.name
from paths(Shipment, 2)
where start.name = 'Sydney'
```

| name |
| --- |
| Adelaide |
