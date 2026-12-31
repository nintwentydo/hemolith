"""Works out the right answers from the CSV files, and nothing else.

It never talks to a database and shares no code with the Go driver. Everything here is the
plainest method that finishes in reasonable time. The rules it follows are in WORKLOADS.md.

    python3 oracle.py answers --csv DIR --out DIR       write questions with their right answers
    python3 oracle.py compare --csv DIR --pool DIR --got DIR    check a database's full answers
    python3 oracle.py totals --csv DIR                  counts and sums for the whole data set
    python3 oracle.py after --csv DIR --pool DIR --ledger FILE  the same, after the writes in a ledger
    python3 oracle.py awkward --csv DIR --pool DIR      count the questions that would catch a query with its rules slightly wrong
"""

import argparse
import heapq
import json
import os
import random
import sys
import time
from array import array
from collections import Counter
from multiprocessing import get_context

SEED = 20261230
FEED_POSTS = 10
SUGGESTIONS = 20
NEWEST_ORDERS = 10
WRITER_EVERY = 5  # in the mixed workload, customers whose ID divides by this are only written to
MIXED_ORDERS = 400_000


# ---------------------------------------------------------------- reading


def rows(csv_dir, name):
    """Yield each line of a CSV file as a list of byte strings. The data has no commas or quotes inside fields."""
    with open(os.path.join(csv_dir, name + ".csv"), "rb", buffering=1 << 20) as f:
        next(f)
        for line in f:
            yield line.rstrip(b"\n").split(b",")


def count_rows(csv_dir, name):
    """Count lines without splitting them."""
    n = 0
    with open(os.path.join(csv_dir, name + ".csv"), "rb") as f:
        while chunk := f.read(1 << 22):
            n += chunk.count(b"\n")
    return n - 1


def text(b):
    return b.decode("utf-8")


class Friends:
    """Every person's friends, as slices of one long array. Each friendship appears under both people."""

    def __init__(self, csv_dir, people):
        a_side, b_side, since = array("i"), array("i"), array("q")
        for a, b, s in rows(csv_dir, "friendships"):
            a_side.append(int(a))
            b_side.append(int(b))
            since.append(int(s))
        start = array("i", bytes(4 * (people + 2)))
        for side in (a_side, b_side):
            for person, n in Counter(side).items():
                start[person + 1] += n
        for i in range(1, people + 2):
            start[i] += start[i - 1]
        # start[p] is where p's friends begin, and start[p + 1] is where they end.
        fill = array("i", start)
        self.friend = array("i", bytes(4 * 2 * len(a_side)))
        self.since = array("q", bytes(8 * 2 * len(a_side)))
        for a, b, s in zip(a_side, b_side, since):
            i = fill[a]
            self.friend[i] = b
            self.since[i] = s
            fill[a] = i + 1
            i = fill[b]
            self.friend[i] = a
            self.since[i] = s
            fill[b] = i + 1
        self.start = start

    def of(self, person):
        return self.friend[self.start[person] : self.start[person + 1]]

    def of_since(self, person, cutoff):
        lo, hi = self.start[person], self.start[person + 1]
        return [f for f, s in zip(self.friend[lo:hi], self.since[lo:hi]) if s >= cutoff]


# ---------------------------------------------------------------- answers about links


def friends_of_friends(friends, person):
    shared = Counter()
    mine = friends.of(person)
    for f in mine:
        shared.update(friends.of(f))
    shared.pop(person, None)
    for f in mine:
        shared.pop(f, None)
    best = sorted(shared.items(), key=lambda kv: (-kv[1], kv[0]))[:SUGGESTIONS]
    return [list(kv) for kv in best]


def within(friends, person, steps):
    """Everyone within this many steps, not counting the person."""
    seen = {person}
    edge = [person]
    for _ in range(steps):
        reached = set()
        for p in edge:
            reached.update(friends.of(p))
        edge = reached - seen
        seen |= edge
    return len(seen) - 1


def distance(neighbours, start, goal):
    """Steps on a shortest route, or None. Grows a ring around each end until the two rings touch."""
    if start == goal:
        return 0
    seen = [{start}, {goal}]
    ring = [{start}, {goal}]
    steps = 0
    while ring[0] and ring[1]:
        side = 0 if len(ring[0]) <= len(ring[1]) else 1
        reached = set()
        for p in ring[side]:
            reached.update(neighbours(p))
        reached -= seen[side]
        steps += 1
        if reached & ring[1 - side]:
            return steps
        seen[side] |= reached
        ring[side] = reached
    return None


