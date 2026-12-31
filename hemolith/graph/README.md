# Graph walks

This package follows links between rows and lists the routes it finds. A link is
a table row that joins two rows, such as a shipment between two warehouses.

It isn't connected to real tables yet. It reads links through a service called
`Links`, and each kind of table gives it a layer. `Links.Sorted` reads a
`SortedLinks`, which holds a table in memory for tests and small graphs.

## What you can ask

| Ask | Answer |
| --- | --- |
| `Paths { steps }` | every route of exactly that many steps |
| `Reachable` | each start and end once, with the fewest steps |
| `Shortest` | every route tied for the fewest steps between its start and end |
| `Cheapest` | every route tied for the lowest total cost between its start and end |

- A route has at least one step. It can visit a row again, but it can't use the
  same link twice.
- Two links between the same rows are different links. A link from a row to
  itself is an ordinary link.
- A ring of links can lead a row back to itself. That counts as an answer.
- In a two-way table, a link can be followed from either side. Going out and
  back over one link isn't a route.
- You can pin the starts, the ends or both. That picks from the same answers and
  never changes what they are. It can change their order, as set out below.
- An empty list of rows means no answers. It never means "any row".

```blood
let limits = Limits { work: 1_000_000, memory: 64_000_000 }
let walk = Walk.new(.Cheapest, .Rows([1]), .Rows([4]), limits)?
provide { Links.Sorted(table) } {
    while walk.next()? {
        if walk.answer() is .Some(route) { show(route.links, route.cost) }
    }
}
```

If you only want what `Reachable` finds within a few steps, call `walk.go_no_further(3)`
before the first `next`. The answers are the ones with that many steps or fewer, and
the walk doesn't read the links after them. The other questions take no notice.

An answer borrows from the walk, so read it before you ask for the next one.
Costs are exact whole numbers up to 128 bits, in the cost field's smallest unit.

Before you ask for `Cheapest`, make sure the cost field is required and can't be
below zero. A walk only notices a bad cost on a link whose cost it reads. A negative
cost anywhere else could make a cheaper route that the walk never sees, and nothing
will say so.

## Keep one layer open

Set up the `Links` layer once and keep it open until the question is finished, as
above. The whole answer then comes from one snapshot of the table, and the layer
isn't set up again for each answer.

If you can't do that, you can set the layer up again for each call to `next`. The
answers are the same, as long as every layer reads the same snapshot. If the
snapshots differ, the answers can be wrong and nothing will say so.

## Errors

If `next` fails, the answers so far aren't the whole answer. Every later call
gives the same error. `next` only returns `false` when the answer is complete.

`error.code()` gives a short name that won't change:

| Code | Meaning |
| --- | --- |
| `work_limit`, `memory_limit` | the walk needed more than its limits allow |
| `negative_cost`, `missing_cost` | the walk read a bad cost, and the error names its link |
| `cost_overflow` | the lowest total for a wanted pair is 2^128 - 1 or more |
| `no_steps` | someone asked for a route with no steps |
| `broken_source` | the source broke one of the promises below |

If the source couldn't read, the error is `SourceFailed`. It holds the source's own
`SourceError` unchanged: a short code such as `damaged_page`, a number such as the
page, and any detail for a person to read. `error.code()` then gives the source's
code. To tell the two kinds of error apart, look for `SourceFailed`, because a
source could use the same code as a walk.

`Walk.new` can fail too. It pays for sorting the pinned rows, so a long list can hit
`work_limit` or `memory_limit` before the walk begins.

## Order

The order is fixed. Callers can rely on it.

The walk searches from the starts. It searches from the ends instead if only the
ends are pinned, or if both are pinned and there are fewer ends. The side it
searches from is the near side. The other is the far side.

1. Near rows come in ascending row number.
2. `Paths`: routes compare by link number, reading from the near side.
3. `Reachable` and `Shortest`: far rows with fewer steps come first. Ties compare
   each row's first shortest route by link number, reading from the near side.
4. `Cheapest`: far rows with a lower cost come first, then lower row numbers.
5. In 3 and 4, a near row's way back to itself comes after its other far rows.
6. `Shortest` and `Cheapest`: routes between the same two rows compare by link
   number, reading from the **far** side.

The first difference decides. If one route runs out first, it comes first.

## What a source must promise

- Links come in strictly ascending link number, starting after the one asked for.
- It adds no more than there's room for.
- It says there are more only if it added at least one.
- Rows follow the same rules.
- In a two-way table, both ways give the same links, and a link from a row to
  itself comes once.
- It gives the same answers for as long as one walk uses it.
- It gives every cost when the walk asks for costs. Calling `add` instead of
  `add_cost` counts as a missing cost.

The walk checks the order, the room, the "more" answer and the costs as it reads,
and fails if one is wrong. It can't check that a source gives the same answers
each time, or the same links both ways. If a source breaks those promises, the
answers can be wrong, but the walk still stops at its limits and doesn't crash.

If a source can't read, it fails with a `SourceError`. It can't raise a walk's errors.

