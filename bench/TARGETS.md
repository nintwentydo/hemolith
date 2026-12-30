# Proposed speed targets

**These are suggestions from an agent. George hasn't agreed to any of them.**

Each target compares Hemolith with another database timed in the same run, on the same machine. That way a busy or slow machine doesn't decide
whether we pass. The figures beside them come from the [first numbers](results/first-2026-12-31/README.md), taken on a busy machine, so they only
show the rough size. A `final` run on a quiet machine should replace them before anyone relies on them.

"Best rival" means the faster of Postgres and Neo4j. Both answer over a network connection, as Hemolith will. SQLite runs inside the app, so it's
shown as a guide to what's possible.

## The four that matter most for the first whole server

| Workload | Why this one | Target, 32 clients | Rough size now | Worth stopping to look at |
| --- | --- | --- | ---: | ---: |
| `order_by_id` | Every request pays for HTTP, the login check and reading the query. This is almost nothing else | Three quarters of the HTTP and JSON stand-in | 41,000 a second | under 20,000 |
| `friends_of_friends` | It's the everyday link question, and the reason to have links built in | 5 times the best rival | 5,500 a second | under 2,700 |
| `place_order` | It touches several tables, all or nothing, and the save has to reach the disk | Match the best rival | 4,900 a second | under 2,400 |
| `mixed` | It shows whether reads keep going while writes are being saved | Match the best rival | not timed yet | half the rival |

The last column is about half the target. The first whole server doesn't have to hit the targets. But if it's below half, the cause is more likely
to be the design than something to tune, and that's cheaper to fix early.

**One rule comes before any speed:** no wrong answers, every write run balances, and nothing is reported as saved before it's flushed. A run that
breaks this has no speed at all.

## Everyday reads

| Workload | Target, 32 clients | Rough size now | Target, median with 1 client | Best rival now |
| --- | --- | ---: | ---: | --- |
| `order_by_id` | Three quarters of the stand-in | 41,000 a second | 0.25 ms | Postgres 60,814, 0.11 ms |
| `customer_by_email` | Three quarters of the stand-in for `order_by_id` | 41,000 a second | 0.25 ms | Postgres 60,928, 0.10 ms |
| `customer_orders` | Match the best rival | 34,000 a second | 0.3 ms | Postgres 34,087~, 0.16 ms |
| `products_by_category` | None | – | – | Postgres 1,610, 2.8 ms |

- **We'd lose to Postgres on single rows, by about a third.** The stand-in does no database work, but still used about 54 µs of processor time for each
  request. Postgres used 65 µs for everything. So HTTP and JSON alone cost nearly as much as a whole Postgres request.
- **The stand-in could go faster than its 55,381 a second.** By then our client was using nearly all of its own cores, and the stand-in still had one of
  its four free.
- **The room we have:** the target allows 96 µs for each `order_by_id` on four cores. Taking off the stand-in's 54 µs leaves about 42 µs to check the
  login, read the query, find the row and write it out.
- **`customer_orders` is the tight one.** The target allows about 117 µs, and the stand-in already used 68 µs. That leaves 49 µs for about a dozen lookups.
- **The stand-in is written in Go.** Blood's HTTP and JSON could cost more or less. Measure that first, because it moves every target on this page.
- **`products_by_category` reads a whole table,** and Hemolith isn't tuned for that. It has to be right, and we publish the number.

## Following links

| Workload | Target, 32 clients | Rough size now | Target, median with 1 client | Best rival now | SQLite now |
| --- | --- | ---: | ---: | --- | --- |
| `friends_of_friends` | 5 times the best rival | 5,500 a second | 1 ms | Postgres 1,099, 3.1 ms | 4,999, 0.48 ms |
| `filtered_route` | 5 times the best rival | 10,000 a second | 0.4 ms | Neo4j 1,993, 2.3 ms | 33,498, 0.10 ms |
| `shortest_route` | Twice the best rival | 19,000 a second | 0.3 ms | Neo4j 9,365, 0.58 ms | 52,320, 0.04 ms |
| `reachable_3` | Twice the best rival | 250 a second | 13 ms | Neo4j 127, 26 ms | 122~, 24 ms |
| `friend_feed` | Twice the best rival | 13,000 a second | 0.4 ms | Postgres 6,327~, 0.58 ms | 24,231~, 0.09 ms |