# ---------------------------------------------------------------- choosing questions


def counts_for(orders, people):
    """How many questions to ask of each kind."""
    big = people >= 1_000_000
    tiny = people < 1_000
    points = 300 if tiny else 100_000
    links = 100 if tiny else 2_000
    return {
        # The pages these touch have to add up to much more than the 3 GB each database gets, or nothing reaches the disk.
        "orders": 1_000_000 if big else points,
        "points": points,
        "links": links,
        "reach": 50 if tiny else 300 if big else 2_000,
        "routes": links,
    }


def choose(csv_dir):
    n = {t: count_rows(csv_dir, t) for t in ("customers", "products", "orders", "people")}
    want = counts_for(n["orders"], n["people"])
    r = random.Random(SEED)
    q = {}
    # Order 0 and one past the end don't exist.
    q["orders"] = [r.randint(1, n["orders"]) for _ in range(want["orders"] - 2)] + [0, n["orders"] + 1]
    q["emails"] = [r.randint(1, n["customers"]) for _ in range(want["points"])]
    q["customers"] = [r.randint(1, n["customers"]) for _ in range(want["points"])]
    q["suggest"] = [r.randint(1, n["people"]) for _ in range(want["links"])]
    q["reach"] = [r.randint(1, n["people"]) for _ in range(want["reach"])]
    q["feed"] = [r.randint(1, n["people"]) for _ in range(want["links"])]

    def pairs(k):
        out = []
        while len(out) < k:
            a, b = r.randint(1, n["people"]), r.randint(1, n["people"])
            if a != b:
                out.append((a, b))
        return out

    q["route"] = pairs(want["routes"])
    q["filtered"] = [(a, b, r.random()) for a, b in pairs(want["routes"])]
    return n, q


# ---------------------------------------------------------------- the jobs, one per output file


