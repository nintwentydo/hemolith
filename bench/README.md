# Performance baselines

This folder measures three databases people already use, on one machine, so that Hemolith's speed targets come from real numbers. Hemolith is
measured the same way. It isn't finished, so no results of its own are published here yet. When they are, that'll include where it loses.

- [WORKLOADS.md](WORKLOADS.md) says what each workload asks, and what the right answer is.
- [results](results/) has the numbers.
- [TARGETS.md](TARGETS.md) suggests speed targets for Hemolith. Nobody has agreed to them yet.
- [settings](settings/) has each database's schema, queries and settings, with a reason beside every setting that isn't the default.

**These are not LDBC Benchmark Results,** and the everyday workloads aren't derived from any TPC benchmark. The questions and the data generator
are our own, and nobody has audited them.

## Run it

You need Linux with cgroup v2, Docker, Python 3.11 or later, and about 150 GB free on a real disk that can clone files (XFS or Btrfs).

```sh
python3 bench/bench.py all --preset final --no-lock     # everything, on both sizes, on a machine nothing else is using
python3 bench/bench.py all --size small --preset first   # shorter runs, one size
python3 bench/bench.py compare RESULTS_FOLDER ANOTHER_FOLDER
```

`all` builds the client and Hemolith's server, then starts with the tiny data, where it checks every answer and plants mistakes to prove that the
checks work. Then it takes one size at a time: it makes the data, loads it, checks every answer, counts flushes and times everything. It writes the
results page again after each step.

`prepare` is the same without the timing. Nothing in it needs a quiet machine, so it can run in the day, and `all` finds it done in the night. Give
both the same folders and options.

Each step also runs alone: `build`, `gen`, `answers`, `load`, `check`, `safety`, `clone-test`, `plant`, `time` and `report`. Finished steps are
skipped, so an interrupted run picks up where it stopped. A step runs again if something it rests on has changed, such as the data, the questions,
the settings, the `--opt` options, the preset or Hemolith's server, and it says what changed. It doesn't notice changes to the client's own code, so use `--again` after those. `--help` lists the rest, such as folders and cores.

**A new Hemolith server doesn't load its data again.** It's checked and timed again, but with the files that an older one loaded, and the results say
which build that was. `load` first has a new server answer a question, and count and add up every row. If it can't use the files, because their
format has changed, or a sum is off, they're loaded again.
A server that doesn't start even with nothing in it is broken, so then the files stay.

**A Hemolith load that's cut off carries on** where it stopped the next time, even with another build. The page says how many goes it took, and
which builds did it. If the server dies on the way, the same run carries on up to twice. Every row is added up at the end, as always. It only starts
again from nothing if the server can't use what's there, or a sum is off. The others load fast enough to start again.

**A second configuration** has other options and a name of its own, such as `--opt log_mb=64 --tag +log64`. Give the same two to `check` and `safety`
before `time`. Proof for one configuration says nothing about another, so without its own its figures are void. It shares the data that the first one
loaded. So to try an option for loading, such as `--opt batch=1000`, leave `--tag` out and use other `--work` and `--results` folders.

**Then Hemolith's log is cleared.** Stopping its server leaves the log as it is, and every start goes through it again. Postgres clears its log by
itself when it stops. So after a load the runner starts Hemolith once more, which clears the log, and then again to see how long a start takes. The page
has both times.

**To see that everything works,** `all --size tiny --preset try` does every step in minutes. Its page starts by saying that nobody should
use its figures.

### A run that nobody watches

- **It says what it's doing.** Each line has the time in UTC. `=== part 4 of 16` says how far it is, and a line comes every five minutes even if a step has nothing to say.
- **It checks the disk first.** It stops at once if there might not be enough space.
- **One database that fails doesn't stop the others.** See below.
- **It can be stopped at any time.** The databases stay level, so what's finished can be compared. The page is written again after every turn, and a
  stop loses one turn at most. With `final` that's up to 40 minutes, warming up included. The same command goes on from there.