- **SQLite shows these are reachable.** It has no special support for links and still beats both rivals on every one but `reachable_3`. It does that
  by not sending anything over a network between steps. Hemolith can do the same, because the whole question arrives in one request.
- **Processor time agrees.** `friends_of_friends` cost Postgres about 3.6 ms for each request, Neo4j 5.8 ms and SQLite 0.7 ms. The target allows 0.73 ms,
  including HTTP. So Hemolith has to follow links about as cheaply as SQLite does.
- **Why 5 times for some and twice for others:** 5 times is where SQLite shows a lot of room. `shortest_route` is something Neo4j is already good at.
  `reachable_3` visits most of the 20,000 people, so nobody can skip much of the work. `friend_feed` spends much of its time on posts and likes, not links.
- **`reachable_3` has a second job.** It's slow for everyone, so check that a few of them running don't hold up short requests. No workload tests
  that yet.

## Writes

| Workload | Target, 32 clients | Rough size now | Target, median with 1 client | Best rival now |
| --- | --- | ---: | --- | --- |
| `insert_order` | Match the best rival | 7,100 a second | One flush, plus 0.5 ms | Postgres 7,074~ |
| `update_order` | Match the best rival | 8,000 a second | One flush, plus 0.5 ms | Postgres 7,991~ |
| `delete_order` | Match the best rival | 7,500 a second | One flush, plus 0.5 ms | Neo4j 7,477~ |
| `place_order` | Match the best rival | 4,900 a second | One flush, plus 1 ms | Postgres 4,903 |

- **These rough sizes are the weakest on the page.** The disk took between 0.7 and 7.5 ms for one flush, depending on what else was running.
- **With one client, the flush is nearly all of it.** So the target is the flush time measured just before, plus a little for our own work. "One flush" only works
  as a target on a quiet machine, where that time holds steady.
- **With 32 clients, saves have to share flushes.** On a disk that takes 1 ms to flush, one save per flush could never pass 1,000 a second.
- **Writes that run one at a time leave little room.** If only one `place_order` can run at once, 4,900 a second means about 200 µs each, for up to
  5 stock changes and 6 new rows. Waiting for the flush can't be part of that 200 µs.
- **Hemolith promises more here.** Its transactions act as if they ran one at a time. Postgres and Neo4j ran at read committed, which promises less.
  Time Postgres at `serializable` too before calling this a loss.

## Slow moments

With 32 clients, the 99th percentile should be no worse than the best rival's in the same run. These are the first numbers, for the workloads where it matters most:

| | Best rival's 99th percentile |
| --- | ---: |
| `order_by_id` | 1.3 ms. The stand-in's was 2.6 ms, so we'd probably miss this one |
| `customer_orders` | 2.8 ms |
| `friends_of_friends` | 118 ms |
| `friend_feed` | 18 ms |
| `place_order` | 16 ms |

## Large data

Use the same comparisons once the large data has been timed. There are no rough sizes yet. It's the more important size for storage, because the
data doesn't fit in the 3 GB each database gets.

Two more numbers to publish, without a target for now:

- **Size on disk.** Loaded, the large data took SQLite 12 GB, Neo4j 22 GB and Postgres 27 GB.
- **Bytes written for each save.** With 32 clients, one `place_order` wrote about 1.4 KB in Neo4j, 3.6 KB in Postgres and 38 KB in SQLite. Those runs were
  short, so they may leave out data written later in the background.

## What would change these

- **A quiet `final` run.** If a gap between rivals closes or flips, the comparison stays and the rough size changes.
- **What HTTP and JSON cost in Blood.** If it's much more than in Go, no amount of work on storage will reach the read targets.
- **A more compact format than JSON.** It would help the single-row reads most. It's extra work for every client, and the format would no longer be readable by eye.
