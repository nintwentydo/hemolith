# Performance baselines

This folder measures three databases people already use, on one machine, so that Hemolith's speed targets come from real numbers. Hemolith is
measured the same way. It isn't finished, so no results of its own are published here yet. When they are, that'll include where it loses.

- [WORKLOADS.md](WORKLOADS.md) says what each workload asks, and what the right answer is.
- [results](results/) has the numbers. The ones from 31 December 2026 were made with an older version of these tools, which is in the history.
- [TARGETS.md](TARGETS.md) suggests speed targets for Hemolith. Nobody has agreed to them yet.
- [settings](settings/) has each database's schema, queries and settings, with a reason beside every setting that isn't the default.

**These are not LDBC Benchmark Results,** and the everyday workloads aren't derived from any TPC benchmark. The questions and the data generator
are our own, and nobody has audited them.

## Run it

You need Linux 6.9 or later with cgroup v2, Docker, Python 3.11 or later, Blood, and a real disk that can clone files (XFS or Btrfs), with about 40 GB free for the
small data.

```sh
python3 bench/bench.py COMMIT --out FOLDER                                 # that commit of Hemolith beside Postgres, each on everything
python3 bench/bench.py COMMIT --out FOLDER --before results.json           # what changed since an earlier run
python3 bench/bench.py COMMIT --out FOLDER --db hemolith,postgres,neo4j,sqlite --preset final
python3 bench/bench.py COMMIT --out FOLDER --db hemolith,hemolith-by-hand,postgres   # Hemolith through two clients
```

One run does everything, from nothing to one page:

1. It builds that commit's server, and the client.
2. It makes the data, and works out the right answers.
3. It loads each database, adds up every row, checks every answer and counts the flushes. The tiny data goes first, because only that has enough
   awkward cases.
4. It times them, one at a time.

`FOLDER` has to be new. In the end it has the page (`page.md`) and all the figures (`results.json`). `--help` lists the options, such as the cores.

**A run uses nothing that an earlier one left.** So if it's stopped, start it again with a new folder. The figures it had by then don't count.
It works in `FOLDER/work`, with a copy of these tools, and removes that at the end. Leave that folder alone meanwhile.

**To compare databases, time them in one run,** without `--before`. Then they all had the same machine, on the same day, with the same settings of these tools.

**With `--before`,** the page has the figures of an earlier run beside the new ones. **That's for seeing what has changed in Hemolith, and it isn't a comparison of
databases.** The others then only do three things. They haven't changed, so if their figures have, the machine isn't as it was, and the page says so.

- **A change only gets a word beside it if one figure is more than 1.2 times the other for reads, or 1.5 times for writes.** That's a rule of thumb, and no proof.
  It comes from one pair of short, equal runs on 31 December 2026. They were up to 15% apart for `order_by_id`, and up to 47% for `insert_order`. Nobody has
  tried the other workloads twice.
- **If a request failed, before or now, there's no verdict,** also if that was while it warmed up, because a request that fails can be a quick one.
- **Only like is compared with like.** If the data, the questions, the time limit, the cores, or another database's version or settings differ, the run
  doesn't start. If Hemolith's own settings or the client differ, the page says so, because those may be what's being tried. If the options of the two
  runs differ, Hemolith can only be timed alone.
- **A question that was asked in another way isn't compared.** The page says which one, and the run ends with 1. Each result says how it was asked, if
  there has been more than one way. Older results don't, so Hemolith's `friend_feed` can't be compared with those. Everything else can.
- **The timings are shorter than in `final`:** 3 repeats of 5 seconds for reads, and 3 of 10 for writes.

**It ends with 0 only if every figure that was asked for is there and can be used,** also in the earlier run, and can be compared with it. The page lists what's
missing first.

**If other people need the machine,** add `--wait`. The run then builds, loads and checks everything, says `READY TO TIME`, and waits until there's a file
called `go` in its folder. The machine only has to be quiet from then on.

