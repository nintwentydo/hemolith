# Asking questions

A question says what one row of the answer stands for, and which values to show about it. Decide that first. Want one row for each shipment? Write `from Shipment`. One for each route? Write `from paths(Shipment, 2)`.

<!-- data: shipments -->

The examples use five warehouses and six shipments. Perth hasn't sent or received anything. [About the examples](README.md#about-the-examples) says how to make the same database.

```sql
select number, origin.name as origin, destination.name as destination, cost, weight
from Shipment
order by number
```

| number | origin | destination | cost | weight |
| --- | --- | --- | --- | --- |
| 1 | Sydney | Melbourne | 500 | 40 |
| 2 | Sydney | Melbourne | 500 | *missing* |
| 3 | Sydney | Brisbane | 700 | 12 |
| 4 | Melbourne | Adelaide | 1100 | 40 |
| 5 | Brisbane | Adelaide | 1300 | *missing* |
| 6 | Adelaide | Sydney | 1700 | 8 |

A shipment can have inspections, each made by an inspector. Shipment 1 has two, shipment 3 has one, and the others have none.

## The parts of a question

They always go in this order. Only `select` and `from` are needed.

<!-- not run: the shape of a question -->
```text
select [distinct] value [as name], …
from Table [as name]
[where condition]
[group by value, …]
[having condition]
[order by value [asc | desc], …]
[limit count] [offset count]
```

- `select distinct` leaves out rows that are the same.
- `as` names a column. Without it, a field goes by its own name, and anything else by its text, such as `sum(cost)`. Two columns can't have the same name.
- Keywords can be in capitals or not. Names of tables and fields have to match exactly.
- `--` starts a comment that runs to the end of the line.

## Following a reference

**A dot follows one row.** Each shipment has one origin, so `origin.name` is one name. Dots can be chained: from an inspection, `shipment.origin.name` works.

You can't select a whole row, only its fields. `origin.id` is a field too.

## Choosing rows

```sql
select number
from Shipment
where origin.name = 'Sydney' and (cost > 600 or weight is null)
order by number
```

| number |
| --- |
| 2 |
| 3 |

Compare with `=`, `!=`, `<`, `<=`, `>` and `>=`. Join conditions with `and`, `or` and `not`. `and` goes before `or`, so use brackets when you mix them.

You can do sums with `+`, `-`, `*` and `/`. With exact numbers (`int` and `decimal`) the answer is exact too, so `5 / 2` is `2.5`. If it never ends, as with `1 / 3`, the request is refused with `inexact`. A `float` is only close to begin with, so its answers are rounded, as in any program.

### Values from people

Never build a query by joining in text that somebody typed. Write `$name` where the value goes, and send the value beside the query, in `parameters`. In these examples, a line at the top shows what's sent:

```sql
-- $from = "Sydney"
-- $most = 600
select number from Shipment
where origin.name = $from and cost <= $most
order by number
```

| number |
| --- |
| 1 |
| 2 |

A parameter is always a value. It can't be the name of a table or a field. [Types in a parameter](http.md#values) shows how to send dates and other types.

## Missing values

Shipments 2 and 5 have no weight. A comparison with a missing value is neither true nor false, so neither of these finds them:

```sql
select number from Shipment where weight > 10 order by number
```

| number |
| --- |
| 1 |
| 3 |
| 4 |

```sql
select number from Shipment where not (weight > 10) order by number
```

| number |
| --- |
| 6 |

Ask for them with `is null`, and for the others with `is not null`:

```sql
select number from Shipment where weight is null order by number
```

| number |
| --- |
| 2 |
| 5 |

`= null` could never be true, so it's refused:

```sql
select number from Shipment where weight = null
```

```text
Refused: null_comparison
A missing value isn't equal to anything, or different from it, so this never matches. Use is null.
```

## Sorting and limits

```sql
select number, cost
from Shipment
order by cost desc, number
limit 3 offset 1
```

| number | cost |
| --- | --- |
| 5 | 1300 |
| 4 | 1100 |
| 3 | 700 |

- **Without `order by`, rows can come in any order,** and it can change from one time to the next.
- Missing values come last, with `asc` and with `desc`.
- Text sorts by character code, so `Z` comes before `a`.
- When you read a page at a time, end the `order by` with something unique. Otherwise a row can turn up on two pages, or on none.

## Totals

| Total | What it gives |
| --- | --- |
| `count(*)` | How many rows |
| `count(weight)` | How many rows have a weight |
| `count(distinct origin)` | How many different origins |
| `sum(cost)` | The sum |
| `min(cost)`, `max(cost)` | The smallest and the largest |
| `avg(cost)` | The average. For exact numbers, only if it can be written exactly. |

```sql
select count(*) as shipments, count(weight) as weighed, sum(weight) as kg
from Shipment
```

| shipments | weighed | kg |
| --- | --- | --- |
| 6 | 4 | 100 |

**A sum skips missing values,** so 100 kg is the weight of four shipments, not six. Compare the two counts when that matters. If every value is missing, the sum is missing too. The sum of no rows at all is 0, and `min`, `max` and `avg` of no rows are missing.

**Most averages of an `int` or a `decimal` are refused,** because Hemolith doesn't round those and most averages never end. Ask for `sum(weight)` and `count(weight)`, and divide in your app. Use the count of that field and not `count(*)`, so that missing values don't pull the average down. If that count is 0, there's no average. A `float` does round, so you can ask for its average.

### In groups

`group by` gives one row for each different value:

```sql
select destination.name, count(*) as shipments, sum(cost) as total
from Shipment
group by destination
having count(*) > 1
order by total desc
```

| name | shipments | total |
| --- | --- | --- |
| Adelaide | 2 | 2400 |
| Melbourne | 2 | 1000 |