- **It ends with `ALL DONE`,** and with exit code 1 if anything failed, any result is void, or one lacks some of the numbers of clients.
- **One command says how it went:** `python3 bench/bench.py outcome --results FOLDER`. It says whether the run finished, then lists everything that failed
  and every void result, with the reason. Its exit code is 0 only if the run finished and all of it is right. Give it the run's `--data` too if the
  results are from before they kept a note of their questions.
- **Nothing can hang for ever.** Every command has a time limit, far above what it has ever needed. If the disk or Docker is stuck, the log says `STUCK:`
  after 10 or 15 minutes. What needed it counts as a failure and isn't timed, and the run goes on.
- **It has its folder to itself.** A second run in the same `--work` folder refuses to start, and so does one that would take over a container in use.

### Timing one commit again

`again.py` shows what a change to Hemolith did, without timing all four databases again. It needs a run that has finished the small data:

```sh
python3 bench/again.py COMMIT --before RESULTS --before-work WORK --data DATA --work FOLDER
```

It builds that commit, loads the small data with it, checks every answer, counts flushes and times it. The earlier run's folders are only read, and
it refuses a `--work` folder that overlaps with them, or has a link in it that leads outside. Their figures go beside the new ones. Three things are timed on Postgres in between. Postgres
hasn't changed, so if its figures have, the machine isn't as it was, and the page says so.

- **It takes about 40 minutes on a quiet machine.** With `--prepare` first, which doesn't need one, 5 of those are done already. It doesn't start on
  anything that would end after `--minutes`, and it lists what it left out.
- **The timings are shorter than in `final`:** 3 repeats of 5 seconds for reads, and 3 of 10 for writes.
- **A change only counts if it's more than two equal runs were apart:** 20% for reads and 50% for writes.
- **Only like is compared with like.** If the data, the questions, the image, the cores or the time limit differ, there's no comparison. Other settings
  or another client only get a warning, because they may be what changed. A figure of another database is left out if it wasn't made like Hemolith's.
- **It ends with 0 only if nothing is missing or void,** before or now. The page lists every gap. With `--workloads` or `--clients`, only those count.
  It doesn't start at all if the earlier run was only a trial.
- **It uses the same cores as the earlier run.** Other options are the same as for `bench.py`. `--rehearse` does all of it in a few minutes, and its
  figures mean nothing.

### When something goes wrong

