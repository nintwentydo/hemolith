# Performance baselines

Hemolith can't be measured yet. This folder measures three databases people already use, on one machine, so that Hemolith's speed targets come from
real numbers. When Hemolith can answer the same questions, it gets measured the same way and the results get published, losses included.

- [WORKLOADS.md](WORKLOADS.md) says what each workload asks, and what the right answer is.
- [results](results/) has the numbers.
- [settings](settings/) has each database's schema, queries and settings, with a reason beside every setting that isn't the default.

**These are not LDBC Benchmark Results,** and the everyday workloads aren't derived from any TPC benchmark. The questions and the data generator
are our own, and nobody has audited them.

## Run it

You need Linux with cgroup v2, Docker, Python 3.11 or later, and about 150 GB free on a real disk that can clone files (XFS or Btrfs).

```sh
python3 bench/bench.py all --size small --preset first    # build, generate, load, check, time, report
python3 bench/bench.py all --size large --preset final --no-lock --server-cores 0-7 --client-cores 8-15
python3 bench/bench.py compare RESULTS_FOLDER ANOTHER_FOLDER
```

Each step also runs alone: `build`, `gen`, `answers`, `load`, `check`, `safety`, `clone-test`, `plant`, `time` and `report`. Finished steps are
skipped, so an interrupted run picks up where it stopped. `--again` repeats a step. `--help` lists the rest, such as folders and cores.
`time` prints an estimate before it starts.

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
| SQLite 3.55 | Inside the client, in one container. **It skips the network completely**, so its short reads aren't a like-for-like comparison |
| HTTP and JSON only | Not a database. A small server that answers from memory. It shows the most HTTP and JSON would let Hemolith do |
| Harness only | Not a database. The client answers itself. It shows the most the client can do |

Each client sends its next request as soon as it has the last answer. Real users don't wait for each other like that, so **these numbers hide the
queueing that a busy app would see**. A slow moment also gets fewer requests, which flatters the slowest times.

## How it's kept fair

- **Same limits.** Each database gets the same four cores, the same disk, and 3 GB of memory with no swap. Linux's file cache counts towards the
  3 GB. The cap is read back from the kernel, and files are dropped from the cache before each start.
- **Same rules.** Unique emails and SKUs, references that must exist, and no negative stock. Neo4j Community can't enforce the last one, so its query checks.
- **Same safety.** Every database flushes every commit to disk. We count the flush calls with `strace` instead of trusting the settings.
- **Same start.** Each write workload starts from a new copy of the same loaded database. Data files are cloned. Log files are really copied,
  because the first write to a cloned block is slower.
- **Tuned.** Each database is set up the way its own documentation advises. What we tried is below.
- **Warmed up.** Each workload runs until its speed settles, before any timing. The JSON has the speed for each second of that.
- **IDs are whole numbers**, because that's what an expert would pick for these three. Hemolith's IDs are UUIDv7, so its adapter will make one from each number.

### Differences you should know about

- **Isolation:** Postgres and Neo4j run at their default, read committed. SQLite only ever runs one write at a time, which is stricter. Hemolith will
  act as if writes ran one at a time too, so it'll be doing more than the first two do here.
- **Checksums:** Postgres checks every page it reads, which is its default. SQLite doesn't.
- **SQLite's link questions** use many small queries from the client. That's normal for a database inside the app, and would be slow over a network.
- **SQLite's writers** queue on a lock in the client, in order. Without it they'd sleep and try again.

## How we know the answers are right

A database that's fast and wrong is no use, so nothing is timed until every answer is checked.

1. [oracle.py](oracle.py) works out the right answers from the CSV files alone. It shares no code with the client.
2. Each database answers every question in the pool, and the oracle marks them. It proves each route step by step.
3. Every timed answer is compared too. One wrong answer voids that measurement.
4. After every write run, counts and sums must equal the loaded data plus what the database said it saved, and a sample is read back.

`bench.py plant` makes mistakes on purpose and fails if a check misses one. The results folder has what each check caught.

## Reading the results

- **Per second** is the median of the repeats. **Spread** is the highest repeat minus the lowest, over the median.
- The 95th percentile needs at least 200 requests, and the 99th needs 1,000. Otherwise there's a dash.
- **Timed out** requests are failures and are always shown.
- **Client was the limit** means the client used over 80% of its cores, so the database could have gone faster.
- **Void** means don't use the number.

## Add a database

Write one file in [driver](driver/), such as `hemolith.go`. It describes the container, and implements the `DB` and `Client` interfaces in
[adapter.go](driver/adapter.go). Nothing else changes. [httpstub.go](driver/httpstub.go) is the smallest example with a server.
