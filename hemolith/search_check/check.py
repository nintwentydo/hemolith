"""Compares hemolith.search with a separate Python version of the same rules, bit for bit.

Build the program, then run this with any Python 3.9 or later. It needs no packages:

    blood build hemolith.search_check.main --release -o search_check
    python3 hemolith/search_check/check.py ./search_check [SEED]

The rules it follows are in hemolith/search/compare.blood.
"""

import math
import random
import struct
import subprocess
import sys

COSINE, EUCLIDEAN, DOT = 0, 1, 2
MOST = 2**64 - 1
F32_MAX = struct.unpack("<f", struct.pack("<I", 0x7F7FFFFF))[0]
BAD = [math.nan, math.inf, -math.inf]


def to_f32(x):
    """The nearest f32, or None if x is too big for one."""
    try:
        return struct.unpack("<f", struct.pack("<f", x))[0]
    except OverflowError:
        return None


def bits(x):
    return struct.unpack("<Q", struct.pack("<d", x))[0]


# The rules, written separately.


def add_up(terms):
    """Adds in 16 lanes, then folds the lanes in half. Python's sum() corrects its rounding, so
    it can't be used here."""
    lanes = [0.0] * 16
    for i, term in enumerate(terms):
        lanes[i % 16] += term
    while len(lanes) > 1:
        half = len(lanes) // 2
        lanes = [lanes[i] + lanes[i + half] for i in range(half)]
    return lanes[0]


def distance(measure, a, b):
    if measure == EUCLIDEAN:
        return math.sqrt(add_up([(x - y) * (x - y) for x, y in zip(a, b)]))
    product = add_up([x * y for x, y in zip(a, b)])
    if measure == DOT:
        return 0.0 - product
    lengths = math.sqrt(add_up([x * x for x in a]) * add_up([y * y for y in b]))
    return min(max(1.0 - product / lengths, 0.0), 2.0)


def vector_error(numbers, declared):
    if not 1 <= declared <= 16000:
        return "error vector_declared_length row=- at=-"
    if len(numbers) != declared:
        return "error vector_length row=- at=-"
    for at, x in enumerate(numbers):
        if not math.isfinite(x):
            return f"error vector_not_finite row=- at={at}"
        if to_f32(x) is None:
            return f"error vector_out_of_range row=- at={at}"
    return None


def show_vector(numbers):
    return "vector " + b"".join(struct.pack("<f", x + 0.0) for x in numbers).hex()


def show_hits(hits, limit, largest=False):
    """Hits are (value, row). Sorts all of them."""
    hits = sorted((-v if largest else v, row) for v, row in hits)[:limit]
    return "".join(["hits"] + [f" {row}:{bits((-v if largest else v) + 0.0)}" for v, row in hits])


def search(measure, limit, query, rows, passing, stored):
    problem = vector_error(query, len(query))
    if problem:
        return problem
    query = [to_f32(x) for x in query]
    if measure == COSINE and not any(query):
        return "error vector_zero row=- at=-"
    length = len(query)
    if len(stored) != length * len(rows):
        return "error vector_block row=- at=-"
    hits = []
    for i, row in enumerate(rows):
        if row not in passing:
            continue
        vector = stored[i * length : (i + 1) * length]
        for at, x in enumerate(vector):
            if not math.isfinite(x):
                return f"error vector_not_finite row={row} at={at}"
        if measure == COSINE and not any(vector):
            return f"error vector_zero row={row} at=-"
        hits.append((distance(measure, query, vector), row))
    return show_hits(hits, limit)


# Random cases. Each gives the bytes to send, the lines to expect, and a word that says what it hit.


def wholes(*ns):
    return struct.pack(f"<{len(ns)}Q", *ns)


def number(r, kind):
    """An f32, as a float."""
    if kind == "whole":
        return float(r.randint(-2, 2))
    if kind == "plain":
        return to_f32(r.uniform(-1, 1))
    if kind == "huge":
        return r.choice([1, -1]) * F32_MAX * r.choice([1.0, 0.5, 0.25])
    if kind == "tiny":
        return r.choice([1, -1]) * r.randint(0, 9) * 2.0**-149
    x = struct.unpack("<f", struct.pack("<I", r.getrandbits(32)))[0]
    return x if math.isfinite(x) else 1.0


KINDS = ["whole", "whole", "plain", "huge", "tiny", "any"]


def vector_case(r):
    count = r.choice([0, 1, 2, 15, 16, 17, 40])
    numbers = [r.choice([number(r, "any"), r.uniform(-9, 9), 10 ** r.uniform(-60, 38), -0.0]) for _ in range(count)]
    if count and r.random() < 0.4:
        halfway = 340282356779733661637539395458142568448.0
        bad = BAD + [1e39, -1e300, halfway, math.nextafter(halfway, 0)] if hasattr(math, "nextafter") else BAD + [1e39]
        numbers[r.randrange(count)] = r.choice(bad)
    declared = r.choice([count] * 12 + [0, count + 1, 16001, MOST])
    sent = wholes(0, declared, count) + struct.pack(f"<{count}d", *numbers)
    want = vector_error(numbers, declared) or show_vector([to_f32(x) for x in numbers])
    return sent, [want], "f64 input: " + want.split()[0]


