#!/usr/bin/env python3
"""Works out graph answers the slow, obvious way, to compare with Hemolith's.

    python3 compare.py cases.txt                 write the usual cases
    python3 compare.py big.txt --count 20000 --seed 9 --links 9
    python3 compare.py --show cases.txt 12       print every answer for line 12

It tries every route that never repeats a link, then applies the definition of
each question to that list. It has no clever search in it on purpose. It shares
no code or method with the Blood version.

One line is one graph. Lines that start with # are notes.

    one|two  LINKS  LONELY  p1 p2 p3 p4 r s c

    one, two   links go one way, or can be followed from either side
    LINKS      link:from:to:cost, joined by commas, in a shuffled order
    LONELY     rows with no links at all, joined by commas, or -
    p1..p4     paths of 1 to 4 steps
    r, s, c    reachable, shortest, cheapest

Each answer is COUNT/STARTS/ENDS. STARTS is a hash of every answer in order,
with nothing pinned. ENDS is a hash of the answers with each row pinned as the
only end in turn, in ascending row order, joined together.

The hash is the low 32 bits of 64-bit FNV-1a over the text below, as 8 hex
digits. Each answer ends with a semicolon. Links and rows are in travel order.

    r           start,end,hops;
    p1..p4, s   start,end,hops|link,link|row,row,row;
    c           start,end,hops|link,link|row,row,row|cost;

Order. The anchor is the start, or the end when only ends are pinned. "Outward"
reads a route from the anchor, "inward" reads it back towards the anchor.

    every kind   anchors by row number
    p            links read outward
    r, s         far rows by steps, then by first shortest route read outward
    c            far rows by cost, then row number
    r, s, c      an anchor's way back to itself comes after its other far rows
    s, c         within a pair, links read inward, a shorter list first
"""
import argparse
import random
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor

KINDS = ['p1', 'p2', 'p3', 'p4', 'r', 's', 'c']


class TooMany(Exception):
    pass


def every_route(links, two_way, limit):
    """Every route from every row, as (start, end, links, rows, cost)."""
    step = defaultdict(list)
    for link, a, b, cost in links:
        step[a].append((link, b, cost))
        if two_way and a != b:
            step[b].append((link, a, cost))
    out = []
    for start in sorted(step):
        todo = [((), (start,), 0)]
        while todo:
            used, rows, total = todo.pop()
            for link, end, cost in step[rows[-1]]:
                if link in used:
                    continue
                route = (used + (link,), rows + (end,), total + cost)
                out.append((start, end) + route)
                if len(out) > limit:
                    raise TooMany
                todo.append(route)
    return out


def answers(routes, kind):
    """The routes that answer a question, by its definition. Not ordered yet."""
    if kind[0] == 'p':
        return [r for r in routes if len(r[2]) == int(kind[1:])]
    size = (lambda r: r[4]) if kind == 'c' else (lambda r: len(r[2]))
    least = {}
    for r in routes:
        pair = r[:2]
        if pair not in least or size(r) < least[pair]:
            least[pair] = size(r)
    return [r for r in routes if size(r) == least[r[:2]]]


def ordered(found, kind, from_end):
    """Applies the promised order, searching from the start or from the end."""
    near, far = (1, 0) if from_end else (0, 1)
    outward = (lambda r: r[2][::-1]) if from_end else (lambda r: r[2])
    inward = (lambda r: r[2]) if from_end else (lambda r: r[2][::-1])
    if kind[0] == 'p':
        return sorted(found, key=lambda r: (r[near], outward(r)))
    if kind == 'c':
        return sorted(found, key=lambda r: (r[near], r[0] == r[1], r[4], r[far], inward(r)))
    first = {}
    for r in found:
        pair = r[:2]
        if pair not in first or outward(r) < first[pair]:
            first[pair] = outward(r)
    return sorted(found, key=lambda r: (r[near], r[0] == r[1], len(r[2]), first[r[:2]], inward(r)))


def lines(found, kind):
    seen = set()
    for start, end, links, rows, cost in found:
        head = f'{start},{end},{len(links)}'
        if kind == 'r':
            if (start, end) in seen:
                continue
            seen.add((start, end))
            yield head + ';'
        else:
            body = f'{head}|{",".join(map(str, links))}|{",".join(map(str, rows))}'
            yield body + (f'|{cost};' if kind == 'c' else ';')


