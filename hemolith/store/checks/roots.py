#!/usr/bin/env python3
"""Checks the store's root slots against the rule in the store's README.

    python3 hemolith/store/checks/roots.py [--seeds N] [--release] [--notes FOLDER]

The rule is written out again here, in Python, by reading the README and not the code. This runs two of the store's tests, and they leave
notes in a folder. One says which slot comes next for every way that five slots can be. The other says everything that the store did to its
files, on a pretend disk where a lot goes wrong. This goes through both.

With --notes it only reads the notes that are in that folder already.
"""
import argparse, collections, os, pathlib, struct, subprocess, sys, tempfile, zlib

PAGE = 8192
SLOTS = 5
OPENING = 1 << 32
ROOT = pathlib.Path(__file__).resolve().parents[3]


class Wrong(Exception):
    pass


def must(true, why):
    if not true:
        raise Wrong(why)


# What's known about a slot. A root is (number, everything else in it).
FREE, UNREADABLE, FAILED = 'free', 'unreadable', 'failed'


def may_be_next(slots):
    """Every slot that the rule allows. There can be more than one when roots have the same number, because then it doesn't matter which."""
    roots = [(i, s) for i, s in enumerate(slots) if isinstance(s, tuple)]
    if len(roots) < 2:
        # Nothing can be left to spare, so only one that has nothing in it.
        free = {i for i, s in enumerate(slots) if s == FREE}
        return {min(free)} if free else {None}
    answers = set()
    top = max(s[0] for _, s in roots)
    for first, a in roots:
        if a[0] != top:
            continue
        rest = [(i, s) for i, s in roots if i != first]
        below = max(s[0] for _, s in rest)
        for second, b in rest:
            if b[0] != below:
                continue
            apart = a[0] - b[0]
            unreadable = {i for i, s in enumerate(slots) if s == UNREADABLE}
            free = {i for i, s in enumerate(slots) if s == FREE}
            old = [(i, s) for i, s in rest if i != second]
            if unreadable and (apart < OPENING or (apart == OPENING and a[1] == b[1])):
                answers |= {min(unreadable)}
            elif free:
                answers |= {min(free)}
            elif old:
                least = min(s[0] for _, s in old)
                answers |= {i for i, s in old if s[0] == least}
            else:
                answers |= {None}
    return answers


def check_choices(text):
    """The answer for every way that five slots can be, in the order that the test goes through them."""
    numbers = [OPENING + 1, OPENING + 2, 2 * OPENING + 1, 2 * OPENING + 2, 3 * OPENING + 1]
    kinds = [FREE, UNREADABLE, FAILED] + [(n, other) for n in numbers for other in (False, True)]
    must(len(text) == len(kinds) ** SLOTS, f'there are {len(text)} answers and not {len(kinds) ** SLOTS}')
    for n, said in enumerate(text):
        slots, rest = [], n
        for _ in range(SLOTS):
            rest, kind = divmod(rest, len(kinds))
            slots.append(kinds[kind])
        allowed = may_be_next(slots)
        must((None if said == '-' else int(said)) in allowed, f'the slots are {slots}, the rule says {allowed}, and the store says {said}')
    return len(text)


class Root:
    """What's in a slot, read without the store's help."""
    def __init__(self, short):
        body, crc = short.split('/')
        body = bytes.fromhex(body)
        self.empty = not body and crc == '00000000'
        self.good = False
        whole = body + bytes(PAGE - 4 - len(body))
        if len(body) > PAGE - 4 or zlib.crc32(whole) != struct.unpack('<I', bytes.fromhex(crc))[0]:
            return
        magic, self.place, self.number = struct.unpack_from('<IIQ', whole)
        self.good = magic == 0x31526D48
        # Everything after the number. `about` is what a tidy-up changes, and `known` is what a small save can change.
        self.rest = whole[16:]
        size = struct.unpack_from('<H', whole, 66)[0]
        must(size == 44, f'a root has {size} extra bytes')
        self.about, self.known = whole[16:68 + 20], whole[68 + 20:68 + 44]