def bytes_case(r):
    declared = r.choice([0, 1, 2, 5, 17])
    size = r.choice([declared * 4, declared * 4, declared * 4, r.randrange(80)])
    data = bytes(r.choice([255, r.randrange(256)]) for _ in range(size))
    if r.random() < 0.5:
        numbers = [r.choice([number(r, "any"), number(r, "any"), -0.0]) for _ in range(size // 4)]
        data = b"".join(struct.pack("<f", x) for x in numbers) + data[: size % 4]
    numbers = [x for (x,) in struct.iter_unpack("<f", data[: size // 4 * 4])]
    if declared == 0:
        want = "error vector_declared_length row=- at=-"
    elif size != declared * 4:
        want = "error vector_byte_count row=- at=-"
    else:
        want = vector_error(numbers, declared) or show_vector(numbers)
    return wholes(1, declared, size) + data, [want], "bytes: " + want.split()[0]


def top_case(r):
    count = r.choice([0, 1, 5, 60])
    spread = r.choice([[-1.0, -0.0, 0.0, 1.0], [r.gauss(0, 9) for _ in range(99)], [math.inf, -math.inf, 0.0]])
    hits = [(r.choice(spread), r.choice([r.randrange(8), MOST - r.randrange(3)])) for _ in range(count)]
    limit = r.choice([0, 1, 3, 10, count, MOST])
    largest = r.randrange(2)
    sent = wholes(2, largest, limit, count) + b"".join(struct.pack("<dQ", *h) for h in hits)
    return sent, [show_hits(hits, limit, largest)], "results: " + ("largest" if largest else "smallest")


def search_case(r, length=None, count=None):
    measure = r.randrange(3)
    length = length or r.choice([1, 2, 3, 15, 16, 17, 31, 32, 33, 70])
    count = r.choice([0, 1, 2, 10, 40]) if count is None else count
    kind = r.choice(KINDS)
    query = [number(r, kind) for _ in range(length)]
    vectors = [[number(r, kind) for _ in range(length)] for _ in range(count)]
    for i in range(count):
        # Copies and exact multiples of other vectors make ties. Multiples of the query push cosine
        # to its limits.
        if r.random() < 0.2:
            vectors[i] = list(r.choice(vectors))
        elif r.random() < 0.2:
            times = r.choice([1.0, 2.0, -1.0, 3.0])
            scaled = [to_f32(x * times) for x in query]
            if None not in scaled:
                vectors[i] = scaled
    if measure == COSINE:
        for v in [query] + vectors:
            if not any(v) and r.random() < 0.95:
                v[0] = 1.0
    rows = [r.randrange(max(1, count)) + r.choice([0, 0, 2**40]) for _ in range(count)]
    # One rate for the whole case, or nearly every case would pass about half its rows.
    rate = r.choice([0, 0.05, 0.5, 0.95, 1])
    passing = {row for row in rows if r.random() < rate}
    stored = [x for v in vectors for x in v]
    if stored and r.random() < 0.15:
        stored[r.randrange(len(stored))] = r.choice(BAD)
    if r.random() < 0.05:
        stored = stored[: r.randrange(len(stored) + 1)]
    limit = r.choice([0, 1, 1, 3, 10, count, MOST])
    want = search(measure, limit, query, rows, passing, stored)
    what = f"search: {['cosine', 'euclidean', 'dot'][measure]} " + (want.split()[1] if want[0] == "e" else "answered")
    sent = (
        wholes(3, measure, limit, length)
        + struct.pack(f"<{length}d", *query)
        + wholes(count, *rows)
        + wholes(len(passing), *passing)
        + wholes(len(stored))
        + struct.pack(f"<{len(stored)}f", *stored)
    )
    # One line for each way to search. A block of the wrong size can't be offered one row at a time.
    return sent, [want] * (2 if "vector_block" in want else 3), what


def main():
    program = sys.argv[1]
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    r = random.Random(seed)
    cases = []
    for _ in range(600):
        cases += [vector_case(r), bytes_case(r), top_case(r)]
    for _ in range(3000):
        cases.append(search_case(r))
    # Big enough that the many-core search splits them up.
    for length, count in [(3072, 200), (1536, 400), (384, 1500), (16000, 40), (70, 9000)]:
        cases.append(search_case(r, length, count))

    sent = b"".join(case[0] for case in cases)
    run = subprocess.run([program, "answer"], input=sent, stdout=subprocess.PIPE, check=True)
    got = run.stdout.decode().splitlines()
    want = [line for case in cases for line in case[1]]
    seen = {}
    at = wrong = 0
    for i, (_, lines, what) in enumerate(cases):
        seen[what] = seen.get(what, 0) + 1
        if got[at : at + len(lines)] != lines:
            wrong += 1
            if wrong <= 5:
                print(f"case {i} ({what})\n  want {lines}\n  got  {got[at : at + len(lines)]}"[:900])
        at += len(lines)
    for what in sorted(seen):
        print(f"{seen[what]:6} {what}")
    print(f"seed {seed}: compared {len(cases)} cases and {len(want)} answers, {wrong} wrong")
    if wrong or len(got) != len(want):
        sys.exit(1)


if __name__ == "__main__":
    main()