def digest(texts):
    h = 0xcbf29ce484222325
    for text in texts:
        for byte in text.encode():
            h = ((h ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return f'{h & 0xffffffff:08x}'


def pick_graph(rng, max_links):
    two_way = rng.random() < 0.45
    n = rng.randint(1, 6)
    wide = rng.random() < 0.1
    top = (1 << 63) + 1000 if wide else rng.choice([9, 99, 5000])
    rows = rng.sample(range(top - 9, top + 9) if wide else range(1, top + 1), n)
    m = rng.randint(1, max_links)
    names = rng.sample(range(1, 40 if rng.random() < 0.5 else 100000), m)
    costs = rng.choice([[0], [0, 1], [0, 0, 0, 1], [0, 1, 2], [1], [1, 2, 3], [0, 5, 7, 10], [0, 2**62, 2**62 + 1]])
    loops = rng.choice([0, 0.15, 0.4])
    again = rng.choice([0, 0.2, 0.5])
    links = []
    for name in names:
        a = rng.choice(rows)
        b = a if rng.random() < loops else rng.choice(rows)
        if links and rng.random() < again:
            _, a, b, _ = rng.choice(links)
            if rng.random() < 0.4:
                a, b = b, a
        links.append((name, a, b, rng.choice(costs)))
    touched = {x for link in links for x in link[1:3]}
    return two_way, links, sorted(set(rows) - touched)


def by_hand():
    """Graphs that once caught, or could catch, a particular mistake."""
    a, b, c, d, e = 1, 2, 3, 4, 5
    ship = [(1, a, b, 500), (2, a, b, 500), (3, a, c, 700), (4, b, d, 1100), (5, c, d, 1300), (6, d, a, 1700), (7, b, b, 0)]
    yield 'the shipments', False, ship, [e]
    yield 'with a direct shipment', False, ship + [(8, a, d, 2500)], [e]
    yield 'shipments either way', True, ship, [e]
    yield 'one two-way link, no way back', True, [(1, a, b, 0)], []
    yield 'two parallel two-way links', True, [(1, a, b, 3), (2, a, b, 3)], []
    yield 'a two-way loop', True, [(1, a, a, 4)], []
    yield 'a stem to a free ring', True, [(1, a, b, 1), (2, b, c, 0), (3, c, d, 0), (4, d, b, 0)], []
    yield 'a free ring half way round', True, [(1, a, b, 1), (2, b, c, 0), (3, c, d, 0), (4, d, b, 0), (5, d, a, 1)], []
    yield 'free links on both halves', True, [(1, a, b, 1), (2, b, b, 0), (3, b, c, 1), (4, c, c, 0), (5, c, d, 1), (6, d, d, 0), (7, d, a, 1)], []
    yield 'uneven halves', True, [(1, a, b, 1), (2, b, c, 4), (3, c, a, 2), (4, a, d, 7), (5, d, a, 0)], []
    yield 'free way back through the anchor', False, [(1, a, b, 0), (2, b, a, 0), (3, a, c, 0), (4, c, a, 0), (5, a, d, 1)], []
    yield 'dead end after the only answer', False, [(1, a, b, 0), (2, b, c, 0), (3, c, d, 0), (4, d, e, 0), (5, e, d, 0), (6, d, a, 0), (7, d, d, 0)], []


def solve(job):
    two_way, links, lonely, limit, most = job
    try:
        routes = every_route(links, two_way, limit)
        found = {kind: answers(routes, kind) for kind in KINDS}
    except TooMany:
        return None
    if max(map(len, found.values())) > most:
        return None
    rows = sorted({x for link in links for x in link[1:3]} | set(lonely))
    parts = []
    for kind in KINDS:
        starts = list(lines(ordered(found[kind], kind, False), kind))
        ends = [t for row in rows for t in lines(ordered([r for r in found[kind] if r[1] == row], kind, True), kind)]
        assert len(starts) == len(ends)
        parts.append(f'{len(starts)}/{digest(starts)}/{digest(ends)}')
    text = ','.join(':'.join(map(str, link)) for link in links)
    line = f"{'two' if two_way else 'one'} {text} {','.join(map(str, lonely)) or '-'} {' '.join(parts)}"
    return line, seen_in(two_way, links, lonely, found)


def seen_in(two_way, links, lonely, found):
    """What this graph exercises, so a quiet generator can't pass unnoticed."""
    word = 'two-way' if two_way else 'one-way'
    pairs = Counter(tuple(sorted(l[1:3])) if two_way else l[1:3] for l in links)
    tied = Counter(r[:2] for r in found['c'])
    revisit = lambda kind: any(len(set(r[3][1:-1])) < len(r[3][1:-1]) or (r[0] != r[1] and {r[0], r[1]} & set(r[3][1:-1])) for r in found[kind])
    checks = {
        'loop': any(l[1] == l[2] for l in links),
        'free loop': any(l[1] == l[2] and l[3] == 0 for l in links),
        'parallel links': max(pairs.values()) > 1,
        'free link': any(l[3] == 0 for l in links),
        'row with no links': bool(lonely),
        'way back to the start': any(r[0] == r[1] for r in found['r']),
        'way back with a cost': any(r[0] == r[1] and r[4] > 0 and len(r[2]) > 2 for r in found['c']),
        'pair nobody can join': len({r[:2] for r in found['r']}) < len({x for l in links for x in l[1:3]}) ** 2,
        'tied cheapest': max(tied.values()) > 1,
        'cheapest visits a row twice': revisit('c'),
        'cheapest is not shortest': {r[:3] for r in found['c']} != {r[:3] for r in found['s']},
        'huge row number': any(x >= 1 << 62 for l in links for x in l[1:3]),
    }
    return [f'{word}, {name}' for name, hit in checks.items() if hit]


def write(args):
    rng = random.Random(args.seed)
    seen, skipped, made = Counter(), 0, 0
    with ProcessPoolExecutor(args.jobs) as pool, open(args.file, 'w') as out:
        print(f'# Written by compare.py --count {args.count} --seed {args.seed} --links {args.links}. Do not edit.', file=out)
        for name, two_way, links, lonely in by_hand():
            line, hits = solve((two_way, links, lonely, 10**6, 10**6))
            print(f'# {name}\n{line}', file=out)
        print('# made at random', file=out)
        while made < args.count:
            jobs = [(*pick_graph(rng, args.links), args.routes, args.most) for _ in range(500)]
            for result in pool.map(solve, jobs, chunksize=10):
                if result is None:
                    skipped += 1
                elif made < args.count:
                    made += 1
                    print(result[0], file=out)
                    seen.update(result[1])
    print(f'{made} graphs, {skipped} left out for having too many routes')
    for name, count in sorted(seen.items()):
        print(f'{count:6} {name}')
    wanted = {f'{w}, {n}' for w in ('one-way', 'two-way') for n in ('loop', 'free loop', 'parallel links', 'free link', 'row with no links', 'way back to the start', 'way back with a cost', 'pair nobody can join', 'tied cheapest', 'cheapest visits a row twice', 'cheapest is not shortest')}
    rare = [n for n in sorted(wanted) if seen[n] < args.count / 200]
    if rare:
        sys.exit(f'Too few graphs with: {rare}')


def show(path, number):
    text = open(path).read().splitlines()[number - 1]
    way, links, lonely, *_ = text.split()
    links = [tuple(map(int, l.split(':'))) for l in links.split(',')]
    print(text)
    routes = every_route(links, way == 'two', 10**7)
    for kind in KINDS:
        print(kind)
        for line in lines(ordered(answers(routes, kind), kind, False), kind):
            print('  ' + line)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('file', nargs='?')
    p.add_argument('--show', nargs=2, metavar=('FILE', 'LINE'))
    p.add_argument('--count', type=int, default=2500)
    p.add_argument('--seed', type=int, default=6)
    p.add_argument('--links', type=int, default=8)
    p.add_argument('--routes', type=int, default=60000, help='leave out a graph with more routes than this')
    p.add_argument('--most', type=int, default=1500, help='leave out a graph with more answers than this to one question')
    p.add_argument('--jobs', type=int, default=8)
    args = p.parse_args()
    if args.show:
        show(args.show[0], int(args.show[1]))
    elif args.file:
        write(args)
    else:
        p.error('name a file to write')