def write(out_dir, workload, pairs):
    path = os.path.join(out_dir, workload + ".jsonl")
    with open(path + ".part", "w", encoding="utf-8") as f:
        for q, a in pairs:
            f.write(json.dumps({"q": q, "a": a}, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(path + ".part", path)


def job_shop_orders(csv_dir, out_dir, n, q):
    """order_by_id and customer_orders, in one pass over the orders."""
    ids = set(q["orders"])
    wanted = set(q["customers"])
    by_id = {}
    newest = {c: [] for c in wanted}
    writers = array("i")
    for row in rows(csv_dir, "orders"):
        i, c = int(row[0]), int(row[1])
        if c % WRITER_EVERY == 0:
            writers.append(i)
        if i in ids:
            by_id[i] = b",".join(row)  # a million of these are much smaller as they are than as lists
        if c in wanted:
            entry = (int(row[2]), i, text(row[3]), int(row[4]))
            heap = newest[c]
            if len(heap) < NEWEST_ORDERS:
                heapq.heappush(heap, entry)
            elif entry > heap[0]:
                heapq.heapreplace(heap, entry)
    chosen = random.Random(SEED + 2).sample(writers, min(MIXED_ORDERS, len(writers)))
    with open(os.path.join(out_dir, "mixed_orders.txt"), "w") as f:
        f.writelines(f"{i}\n" for i in chosen)
    names = {}
    for row in rows(csv_dir, "customers"):
        i = int(row[0])
        if i in wanted:
            names[i] = text(row[2])
    def order(line):
        if line is None:
            return None
        i, c, at, status, total, note = line.split(b",")
        return [int(i), int(c), int(at), text(status), int(total), text(note)]

    write(out_dir, "order_by_id", (([i], order(by_id.get(i))) for i in q["orders"]))

    def orders_of(c):
        return [[i, at, status, total] for at, i, status, total in sorted(newest[c], reverse=True)]

    write(out_dir, "customer_orders", (([c], [names[c], orders_of(c)]) for c in q["customers"]))


def job_customers(csv_dir, out_dir, n, q):
    """customer_by_email. One email in 20 doesn't exist."""
    ids = set(q["emails"])
    found = {}
    for row in rows(csv_dir, "customers"):
        i = int(row[0])
        if i in ids:
            found[i] = [i, text(row[1]), text(row[2]), text(row[3]), int(row[4]), text(row[5])]

    def ask():
        for k, i in enumerate(q["emails"]):
            email = found[i][1]
            if k % 20 == 19:
                yield ["x" + email], None
            else:
                yield [email], found[i]

    write(out_dir, "customer_by_email", ask())


def job_products(csv_dir, out_dir, n, q):
    groups = {}
    prices = []
    for i, _, _, category, price, stock in rows(csv_dir, "products"):
        price, stock = int(price), int(stock)
        prices.append(price)
        if int(i) != len(prices):
            raise SystemExit("product IDs must run from 1 without gaps")
        g = groups.setdefault(text(category), [0, 0, price, price])
        g[0] += 1
        g[1] += stock
        g[2] = min(g[2], price)
        g[3] = max(g[3], price)
    write(out_dir, "products_by_category", [([], [[name, *groups[name]] for name in sorted(groups)])])
    with open(os.path.join(out_dir, "prices.txt"), "w") as f:
        f.writelines(f"{p}\n" for p in prices)


FRIENDS = None
WATCH = None


def link_answer(task):
    kind, args = task
    if kind == "suggest":
        return friends_of_friends(FRIENDS, args)
    if kind == "reach":
        return within(FRIENDS, args, 3)
    if kind == "route":
        return distance(FRIENDS.of, *args)
    a, b, cutoff = args
    return distance(lambda p: FRIENDS.of_since(p, cutoff), a, b)


def misses_the_day(friends, a, b, cutoff):
    """Does the answer change if friendships made exactly on the date are left out?"""
    return distance(lambda p: friends.of_since(p, cutoff), a, b) != distance(lambda p: friends.of_since(p, cutoff + 1), a, b)


def on_the_day(friends, people, k):
    """filtered_route questions whose every shortest route uses a friendship made exactly on the date. Half are longer than one step."""
    r = random.Random(SEED + 3)
    direct, longer = [], []
    while len(direct) < k // 2 or len(longer) < k - k // 2:
        a, b, cutoff = r.randint(1, people), r.randint(1, people), r.choice(friends.since)
        found = direct if b in friends.of(a) else longer
        if found is direct:
            cutoff = friends.since[friends.start[a] + friends.of(a).index(b)]
        if a != b and len(found) < (k // 2 if found is direct else k - k // 2) and misses_the_day(friends, a, b, cutoff):
            found.append((a, b, cutoff))
    return direct + longer


def job_links(csv_dir, out_dir, n, q, workers):
    global FRIENDS
    FRIENDS = Friends(csv_dir, n["people"])
    # Cutoffs are picked so that between 5% and 60% of friendships are new enough.
    ordered = sorted(random.Random(SEED + 1).sample(FRIENDS.since, min(len(FRIENDS.since), 100_000)))
    filtered = [(a, b, ordered[int(len(ordered) * (0.40 + 0.55 * u))]) for a, b, u in q["filtered"]]
    if n["people"] < 1_000:  # a date that falls exactly on a friendship is too rare to leave to chance
        exact = on_the_day(FRIENDS, n["people"], len(filtered) // 4)
        filtered[: len(exact)] = exact
        # The same questions, asked for one millisecond later. Now that friendship is just too old.
        filtered[len(exact): 2 * len(exact)] = [(a, b, cutoff + 1) for a, b, cutoff in exact]
    tasks = [("suggest", p) for p in q["suggest"]]
    tasks += [("reach", p) for p in q["reach"]]
    tasks += [("route", pair) for pair in q["route"]]
    tasks += [("filtered", t) for t in filtered]
    with get_context("fork").Pool(workers) as pool:
        answers = iter(pool.map(link_answer, tasks, chunksize=8))
    write(out_dir, "friends_of_friends", [([p], next(answers)) for p in q["suggest"]])
    write(out_dir, "reachable_3", [([p], next(answers)) for p in q["reach"]])
    write(out_dir, "shortest_route", [(list(pair), next(answers)) for pair in q["route"]])
    write(out_dir, "filtered_route", [(list(t), next(answers)) for t in filtered])


def job_feed(csv_dir, out_dir, n, q):
    """friend_feed. Works from each question outwards, so it never needs all posts in memory."""
    asked = sorted(set(q["feed"]))
    watchers = {}  # friend -> the people asking who will see their posts
    wanted = set(asked)
    for a, b, _ in rows(csv_dir, "friendships"):
        a, b = int(a), int(b)
        if a in wanted:
            watchers.setdefault(b, []).append(a)
        if b in wanted:
            watchers.setdefault(a, []).append(b)
    newest = {p: [] for p in asked}
    for row in rows(csv_dir, "posts"):
        author = int(row[1])
        for person in watchers.get(author, ()):
            entry = (int(row[2]), int(row[0]), author, row[3])
            heap = newest[person]
            if len(heap) < FEED_POSTS:
                heapq.heappush(heap, entry)
            elif entry[:2] > heap[0][:2]:
                heapq.heapreplace(heap, entry)
    shown = {e[1] for heap in newest.values() for e in heap}
    likes = Counter()
    for _, post, _ in rows(csv_dir, "likes"):
        post = int(post)
        if post in shown:
            likes[post] += 1
    authors = {e[2] for heap in newest.values() for e in heap}
    names = {}
    for row in rows(csv_dir, "people"):
        i = int(row[0])
        if i in authors:
            names[i] = text(row[1])

    def feed(p):
        return [[i, at, who, names[who], text(body), likes[i]] for at, i, who, body in sorted(newest[p], reverse=True)]

    write(out_dir, "friend_feed", (([p], feed(p)) for p in q["feed"]))


def around(n):
    """The same whole number as the client gets, which counts round and round in 64 bits."""
    n &= (1 << 64) - 1
    return n - (1 << 64) if n >> 63 else n


def mark(*values):
    """One number made of a few. Added up over all rows, it shows if any one of them is wrong. The client has the same function, and says more."""
    h = 0
    for v in values:
        h = (h ^ v) * 0x9E3779B97F4A7C15 & (1 << 64) - 1
        h ^= h >> 32
    return around(h)


def part_of_totals(job):
    csv_dir, name = job
    t = {}
    if name == "products":
        stock = n = 0
        for row in rows(csv_dir, name):
            n += 1
            stock += int(row[5])
        t = {"products": n, "stock": stock}
    elif name == "orders":
        total = n = 0
        count, ids = Counter(), Counter()
        for row in rows(csv_dir, name):
            n += 1
            total += int(row[4])
            count[row[3]] += 1
            ids[row[3]] += int(row[0])
        t = {"orders": n, "order_total": total}
        t |= {"orders " + text(s): k for s, k in count.items()} | {"order_ids " + text(s): k for s, k in ids.items()}
    elif name == "order_lines":
        n = quantity = value = products = 0
        for _, _, product, q, p in rows(csv_dir, name):
            n += 1
            quantity += int(q)
            value += int(q) * int(p)
            products += int(q) * int(product)
        t = {"order_lines": n, "line_quantity": quantity, "line_value": value, "line_products": products}
    elif name == "friendships":
        n = since = 0
        for _, _, s in rows(csv_dir, name):
            n += 1
            since += int(s) // 1000
        t = {"friendships": n, "friend_since_seconds": since}
    else:
        t = {name: count_rows(csv_dir, name)}
    return t


def totals(csv_dir):
    """Counts and sums that every database must agree with after loading."""
    names = ["customers", "products", "orders", "order_lines", "people", "friendships", "posts", "likes"]
    out = {}
    with get_context("fork").Pool(4) as pool:
        for part in pool.imap_unordered(part_of_totals, [(csv_dir, n) for n in names]):
            out.update(part)
    return dict(sorted(out.items()))


def after(csv_dir, pool_dir, ledger_path, changes=False):
    """What the totals must be once every write in the ledger has happened, and no other. And the marks: of each product's stock, and of each new line.

    With changes, the totals are what the driver's quicker `changes` command reports.
    """
    with open(os.path.join(pool_dir, "totals.json")) as f:
        t = json.load(f)
    with open(ledger_path) as f:
        ledger = json.load(f)
    sums = ("orders", "order_total", "order_lines", "line_quantity", "line_value", "line_products")
    for k in sums:
        t[k] += ledger[k]
    t["stock"] -= ledger["line_quantity"]
    gone = set(ledger["deleted"] or [])
    if len(gone) != len(ledger["deleted"] or []):
        raise SystemExit("the ledger has the same order deleted twice")
    now = {int(i): status for i, status in (ledger["updated"] or {}).items()}

    def count(status, orders, ids):
        for k, v in (("orders " + status, orders), ("order_ids " + status, ids)):
            t[k] = t.get(k, 0) + v

    count("new", ledger["orders"], ledger["order_ids"])
    if gone or now:
        for row in rows(csv_dir, "orders"):
            i = int(row[0])
            if i in gone:
                t["orders"] -= 1
                t["order_total"] -= int(row[4])
            if i in gone or i in now:
                count(text(row[3]), -1, -i)
            if i in now and i not in gone:
                count(now[i], 1, i)
    if gone:
        for order, _, product, q, p in rows(csv_dir, "order_lines"):
            if int(order) in gone:
                t["order_lines"] -= 1
                t["line_quantity"] -= int(q)
                t["line_value"] -= int(q) * int(p)
                t["line_products"] -= int(q) * int(product)
    if changes:
        t = {k: v for k, v in t.items() if k in ("orders", "order_lines", "stock") or k.startswith(("orders ", "order_ids "))}
        t |= {"new_" + k: ledger[k] for k in sums}
    t["stock_marks"] = around(sum(mark(int(row[0])) * int(row[5]) for row in rows(csv_dir, "products")) - ledger["stock_marks"])
    t["line_marks"] = ledger["line_marks"]
    return dict(sorted(t.items()))


def awkward(csv_dir, pool_dir):
    """Count the questions whose answers would change if a query got one of its rules slightly wrong.

    Works from the CSV files again instead of trusting how the questions were made. Small files only.
    """
    def questions(workload):
        with open(os.path.join(pool_dir, workload + ".jsonl"), encoding="utf-8") as f:
            return [json.loads(line)["q"] for line in f]

    def ties(entries, keep):
        """Does a tie decide the order of those kept, and does one decide which are kept?"""
        times = [e[0] for e in sorted(entries, reverse=True)]
        return len(set(times[:keep])) < len(times[:keep]), len(times) > keep and times[keep - 1] == times[keep]

    friends = Friends(csv_dir, count_rows(csv_dir, "people"))
    orders, posts = {}, {}
    for row in rows(csv_dir, "orders"):
        orders.setdefault(int(row[1]), []).append((int(row[2]), int(row[0])))
    for row in rows(csv_dir, "posts"):
        posts.setdefault(int(row[1]), []).append((int(row[2]), int(row[0])))
    asked = [ties(orders.get(c, []), NEWEST_ORDERS) for (c,) in questions("customer_orders")]
    feeds = [ties([e for f in friends.of(p) for e in posts.get(f, [])], FEED_POSTS) for (p,) in questions("friend_feed")]
    routes = [(friends, *q) for q in questions("filtered_route")]
    return {
        "customer_orders with a tie among the ten": sum(a for a, _ in asked),
        "customer_orders with a tie at the tenth place": sum(b for _, b in asked),
        "friend_feed with a tie among the ten": sum(a for a, _ in feeds),
        "friend_feed with a tie at the tenth place": sum(b for _, b in feeds),
        "filtered_route that needs a friendship made exactly on the date": sum(misses_the_day(*q) for q in routes),
        "filtered_route that has to leave out one made a millisecond too early": sum(misses_the_day(f, a, b, cutoff - 1) for f, a, b, cutoff in routes),
    }


def run_job(job):
    name, args = job
    began = time.time()
    globals()[name](*args)
    return name, round(time.time() - began, 1)


def answers(csv_dir, out_dir, workers):
    os.makedirs(out_dir, exist_ok=True)
    n, q = choose(csv_dir)
    ctx = get_context("fork")
    simple = ["job_shop_orders", "job_customers", "job_products", "job_feed"]
    with ctx.Pool(len(simple)) as pool:
        pending = pool.imap_unordered(run_job, [(j, (csv_dir, out_dir, n, q)) for j in simple])
        began = time.time()
        job_links(csv_dir, out_dir, n, q, workers)
        print(f"  job_links {time.time() - began:.1f} s", flush=True)
        for name, took in pending:
            print(f"  {name} {took} s", flush=True)
    t = totals(csv_dir)
    with open(os.path.join(out_dir, "totals.json"), "w") as f:
        json.dump(t, f, indent=2)
    if n["people"] < 1_000:
        need_awkward(awkward(csv_dir, out_dir))


def need_awkward(counts, least=10):
    """tiny is the only set where these cases happen, so without them a wrong tie rule would pass every check."""
    for case, k in counts.items():
        print(f"  {k} questions for {case}")
    if min(counts.values()) < least:
        raise SystemExit(f"the tiny questions need at least {least} of each awkward case")


# ---------------------------------------------------------------- checking a database's answers


def compare(csv_dir, pool_dir, got_dir, only=()):
    """Every answer a database gave, against the right one. Routes are proved step by step from the CSV."""
    problems = []
    checked = {}
    routes = []
    for name in sorted(os.listdir(pool_dir)):
        if not name.endswith(".jsonl"):
            continue
        workload = name[: -len(".jsonl")]
        if only and workload not in only:
            continue
        path = os.path.join(got_dir, name)
        if not os.path.exists(path):
            problems.append(f"{workload}: no answers file")
            continue
        seen = 0
        with open(os.path.join(pool_dir, name), encoding="utf-8") as want, open(path, encoding="utf-8") as got:
            for number, line in enumerate(want, 1):
                expected = json.loads(line)
                answer = got.readline()
                if not answer:
                    problems.append(f"{workload}: stopped after {number - 1} answers")
                    break
                given = json.loads(answer)
                if given["q"] != expected["q"]:
                    problems.append(f"{workload} line {number}: answered {given['q']}, asked {expected['q']}")
                    break
                seen += 1
                if workload in ("shortest_route", "filtered_route"):
                    a, b, *cutoff = expected["q"]
                    route = given["a"]
                    if (route is None) != (expected["a"] is None):
                        problems.append(f"{workload} {expected['q']}: got {route}, expected {expected['a']} steps")
                    elif route is not None:
                        if len(route) - 1 != expected["a"] or route[0] != a or route[-1] != b:
                            problems.append(f"{workload} {expected['q']}: got {route}, expected {expected['a']} steps")
                        routes.append((workload, route, cutoff[0] if cutoff else None))
                elif given["a"] != expected["a"]:
                    problems.append(f"{workload} {expected['q']}: got {str(given['a'])[:200]}, expected {str(expected['a'])[:200]}")
            if got.readline():
                problems.append(f"{workload}: more answers than questions")
        checked[workload] = seen
    if not any(checked.values()):
        problems.append("nothing was checked")
    steps = {}
    for workload, route, cutoff in routes:
        for a, b in zip(route, route[1:]):
            steps.setdefault((min(a, b), max(a, b)), None)
    for a, b, s in rows(csv_dir, "friendships"):
        key = (int(a), int(b))
        if key in steps:
            steps[key] = int(s)
    for workload, route, cutoff in routes:
        for a, b in zip(route, route[1:]):
            since = steps[(min(a, b), max(a, b))]
            if since is None:
                problems.append(f"{workload}: route {route} uses {a}-{b}, who aren't friends")
            elif cutoff is not None and since < cutoff:
                problems.append(f"{workload}: route {route} uses {a}-{b}, friends since {since}, before {cutoff}")
    return checked, problems


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["answers", "compare", "totals", "after", "awkward"])
    p.add_argument("--csv", required=True)
    p.add_argument("--out")
    p.add_argument("--pool")
    p.add_argument("--got")
    p.add_argument("--ledger")
    p.add_argument("--changes", action="store_true", help="for after: only what `driver changes` reports")
    p.add_argument("--only", default="", help="for compare: just these workloads, comma-separated")
    p.add_argument("--workers", type=int, default=8)
    a = p.parse_args()
    if a.command == "answers":
        answers(a.csv, a.out, a.workers)
    elif a.command == "totals":
        print(json.dumps(totals(a.csv), indent=2))
    elif a.command == "awkward":
        need_awkward(awkward(a.csv, a.pool))
    elif a.command == "after":
        print(json.dumps(after(a.csv, a.pool, a.ledger, a.changes), indent=2))
    else:
        checked, problems = compare(a.csv, a.pool, a.got, a.only.split(",") if a.only else ())
        for w, n in checked.items():
            print(f"  {w}: {n} answers checked")
        shown = Counter()
        for line in problems:
            workload = line.split(":")[0].split(" ")[0]
            shown[workload] += 1
            if shown[workload] <= 5:
                print("  WRONG " + line)
        if problems:
            print(f"{len(problems)} problems")
            sys.exit(1)
        print("every answer is right")


if __name__ == "__main__":
    main()
