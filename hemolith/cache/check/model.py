"""The cache's policy again, written separately and without threads, to compare with the real one.

Runs a long list of reads, puts, saves and forgets, and prints what `policy_tests.blood` has to get: how many looks hit
and missed, how many puts were refused, how many pages were dropped, and a digest of every outcome and every dropped page
in order.

Run: python3 model.py
"""
from collections import OrderedDict, deque

MASK = (1 << 64) - 1


def mix(n):
    x = (n + 0x9E3779B97F4A7C15) & MASK
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & MASK
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & MASK
    return x ^ (x >> 31)


class Cache:
    def __init__(s, frames):
        s.frames = frames
        s.new, s.main, s.unwritten = OrderedDict(), OrderedDict(), {}
        s.marked = set()
        # Page numbers, oldest first. None is a place whose page came back.
        s.gone = deque([None] * max(frames // 4, 1))
        s.most_new, s.most_unwritten = max(frames // 10, 1), frames - max(frames // 4, 1)
        s.puts = s.hits = s.misses = s.dropped = s.refused = s.digest = 0

    def tell(s, what): s.digest = mix(s.digest ^ what)
    def has(s, p): return p in s.new or p in s.main or p in s.unwritten
    def count(s): return len(s.new) + len(s.main) + len(s.unwritten)

    def forget_ghost(s, p):
        if p in s.gone: s.gone[s.gone.index(p)] = None; return True
        return False

    def arrive(s, p): (s.main if s.forget_ghost(p) else s.new)[p] = True

    def remove(s, p):
        for q in (s.new, s.main, s.unwritten): q.pop(p, None)
        s.marked.discard(p)

    def make_room(s):
        """Returns whether there's a frame to fill."""
        if s.count() < s.frames: return True
        if not s.new and not s.main: return False
        if len(s.new) > s.most_new or not s.main:
            p = next(iter(s.new))
            # The oldest place is the next to be used, whether or not its page came back.
            s.forget_ghost(p); s.gone.popleft(); s.gone.append(p)
        else:
            chances = min(len(s.main), 128)
            p = next(iter(s.main))
            while chances and p in s.marked:
                s.marked.discard(p); s.main.move_to_end(p); chances -= 1
                p = next(iter(s.main))
        s.remove(p)
        s.dropped += 1
        s.tell(p * 8 + 1)
        return True

    def read(s, p):
        if s.has(p): s.hits += 1; s.marked.add(p); s.tell(2); return
        s.misses += 1
        # With plenty of frames, a miss makes room before it reads the page, not after.
        room = s.frames >= 16 and s.make_room()
        s.tell(3)
        if room or s.make_room(): s.arrive(p)

    def put(s, p):
        """Returns a ticket, or None if there's no room."""
        if len(s.unwritten) >= s.most_unwritten + (p in s.unwritten) or not s.make_room():
            s.refused += 1; s.tell(4); return None
        s.remove(p)
        s.puts += 1
        s.unwritten[p] = s.puts
        return p, s.puts

    def written(s, ticket):
        p, n = ticket
        if s.unwritten.get(p) != n: s.tell(5); return
        del s.unwritten[p]
        s.arrive(p)
        s.tell(6)


def run(frames, pages, seed, count):
    c, tickets = Cache(frames), deque()
    for i in range(count):
        n = mix(seed + i)
        kind, a, b = n % 100, (n >> 8) % pages, (n >> 32) % pages
        p = a * b // pages                    # low numbers are much more popular
        turn = i % 5000
        # Now and then, look through the busiest pages twice, so that the clock meets a long row of marked ones.
        if turn < pages // 2: c.read(turn % (pages // 4))
        elif kind < 80: c.read(p)
        elif kind < 90:
            t = c.put(p)
            if t: tickets.append(t)
        elif kind < 99:
            if tickets: c.written(tickets.popleft())
        else: c.remove(p)
    return c


if __name__ == '__main__':
    for frames, pages, seed in ((2, 10, 1), (3, 10, 2), (10, 40, 3), (64, 400, 4), (500, 2000, 5), (2000, 9000, 6)):
        c = run(frames, pages, seed * 1_000_003, 100_000)
        print(f'    Answer {{ frames: {frames}, pages: {pages}, seed: {seed}, hits: {c.hits}, misses: {c.misses}, refused: {c.refused}, '
              f'dropped: {c.dropped}, digest: {c.digest:#018x} }},')