A source can end a walk early by failing, for example because someone has stopped
the request. A walk can also be busy for a long time with what it has read already.
So after 1,024 steps without a read, it calls the source's `keep_going`. That does
nothing unless the source has its own version, and most sources don't need one.
Three things are done in one go without that call: clearing or growing a table,
copying a list, and sorting the pinned rows before a walk begins. The memory limit
keeps the first two short.

A source can also say what its highest row number is. If row numbers are close
together, a walk that meets a good share of them then runs faster. A wrong number
doesn't change the answers.

## Limits

The limits cover the whole walk, not each answer.

**Work** is one unit for each link or row read, each row opened, and each step
taken to put a route together or check for a dead end. Unusually long searches
in the table of visited rows cost work too, so awkward row numbers can't slow a
walk down for free. Sorting costs only one unit for each item sorted. A pinned row
costs one, and one more if it's on the far side.

**Memory** is every byte held in the walk's buffers. The walk checks before a
buffer grows, and counts the old and new copies together. Once the buffers are
big enough, a walk allocates nothing.

With a different row pinned on each side, a walk starts from the end with fewer
links. It finds that end by counting some links at each, which can read a few times
as many links as the quieter row has. So a pair with one very busy row is cheap if
the other row is quiet. If both are busy, the counting can double the cost.
`Reachable` stops counting if it finds a link straight from one row to the other.

A route can't use a link twice, so a long one needs enough links within reach. For
more than 16 steps, `Paths` checks that first. With one row pinned on each side, it
checks both ends. Otherwise it only checks the near side.

Five cases can use a lot of work for few answers:

- `Paths` with both sides pinned can try many routes that fail because they'd
  use a link twice. Only the work limit stops this.
- `Paths` with both sides pinned finds the rows for every step before it can tell
  that no route fits. One example is an odd number of steps between two rows that
  only even routes join.
- `Cheapest` checks for a way out each time it follows a link that costs
  nothing. In a large group of rows joined by free links, each check can read
  the whole group.
- `Cheapest` for a pair can read every link that leads into the start or out of
  the end, even if there are a lot. It has to look for free links that lead back
  to the row, because those make more routes that tie. In a two-way table, that's
  every link the row has.
- `Paths` with several rows pinned on one side doesn't check each of them for a
  very busy row.

## Speed

Times are for one thread and a random graph of 150,000 rows and 1,150,000 links.
A few rows have most of the links. The busiest has about one link in 50.

| Question | Median | Slowest 1% start at | Answers | Work | Per unit of work |
| --- | --- | --- | --- | --- | --- |
| Friends of friends, all | 9.0 µs | 1.3 ms | 2,887 | 2,903 | 37 ns |
| Friends of friends, first 10 | 1.4 µs | 2.1 µs | 9 | 25 | 60 ns |
| Reachable, all | 80 ms | 210 ms | 150,000 | 1,314,252 | 65 ns |
| Reachable, all, rows numbered close together | 61 ms | 103 ms | 150,000 | 1,302,840 | 48 ns |
| Reachable, first 10 | 1.3 µs | 2.2 µs | 10 | 18 | 72 ns |
| Reachable, one pair | 14 µs | 0.74 ms | 1 | 823 | 43 ns |
| Shortest for one pair, from both ends | 67 µs | 1.4 ms | 63 | 5,149 | 41 ns |
| Shortest for one pair, from one end | 32 ms | 101 ms | 72 | 583,983 | 62 ns |
| Cheapest for one pair, from both ends | 2.4 ms | 4.7 ms | 1 | 35,533 | 67 ns |
| Cheapest for one pair, from one end | 130 ms | 276 ms | 1 | 841,268 | 146 ns |

The machine was very busy at the time, so expect better on a quiet one. When it was
busier still, the medians were up to 2.4 times as long. The slowest 1% are
especially rough.

Answers and work are averages for one question. One or two busy rows can push
them well above what the median question needs. "From one end" shows what searching
from both ends saves. Those lines used fewer pairs, so their answers differ a
little.

The in-memory source finds a row almost at once. Real tables will be slower. In a
whole-table walk here, most of the time goes on waiting for memory: the lists of
links, and the table of visited rows.

Starting a pair from its quieter end made no real difference to random pairs. When
one row was the busiest in the graph, `Reachable`, `Shortest` and `Paths` were 6 to
190 times faster in total. `Cheapest` was up to 6% slower.

To run it again:

```sh
HEMOLITH_GRAPH_MEASURE=1 blood test --release --show-output hemolith/graph -k measure
```

Use `friends`, `reachable`, `shortest` or `cheapest` instead of `1` to run only
that part.

## Checking the answers

`compare/compare.py` works out answers the slow, obvious way and shares no code
with this package. The tests compare every answer with `compare/cases.txt`, in
order, for about 2,500 small graphs. To try different graphs, make a file with at
least 2,000 (it makes 2,500 unless you say otherwise):

```sh
python3 hemolith/graph/compare/compare.py /tmp/more.txt --seed 9 --links 9
HEMOLITH_GRAPH_CASES=/tmp/more.txt blood test --release hemolith/graph -k compare.py
```