**To try a setting,** use `--opt log_mb=64`, in a run of its own. **To see that everything works,** use `--size tiny --preset try`. It takes minutes, and its page starts by saying that nobody should use its figures.
The tiny data has so few orders that `mixed` can delete them all too early. Then the page says so, and the run ends with 1.

### When something goes wrong

The page says what happened: a database **never started**, **stopped by itself**, **stopped answering**, **gave a wrong answer**, **broke a rule** (it
didn't refuse an order that it must refuse), **couldn't do everything**, **has the wrong rows**, **had another memory cap** or **didn't flush every commit**. The others go on.

- **A database that isn't loaded, checked and counted without a mistake isn't timed at all.** If it only couldn't answer one kind of question, that one is
  left out.
- **If a timing fails,** what it was timing has no figure.
- **A figure is void** if its own run had a wrong answer, also while it warmed up, a write that got lost, a write that nobody knows the outcome of, or a repeat
  without any answer. It's void too if more than one request in a thousand failed, while it was timed or while it warmed up, or if it ran out of orders to delete before one whole repeat. Then the page
  says why, and shows no number. A mistake in our client can do that too.
- **A slow request isn't a server that stopped answering.** While timing, a request that's still waiting 30 seconds after its repeat ended is given up
  and counts as failed. The timing goes on if the server answers on another connection. If it doesn't, for another 15 seconds, there's no figure.
- **Nothing can hang for ever,** and a run that ends or is told to stop leaves no container or program behind. If Docker can't remove one, the run says so and ends with 1.

`trouble.py` proves all this. It makes real servers answer wrongly, lose writes, die, hang and never start, and stops whole runs at bad moments:

```sh
python3 bench/trouble.py COMMIT --out FOLDER
```

`--port-shift 1000` puts the servers on other ports, so a check can run beside a timed run. Stay under 4,600. From port
32768 on, Linux can give a client that waits for its server the very port that it's knocking on. The client is then connected to itself, and the server
can't start. Runs that share a `--lock` file never time anything at once.

Run the tests, which need no database:

```sh
python3 -m unittest discover -s bench
bench/driver/build.sh CACHE_FOLDER OUTPUT_FOLDER vet ./...
bench/driver/build.sh CACHE_FOLDER OUTPUT_FOLDER test ./...
```

## What gets measured

| | How it runs |
| --- | --- |
| PostgreSQL 18 | Its own container. The client connects over TCP on the same machine |
| Neo4j Community 2026.11 | The same. Community doesn't include Enterprise's faster query runtimes, so this isn't Neo4j at its fastest |
| Hemolith | The same. Each request goes over HTTP, as JSON, with a password. The client uses Go's own HTTP and JSON libraries |
| Hemolith, client by hand | The same server and the same requests, from a client written by hand, only for these tests. It's only timed if you ask for it |
| SQLite 3.55 | Inside the client, in one container. **It skips the network completely**, so its short reads aren't a like-for-like comparison |

The first results also have two stand-ins that aren't databases. `HTTP and JSON only` ([httpstub.go](driver/httpstub.go)) is a small server that answers from
memory, and in `Harness only` ([noop.go](driver/noop.go)) the client answers itself. `bench.py` doesn't time them any more.

Each client sends its next request as soon as it has the last answer. Real users don't wait for each other like that, so **these numbers hide the
queueing that a busy app would see**. A slow moment also gets fewer requests, which flatters the slowest times.

## How it's kept fair

- **Same limits.** Each database gets the same four cores, the same disk, and 3 GB of memory with no swap. Linux's file cache counts towards the
  3 GB. Both caps are read back from the kernel, and files are dropped from the cache before each start.
- **Same rules, with one gap.** Unique emails and SKUs, references that must exist, no negative stock, and quantities above zero. Neo4j Community can
  only enforce the unique ones, so its queries check references and stock. Nothing there stops a quantity of zero or less. No workload sends one.
- **Same safety, as far as we can see.** Every database has to flush every commit to disk. We count the flushes with `strace` instead of trusting the settings:
  there have to be at least as many that worked as commits. That shows when a database skips saving. It doesn't show which flush belongs to which commit, so
  others could hide one that's missing. And it doesn't show that nothing is lost in a crash. For Hemolith, other tests in this repository try that.
- **Same questions for reads.** What a repeat asks depends only on the workload, the number of clients and which repeat it is, and not on how long the
  database took to warm up. A quicker database gets further down the same list.
- **Writes are drawn in the same way, but they aren't the same.** The IDs, times and statuses differ, and so does the number of orders that are already there.
  That's because a faster database has always written more by the time a repeat starts. The page says how many orders there were when each timing began.
- **Same start.** Each write workload starts from a new copy of the same loaded database. On small it's a full copy. On large that would take too
  long, so the data files are clones, and only the log files are really copied. The first write to a cloned block is slower, and nobody has measured
  by how much. So don't rely on write figures for the large data yet.
- **Cores of their own.** `--server-cores` and `--client-cores` are only used while something is timed, and one database runs at a time. Making
  data, loading and marking use `--work-cores`, and warming up uses `--quiet-cores`. If the client has too few cores, the results say so.
- **Tuned.** Each database is set up the way its own documentation advises. What we tried is below. Neo4j keeps the settings its image comes with,
  and ours are added at the end. The settings and Java options in the results are read back from the running server. Hemolith can't tell us its own yet, so
  there the results only have what we started it with.
- **Warmed up.** Before any timing, each workload runs with 32 clients until requests stop getting cheaper. We compare the processor time and the disk
  reads for each request. Settling ends when none of the last three stretches beats the best one before them by more than 5%. Speed alone isn't enough: when other
  programs were using the cores, a cold Neo4j looked level too. A stretch is at least 5 seconds, and longer if the database isn't getting much
  processor time. It gets up to 4 minutes in all, and it ends sooner if there wouldn't be enough orders left to time: once `delete_order` has
  deleted a quarter of them, or `mixed` half of those that it may delete. The page says how many were left when each timing ended. If requests were still getting cheaper
  at the end, the result says so.
- **Stops are shown.** When no client gets an answer for a second or more, the results say when, for how long, and how busy the disk was. An average
  would hide it. With one client, a wait only counts if it's ten times the usual one, because a slow question takes as long every time.
- **IDs are whole numbers**, because that's what an expert would pick for these three. Hemolith's IDs are UUIDv7, so its adapter makes one from each number.

### Two clients for Hemolith

An app waits for its client as well as for the database. `hemolith-by-hand` shows how much another client changes. It asks the same server for the same things,
and only the client differs:

- **`hemolith`** uses Go's own HTTP and JSON libraries, as anybody could today.
- **`hemolith-by-hand`** ([hemolith_by_hand.go](driver/hemolith_by_hand.go)) writes and reads the same HTTP and JSON itself. It also gets the text of each question ready
  beforehand, where the first one turns it into JSON every time.

The gap between the two isn't all of the client's part, because the second one takes time too.

**The second one isn't a library that Hemolith supports, and nobody can use it in an app.** It only knows the questions of these workloads. Whether there's ever
a library for Go, or for any other language, is George's decision each time, and this doesn't settle it. Postgres is asked through `pgx`, a library that many
apps use. So the first column is the one to put beside Postgres today. The second gives an idea of what a quick library could do.

**It knows every answer byte for byte, apart from the values.** Another column or type, a `null`, a wrong length, an answer that stops early or has something
after its end is an error, and never a guess. That goes for refusals too, because they say whether a write may have happened. A newer server may add a field that
apps can ignore. Then this client stops too, and has to be changed.

**Before the timing, both clients read every answer from the same bytes,** and they have to agree. They share no code for reading a value. Those answers are
marked against the CSV files too, like everybody's. While timing, only one of them reads.

**Both name every request** in a `Hemolith-Request` header, and only believe an answer with that name. Until 1 January 2027 the first one didn't.

The data is loaded once for both. Each still has its answers checked, its flushes counted, and every write timed on a copy of its own.

### Differences you should know about

- **Isolation:** Postgres and Neo4j run at their default, read committed. SQLite only ever runs one write at a time, which is stricter. Hemolith
  acts as if writes ran one at a time too, so it does more than the first two do here.
- **Checksums:** Postgres checks every page it reads, which is its default. SQLite doesn't.
- **SQLite's link questions** use many small queries from the client. That's normal for a database inside the app, and would be slow over a network.
- **Hemolith's `friend_feed`** is one request that gives the 10 posts. Until 31 December 2026 it asked for the 10 newest of each friend, and the
  client picked from those. `--opt feed=client` still times it that way.
- **Hemolith can't do `filtered_route` yet.** A search for the shortest route can't leave out some of the links, so the results say it wasn't asked.
- **Hemolith clears its log at 256 MB** (`log_mb`), where the usual is 64. Postgres gets 8 GB here.
- **SQLite's writers** queue on a lock in the client, in order. Without it they'd sleep and try again.

### What we tried

The winner of each is in bold. Times are for the whole set of questions, and speeds are the better of two runs. The machine was busy, so small gaps
mean nothing.

| Database | Question | What we tried |
| --- | --- | --- |
| Postgres | `friends_of_friends`, 2,000 questions | **`NOT IN` 1.8 s**, counting first 2.7 s, `NOT EXISTS` 2.9 s |
| Postgres | `reachable_3`, 400 questions | **`UNION ALL` then `count(DISTINCT …)` 7.8 s**, a recursive query 8.6 s, `UNION` 9.4 s, following only the last link 12.3 s |
| Postgres | Row estimates on the large data | It thought people had 864 friends and not 56, so `reachable_3` took about 10 s. A sample of 5,000 fixed the guess, but then planning one join took 260 ms. **Telling it how many different values there are** fixed both |
| Postgres | When to plan, `friends_of_friends` on the large data | 2,000 questions with that bigger sample: planning each time 48 s, letting Postgres choose 24 s, **planning once 4 s**. Left to choose, some connections planned every request and others didn't. The plan was the same good one each time. It read exactly the same number of pages either way, for every link query and `customer_orders` |
| Postgres | `place_order` | One statement for all the lines deadlocked. **Taking the lines in product order** didn't |
| Postgres | `place_order` sent as one batch | Slower than **a statement at a time in one function call**: 1,277 a second against 2,386 with 32 clients. One run each, side by side on two cores |
| Neo4j | `friends_of_friends`, 2,000 questions | **A `CALL` subquery 2.9 s**, no labels 3.3 s, the plain pattern 4.2 s, `NOT EXISTS` 6.6 s |
| Neo4j | `reachable_3`, processor time for each | **No label on the far end 25 to 30 ms**, with a label 43 to 50 ms |
| SQLite | `reachable_3`, 400 questions | **Many small queries 3.1 s**. One big query for each question hadn't finished after 50 s |
| SQLite | Reading the large file, 32 clients | `customer_orders`: mapped 2,400 a second, reading 580 KB from the disk for each. **Mapped, with Linux told that reads are random, 55,500**, reading 0.8 KB. Plain reads with an 8 MB cache for each connection 48,100, and with 40 MB 9,400 |
| SQLite | The same, processor time for each `friend_feed` | Mapped 242 µs, **mapped for random reads 229 µs**, plain reads 541 µs |
| SQLite | The same on small, 32 clients | `order_by_id`: mapped 341,000 a second, **mapped for random reads 399,000**, plain reads 215,000 |
| SQLite | Memory allocator, 8 clients | `products_by_category`: the C library's own 199 a second, **mimalloc 652**. `order_by_id`, `customer_orders` and `reachable_3` came out the same with either |

Not compared yet:

- Neo4j's memory split. It gets 1,000 MB for Java's heap and 1,300 MB for its page cache, which leaves room under the cap for what Java needs besides.
- Postgres at `serializable`, which is closer to what Hemolith will do. `--opt isolation=serializable` runs it.

## How we know the answers are right

A database that's fast and wrong is no use, so nothing is timed until every answer is checked.

1. [oracle.py](oracle.py) works out the right answers from the CSV files alone. It shares no code with the client.
2. Each database answers every question in the pool, and the oracle marks them. It proves each route step by step.
3. Every timed answer is compared too, and those while warming up. One wrong answer voids that measurement. Of a shortest route, only the length and both ends
   are checked then. Step 2 checks every step.
4. After every write run, counts and sums must equal the loaded data plus what the database said it saved. They cover every row, including how many orders
   have each status. The stock of each product is compared too, one by one. So is each new order line, by its order and number: for that we add up a hash of
   each line. A sample is read back as well. On large, the sums over the order lines only cover the new ones, because adding up all 45
   million takes Neo4j too long.
5. Each database must refuse six orders that can't be right, such as one for a product that doesn't exist, and nothing may change.

The tiny data holds the awkward cases: orders and posts that share a time, and friendships made exactly on the date asked about. They're too rare
in the other two sizes to test anything, so a run checks tiny first, and the oracle refuses to go on if tiny ever loses them.

`trouble.py` makes mistakes on purpose and fails if a check misses one.

The unit tests bring a stand-in for Docker, and don't start if they'd reach the real one. **If you break these tools on purpose to see whether a test
notices, do it where they can't reach Docker, other programs or your files.** One such mistake once removed every container on a machine. Since then, the
tools check for themselves that a program, container or folder is their own before they end or delete it, but a mistake can be in that check too.

## Reading the results

- **Per second** is the median of the repeats. **Spread** is the highest repeat minus the lowest, over the median.
- Speeds, spreads and percentiles all leave out repeats that were thrown away because the machine froze.
- **`~`** in the first table means don't lean on that number. The reasons are listed under the table.
- `results.json` has more than the page, such as the 95th and 99th percentiles, the memory each server used, and its settings.
- **The times are what an app sees,** so the client's own work is in them. Postgres's statements are prepared once, and Hemolith gets the text of the question
  each time. The page says so for each database.
- Requests that **failed** are always shown.
- **The client's cores were full** means that over 80% of them were busy, whoever used them. The database could have gone faster.
- **Void** means don't use the number. The note says why.
- **Still speeding up** means requests were still getting cheaper when timing began, so the real speed is probably higher. For writes, it can also
  mean the disk got faster or slower.
- **Other programs took** some of the timing cores, or **the computer that this virtual machine runs on took** some: the number may be too low. The second is
  time that the virtual machine wanted and didn't get. Nothing inside it can show who did.
- **MB on disk** leaves out the room that XFS sets aside after the end of a file that grows. XFS takes that back by itself, some minutes later.
- **Seconds to start again** begin when the server's program does, so Docker's own time isn't in them. Pages from before 1 January 2027 counted both of these in
  another way.
- **`flush_us`** in `results.json` is how long the disk took to flush one small write just before that workload. The disk is shared, so compare it before you
  compare two write results.
- **Ran out of orders** means the last repeat stopped early, so it was left out.
- **Frozen** means the whole machine stopped for a moment during a repeat. If there's time, that repeat is thrown away and run again, but never more
  repeats than we keep. If counting them would move the median by more than a tenth, the result says what it would be. The JSON keeps them.

## Add a database

Write one file in [driver](driver/). It describes the container, and implements the `DB` and `Client` interfaces in
[adapter.go](driver/adapter.go). Nothing else changes. [httpstub.go](driver/httpstub.go) is the smallest example with a server.

[hemolith.go](driver/hemolith.go) is the one for Hemolith. In place of a commit, `bench.py` also takes the path of a server that's built already.
Use `--db hemolith` to measure it alone. A second way to ask the same server gives that one's name in `SameServerAs`.
