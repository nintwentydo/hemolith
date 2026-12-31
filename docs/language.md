# The whole language on one page

Read this before you write a query. [Asking questions](queries.md) and [changing data](changes.md) explain the same things slowly.

<!-- data: shipments -->
<!-- not run: a summary of the tables -->
```text
Warehouse   name text unique · departures: many Shipment · arrivals: many Shipment
Shipment    number int unique · origin: one Warehouse · destination: one Warehouse
            cost int check (cost >= 0) · weight int optional · inspections: many Inspection · links from origin to destination
Inspection  number int unique · inspector: one Inspector · shipment: one Shipment
Inspector   name text unique · inspections: many Inspection
```

**Is it one row or many?** Follow **one** row with a dot, as in `origin.name` or `shipment.origin.name`. Never put a dot after **many** rows, such as `departures`. Put them inside `count`, `exists`, `sum`, `min`, `max`, `avg` or `list`.

## Reading

```sql
select destination.name, count(*) as shipments, sum(cost) as total
from Shipment
where origin.name = 'Sydney' and cost < 1000
group by destination
having sum(cost) > 100
order by total desc, name
limit 10 offset 0
```

| name | shipments | total |
| --- | --- | --- |
| Melbourne | 2 | 1000 |
| Brisbane | 1 | 700 |

- Keep the clauses in that order. Only `select` and `from` are needed. `select distinct` drops repeats.
- A column is called by its last name, so `destination.name` is `name`. If two would share a name, use `as`. Only `order by` can use a column's new name.
- `group by` takes a field, a row, or something worked out for each row, such as `count(departures)` or `cost > 500`.
- You can't select a whole row. Select its fields, or `origin.id` for its ID.
- Compare with `=`, `!=`, `<`, `<=`, `>`, `>=`. Join conditions with `and`, `or`, `not` and brackets. An `enum` sorts in the order its values were declared.
- Text, dates and times go in single quotes: `'2026-12-31'`, `'09:30:00'`, `'2026-12-31T09:30:00Z'`. If nothing else shows the type, write it in front: `date '2026-12-31'`.
- `$name` is a value sent beside the query. Table and field names have to match exactly, capitals too.
- A value can only be missing if its field, or a reference on the way to it, is `optional`. Test with `is null` or `is not null`, never `= null`. A missing value matches no comparison, not even inside `not (…)`, and sorts last. A sum skips missing values, and is missing if all of them are. With no rows, `count` and `sum` are 0, and `min`, `max` and `avg` are missing.

## Related rows

Inside the brackets, names belong to the many rows. You still get one row for each warehouse.

```sql
select name,
  count(departures where weight > 10) as heavy,
  sum(cost from departures) as cost,
  list(number from departures where cost > 0 order by number limit 2) as first_two
from Warehouse
where exists(departures where destination.name = 'Melbourne') or not exists(arrivals)
order by name
```

| name | heavy | cost | first_two |
| --- | --- | --- | --- |
| Perth | 0 | 0 | [] |
| Sydney | 2 | 1700 | [1, 2] |

- Two conditions about the same related row go in one `exists`. Brackets can go inside brackets: `exists(departures where count(inspections) > 1)`.
- To list each value once, in order: `list(distinct destination.name from departures order by destination.name)`.
- Any table can go in the brackets. Name the outer row to compare with it: `from Shipment as s where exists(Shipment where origin = s.destination)`. For the whole row, compare with `s`.
- `one(Warehouse where name = 'Perth')` is a single row, and a dot can follow it. The request is always refused unless exactly one matches, even if the rest of the statement finds no rows.
- **`sum(shipment.cost)` from `Inspection` is refused,** because two inspections can share a shipment. Start from the table you're adding up: `select sum(cost) from Shipment where exists(inspections)`. If you do want every repeat, write `sum(all shipment.cost)`, or `sum(all shipment.cost from inspections)` for each `Inspector`.

## Routes

