"""How many frames a small file needs while looks are open, worked out separately from the cache.

Ten pages are written in turn. `held` looks stay open from start to end, each on a frame whose page was forgotten. Whenever a
page is about to be replaced, somebody starts a look at it, and lets go `lasts` writes later. This follows only the
queues, and prints what `used_tests.blood` has to get.

Run: python3 looks.py
"""
from collections import deque

OTHERS = 8


def run(held, lasts, writes):
    # Which write each frame is free of looks from. The long looks never end.
    clear = {f: writes for f in range(held)}
    retired, vacant, used, home = deque(range(held)), deque(), held, {}
    for w in range(writes):
        take = None
        if vacant: take = vacant.popleft()
        elif retired:
            first = retired.popleft()
            if clear[first] <= w: take = first
            else:
                others = [retired.popleft() for _ in range(min(OTHERS, len(retired)))]
                retired.append(first)
                for f in others: (vacant if clear[f] <= w else retired).append(f)
                if vacant: take = vacant.popleft()
        if take is None: take, used = used, used + 1
        page = w % 10
        if page in home:
            clear[home[page]] = w + lasts
            retired.append(home[page])
        home[page] = take
    return used


if __name__ == '__main__':
    for lasts in (0, 2, 5):
        for held in (0, 3, 4, 8, 12):
            counts = [run(held, lasts, n) for n in (1000, 10_000, 50_000)]
            print(f'lasts {lasts}, held {held}: {counts[0]} frames after 1,000 writes, {counts[1]} after 10,000, {counts[2]} after 50,000')
