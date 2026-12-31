# What it doesn't do

Hemolith is made for everyday reading and writing in apps, and for following links. This page says what isn't there, so you can find out before you start.

> There's no release yet. A newer version doesn't have to open an older one's files, and there's no export yet to move the data with. Don't keep anything in Hemolith that you can't lose.

<!-- data: shipments -->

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
