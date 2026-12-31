"""How many frames a small file needs while looks are open, worked out separately from the cache.

Ten pages are written in turn. `held` looks stay open from start to end, each on a frame whose page was forgotten. Whenever a
page is about to be replaced, somebody starts a look at it, and lets go `lasts` writes later. This follows only the
queues, and compares what it gets with the formula that `used_tests.blood` checks the real cache against.

Run: python3 looks.py
"""
from collections import deque
from multiprocessing import Pool

PAGES, BATCH = 10, 8


def run(held, lasts, writes, batch=BATCH):
    # Which write each frame is free of looks from. The long looks never end.
    clear = {f: writes for f in range(held)}
    retired, vacant, used, home = deque(range(held)), deque(), held, {}
    noted = set()  # What the last check found in use.
    for w in range(writes):
        take = None
        if vacant: take = vacant.popleft()
        elif retired:
            first = next((f for f in retired if f not in noted), retired[0])
            retired.remove(first)
            if clear[first] <= w: take = first
            else:
                # Every frame that nobody is looking at can go, up to a batch. The others keep their places.
                retired.append(first)
                noted = {f for f in [*retired, *home.values()] if clear.get(f, 0) > w}
                free = [f for f in retired if clear[f] <= w][:batch]
                for f in free: retired.remove(f)
                vacant.extend(free)
                if vacant: take = vacant.popleft()
        if take is None: take, used = used, used + 1
        page = w % PAGES
        if page in home:
            clear[home[page]] = w + lasts
            retired.append(home[page])
        home[page] = take
    return used


def formula(held, lasts):
    # A frame for each page, each long look, and each short one on a page that has been replaced, and one to write to.
    return PAGES + held + max(lasts, 1)


if __name__ == '__main__':
    cases = [(held, lasts, writes) for writes in (50_000, 1000) for held in range(41) for lasts in (0, 1, 2, 5, 20)]
    with Pool(8) as pool:
        for case, got in zip(cases, pool.starmap(run, cases, chunksize=1)):
            assert got == formula(*case[:2]), (*case, got)
    print('The formula holds for 0 to 40 long looks, with short ones that last 0, 1, 2, 5 and 20 writes.')