- `where` picks rows before they're added up. `having` picks groups after.
- Everything you select has to be a total, or follow from what you group by.
- Group by the reference, not by the name. Two warehouses with the same name would otherwise end up in one group.
- Rows with a missing value make a group of their own.

## Related rows

A warehouse has many departures. **You can't put a dot after many rows,** as in `departures.cost`. Put them inside a function, which turns them into one value for each warehouse:

```sql
select name,
  count(departures) as sent,
  sum(cost from departures) as total,
  exists(departures where cost > 1000) as has_dear_one,
  list(number from departures order by number) as shipments
from Warehouse
order by name
```

| name | sent | total | has_dear_one | shipments |
| --- | --- | --- | --- | --- |
| Adelaide | 1 | 1700 | true | [6] |
| Brisbane | 1 | 1300 | true | [5] |
| Melbourne | 1 | 1100 | true | [4] |
| Perth | 0 | 0 | false | [] |
| Sydney | 3 | 1700 | false | [1, 2, 3] |

These all take related rows in their brackets:

| Function | What it gives |
| --- | --- |
| `count(departures where …)` | How many |
| `exists(departures where …)` | Whether there's at least one |
| `sum(cost from departures where …)`, and `min`, `max`, `avg` | A total |
| `list(number, cost from departures where … order by … limit …)` | A list. With one value in front of `from` it's a plain list, and with more, a list of small lists. |

The `where`, `order by` and `limit` can be left out.

**Inside the brackets, a name belongs to the related rows.** In `exists(inspections where number = 10)`, `number` is the inspection's. Two conditions in one `exists` have to be true of the same row.

### Any table, not only a way back

You can name any table in the brackets. To compare its rows with the row outside, name that one with `as`. Which shipments go to a place that nothing has left?

```sql
select number
from Shipment as s
where not exists(Shipment where origin = s.destination)
```

*No rows.*

Every place that a shipment goes to has sent one too, so there are none.

### One particular row

`one(…)` finds a single row, and you can follow it with a dot. Which shipments cost the same as shipment 2?

```sql
select number
from Shipment
where cost = one(Shipment where number = 2).cost and number != 2
```

| number |
| --- |
| 1 |

If it doesn't find exactly one row, the request is refused with `not_one`.

### Adding up the right thing

How much did the inspected shipments cost? Shipment 1 cost 500 and has two inspections. Shipment 3 cost 700 and has one. So the answer is 1,200:

```sql
select sum(cost) as total from Shipment where exists(inspections)
```

| total |
| --- |
| 1200 |

Starting from the inspections would add shipment 1 twice. Hemolith stops you:

```sql
select sum(shipment.cost) from Inspection
```

```text
Refused: repeats
'shipment.cost' belongs to another row, which could be added more than once. Start from that row's table, or say sum(all …) to add it every time.
```

**Start from the table whose field you're adding up,** and use `exists` to pick its rows. If you do want to add it every time, write `sum(all shipment.cost)`.

## Routes

A table that [is a link](tables.md#a-table-as-a-link) can be followed for any number of steps, if both its ends are in the same table. A shipment goes from one warehouse to another, so it can. An inspection goes from an inspector to a shipment, so only `paths(Inspection, 1)` works. That one has no `nodes`, and you can't compare `start` with `end`.

Put one of these after `from`:

| Source | One row for each |
| --- | --- |
| `paths(Shipment, 2)` | Route of exactly 2 shipments |
| `reachable(Shipment)` | Pair of places where you can get from one to the other |
| `shortest(Shipment)` | Route with the fewest shipments between its two ends |
| `cheapest(Shipment, cost)` | Route with the lowest total cost between its two ends |

Each row has these. `reachable` only has the first three, because it doesn't keep the routes.

| Name | What it is |
| --- | --- |
| `start`, `end` | The first and last place, as single rows |
| `hops` | How many links. For `reachable`, the fewest it takes. |
| `nodes`, `edges` | The places and the links, in the order you'd travel. Many rows, so use a function. |
| `first`, `last` | The first and last link, as single rows |

### Every route of two steps

```sql
select list(number from edges) as shipments, sum(cost from edges) as cost
from paths(Shipment, 2)
where start.name = 'Sydney' and end.name = 'Adelaide'
order by cost, first.number
```

| shipments | cost |
| --- | --- |
| [1, 4] | 1600 |
| [2, 4] | 1600 |
| [3, 5] | 2000 |

Shipment 4 is on two routes, and both count.

### Where can I get to?

```sql
select end.name, hops
from reachable(Shipment)
where start.name = 'Sydney' and end.name != 'Sydney'
order by hops, name
```

| name | hops |
| --- | --- |
| Brisbane | 1 |
| Melbourne | 1 |
| Adelaide | 2 |

Shipment 6 goes back to Sydney, so Sydney can reach itself. The last condition leaves that out. To ask what can get *to* a place, filter on `end` and show `start`.

### The best route

```sql
select list(name from nodes) as places, hops
from shortest(Shipment)
where start.name = 'Melbourne' and end.name = 'Brisbane'
```

| places | hops |
| --- | --- |
| ["Melbourne", "Adelaide", "Sydney", "Brisbane"] | 3 |

- **`shortest` and `cheapest` give every route that ties,** for each pair of places that `where` lets through. If you only want one route, name both places in `where`, and add an `order by` and `limit 1`.
- If there's no route, there's no row.
- A route never uses the same link twice. It can pass through the same place again.
- `cheapest` needs a required `int` field with a check such as `cost >= 0`.

**`where` picks from the finished routes.** It can't take a link away before the search. So you can't ask for the cheapest route that avoids a closed road, only whether the cheapest route happens to.
