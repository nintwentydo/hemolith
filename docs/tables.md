# Tables and links

Everything in Hemolith is a table. You declare each table and its fields first, and anything you haven't declared is refused. A table can also say that it's a link between two rows, and then you can follow it like a graph.

This page builds up a small set of tables, one piece at a time. To change a table later, see [changing the structure](structure.md).

## A table

```sql
create table Carrier (
  name text unique,
  phone text optional
)
```

*Done.*

- **A field is required unless you say `optional`.** An optional field can have no value, which is called missing.
- `unique` stops two rows from having the same value. Rows where it's missing don't clash.
- Names of tables and fields have to match exactly, capitals too. A name starts with a letter or `_`, then has letters, digits or `_`, and can be up to 63 letters long.

<!-- list: reserved-words -->
Nothing can be called by one of these words: `select`, `from`, `where`, `having`, `and`, `or`, `not`, `is`, `null`, `true`, `false`, `as`, `distinct`, `all`, `between`, `unique`, `check`, `constraint`, `references`.

## Field types

<!-- list: types -->
| Type | What it holds | How to write one in a query |
| --- | --- | --- |
| `text` | Text of up to 1 MB | `'Sydney'`, and `'O''Brien'` for a quote inside |
| `boolean` | True or false | `true` |
| `int` | A whole number, up to about 9.2 quintillion either way | `500` |
| `decimal(2)` | An exact number with that many places, from 0 to 28. There's always room for 28 digits in all. Use it for money. | `12.50` |
| `float` | An approximate number, for measurements | `1e3` or `0.5` |
| `date` | A day | `'2026-12-31'` |
| `time` | A time on the clock, down to a microsecond | `'09:30:00'` |
| `timestamp` | An exact moment. It needs a time zone, and is saved as UTC. | `'2026-12-31T09:30:00+11:00'` |
| `enum('new', 'sent')` | One of the choices you list. They sort in the order you list them. | `'sent'` |
| `bytes` | Raw bytes, written in hex | `'00ff'` |
| `vector(384)` | A list of that many numbers, to [find the nearest ones](#vectors) | `'[0.1, -2, 3e-5]'` |
| `json` | JSON, apart from a `null` by itself. You can save it and read it back, but not search or sort by what's in it. A name that's there twice, or a number with too many digits, is refused. | `'{"a": 1}'` |

**Hemolith never rounds an exact number to make it fit.** It refuses the value. Only a `float` rounds: it keeps about 15 digits.

```sql
create table Parcel (
  code text unique,
  fee decimal(2) default 0.00,
  status enum('new', 'sent', 'arrived') default 'new',
  made timestamp default now(),
  carrier references Carrier optional on delete set null inverse parcels
);
insert into Carrier set name = 'Southern Freight';
insert into Parcel set code = 'P1', fee = 12.5, carrier = one(Carrier where name = 'Southern Freight');
select code, fee, status, carrier.name as carrier from Parcel
```

*2 rows changed.*

| code | fee | status | carrier |
| --- | --- | --- | --- |
| P1 | 12.50 | new | Southern Freight |

```sql
insert into Parcel set code = 'P2', fee = 1.255
```

```text
Refused: bad_value
1.255 doesn't fit Parcel.fee, which is a decimal(2). Hemolith doesn't round.
```

- `default` gives a value to rows that don't set one. For a timestamp it can be `now()`, which is the moment of the request.
- There's no type for a length of time, and none for a list. Use a number of seconds, and another table.
- For something at a local time in the future, such as 9 am in Melbourne next March, keep a date, a time and the name of the zone in three fields. The rules for that zone can change before then.

### Vectors

Some programs turn a text or a picture into a list of numbers, so that things that are alike get numbers that are close. Save each list in a `vector`, and `distance` finds the nearest:

```sql
create table Photo (name text unique, looks vector(3) optional);
insert into Photo set name = 'harbour', looks = '[0.9, 0.1, 0]';
insert into Photo set name = 'beach', looks = '[0.8, 0.3, 0.1]';
insert into Photo set name = 'forest', looks = '[0, 0.2, 0.9]';
select name from Photo where looks is not null order by distance(looks, '[1, 0, 0]') limit 2
```

*3 rows changed.*

| name |
| --- |
| harbour |
| beach |

- **Say how many numbers each one has,** from 1 to 16,000. A list with more or fewer is refused.
- **Write a vector as text**, in quotes or [as a parameter](http.md#values).
- **You can't get one back yet.** A query that shows a vector is refused with `not_supported`. If you need the numbers again, save them in a `json` field too.
- `vector(3)` compares directions, by cosine. If your numbers need another way, write `vector(3, euclidean)` or `vector(3, dot)`. You can't change it later.
- Each number is a 32-bit float, so it keeps about 7 digits.
- It works out the distance for every row that `where` lets through. There's no index that makes this quicker.

## Every row has an ID

You don't declare it. Every row has a field called `id`, which never changes. The table never uses it again, even after the row is gone. It's a UUIDv7, so it also shows roughly when it was made.

Hemolith makes the ID unless you set it yourself in an `insert`. Making it in your app is handy when you need to know it before you've saved the row.

You won't often need to see one. Rows point at each other by ID, but you find them by their own fields, as in `one(Carrier where name = 'Southern Freight')`.

## References

A field can point at a row of another table. `Parcel.carrier` above does. The row it points at has to be there, and Hemolith looks after that for as long as both rows exist.

**`inverse parcels` gives the way back a name.** A carrier now has `parcels`, which is every parcel that points at it. Nothing is saved twice.

```sql
select name, count(parcels) as parcels from Carrier
```

| name | parcels |
| --- | --- |
| Southern Freight | 1 |

### What happens on a delete

Each reference says what to do when the row it points at is deleted:

| Rule | What happens to the row with the reference |
| --- | --- |
| `on delete restrict` | The delete is refused while the row is there. You get this one if you don't say. |
| `on delete cascade` | It's deleted too. |
| `on delete set null` | It stays, and the reference becomes missing. The field has to be `optional`. |

`Parcel.carrier` says `set null`, so a carrier can go and its parcels stay:

```sql
delete one from Carrier where name = 'Southern Freight';
select code, carrier.name as carrier from Parcel
```

*1 row changed.*

| code | carrier |
| --- | --- |
| P1 | *missing* |

A reference with a missing value gives a missing value through the dot, too.

### Pointing at several tables

A reference can name more than one table. A note can be about a carrier or a parcel:

```sql
create table Note (
  body text,
  about references Carrier | Parcel on delete cascade inverse notes
);
insert into Note set body = 'Fragile', about = one(Parcel where code = 'P1');
select code, list(body from notes) as notes from Parcel
```

*1 row changed.*

| code | notes |
| --- | --- |
| P1 | ["Fragile"] |

After a reference like that, only `id` works for now. It gives the table and the ID together:

```sql
select body, about.id from Note
```

| body | id |
| --- | --- |
| Fragile | {"table": "Parcel", "id": "019b7e00-0000-7000-8000-000000000002"} |

Your ID will be another one. `about.code` is refused, because `about` could be a carrier. To read the rest of the row, ask from the other side, as above.

## A table as a link

Give a table two references, and say which way it goes:

```sql
create table Warehouse (name text unique);
create table Shipment (
  number int unique,
  origin references Warehouse inverse departures,
  destination references Warehouse inverse arrivals,
  cost int check (cost >= 0),
  carrier references Carrier optional on delete set null,
  from origin to destination
)
```

*Done.*

**It's still an ordinary table.** It has its own fields and rules, other tables can point at it, and it can point at more than the two ends. The last line only says which pair to follow in `paths`, `reachable`, `shortest` and `cheapest`. See [routes](queries.md#routes).

Both ends have to be required, and each names one table. A table can have one pair of ends.

To find the cheapest route, the cost has to be a required `int` with a check that keeps it at zero or more. Write the check as plainly as it is here, or Hemolith can't tell.

### Links that go both ways

A road from Sydney to Melbourne is also a road from Melbourne to Sydney. Say `between` where a one-way link says `from`:

```sql
create table Road (
  a references Warehouse,
  b references Warehouse,
  km int check (km > 0),
  between a and b inverse neighbours,
  unique (a, b)
);
insert into Warehouse set name = 'Sydney';
insert into Warehouse set name = 'Melbourne';
insert into Warehouse set name = 'Adelaide';
insert into Road set km = 880, a = one(Warehouse where name = 'Sydney'), b = one(Warehouse where name = 'Melbourne');
insert into Road set km = 730, a = one(Warehouse where name = 'Adelaide'), b = one(Warehouse where name = 'Melbourne');
select name, list(name from neighbours order by name) as neighbours from Warehouse order by name
```

*5 rows changed.*

| name | neighbours |
| --- | --- |
| Adelaide | ["Melbourne"] |
| Melbourne | ["Adelaide", "Sydney"] |
| Sydney | ["Melbourne"] |

The road is saved once, and followed from either end. `unique (a, b)` treats both orders as the same pair, so nobody can add it again the other way round.

Both ends point at the same table, and only the pair can have an `inverse`. A unique rule that has one end in it needs the other as well.

You can't read `a` or `b` in a query. If you could, a search on `a` would miss the roads that were saved the other way round. To find one road, and its ID, ask for a route of one step:

```sql
select first.km, first.id
from paths(Road, 1)
where start.name = 'Melbourne' and end.name = 'Sydney'
```

| km | id |
| --- | --- |
| 880 | 019b7e00-0000-7000-8000-000000000001 |

## Rules

| Rule | Where it goes | Example |
| --- | --- | --- |
| Unique | On a field, or on its own line for several fields together | `unique (person, post)` |
| Check | On a field, or on its own line to compare fields | `check (low <= high)` |

- **A check reads one row.** It can't follow a reference or look at other rows. Rules like that belong in your app, inside one request.
- **A check only fails if its answer is false.** With a missing value, a comparison has no answer, so `check (low <= high)` passes when `high` is missing. `check (shop is not null or spare)` still fails if `shop` is missing and `spare` is false.
- Unique rules and references are looked at once, when the request ends. So two rows that point at each other can go in together.

## Indexes

An index can make a search quicker, and never changes an answer. References and unique fields have one already. Add one for other fields that you often search or sort by:

```sql
create index on Shipment (carrier, cost)
```

*Done.*

It works best when the fields you compare with `=` come first, and the one you sort by comes last. `desc` after a field turns its order around. Each index takes space, and is more work for every change to its table.
