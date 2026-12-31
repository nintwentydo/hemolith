"""Does to SQLite what main.blood does to Hemolith, with the same rows: python3 sqlite.py NEW_FILE ROWS [CACHE_MB]"""
import resource
import sqlite3
import sys
import time

MASK = (1 << 64) - 1


def mix64(x):
    """The same as Blood's std.hash.mix64, so that both have the same rows."""
    x = (x ^ x >> 33) * 18397679294719823053 & MASK
    x = (x ^ x >> 33) * 14181476777654086739 & MASK
    return x ^ x >> 33


def items(rows):
    for i in range(rows):
        mixed = mix64(i + 0x9E3779B9 & MASK)
        yield f"C{mixed % 100_000_000_000}-{i}", mixed % 1_000_000, i % 5000, f"item number {i}"


CHANGES = [
    ("make an index", ["create index by_code on Item (code)"]),
    ("make an index on two whole numbers", ["create index by_qty on Item (qty, price)"]),
    # SQLite can't change a column's type, so this is the way its manual gives. The indexes that use the field come back too, as in Hemolith.
    ("change a type, so every row is written again", [
        "create table New (id integer primary key, code text not null, price text not null, qty int not null, note text) strict",
        "insert into New select id, code, printf('%d.00', price), qty, note from Item", "drop table Item", "alter table New rename to Item",
        "create index by_code on Item (code)", "create index by_qty on Item (qty, price)"]),
    ("add a unique rule", ["create unique index one_code on Item (code)"]),
    ("need a value", ["select count(*) from Item where note is null"]),
    # A check can't be added to a table that's there already, so this reads the rows the way SQLite would have to.
    ("add a check", ["select count(*) from Item where not price >= 0"]),
    ("add a check that some rows break", ["select count(*) from Item where not qty != 4999"]),
    ("drop an index", ["drop index by_qty"]),
    ("drop the table", ["drop table Item"]),
]


def main():
    path, rows, cache = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 256
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("pragma journal_mode = wal")
    db.execute("pragma synchronous = full")
    db.execute(f"pragma cache_size = -{cache * 1024}")
    db.execute("create table Item (id integer primary key, code text not null, price int not null, qty int not null, note text) strict")
    db.execute("begin")
    start = time.perf_counter()
    db.executemany("insert into Item (code, price, qty, note) values (?, ?, ?, ?)", items(rows))
    db.execute("commit")
    print(f"add {rows} rows (mostly Python's time): {(time.perf_counter() - start) * 1000:.0f} ms", flush=True)
    for what, commands in CHANGES:
        start = time.perf_counter()
        db.execute("begin")
        for c in commands:
            db.execute(c).fetchall()
        db.execute("commit")
        ms = (time.perf_counter() - start) * 1000
        print(f"{what}: {ms:.0f} ms, {ms * 1e6 / rows:.0f} ns a row", flush=True)
    print(f"at most {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024} MB in all")


if __name__ == "__main__":
    main()
