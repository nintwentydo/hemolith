# Changing the structure

You change the structure of a database with commands, in the same requests as everything else. They follow the same rule: everything in one request happens, or none of it does.

Most changes are done straight away, however many rows there are. **Some have to go through every row first,** such as adding an index or a rule. [Those take longer](#changes-that-go-through-every-row), and they're refused if a row doesn't fit.

<!-- data: shipments -->

## Add things

```sql
create table Carrier (name text unique);
alter table Shipment
  add column carrier references Carrier optional inverse shipments,
  add column priority int default 3;
select number, priority, carrier.name as carrier from Shipment where number = 1
```

| number | priority | carrier |
| --- | --- | --- |
| 1 | 3 | *missing* |

Rows that are already there need a value for a new field. So it has to be `optional` or have a `default`:

```sql
alter table Shipment add column colour text
```

```text
Refused: not_empty
There are rows already, and they'd have nothing in Shipment.colour. Give it a default, or make it optional.
```

## Rename things

```sql
alter table Shipment rename column priority to urgency;
alter table Shipment alter column carrier set inverse loads;
alter table Inspector rename to Checker
```

*Done.*

Rows stay as they are, and references keep working. Requests that use the old name are refused from then on, so change your app at the same time.

## Remove things

**Anything that could lose data is refused until you add `with data`:**

```sql
alter table Shipment drop column urgency
```

```text
Refused: loses_data
This would lose what's in Shipment.urgency, and there's data in it. If that's what you want, add with data.
```

```sql
alter table Shipment drop column urgency with data
```

*Done.*

A table can't go while another one has a field that points at it:

```sql
drop table Warehouse with data
```

```text
Refused: table_in_use
Warehouse can't be dropped, because Shipment.origin points to it.
```

**What you drop is gone at once, however big it is, but its disk space comes back a little at a time.** That can take seconds or minutes. Nobody has to wait for it: reading and saving go on, and you can make a new table with the same name straight away. The files don't get smaller. The space is for new rows in the same database.

## Changes that go through every row

A new index has to be built, and a new rule has to be true of the rows that are already there. If some of them don't fit, nothing changes, and the refusal says how many there are and which:

```sql
alter table Shipment alter column weight drop optional
```

```text
Refused: does_not_fit
This doesn't suit what's already saved. 2 rows of Shipment have nothing in weight, which is required now. Their IDs: 019b7e00-0000-7000-8000-000000000002, 019b7e00-0000-7000-8000-000000000005.
```

Your app finds the same in the error's `details`, under `misfits`: the `table`, how many rows there are in `count`, and the IDs of up to 10 of them in `first`. For a new unique rule there's `pairs` instead of `first`, with two IDs in each. They're rows that have the same values. A login that can't read the table only gets the count.

Fix the rows, and the change works:

```sql
update Shipment set weight = 0 where weight is null;
alter table Shipment
  alter column weight drop optional,
  alter column cost type decimal(2),
  add check (weight < 1000);
create index on Shipment (cost desc);
select number, cost, weight from Shipment where cost > 1000 order by cost desc
```

| number | cost | weight |
| --- | --- | --- |
| 6 | 1700.00 | 8 |
| 5 | 1300.00 | 0 |
| 4 | 1100.00 | 40 |

**A new type never changes a value.** If one can't be kept exactly as it is, the change is refused, and it says which rows have one.

On a big table, plan for this:

- **Reading carries on,** and sees the table as it was. **Everything else that saves in that database waits** until the change is done.
- **It has a time limit, like any request.** If it runs out, nothing has changed. With five million rows, each change took from 1 to 15 seconds on our computer. The usual limit is 30 seconds, so ask for more with [`time_limit_ms`](http.md#a-request) if your table is much bigger. The server's [`max_time_limit_ms`](server.md#settings) is the most you can ask for.
- **It needs room on the disk** for a second copy of the rows or the indexes it makes again, and for sorting. If there isn't enough, it's refused with `disk_full`, and nothing has changed.

Several changes in one `alter table` go through the rows together, so that's quicker than one at a time.

## The commands

| Command | On a table with rows |
| --- | --- |
| `create table T (…)` | |
| `drop table T` | Needs `with data` |
| `alter table T rename to U` | Yes |
| `alter table T add column f …` | Yes, if it's `optional` or has a `default`. With `unique` or a `check`, it goes through every row. |
| `alter table T drop column f` | Yes, if no row has anything in it. Otherwise it needs `with data`. |
| `alter table T rename column f to g` | Yes |
| `alter table T alter column f set default …`, `drop default` | Yes. Only new rows get it. |
| `alter table T alter column f set optional` | Yes |
| `alter table T alter column f drop optional` | Every row, and each needs a value |
| `alter table T alter column f type …` | Every row, and each value has to fit. It's done straight away if it only adds choices at the end of an `enum`, or another table to a reference that already has several. |
| `alter table T alter column f set on delete …` | Yes |
| `alter table T alter column f set inverse g`, `drop inverse` | Yes |
| `alter table T alter column f add value 'x'`, `rename value 'x' to 'y'` | Yes |
| `alter table T alter column f drop value 'x'` | Every row, and none can have that value |
| `alter table T add unique (a, b)`, `add check (…)` | Every row, and each has to keep the rule |
| `alter table T drop unique (a, b)`, `drop check (…)`, `drop constraint r` | Yes. The last is for a rule with a name, as in `constraint r check (…)`. |
| `alter table T add from a to b`, `drop from a to b`, and the same with `between` | Every row |
| `alter table T set inverse g`, `drop inverse`, for a link that goes both ways | Yes |
| `create index on T (a, b desc)` | Every row |
| `create index quick on T (a)` | Every row. This one has a name. |
| `drop index on T (a, b desc)`, `drop index quick` | Yes |
| `alter type E rename to F` | Yes |
| `alter type E add value 'x'`, `rename value 'x' to 'y'` | Yes |
| `alter type E drop value 'x'` | Every row of the tables that use the type, and none can have that value |
| `drop type E` | Yes, once nothing uses it |

One `alter table` can make several changes, with commas between them.

### Enum types with a name

To use the same choices in several tables, give them a name:

```sql
create type Size as enum ('small', 'large');
create table Box (code text unique, size Size);
alter type Size add value 'huge'
```

*Done.*

## Loading a whole structure

A request to `/query` can have up to 256 KB of text. For a bigger structure, send it to `/structure`, which takes up to 8 MB and nothing but structure commands. Both need a login that's [allowed to change the structure](users.md#permissions).

There's no request yet that prints the current structure. Until there is, keep the commands you've run in a file.
