"""Compare ways to choose which page to drop. Prints the share of looks that found their page in memory.

Run: python3 policies.py. It takes about 20 seconds on six cores.
"""
import bisect, random
from collections import OrderedDict, deque
from multiprocessing import Pool

MARKS = 128


class LRU:
    def __init__(s, n): s.n, s.d = n, OrderedDict()
    def look(s, p):
        if p in s.d: s.d.move_to_end(p); return True
        if len(s.d) >= s.n: s.d.popitem(last=False)
        s.d[p] = 1
        return False


class Clock:
    def __init__(s, n): s.n, s.q, s.used = n, deque(), {}
    def look(s, p):
        if p in s.used: s.used[p] = 1; return True
        if len(s.used) >= s.n:
            while True:
                old = s.q.popleft()
                if s.used[old]: s.used[old] = 0; s.q.append(old)
                else: del s.used[old]; break
        s.q.append(p); s.used[p] = 0
        return False


class S3Fifo:
    """Small queue of a tenth, main queue, and as many ghosts as frames. A page needs `need` more looks to move to main."""
    need = 1
    def __init__(s, n):
        s.n, s.small_max = n, max(n // 10, 1)
        s.small, s.main, s.freq, s.ghost = deque(), deque(), {}, OrderedDict()
    def look(s, p):
        if p in s.freq: s.freq[p] = min(s.freq[p] + 1, 3); return True
        if len(s.freq) >= s.n: s.drop()
        if p in s.ghost: del s.ghost[p]; s.main.append(p)
        else: s.small.append(p)
        s.freq[p] = 0
        return False
    def drop(s):
        while True:
            if len(s.small) >= s.small_max or not s.main:
                p = s.small.popleft()
                if s.freq[p] > s.need: s.freq[p] = 0; s.main.append(p); continue
                del s.freq[p]; s.ghost[p] = 1
                if len(s.ghost) > s.n: s.ghost.popitem(last=False)
                return
            p = s.main.popleft()
            if s.freq[p]: s.freq[p] -= 1; s.main.append(p); continue
            del s.freq[p]; return


class TwoQueues:
    """What the cache does. New pages queue first in, first out. One that comes back while it's still remembered goes to
    the main part, which is a clock. `ghosts` is how many are remembered, as a share of the frames."""
    def __init__(s, n, share=10, ghosts=0.25):
        s.n, s.new_max = n, max(n // share, 1)
        s.new, s.main, s.where, s.used = OrderedDict(), OrderedDict(), {}, {}
        s.ring, s.at = [None] * max(int(n * ghosts), 1), 0
        s.ghost = {}
        s.dropped = []
    def arrive(s, p):
        to = s.new
        if p in s.ghost: s.ring[s.ghost.pop(p)] = None; to = s.main
        to[p] = 1; s.where[p] = to; s.used[p] = 0
    def look(s, p):
        if p in s.where: s.used[p] = 1; return True
        if len(s.where) >= s.n: s.drop()
        s.arrive(p)
        return False
    def drop(s):
        if len(s.new) > s.new_max or not s.main:
            p, _ = s.new.popitem(last=False)
            if p in s.ghost: s.ring[s.ghost.pop(p)] = None
            if s.ring[s.at] is not None: del s.ghost[s.ring[s.at]]
            s.ring[s.at] = p; s.ghost[p] = s.at
            s.at = (s.at + 1) % len(s.ring)
        else:
            marks = min(len(s.main), MARKS)
            while True:
                p = next(iter(s.main))
                if marks and s.used[p]: s.used[p] = 0; marks -= 1; s.main.move_to_end(p); continue
                break
            del s.main[p]
        del s.where[p], s.used[p]
        s.dropped.append(p)


WAYS = {
    'LRU': LRU, 'clock': Clock, 'S3-FIFO': S3Fifo,
    '2Q 1/4 new, 1/1 seen': lambda n: TwoQueues(n, 4, 1.0),
    '2Q 1/4 new, 1/2 seen': lambda n: TwoQueues(n, 4, 0.5),
    '2Q 1/10 new, 1/2 seen': lambda n: TwoQueues(n, 10, 0.5),
    '2Q 1/10 new, 1/4 seen': lambda n: TwoQueues(n, 10, 0.25),
}
PAGES, LOOKS = 20_000, 600_000


def zipf(skew, count, seed):
    rnd = random.Random(seed)
    total, sums = 0.0, []
    for i in range(PAGES): total += 1 / (i + 1) ** skew; sums.append(total)
    names = list(range(PAGES)); rnd.shuffle(names)
    return [names[bisect.bisect_left(sums, rnd.random() * total)] for _ in range(count)]


def load(name, seed):
    """Returns looks as (page, whether it counts). Looks made by a scan don't count, only the ones it gets in the way of."""
    if name == 'even': r = random.Random(seed); return [(r.randrange(PAGES), 1) for _ in range(LOOKS)]
    skew = 0.99 if '0.99' in name else 0.8
    base = zipf(skew, LOOKS, seed)
    if 'changes' in name: base = base[:LOOKS // 2] + zipf(skew, LOOKS // 2, seed + 100)
    if 'scan' not in name: return [(p, 1) for p in base]
    each = 50 if '50' in name else 1
    out, scan = [], 0
    # The scan reads every page once from a third of the way through, one page for each four ordinary looks.
    for i, p in enumerate(base):
        out.append((p, 1))
        if i >= LOOKS // 3 and i % 4 == 0 and scan < PAGES:
            out.extend([(scan, 0)] * each); scan += 1
    return out


LOADS = ['even', 'Zipf 0.8', 'Zipf 0.99', 'Zipf 0.8, changes halfway', 'Zipf 0.99, changes halfway',
         'Zipf 0.8 + scan', 'Zipf 0.99 + scan', 'Zipf 0.8 + scan, 50 looks',
         'Zipf 0.99 + scan, 50 looks']


def one(job):
    name, frames, seed = job
    looks, out = load(name, seed), {}
    for way, make in WAYS.items():
        c, hits, count, warm = make(frames), 0, 0, len(looks) // 4
        for i, (p, counts) in enumerate(looks):
            found = c.look(p)
            if counts and i >= warm: hits += found; count += 1
        out[way] = hits / count
    return job, out


def compare():
    jobs = [(n, f, seed) for n in LOADS for f in (PAGES // 20, PAGES // 4) for seed in (1, 2)]
    with Pool(6) as pool: got = dict(pool.map(one, jobs, chunksize=1))
    print(f'{"":28} {"frames":>6}  ' + '  '.join(f'{w:>21}' for w in WAYS))
    for n in LOADS:
        for f in (PAGES // 20, PAGES // 4):
            row = [sum(got[(n, f, s)][w] for s in (1, 2)) / 2 for w in WAYS]
            print(f'{n:28} {f:6}  ' + '  '.join(f'{x * 100:20.2f}%' for x in row))


if __name__ == "__main__": compare()
