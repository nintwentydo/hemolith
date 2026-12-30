"""Compares hemolith.search with a separate Python version of the same rules, bit for bit.

Build the program, then run this with any Python 3.9 or later. It needs no packages:

    blood build hemolith.search_check.main --release -o search_check
    python3 hemolith/search_check/check.py ./search_check [SEED]

The rules it follows are in hemolith/search/compare.blood. It counts the kinds of case it tried, and
fails if a seed misses any that matter.
"""

import functools
import math
import operator
import random
import struct
import subprocess
import sys

COSINE, EUCLIDEAN, DOT = 0, 1, 2
NAMES = ["cosine", "euclidean", "dot"]
MOST = 2**64 - 1
LONGEST = 16000
# The search on many cores gives each piece of work about this many numbers.
CHUNK_NUMBERS = 262144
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
    """Adds in 16 lanes, one term at a time, then folds the lanes in half. Python's sum() corrects its
    rounding, so it can't be used here."""
    lanes = [functools.reduce(operator.add, terms[i::16], 0.0) for i in range(16)]
    while len(lanes) > 1:
        half = len(lanes) // 2
        lanes = [lanes[i] + lanes[i + half] for i in range(half)]
    return lanes[0]


def distance(measure, a, b):
    if measure == EUCLIDEAN:
        return math.sqrt(add_up([(x - y) * (x - y) for x, y in zip(a, b)]))
    if measure == DOT:
        return 0.0 - add_products(a, b)
    return min(max(unlimited_cosine(a, b), 0.0), 2.0)


def unlimited_cosine(a, b):
    """Rounding can take this just past 0 or 2."""
    return 1.0 - add_products(a, b) / math.sqrt(add_products(a, a) * add_products(b, b))


def add_products(a, b):
    return add_up(list(map(operator.mul, a, b)))


def vector_error(numbers, declared):
    if not 1 <= declared <= LONGEST:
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


# Random cases. Each gives the bytes to send, the lines to expect, and names for the kinds of case it is.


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


def vector_case(r, count=None, declared=None, bad_rate=0.4):
    count = r.choice([0, 1, 2, 15, 16, 17, 40]) if count is None else count
    numbers = [r.choice([number(r, "any"), r.uniform(-9, 9), 10 ** r.uniform(-60, 38), -0.0]) for _ in range(count)]
    if count and r.random() < bad_rate:
        halfway = 340282356779733661637539395458142568448.0
        bad = BAD + [1e39, -1e300, halfway, math.nextafter(halfway, 0)] if hasattr(math, "nextafter") else BAD + [1e39]
        numbers[r.randrange(count)] = r.choice(bad)
    declared = r.choice([count] * 12 + [0, count + 1, LONGEST + 1, MOST]) if declared is None else declared
    sent = wholes(0, declared, count) + struct.pack(f"<{count}d", *numbers)
    want = vector_error(numbers, declared) or show_vector([to_f32(x) for x in numbers])
    return sent, [want], vector_kinds("f64 input", want, numbers, declared)


def bytes_case(r):
    declared = r.choice([0, 1, 2, 5, 17])
    size = r.choice([declared * 4, declared * 4, declared * 4, r.randrange(80)])
    return bytes_of_size(r, declared, size, r.random() < 0.5)