A table with `from origin to destination` is a link. If both ends are in the same table, put one of these after `from`. If they aren't, only `paths` with 1 works, and it has no `nodes`.

<!-- list: routes -->
| Source | One row for each |
| --- | --- |
| `paths(Shipment, 2)` | route of exactly 2 links |
| `reachable(Shipment)` | pair of places with a route between them, once. `hops` is the fewest links it takes. |
| `shortest(Shipment)` | route with the fewest links for its pair, ties included |
| `cheapest(Shipment, cost)` | route with the lowest total cost for its pair, ties included |

All have `start`, `end` and `hops` (how many links). All but `reachable` also have many `nodes` (places) and many `edges` (links), both in travel order, and one `first` and one `last` link.

```sql
select list(name from nodes) as places, list(number from edges) as shipments, sum(cost from edges) as cost
from cheapest(Shipment, cost)
where start.name = 'Brisbane' and end.name = 'Melbourne'
order by first.number, last.number
```

| places | shipments | cost |
| --- | --- | --- |
| ["Brisbane", "Adelaide", "Sydney", "Melbourne"] | [5, 6, 1] | 3500 |
| ["Brisbane", "Adelaide", "Sydney", "Melbourne"] | [5, 6, 2] | 3500 |

- A route never uses a link twice, but it can come back to its start. Add `start != end` to the `where` to leave that out, if both ends are in the same table.
- `cheapest` needs a required `int` with a check such as `cost >= 0`.
- `where` picks from the finished routes. It can't take links away before the search.
- **A link that goes both ways** is declared as `between a and b inverse friends`. Use `friends` like any other many rows. You can't read `a` or `b`. To delete one, get its ID with `select first.id from paths(Knows, 1) where start.name = … and end.name = …`, then `delete one from Knows where id = $id`.

## Changing

```sql
-- $number = 7
insert into Shipment set
  number = $number,
  origin = one(Warehouse where name = 'Perth'),
  destination = one(Warehouse where name = 'Sydney'),
  cost = 2100;
update one Shipment set cost = cost + 50 where number = $number;
delete one from Inspection where number = 12;
select count(*) as shipments, sum(cost) as total from Shipment
```

*3 rows changed.*

| shipments | total |
| --- | --- |
| 7 | 7950 |

- A field you leave out of an `insert` gets its default. Without one, an optional field is missing, and any other is refused. `set weight = null` makes it missing again.
- **Separate statements with `;`. They all happen, or none do.** Each sees what the ones before it did. If the last is a `select`, you get its rows.
- `one` after `update` or `delete` refuses the request unless exactly one row matches. Without it, every match changes, and no match is fine.
- `update` and `delete` need a `where`. Write `where true` for every row. They can't name their table with `as`. An `update` works out every new value from the old ones.
- To act only if something is true, put it in the `where` and use `one`: `update one Product set stock = stock - 1 where name = $name and stock > 0`.

**An answer can get lost after a change is saved.** So send a new UUIDv7 with each change, as `write_id` beside the query. Send a new name with every request too, in a `Hemolith-Request` header. An answer without that name isn't yours, so take it as no answer. If you don't hear back, send exactly the same request to the same database with the same ID within a day, and it won't happen twice. See [if you don't hear back](changes.md#if-you-dont-hear-back).

## What isn't there

- No `join`, `union`, `with`, `case`, `select *`, or `select` inside a `select`.
- No `like`, `in` or `between` for values. Write `(status = 'open' or status = 'paid')`.
- No functions for text, dates or rounding. `now()` is only for `default now()` in a table, so send the time as a parameter. You can't add or subtract times.
- No `coalesce` and no `over (…)`. Do those in your app.
- `paths` and the others only go in the main `from`, never inside brackets.
- **An `int` or a `decimal` is never rounded.** `1 / 3` and most uses of `avg` are refused, because the answer never ends. Ask for `sum(weight)` and `count(weight)`, and divide in your app, unless the count is 0. A `float` is rounded, and can't be mixed with an `int` or `decimal` field in one sum.
