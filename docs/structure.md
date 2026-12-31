# Changing the structure

You change the structure of a database with commands, in the same requests as everything else. They follow the same rule: everything in one request happens, or none of it does.

**For now, a change that has to read every row only works on an empty table.** That goes for adding an index, a unique rule or a check, for making a field required, and making a table a link. On a table that has rows, it's refused with `change_needs_every_row`. So plan your indexes and rules before you add data.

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
This only works on a table with no rows, because they'd have nothing in the new field. Give it a default, or make it optional.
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

## The commands

| Command | On a table with rows |
| --- | --- |
| `create table T (…)` | |
| `drop table T` | Needs `with data` |
| `alter table T rename to U` | Yes |
| `alter table T add column f …` | Yes, if it's `optional` or has a `default`, and has no `unique` or `check` |
| `alter table T drop column f` | Yes, if no row has anything in it. Otherwise it needs `with data`. |
| `alter table T rename column f to g` | Yes |
| `alter table T alter column f set default …`, `drop default` | Yes. Only new rows get it. |
| `alter table T alter column f set optional` | Yes |
| `alter table T alter column f drop optional` | Not yet |
| `alter table T alter column f type …` | Not yet, unless it only adds choices at the end of an `enum`, or another table to a reference that already has several |
| `alter table T alter column f set on delete …` | Yes |
| `alter table T alter column f set inverse g`, `drop inverse` | Yes |
| `alter table T alter column f add value 'x'`, `rename value 'x' to 'y'` | Yes |
| `alter table T alter column f drop value 'x'` | Not yet |
| `alter table T add unique (a, b)`, `add check (…)` | Not yet |
| `alter table T drop unique (a, b)`, `drop check (…)`, `drop constraint r` | Yes. The last is for a rule with a name, as in `constraint r check (…)`. |
| `alter table T add from a to b`, `drop from a to b`, and the same with `between` | Not yet |
| `alter table T set inverse g`, `drop inverse`, for a link that goes both ways | Yes |
| `create index on T (a, b desc)` | Not yet |
| `create index quick on T (a)` | Not yet. This one has a name. |
| `drop index on T (a, b desc)`, `drop index quick` | Yes |
| `alter type E rename to F` | Yes |
| `alter type E add value 'x'`, `rename value 'x' to 'y'` | Yes |
| `alter type E drop value 'x'` | Not yet, if a table that uses the type has rows |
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
