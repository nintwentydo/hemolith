"""Compares how Hemolith indexes, finds and ranks text with reference.py.

    blood build hemolith.search_check.main --release -o search_check
    python3 hemolith/search_check/check_text.py ./search_check random [SEED]
    python3 hemolith/search_check/check_text.py ./search_check corpus FOLDER [PART PARTS]

FOLDER has a corpus.jsonl and a queries.jsonl, as in the BEIR collections. PART and PARTS split its
searches, to run a few at the same time.

Index entries have to be the same bytes. Found rows have to be the same rows in the same order, with
scores within one part in 10^12. The last digit can differ, because so can two versions of ln. If that
swaps two rows whose scores are that close, the swap is counted as a near tie, not as wrong.
"""

import collections
import functools
import json
import os
import random
import struct
import subprocess
import sys

import check_words
import reference

ALL = 2**64 - 1


def whole(n):
    return struct.pack("<Q", n)


def text(s):
    raw = s.encode()
    return whole(len(raw)) + raw


def wholes(ns):
    return whole(len(ns)) + b"".join(map(whole, ns))


def count(n):
    """A count as an index saves it: seven bits to a byte, lowest first."""
    out = bytearray()
    while n > 127:
        out.append(n & 127 | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


class Rows:
    """What the index should know, worked out from the texts alone."""

    def __init__(self, texts):
        self.lengths, self.lists = {}, {}
        for row in sorted(texts):
            found = collections.Counter(reference.words(texts[row]))
            self.lengths[row] = sum(found.values())
            for word, times in found.items():
                self.lists.setdefault(word, {})[row] = times
        self.words = sum(self.lengths.values())
        self.added = functools.cache(self.added)

    def entries(self, settings):
        """Every entry, straight from the table in entries.blood."""
        out = [settings]
        if self.lengths:
            out.append((b"\1", count(len(self.lengths)) + count(self.words)))
        out += [(b"\2" + struct.pack(">Q", row), count(n)) for row, n in self.lengths.items()]
        for word in sorted(self.lists):
            rows = self.lists[word]
            out.append((b"\3" + word + b"\0", count(len(rows))))
            out += [(b"\3" + word + b"\0" + struct.pack(">Q", row), count(n)) for row, n in rows.items()]
        return "".join(f"{k.hex()} {v.hex()}\n" for k, v in out)

    def added(self, word):
        rows = self.lists.get(word, {})
        return {
            row: reference.score(times, self.lengths[row], len(rows), len(self.lengths), self.words)
            for row, times in rows.items()
        }

    def scores(self, typed, every):
        """The score of every matching row, or None if nothing typed is a word."""
        groups = reference.groups(typed)
        if not groups:
            return None
        out = collections.defaultdict(float)
        for word in sorted(set(reference.words(typed))):
            for row, more in self.added(word).items():
                out[row] += more
        if every:

            def has(row, group):
                parts, joined = group
                return all(row in self.lists.get(p, ()) for p in parts) or (joined and row in self.lists.get(joined, ()))

            out = {row: score for row, score in out.items() if all(has(row, g) for g in groups)}
        return dict(out)


NO_WORDS = "error no_words row=- at=-"


def best(scores, passing, limit):
    """The best rows, and every row they could have been."""
    if scores is None:
        return NO_WORDS
    some = {row: score for row, score in scores.items() if passing is None or row in passing}
    return sorted(some.items(), key=lambda x: (-x[1], x[0]))[:limit], some


def number(bits):
    return struct.unpack("<d", whole(int(bits)))[0]


def close(a, b):
    return abs(a - b) <= 1e-12 * max(abs(a), abs(b))


near_ties = 0


def same_best(line, want):
    global near_ties
    if isinstance(want, str) or not line.startswith("hits"):
        return line == want
    want, some = want
    got = [(int(row), number(bits)) for row, bits in (x.split(":") for x in line.split()[1:])]
    if len(got) != len(want) or got != sorted(set(got), key=lambda x: (-x[1], x[0])):
        return False
    for (row, value), (_, score) in zip(got, want):
        if row not in some or not close(value, some[row]) or not close(value, score):
            return False
    near_ties += [row for row, _ in got] != [row for row, _ in want]
    return True


def same_scores(line, want):
    if isinstance(want, str) or not line.startswith("scores"):
        return line == want
    got = line.split()[1:]
    return len(got) == len(want) and all((g == "-") == (w is None) and (w is None or close(number(g), w)) for g, w in zip(got, want))


class Check:
    def __init__(self, program):
        self.program, self.input, self.wants = program, [], []
        self.counts = collections.Counter()
        self.repeats = collections.Counter()

    def ask(self, name, data, want, same=lambda line, want: line == want):
        self.input.append(data)
        self.wants.append((name, want, same))

    def run(self):
        """Compares all the answers and returns how many are wrong."""
        done = subprocess.run([self.program, "answer"], input=b"".join(self.input), stdout=subprocess.PIPE, check=True)
        lines = done.stdout.decode().split("\n")
        at = wrong = 0
        for name, want, same in self.wants:
            size = want.count("\n") + 1 if name == "entries" else 1
            line = "\n".join(lines[at : at + size])
            at += size
            self.counts[name] += 1
            if not same(line, want):
                wrong += 1
                if wrong <= 5:
                    print(f"WRONG {name}\n  got  {line[:300]}\n  want {str(want)[:300]}")
        if lines[at:] != [""]:
            wrong += 1
            print(f"WRONG number of answers: {len(lines) - 1}, not {at}")
        return wrong

    def count_repeats(self, rows, typed):
        """Counts the searches for every word that repeat something, by how they repeat it."""
        groups = [(tuple(sorted(parts)), joined) for parts, joined in reference.groups(typed)]
        found = rows.scores(typed, True)
        if found:
            shared = collections.Counter(p for parts, _ in set(groups) for p in set(parts))
            self.repeats["the same thing twice"] += len(set(groups)) < len(groups)
            self.repeats["a part twice in one thing"] += any(len(set(parts)) < len(parts) for parts, _ in groups)
            self.repeats["a part in two different things"] += any(n > 1 for n in shared.values())
        # Rows that would be wrongly found if having one joined form meant having its parts.
        have = {p: set(rows.lists.get(p, ())) for parts, _ in groups for p in parts}
        for parts, joined in groups:
            for p in parts:
                have[p] |= set(rows.lists.get(joined, ()))
        loose = [row for row in rows.lengths if groups and all(row in have[p] for p in have)]
        self.repeats["a joined form that isn't enough"] += len(loose) > len(found or ())

    def searches(self, rows, typed, passing, limits, picked):
        for every in (0, 1):
            scores = rows.scores(typed, every)
            for filtered in (0, 1):
                keep = passing if filtered else None
                for limit in limits:
                    self.ask("best rows", whole(9) + whole(every) + whole(filtered) + whole(limit) + text(typed), best(scores, keep, limit), same_best)
                found = NO_WORDS
                if scores is not None:
                    found = " ".join(["rows"] + [str(row) for row in sorted(scores) if keep is None or row in keep])
                self.ask("every row", whole(10) + whole(every) + whole(filtered) + text(typed), found)
            want = NO_WORDS if scores is None else [scores.get(row) for row in picked]
            self.ask("scores", whole(11) + whole(every) + text(typed) + wholes(picked), want, same_scores)


def settings_of(program):
    """The first entry says how the index was made. Python can't know Blood's Unicode version."""
    line = subprocess.run([program, "answer"], input=whole(7), stdout=subprocess.PIPE, check=True).stdout.decode()
    key, value = (bytes.fromhex(x) for x in line.split())
    assert key == b"\0" and value[:2] == b"\1\1" and value[2:].decode().count(".") == 2, line
    return key, value


def changes_between(old, new):
    """How many entries differ between two rows' own entries, counting the ones they share with others."""
    a = collections.Counter(reference.words(old)) if old is not None else {}
    b = collections.Counter(reference.words(new)) if new is not None else {}
    n = sum(1 if w in a and w in b else 2 for w in a.keys() | b.keys() if a.get(w) != b.get(w))
    if (old is None) != (new is None) or sum(a.values()) != sum(b.values()):
        n += 2
    return n


def check_random(program, seed, collections_count=250):
    r = random.Random(seed)
    check, settings = Check(program), settings_of(program)
    vocabulary = ["the", "a", "of", "cat", "Cat", "dog", "e-mail", "email", "SKU-1042", "sku", "1042", "東京都", "東京", "京都", "É", "e", "ß", "x.y.z", "!"]

    def some_text(longest):
        # Mostly shared words, so rows have something in common. Lower ones come up more.
        words = [vocabulary[r.randrange(r.randint(1, len(vocabulary)))] for _ in range(r.randint(0, longest))]
        if r.random() < 0.3:
            words.append(check_words.random_text(r))
        if r.random() < 0.3:
            words.append(some_repeats())
        return " ".join(words)

    def some_repeats():
        """One or a few common words, typed again and again."""
        some = r.sample(vocabulary[:8] + ["東京都"], r.randint(1, 4))
        times = r.randint(2, 6)
        return r.choice([
            lambda: " ".join(some * times),
            lambda: "-".join(some * times),
            lambda: " ".join(["-".join(some)] * times),
            lambda: "".join(some * times),
            lambda: " ".join(f"{a}-{b}" for a in some for b in some),
        ])()

    def run_together(longest):
        """Words that some rows only have run together, so a row can match in more than one way."""
        return " ".join(r.choice(["a", "b", "c", "ab", "ac", "bc", "ba", "abc"]) for _ in range(r.randint(1, longest)))

    def joined(longest):
        return " ".join(r.choice(["a-b", "a-c", "b-c", "b-a", "a-b-c", "a", "b"]) for _ in range(r.randint(1, longest)))

    for _ in range(collections_count):
        small = r.random() < 0.3
        check.input.append(whole(5))
        texts = {}
        numbers = r.choice([range(20), range(300), [2**k + d for k in range(1, 64) for d in (-1, 0)]])
        for _ in range(r.randint(1, 5)):
            data, wants = [], []
            for row in r.sample(numbers, r.randint(1, 20)):
                old, new = texts.pop(row, None), (run_together(4) if small else some_text(r.choice([1, 5, 40]))) if r.random() < 0.8 else None
                data.append(whole(row) + (whole(0) if new is None else whole(1) + text(new)))
                wants.append(changes_between(old, new))
                if new is not None:
                    texts[row] = new
            check.ask("changed entries", whole(6) + whole(len(data)) + b"".join(data), " ".join(["changes"] + [str(n) for n in wants]))
            rows = Rows(texts)
            check.ask("entries", whole(7), rows.entries(settings)[:-1])
        passing = {row for row in numbers if r.random() < 0.5}
        check.input.append(whole(8) + wholes(sorted(passing)))
        for _ in range(8):
            typed = joined(4) if small else some_text(r.choice([1, 3, 12])) if r.random() < 0.6 else some_repeats()
            check.count_repeats(rows, typed)
            check.searches(rows, typed, passing, [1, 2, 10, ALL], [r.choice(numbers) for _ in range(12)])
    return check


def check_corpus(program, folder, part, parts):
    def lines(name):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    reference.fold = functools.cache(reference.fold)
    check, settings = Check(program), settings_of(program)
    texts = {n: d["title"] + " " + d["text"] for n, d in enumerate(lines("corpus.jsonl"))}
    rows = Rows(texts)
    data = b"".join(whole(row) + whole(1) + text(t) for row, t in texts.items())
    check.ask("changed entries", whole(6) + whole(len(texts)) + data, " ".join(["changes"] + [str(changes_between(None, t)) for t in texts.values()]))
    if part == 0:
        check.ask("entries", whole(7), rows.entries(settings)[:-1])
    r = random.Random(part)
    passing = {row for row in texts if r.random() < 0.3}
    check.input.append(whole(8) + wholes(sorted(passing)))
    searches = [q["text"] for q in lines("queries.jsonl")][part::parts]
    for n, typed in enumerate(searches):
        # Every row of every search would be gigabytes, so only some ask for all of them.
        if n % 10 == 0:
            check.searches(rows, typed, passing, [1, 10, ALL], r.sample(sorted(texts), 50))
            continue
        for every in (0, 1):
            scores = rows.scores(typed, every)
            for filtered in (0, 1):
                for limit in (1, 10):
                    want = best(scores, passing if filtered else None, limit)
                    check.ask("best rows", whole(9) + whole(every) + whole(filtered) + whole(limit) + text(typed), want, same_best)
    return check


def main():
    program, kind, *more = sys.argv[1:]
    if kind == "random":
        check = check_random(program, int(more[0]) if more else 1)
    else:
        part, parts = map(int, more[1:]) if len(more) > 1 else (0, 1)
        check = check_corpus(program, more[0], part, parts)
    wrong = check.run()
    if kind == "random":
        print("searches with " + ", ".join(f"{name}: {n}" for name, n in check.repeats.items()))
        if len(check.repeats) < 4 or min(check.repeats.values()) < 20:
            print("WRONG too few of one of these to mean much")
            wrong += 1
    print(", ".join(f"{n} {name}" for name, n in check.counts.items()) + f": {wrong} wrong, {near_ties} near ties")
    sys.exit(wrong > 0)


main()