A failure is written down as what it is, and the rest goes on: it **never started**, **stopped by itself**, **stopped answering**, **gave a wrong
answer**, **broke a rule** (it didn't refuse an order that it must refuse, or not properly), **couldn't do everything**, **has the wrong rows** or
**didn't flush every commit**. The page lists them at the top. Starting the same command again tries only what's missing.

**A slow request isn't a server that stopped answering.** While timing, a request that's still waiting 30 seconds after its repeat ended is given up and counts
as an error. The timing goes on if the server answers on another connection. If it doesn't, for another 15 seconds, it has stopped answering, and
there's no figure.

**A server that dies or hangs is always on the page,** also if the next try went well: when it happened, the exit code, whether Linux stopped it for its
memory, and the last lines of its log.

A failure also decides which figures can be shown. These are void, whatever their own run looked like:

- every figure of a database that gave a wrong answer or broke a rule when it was checked, on that size
- figures of a database whose answers weren't checked, or were checked with other data, questions, settings, options or another build
- figures for a workload that the database couldn't answer every question of
- write figures, if nobody counted the flushes, some were missing, or they were counted with anything else that differs
- write figures, if nobody added up the counts and sums after the writing
- figures without a note of how they were checked, or of which questions they were asked. Older results lack the second one. They still count if the
  questions in `--data` are the ones that were checked, and none of them has changed since before the timing
- figures from another build of the server than the newest ones
- a figure from before, if timing it again failed. It stays void until that works
- a figure whose own run had a wrong answer, a write that got lost, or a write that nobody knows the outcome of

A void result shows no figures anywhere on the page, and `compare` leaves it out. It says **void**, and why. That's the same for every database, because
a mistake in our client can do it too.

**The results in `results/first-2026-12-31` count as void in these tools now,** because that run kept no note of how its checks were made. Its page is
as it was. Don't make it again with `report`.

A workload that fails while it shares a server with others is tried once more by itself, so one bad workload can't take good ones with it. A server that
doesn't start three times in a row isn't tried again on that size.

`trouble.py` proves all this. It makes a real server die, hang, never start and give a wrong answer, cuts a whole run off, stops one while its first
servers are starting, and looks at what's left:

```sh
python3 bench/bench.py all --size tiny --preset try --work WORK --data DATA    # something to start from
python3 bench/trouble.py --base WORK --data DATA --work FOLDER
```

`--port-shift 1000` puts the servers on other ports, so a check can run beside a timed run. Stay under 4,600. From port
32768 on, Linux can give a client that waits for its server the very port that it's knocking on. The client is then connected to itself, and the server
can't start. Don't time writes in two runs at once. One would be flushing to the disk while the other was being timed.

**How long it takes:** about 9.5 hours for `final` on both sizes, or 4 hours for small alone. For `first` it's about 6 hours, or 2 for small alone.
Those are worked out from how long each step took on the machine in the results, which was busy. Two parts are guesses, because we haven't done
them yet: timing the large data, and a whole `final` run. Loading comes on top. It's minutes for the small data and under an hour for the large, except
for Hemolith: on a busy machine it took in 24 of the 136 million rows of the large data in 47 minutes.
`all` prints its own estimate when it starts, and `steps.json` in the results keeps the real times.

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
| Hemolith | The same. Each request goes over HTTP, as JSON, with a password |
| SQLite 3.55 | Inside the client, in one container. **It skips the network completely**, so its short reads aren't a like-for-like comparison |
| HTTP and JSON only | Not a database. A small server that answers from memory. It shows the most HTTP and JSON would let Hemolith do |
| Harness only | Not a database. The client answers itself. It shows the most the client can do |

Each client sends its next request as soon as it has the last answer. Real users don't wait for each other like that, so **these numbers hide the
queueing that a busy app would see**. A slow moment also gets fewer requests, which flatters the slowest times.

## How it's kept fair

- **Same limits.** Each database gets the same four cores, the same disk, and 3 GB of memory with no swap. Linux's file cache counts towards the
  3 GB. Both caps are read back from the kernel, and files are dropped from the cache before each start.
- **Same rules, with one gap.** Unique emails and SKUs, references that must exist, no negative stock, and quantities above zero. Neo4j Community can
  only enforce the unique ones, so its queries check references and stock. Nothing there stops a quantity of zero or less. No workload sends one.
- **Same safety.** Every database flushes every commit to disk. We count the flush calls with `strace` instead of trusting the settings.
- **Same start.** Each write workload starts from a new copy of the same loaded database. On small it's a full copy. On large that would take too
  long, so the data files are clones, and only the log files are really copied. The first write to a cloned block is slower. `clone-test` measures
  how much that matters, and it has to run on a quiet disk before anyone relies on the large write figures.
- **Cores of their own.** `--server-cores` and `--client-cores` are only used while something is timed, and one database runs at a time. Making
  data, loading and marking use `--work-cores`, and warming up uses `--quiet-sets`. If the client has too few cores, the results say it was the limit.
- **Tuned.** Each database is set up the way its own documentation advises. What we tried is below. Neo4j keeps the settings its image comes with,
  and ours are added at the end. The settings and Java options in the results are read back from the running server.
- **Warmed up.** Before any timing, each workload runs with 32 clients until requests stop getting cheaper. We compare the processor time and the disk
  reads for each request. Settling ends when none of the last three stretches beats the best one before them by more than 5%. Speed alone isn't enough: when other
  programs were using the cores, a cold Neo4j looked level too. A stretch is at least 5 seconds, and longer if the database isn't getting much
  processor time. It gets up to 4 minutes in all, and `delete_order` stops once a quarter of the orders are gone. If requests were still getting cheaper
  at the end, the result says so.
- **Never more than three settling at once,** each on its own cores.
- **Stops are shown.** When no client gets an answer for a second or more, the results say when, for how long, and how busy the disk was. An average
  would hide it. With one client, a wait only counts if it's ten times the usual one, because a slow question takes as long every time.
- **IDs are whole numbers**, because that's what an expert would pick for these three. Hemolith's IDs are UUIDv7, so its adapter makes one from each number.

### Differences you should know about

- **Isolation:** Postgres and Neo4j run at their default, read committed. SQLite only ever runs one write at a time, which is stricter. Hemolith
  acts as if writes ran one at a time too, so it does more than the first two do here.
- **Checksums:** Postgres checks every page it reads, which is its default. SQLite doesn't.
- **SQLite's link questions** use many small queries from the client. That's normal for a database inside the app, and would be slow over a network.
- **Hemolith's `friend_feed`** is one request for the newest posts of each friend, and the client picks the newest of them all. Asked for those
  directly, Hemolith reads every post there is, and takes seconds. `--opt feed=plain` times it that way.
- **Hemolith can't do `filtered_route` yet.** A search for the shortest route can't leave out some of the links, so the results say it wasn't asked.
- **Hemolith clears its log at 256 MB** (`log_mb`), where the usual is 64. Postgres gets 8 GB here. `--opt log_mb=64 --tag +log64` times Hemolith with
  the usual size, in a row of its own.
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
3. Every timed answer is compared too. One wrong answer voids that measurement.
4. After every write run, counts and sums must equal the loaded data plus what the database said it saved. They cover every row, including which
   product is on each line and how many orders have each status. A sample is read back too. On large, sums over the order lines only cover the new
   ones, because adding up all 45 million takes Neo4j too long.
5. Each database must refuse six orders that can't be right, such as one for a product that doesn't exist, and nothing may change.

The tiny data holds the awkward cases: orders and posts that share a time, and friendships made exactly on the date asked about. They're too rare
in the other two sizes to test anything, so `all` checks tiny first, and the oracle refuses to go on if tiny ever loses them.

`bench.py plant` makes mistakes on purpose and fails if a check misses one. The results folder has what each check caught.

## Reading the results

- **Per second** is the median of the repeats. **Spread** is the highest repeat minus the lowest, over the median.
- Speeds, spreads and percentiles all leave out repeats that were thrown away because the machine froze.
- **`~`** in the first table means don't lean on that number. The reasons are listed under the table.
- The 95th percentile needs at least 200 requests, and the 99th needs 1,000. Otherwise there's a dash.
- **Timed out** requests are failures and are always shown.
- **Client was the limit** means the client used over 80% of its cores, so the database could have gone faster.
- **Void** means don't use the number. The note says why.
- **Memory, after timing** is what Linux counted for each database. "Its own" leaves out files that Linux keeps in memory for it.
- **Still speeding up** means requests were still getting cheaper when timing began, so the real speed is probably higher. For writes, it can also
  mean the disk got faster or slower.
- **Other programs took** some of the timing cores means the number may be too low.
- **One flush** is how long the disk took to flush one small write just before that workload: the middle of 100. The disk is shared, so compare it
  before you compare two write results.
- **Frozen** means the whole machine stopped for a moment during a repeat. If there's time, that repeat is thrown away and run again, but never more
  repeats than we keep. If counting them would move the median by more than a tenth, the result says what it would be. The JSON keeps them.

## Add a database

Write one file in [driver](driver/). It describes the container, and implements the `DB` and `Client` interfaces in
[adapter.go](driver/adapter.go). Nothing else changes. [httpstub.go](driver/httpstub.go) is the smallest example with a server.

[hemolith.go](driver/hemolith.go) is the one for Hemolith. The `build` step builds the server too, or takes one that's built already with `--program`.
Use `--db hemolith` to measure it alone.