def bytes_of_size(r, declared, size, all_finite):
    data = bytes(r.choice([255, r.randrange(256)]) for _ in range(size))
    if all_finite:
        numbers = [r.choice([number(r, "any"), number(r, "any"), -0.0]) for _ in range(size // 4)]
        data = b"".join(struct.pack("<f", x) for x in numbers) + data[: size % 4]
    numbers = [x for (x,) in struct.iter_unpack("<f", data[: size // 4 * 4])]
    if not 1 <= declared <= LONGEST:
        want = "error vector_declared_length row=- at=-"
    elif size != declared * 4:
        want = "error vector_byte_count row=- at=-"
    else:
        want = vector_error(numbers, declared) or show_vector(numbers)
    return wholes(1, declared, size) + data, [want], vector_kinds("bytes", want, numbers, declared)


def vector_kinds(source, want, numbers, declared):
    kinds = [f"{source}: {want.split()[0] if want[0] == 'v' else want.split()[1]}"]
    if want[0] == "v" and any(x == 0 and math.copysign(1, x) < 0 for x in numbers):
        kinds.append(f"{source}: a negative zero")
    if len(numbers) == declared > LONGEST:
        kinds.append(f"{source}: really is too long")
    if len(numbers) == LONGEST and want[0] == "v":
        kinds.append(f"{source}: the longest allowed")
    return kinds


def top_case(r):
    count = r.choice([0, 1, 5, 60])
    spread = r.choice([[-1.0, -0.0, 0.0, 1.0], [r.gauss(0, 9) for _ in range(99)], [math.inf, -math.inf, 0.0]])
    hits = [(r.choice(spread), r.choice([r.randrange(8), MOST - r.randrange(3)])) for _ in range(count)]
    if count and r.random() < 0.2:
        for _ in range(r.randint(1, 2)):
            at = r.randrange(count)
            hits[at] = (math.nan, hits[at][1])
    limit = r.choice([0, 1, 3, 10, count, MOST])
    largest = r.randrange(2)
    sent = wholes(2, largest, limit, count) + b"".join(struct.pack("<dQ", *h) for h in hits)
    kind = "results: " + ("largest" if largest else "smallest")
    # The first one offered stops everything, even when nothing would be kept.
    for value, row in hits:
        if math.isnan(value):
            return sent, [f"error value_not_a_number row={row} at=-"], [kind + " with a NaN"]
    return sent, [show_hits(hits, limit, largest)], [kind]


def random_search(r, measure=None, trouble=None):
    measure = r.randrange(3) if measure is None else measure
    trouble = trouble or r.choice(["none"] * 30 + ["bad number"] * 4 + TROUBLES)
    length = r.choice([1, 2, 3, 15, 16, 17, 31, 32, 33, 70])
    count = r.choice([1, 2, 10, 40] if trouble in STORED_TROUBLES else [0, 1, 2, 10, 40])
    query, vectors = random_vectors(r, length, count, r.choice(KINDS))
    if trouble == "query is empty":
        query = []
    elif trouble == "query is zeros":
        query = [0.0] * length
    elif trouble == "query has a bad number":
        query[r.randrange(length)] = r.choice(BAD)
    elif trouble == "query is out of range":
        query[r.randrange(length)] = r.choice([1e39, -1e300])
    elif trouble == "a stored vector is zeros":
        vectors[r.randrange(count)] = [0.0] * length
    stored = [x for v in vectors for x in v]
    if trouble == "bad number":
        stored[r.randrange(len(stored))] = r.choice(BAD)
    elif trouble == "stored numbers are missing":
        stored = stored[: r.randrange(len(stored))]
    rows = row_numbers(r, count)
    # One rate for the whole case, or nearly every case would pass about half its rows.
    rate = r.choice([0, 0.05, 0.5, 0.95, 1])
    passing = {row for row in rows if r.random() < rate}
    return search_case(measure, r.choice([0, 1, 1, 3, 10, count, MOST]), query, rows, passing, stored)


STORED_TROUBLES = ["bad number", "a stored vector is zeros", "stored numbers are missing"]
TROUBLES = STORED_TROUBLES + ["query is empty", "query is zeros", "query has a bad number", "query is out of range"]


def random_vectors(r, length, count, kind):
    """A query, and vectors to search. None of them is all zeros."""
    query = [number(r, kind) for _ in range(length)]
    vectors = [[number(r, kind) for _ in range(length)] for _ in range(count)]
    for i in range(count):
        # Copies and exact multiples of other vectors make ties. Multiples of the query push cosine
        # to its limits.
        if r.random() < 0.2:
            vectors[i] = list(r.choice(vectors))
        elif r.random() < 0.2:
            vectors[i] = scaled(query, r.choice([1.0, 2.0, -1.0, 3.0])) or vectors[i]
    for v in [query] + vectors:
        v[0] = v[0] or 1.0
    return query, vectors


def scaled(vector, times):
    out = [to_f32(x * times) for x in vector]
    return None if None in out else out


def row_numbers(r, count):
    return [r.randrange(max(1, count)) + r.choice([0, 0, 2**40]) for _ in range(count)]


def big_search(r, measure, length, count, bad_chunks=0):
    """Big enough that the search on many cores splits it up. Always has an answer, unless some of
    its chunks are given a bad number."""
    query, vectors = random_vectors(r, length, count, r.choice(["plain", "whole", "huge"]))
    rows = row_numbers(r, count)
    rate = r.choice([0.5, 1])
    passing = {row for row in rows if r.random() < rate}
    chunk = CHUNK_NUMBERS // length
    chunks = [range(start, min(start + chunk, count)) for start in range(0, count, chunk)]
    for some in r.sample(chunks, bad_chunks):
        i = r.choice(some)
        passing.add(rows[i])
        vectors[i][r.randrange(length)] = r.choice(BAD)
    sent, lines, kinds = search_case(measure, r.choice([1, 10, count, MOST]), query, rows, passing, [x for v in vectors for x in v])
    kinds.append(f"big search: {NAMES[measure]} " + (f"with {bad_chunks} bad chunks" if bad_chunks else "answered"))
    assert len(chunks) > 1 and (lines[0][0] == "e") == (bad_chunks > 0)
    return sent, lines, kinds


def past_limit_search(r, limit):
    """A cosine that rounding takes below 0 or past 2. Both are rare, so this looks for one."""
    for _ in range(2000):
        query = [number(r, "huge") for _ in range(1000)]
        vector = scaled(query, 0.7 if limit == 0 else -0.7)
        raw = unlimited_cosine(query, vector)
        if raw < 0 if limit == 0 else raw > 2:
            other = [number(r, "huge") for _ in range(1000)]
            return search_case(COSINE, 3, query, [4, 7], {4, 7}, vector + other)
    raise AssertionError(f"no cosine past {limit} was found")


def search_case(measure, limit, query, rows, passing, stored):
    want = search(measure, limit, query, rows, passing, stored)
    if want[0] == "e":
        code, row = want.split()[1:3]
        whose = "query" if row == "row=-" and code != "vector_block" else "stored"
        kinds = [f"search: {NAMES[measure]}, {whose} {code}"]
    else:
        kinds = [f"search: {NAMES[measure]} answered"]
        if rows and not passing:
            kinds.append("search: no row passes")
        if measure == COSINE:
            shown = {int(x.split(":")[0]) for x in want.split()[1:]}
            narrow = [to_f32(x) for x in query]
            for i, row in enumerate(rows):
                # Rows can share a number, so only one that's there once is sure to be the one shown.
                if row in shown and rows.count(row) == 1:
                    raw = unlimited_cosine(narrow, stored[i * len(query) : (i + 1) * len(query)])
                    kinds += ["search: cosine held at 0"] * (raw < 0) + ["search: cosine held at 2"] * (raw > 2)
    sent = (
        wholes(3, measure, limit, len(query))
        + struct.pack(f"<{len(query)}d", *query)
        + wholes(len(rows), *rows)
        + wholes(len(passing), *passing)
        + wholes(len(stored))
        + struct.pack(f"<{len(stored)}f", *stored)
    )
    # One line for each way to search. A block of the wrong size can't be offered one row at a time.
    return sent, [want] * (2 if "vector_block" in want else 3), kinds


# Every seed has to try all of these. Without them, a mistake could get past.
NEEDED = (
    [
        f"{source}: {what}"
        for source in ("f64 input", "bytes")
        for what in ("vector", "a negative zero", "vector_not_finite", "vector_declared_length", "really is too long", "the longest allowed")
    ]
    + ["f64 input: vector_length", "f64 input: vector_out_of_range", "bytes: vector_byte_count"]
    + [f"results: {best}{nan}" for best in ("largest", "smallest") for nan in ("", " with a NaN")]
    + [f"search: {name} answered" for name in NAMES]
    + [f"search: {name}, stored {code}" for name in NAMES for code in ("vector_not_finite", "vector_block")]
    + [f"search: {name}, query {code}" for name in NAMES for code in ("vector_not_finite", "vector_out_of_range", "vector_declared_length")]
    + ["search: cosine, query vector_zero", "search: cosine, stored vector_zero"]
    + ["search: no row passes", "search: cosine held at 0", "search: cosine held at 2"]
    + [f"big search: {name} {what}" for name in NAMES for what in ("answered", "with 2 bad chunks")]
)


def main():
    program = sys.argv[1]
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    r = random.Random(seed)
    cases = []
    for _ in range(600):
        cases += [vector_case(r), bytes_case(r), top_case(r)]
    for length in (LONGEST, LONGEST + 1):
        for bad in (0, 1):
            cases += [vector_case(r, length, length, bad), bytes_of_size(r, length, length * 4, not bad)]
    cases += [random_search(r) for _ in range(2700)]
    # Twenty of each, so that no seed misses any.
    for measure in (COSINE, EUCLIDEAN, DOT):
        cases += [random_search(r, measure, trouble) for trouble in TROUBLES for _ in range(20)]
    cases += [past_limit_search(r, limit) for limit in (0, 2) for _ in range(3)]
    for measure in (COSINE, EUCLIDEAN, DOT):
        cases += [big_search(r, measure, *size) for size in [(3072, 200), (384, 1500), (16000, 40), (70, 9000)]]
        cases += [big_search(r, measure, *size, bad_chunks=2) for size in [(3072, 260), (100, 7000)]]

    sent = b"".join(case[0] for case in cases)
    run = subprocess.run([program, "answer"], input=sent, stdout=subprocess.PIPE, check=True)
    got = run.stdout.decode().splitlines()
    want = [line for case in cases for line in case[1]]
    seen = dict.fromkeys(NEEDED, 0)
    at = wrong = 0
    for i, (_, lines, kinds) in enumerate(cases):
        for kind in set(kinds):
            seen[kind] = seen.get(kind, 0) + 1
        if got[at : at + len(lines)] != lines:
            wrong += 1
            if wrong <= 5:
                print(f"case {i} ({', '.join(kinds)})\n  want {[x[:200] for x in lines]}\n  got  {[x[:200] for x in got[at : at + len(lines)]]}")
        at += len(lines)
    for kind in sorted(seen):
        print(f"{seen[kind]:6} {kind}")
    missed = [kind for kind in NEEDED if seen[kind] == 0]
    for kind in missed:
        print(f"NEVER TRIED: {kind}")
    print(f"seed {seed}: compared {len(cases)} cases and {len(want)} answers, {wrong} wrong, {len(missed)} kinds never tried")
    if wrong or missed or len(got) != len(want):
        sys.exit(1)


if __name__ == "__main__":
    main()
