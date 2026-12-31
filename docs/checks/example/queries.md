<!-- data: shipments -->

# An example page

This page is only for the check. It has one of each thing a page can have, and `../plant_mistakes.py` breaks them one at a time.

## Reading

What left Sydney?

```sql
-- $from = "Sydney"
select number, destination.name, cost, weight
from Shipment
where origin.name = $from
order by number
```

| number | name | cost | weight |
| --- | --- | --- | --- |
| 1 | Melbourne | 500 | 40 |
| 2 | Melbourne | 500 | *missing* |
| 3 | Brisbane | 700 | 12 |

Two shipments can follow one another, and this is what each way there costs:

```sql
select list(number from edges) as shipments, sum(cost from edges) as cost
from paths(Shipment, 2)
where start.name = 'Sydney' and end.name = 'Adelaide'
order by first.number
```

| shipments | cost |
| --- | --- |
| [1, 4] | 1600 |
| [2, 4] | 1600 |
| [3, 5] | 2000 |

Nothing leaves Perth:

```sql
select number from Shipment where origin.name = 'Perth'
```

*No rows.*

## Changing

```sql
update Shipment set cost = 800 where number = 3
```

*1 row changed.*

One request can change something and then look at it. This is its answer:

```sql
update Shipment set cost = 900 where origin.name = 'Sydney';
select number, cost from Shipment where cost = 900 order by number
```

*3 rows changed.*

| number | cost |
| --- | --- |
| 1 | 900 |
| 2 | 900 |
| 3 | 900 |

```sql
create table Note (words text)
```

*Done.*

## Refusals

A cost can't be less than 0, so this is refused:

```sql
update Shipment set cost = -1 where number = 1
```

```text
Refused: check_failed
This breaks a rule of Shipment, which is check (cost >= 0).
```
