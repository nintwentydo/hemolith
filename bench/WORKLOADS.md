# The workloads

Each workload is one question an app might ask, or one change it might make. This page says exactly what the right answer is.
[oracle.py](oracle.py) works out the answers from the CSV files alone, and every database has to match.

The everyday workloads aren't derived from any TPC benchmark. The social data comes from our own generator, shaped like the data in the
[LDBC Social Network Benchmark](https://ldbcouncil.org/benchmarks/snb/). We wrote our own questions, and nobody has audited the results.
**These are not LDBC Benchmark Results.**

## The data

Two sets, in two sizes. The same seed always makes the same bytes. IDs count up from 1, money is whole cents, and times are
milliseconds since 1970 in UTC.

| Shop | small | large |
| --- | ---: | ---: |
| customers (id, email, name, city, joined, note) | 100,000 | 2,000,000 |
| products (id, sku, name, category, price, stock) | 10,000 | 200,000 |
| orders (id, customer, placed_at, status, total, note) | 500,000 | 15,000,000 |
| order lines (order, line, product, quantity, price) | 1,500,458 | 45,004,996 |

| Social | small | large |
| --- | ---: | ---: |
| people (id, name, city, joined) | 20,000 | 1,000,000 |
| friendships (a, b, since) | 446,200 | 28,084,599 |
| posts (id, author, created_at, text) | 200,000 | 5,000,000 |
| likes (person, post, at) | 1,000,000 | 40,000,000 |

- **Friends:** most people have a few dozen, and some have close to 1,000. 90% of friendships join people who sit near each other in one of two
  hidden line-ups, which is why friends share friends. The other 10% are random.
- **No route:** 1 person in 100 has no friends, and a few small groups know only each other.
- **Buyers and authors:** some buy or post far more than others. Products and likes are spread evenly.
- **Order notes** are 200 to 600 characters, so orders on the large data don't fit in 3 GB of memory.
- **Which large workloads need the disk?** We can't list them properly until they're timed. In a short trial with SQLite, `order_by_id` and
  `customer_orders` read just under 1 KB from the disk for each request, and `friend_feed` read nothing. Its 2,000 questions only touch a few pages.
- **Times** almost never tie where it matters. No answer on small has a tie in it, and two on large do, so those sizes can't show whether a database
  follows the tie rules below. The tiny data can: many of its orders and posts share a time, times don't rise with IDs, a quarter of its
  `filtered_route` questions need a friendship made exactly on the date, and another quarter have to leave out one made a millisecond before it.
  Tiny is only for checking, and is never timed.

The databases must enforce, where they can: emails and SKUs are unique, an order's customer and products exist, an order line's order exists,
and stock never goes below zero.

## How questions are chosen

The oracle picks a fixed pool of questions with a fixed seed. Timed runs draw from the pool at random, and check every answer.

| Workloads | Questions in the pool |
| --- | ---: |
| `order_by_id` | 100,000 on small, 1,000,000 on large |
| `customer_by_email`, `customer_orders` | 100,000 each |
| `friends_of_friends`, `shortest_route`, `filtered_route`, `friend_feed` | 2,000 each |
| `reachable_3` | 2,000 on small, 300 on large |

## Everyday

**`order_by_id`**: every field of one order. Every order is equally likely. Two questions in the pool ask for orders that don't exist, and the
right answer is "not found".

**`customer_by_email`**: every field of one customer, by exact email. One question in 20 asks for an email nobody has, and the right answer is "not found".

**`customer_orders`**: a customer's name, and the ID, time, status and total of their 10 newest orders. Newest first. If times tie, the highest ID goes
first. A customer with no orders gets their name and an empty list. Every customer is equally likely.

**`insert_order`**: save one order with no lines. The app supplies the ID. It's refused if the customer doesn't exist.

**`place_order`**: all or nothing. For 1 to 5 different products, 1 to 4 of each: take the stock, then save the order and its lines at the products'
current prices. The answer is the total, which the database works out. If any product is short, the answer is "refused" and nothing changes.
One order in 100 asks for far more than there is.

**`update_order`**: change one order's status by ID. The new status is always different from the stored one, because SQLite skips the save when
nothing changes.

**`delete_order`**: delete one order and its lines, by ID. Each order is deleted once.

**`mixed`**: 80% reads and 20% writes, each picked at random:

| `order_by_id` | `customer_orders` | `customer_by_email` | `place_order` | `update_order` | `insert_order` | `delete_order` |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 40% | 25% | 15% | 8% | 6% | 4% | 2% |

One customer in five, and their orders, are only written to. The other four are only read, so every read has a known answer while writes go on.

**`products_by_category`**: for each category, how many products, their total stock, and the lowest and highest price. In order of category name.
It reads the whole table, which isn't what Hemolith is for. It's here for the record.

## Links

Friendship goes both ways. No question asks for a route from a person to themselves.

**`friends_of_friends`**: the 20 people who share the most friends with someone and aren't already their friend, with how many they share.
Most shared first. If counts tie, the lowest ID goes first. The person never appears in their own list. Someone with no friends gets an empty list.

**`reachable_3`**: how many other people are 1, 2 or 3 steps away. Each is counted once.

**`shortest_route`**: one shortest route between two people, as a list of IDs including both ends, or "none". Any shortest route is right.
The full check proves from the CSV that each step is a real friendship. Timed runs check the length and both ends.

**`filtered_route`**: the same, using only friendships made on or after a date. The date varies by question, and lets through between 5% and 60% of
friendships.

**`friend_feed`**: the 10 newest posts by someone's friends, each with its ID, time, author's ID and name, text, and number of likes. Newest first.
If times tie, the highest ID goes first. Likes are counted when the question is asked, not kept as a running total.

## After writing

Each write workload starts from a new copy of the loaded database. The driver keeps a ledger of what the database said it saved, from the first
warm-up request to the last timed one. When it's done, all of this must match the CSV files plus the ledger exactly:

- **On tiny and small, every row is added up:** how many orders and order lines there are, how much stock is left, and the sums of order totals,
  quantities, line values, and quantity times product ID. Also how many orders have each status, and the sum of those orders' IDs.
- **On large, adding up 45 million lines takes Neo4j too long.** There we count every order and order line, the orders in each status, and all the
  stock. The sums only cover new orders. Damage to an old order's total, or to its lines, would be missed unless it changed one of those counts.
- **On every size, some rows are read back and compared:** a sample of the new orders without their lines, and up to 2,000 changed and 2,000 deleted ones.

If anything is off, or we can't tell whether a write was saved, the measurement is void.
