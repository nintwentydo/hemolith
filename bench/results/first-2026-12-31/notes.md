## Read this first

**These are first numbers from a crowded machine. Use them for rough size, not as targets yet.** Take the targets from a `final` run on a quiet machine.

- **Other work ran the whole time.** It used the same disk, and sometimes the cores we were timing on. Many rows are marked unsteady, and some
  databases were measured at a worse moment than others. A gap of less than about double could be the machine.
- **Freezes weren't watched for at first.** The first two rounds on the small data have no record of them, so an odd number there may be one.
- **SQLite's `products_by_category` is about three times too slow here with 8 or 32 clients.** It was timed with the C library's own memory allocator,
  which makes threads wait for each other. The driver has since switched to mimalloc. The three other questions we compared weren't affected.
- **Some rows are void.** Neo4j's `customer_orders` and `products_by_category`, and Postgres's `products_by_category`, came from a planning mistake of
  ours, since fixed: other writes had changed the data those questions expected. For Neo4j's `delete_order`, 11 writes failed while warming up and we
  couldn't tell if they were saved. The counts say they weren't. We don't know the cause: leaving connections idle for four minutes didn't bring it back.
- **The large numbers are rough.** Four workloads shared each server, and settling one pushed out what another had warmed up. `bench.py` now
  gives each its own server on the large data, but these haven't been run again.
- **Neo4j hasn't been timed on the large data.** Its answers there are all right.
- **The large Postgres data** had its statistics gathered again and its spare log trimmed by hand after loading. The load step now does both.
