## Read this first

**These are first numbers from a busy machine. Use them for rough size, not as targets yet.** Take the targets from a `final` run on a quiet machine.

- **Other work ran the whole time,** on the same disk and sometimes on the cores we were timing on. Many rows are marked unsteady, and some databases
  were measured at a worse moment than others. For reads, a gap of less than about double could be the machine.
- **For writes, even a big gap can be the disk.** Nearly every write waits for it, and other programs were using it. One small flush took
  anywhere from 0.7 to 7.5 ms. That time is above each write table, so compare it first.
- **SQLite runs inside the client,** so its requests never leave the program. Requests to Postgres, Neo4j and Hemolith go to another program and
  back. The two stand-ins show about what that costs.
- **Each workload was warmed up first,** until requests stopped getting cheaper or 4 minutes had passed. A row says so if it might not have been long enough.
  `delete_order` is the main one. Warming it up stops once a quarter of the orders are gone, so that there are enough left to time.

**Not run yet:**

- **`mixed`** on small. It was still waiting for its turn when this page was made.
- **Nothing on the large data has been timed.** It's loaded in all three databases, and every answer they gave was right.
- **Postgres at `serializable`,** which is closer to what Hemolith will do.
- **The `final` preset,** with five repeats of 10 seconds. These are three repeats of 3 seconds.
- **Writing to a clone against writing to a full copy.** It only matters for the large data, where writes start from clones. On small, each write
  workload started from a full copy.

**About the client:** it changed after these were timed, but the part that sends and times requests didn't. The changes were to how saved rows are read
back, when the disk's flush time is taken, and which mistakes `plant` makes.

**About the times:** the steps were run in parts, side by side, on a busy machine, so there's no `steps.json` here. Loading the large data took SQLite
12 minutes, Postgres 15 and Neo4j 33, with all three going at once.