class Opening:
    """One time that the database was open, from the first thing it did to its files."""
    def __init__(self, seen):
        self.seen = seen
        self.slots = [None] * SLOTS
        self.stage = 'flushing'
        self.rounds = 0
        self.due = 0                # what comes next in this round of flushes
        self.round_failed = False
        self.failed_once = False    # whether anything at all has gone wrong
        self.failed_reads = collections.Counter()
        self.root = None            # the newest one, and how many slots it's safe in
        self.copies = 0
        self.writing = None         # the slot that has been written and not flushed
        self.loose = False          # whether there are pages that no flush has covered yet
        self.stopped = False
        self.is_open = False

    def step(self, line):
        what, *rest = line.split(' ')
        failed = rest[-1:] == ['failed']
        self.failed_once |= failed
        getattr(self, 'on_' + what)([r for r in rest if r != 'failed'], failed)

    def on_open(self, rest, failed):
        pass

    def on_look(self, rest, failed):
        raise Wrong("it read a slot the ordinary way, and Linux may show what the disk doesn't have")

    # First everything that may still be waiting from before is flushed.
    def in_round(self, what, failed):
        order = ['write lock', 'flush lock', 'flush folder', 'flush data']
        must(self.rounds < 2, 'it went on after two rounds of flushes that failed')
        must(what == order[self.due], f'it did "{what}" when it was time for "{order[self.due]}"')
        self.round_failed |= failed
        # Every one gets its turn, whatever happened before it. Only a write that failed leaves nothing to flush.
        self.due += 2 if failed and what == 'write lock' else 1
        if self.due < len(order):
            return
        if self.round_failed:
            self.rounds += 1
            self.seen['a round of flushes failed'] += 1
            self.due, self.round_failed = 0, False
        else:
            self.stage = 'reading'

    def on_read(self, rest, failed):
        must(self.stage == 'reading', f'it read a slot while {self.stage}')
        slot = int(rest[0])
        must(all(s is not None for s in self.slots[:slot]) and self.slots[slot] is None, f'it read slot {slot} out of turn')
        is_half = rest[1:] == ['short']
        if failed or is_half:
            self.failed_once = True
            self.seen['only half of a slot came back'] += is_half
            self.failed_reads[slot] += 1
            if self.failed_reads[slot] == 2:
                self.slots[slot] = UNREADABLE
                self.seen['a slot was unreadable'] += 1
            return
        if self.failed_reads[slot]:
            self.seen['a slot could be read the second time'] += 1
        root = Root(rest[1])
        good = root.good and root.place == slot
        self.slots[slot] = (root.number, root.rest) if good else FREE
        if not good and not root.empty:
            self.seen['a slot was damaged'] += 1
        if good and (self.root is None or root.number > self.root.number):
            self.root = root

    def on_write(self, rest, failed):
        must(not self.stopped, 'it wrote something after it should have stopped')
        if self.stage == 'flushing':
            return self.in_round('write ' + rest[0], failed)
        must(rest[0] != 'lock', 'it wrote in the lock again')
        if rest[0] == 'slot':
            return self.write_slot(int(rest[1]), Root(rest[2]), failed)
        must(self.writing is None, 'it wrote something before it had flushed a slot')
        must(self.stage == 'going', f'it wrote in the {rest[0]} before its first root was safe')
        must(self.copies >= self.wanted, f'it wrote in the {rest[0]} while the new root was in {self.copies} slots and not {self.wanted}')
        if rest[0] == 'pages':
            self.loose = True

    def write_slot(self, slot, root, failed):
        must(root.good and root.place == slot, "it wrote something in a slot that isn't a root for it")
        must(self.writing is None, 'it wrote a second slot before it had flushed the first')
        if self.stage == 'reading':
            must(all(s is not None for s in self.slots), 'it wrote in a slot before it had read all of them')
            must(self.slots.count(UNREADABLE) < 2, "it went on with two slots that couldn't be read")
            must(self.root is not None, 'it went on without a root')
            must(root.number == self.root.number + OPENING, f'its first root is {root.number}, and the newest one was {self.root.number}')
            must(root.rest == self.root.rest, 'its first root is not the same as the newest one')
            self.stage, self.wanted, self.copies = 'going', 2, 0
        elif self.copies >= self.wanted:
            must(root.number == self.root.number + 1, f'root {root.number} comes after {self.root.number}')
            is_new = root.about != self.root.about
            must(not is_new or not self.loose, 'it wrote a root before its pages were flushed')
            self.wanted, self.copies = 2 if is_new else 1, 0
            self.seen['a tidy-up' if is_new else 'a small save'] += 1
        else:
            must((root.number, root.rest) == (self.root.number, self.root.rest), 'the second copy of a root is different')
        allowed = may_be_next(self.slots)
        must(slot in allowed, f'it wrote in slot {slot}, and the rule says {allowed}. The numbers are {[s[0] if isinstance(s, tuple) else s for s in self.slots]}')
        if self.slots[slot] == UNREADABLE:
            self.seen["a slot that couldn't be read was written over"] += 1
        self.root = root
        if failed:
            self.slot_failed(slot)
        else:
            self.writing = slot

    def slot_failed(self, slot):
        self.slots[slot], self.writing = FAILED, None
        if self.is_open:
            self.stopped = True
            self.seen['a slot failed, so it stopped'] += 1
        else:
            self.seen['a slot failed, so it took another'] += 1

    def on_flush(self, rest, failed):
        if self.stage == 'flushing':
            return self.in_round('flush ' + rest[0], failed)
        must(self.stage == 'going', f'it flushed the {rest[0]} while {self.stage}')
        if rest[0] != 'data':
            return
        if self.writing is not None:
            if failed:
                return self.slot_failed(self.writing)
            self.slots[self.writing] = (self.root.number, self.root.rest)
            self.writing = None
            self.copies += 1
            self.loose = False
        elif failed:
            # Nobody can say which pages were lost.
            self.stopped = True
            self.seen['pages were lost, so it stopped'] += 1
        else:
            self.loose = False

    def on_opened(self, rest, failed):
        must(self.stage == 'going' and self.copies >= self.wanted, 'it was open before its root was safe')
        must(self.root.number >= OPENING, 'it was open with an old number')
        self.is_open = True
        self.seen['opened'] += 1

    def on_refused(self, rest, failed):
        must(self.failed_once, f'it refused with {rest[0]}, and nothing had gone wrong')
        self.seen[f'refused with {rest[0]}'] += 1
        self.stopped = True


