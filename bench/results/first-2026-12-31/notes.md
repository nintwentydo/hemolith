## Read this first

**These are first numbers from a crowded machine. Use them for rough size, not as targets yet.** Take the targets from a `final` run on a quiet machine.

- **Other work ran the whole time.** It used the same disk, and sometimes the cores we were timing on. Many rows are marked unsteady, and some
  databases were measured at a worse moment than others. A gap of less than about double could be the machine.
- **Freezes weren't watched for at first.** The first two rounds on the small data have no record of them, so an odd number there may be one.
- **The large numbers are rough.** Four workloads shared each server, and settling one pushed out what another had warmed up. `bench.py` now
  gives each its own server on the large data, but these haven't been run again.
- **Neo4j hasn't been timed on the large data.**
- **The large Postgres data** had its statistics gathered again and its spare log trimmed by hand after loading. The load step now does both.