def check_steps(text, seen):
    day, opening, lines = '?', None, 0
    for at, line in enumerate(text.splitlines(), 1):
        try:
            if line.startswith('day '):
                day, opening = line, None
            elif line in ('cut', 'ended'):
                opening = None
                seen[line] += 1
            else:
                if line == 'open':
                    must(opening is None, 'it was opened twice')
                    opening = Opening(seen)
                must(opening is not None, f'"{line[:60]}" came before it was opened')
                opening.step(line)
                lines += 1
        except Wrong as e:
            raise Wrong(f'{day}, line {at}, "{line[:40]}": {e}')
    return lines


# If one of these never happened, the notes didn't test it.
HAS_TO_HAPPEN = [
    'opened', 'cut', 'ended', 'a tidy-up', 'a small save', 'a slot was unreadable', 'only half of a slot came back', 'a slot could be read the second time', 'a slot was damaged',
    "a slot that couldn't be read was written over", 'a slot failed, so it stopped', 'a slot failed, so it took another', 'a round of flushes failed',
    'pages were lost, so it stopped',
]


def check(folder):
    n = check_choices((folder / 'choices.txt').read_text())
    print(f'All {n:,} choices of a slot are what the rule says.')
    seen, steps = collections.Counter(), 0
    files = sorted(folder.glob('steps-*.txt'))
    must(files, 'the tests left no notes about what the store did')
    for f in files:
        try:
            steps += check_steps(f.read_text(), seen)
        except Wrong as e:
            raise Wrong(f'{f.name}, {e}')
    for what, times in sorted(seen.items(), key=lambda x: -x[1]):
        print(f'{times:>9,}  {what}')
    for what in HAS_TO_HAPPEN:
        must(seen[what], f'this never happened, so nothing tested it: {what}')
    print(f'All {steps:,} steps follow the rule.')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--seeds', type=int, default=16)
    p.add_argument('--release', action='store_true')
    p.add_argument('--notes', type=pathlib.Path)
    a = p.parse_args()
    try:
        if a.notes:
            return check(a.notes)
        with tempfile.TemporaryDirectory(prefix='hemolith-roots-') as folder:
            # With --seeds, Blood leaves out a test that has no seed. So each has a run of its own.
            for picked in (['-k', 'roots: which slot'], ['-k', 'roots: what the store does', '--seeds', str(a.seeds)]):
                run = ['blood', 'test', *(['--release'] if a.release else []), 'hemolith/store/roots_tests.blood', *picked]
                # Blood remembers that a test passed, and then it wouldn't run and leave any notes.
                r = subprocess.run(run, cwd=ROOT, env={**os.environ, 'HEMOLITH_ROOTS': folder, 'BLOOD_NO_VERDICT_CACHE': '1'})
                must(r.returncode == 0, 'the tests failed')
            check(pathlib.Path(folder))
    except Wrong as e:
        sys.exit(f'WRONG: {e}')


if __name__ == '__main__':
    main()
