"""Pulls the plug on a program that has been killed: undoes any part of what it hadn't flushed. See plug.c.

What a power cut can leave, as far as this goes:

  - Of what was written to a file since its last flush, any mix of 512-byte sectors.
  - Any size the file had since then.
  - For each folder, the names in it as they were at any moment since that folder's last flush. A file can be flushed and still
    not have a name, and one folder can be further on than another.
"""

import collections
import os
import shutil
import struct
import subprocess
from pathlib import Path

HEAD = struct.Struct("<IIQQQ")
SECTOR = 512
WRITE, FLUSH, SIZE, MADE, RENAMED, REMOVED, ZEROS, CUT, NEVER, FAILED = range(1, 11)
Change = collections.namedtuple("Change", "at kind path offset rest file")


def build(into):
    made = Path(into) / "libplug.so"
    subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", made, Path(__file__).with_name("plug.c"), "-ldl"], check=True)
    return made


def records(journal, at=0):
    """Every record that was finished, as (where it starts, kind, path, offset, where the rest is, its length, number). `at` is where one starts."""
    size = os.fstat(journal.fileno()).st_size
    while at + HEAD.size <= size:
        journal.seek(at)
        kind, path_len, offset, length, number = HEAD.unpack(journal.read(HEAD.size))
        rest = at + HEAD.size + path_len
        if rest + length > size:
            return  # The kill struck while this was being noted, so the change it's about never began.
        yield at, kind, journal.read(path_len).decode(), offset, rest, length, number
        at = rest + length


def steps(journal):
    """How many changes and flushes there were."""
    with open(journal, "rb") as f:
        return max((number for *_, number in records(f)), default=0)


def failed_flushes(journal):
    """For each database's folder where a flush was made to fail: where the last of those is in the journal, and whether a flush of its data
    file has worked since. If not, that database hasn't been opened again, because opening always saves a new root."""
    last, since = {}, set()
    with open(journal, "rb") as f:
        for at, kind, path, began, *_ in records(f):
            folder, name = os.path.split(path)
            if name not in ("data", "log0", "log1"):
                continue
            if kind == FAILED:
                last[folder] = at
                since.discard(folder)
            elif kind == FLUSH and name == "data" and folder in last and began > last[folder]:
                since.add(folder)
    return {folder: (at, folder in since) for folder, at in last.items()}


def copy_of(kept):
    """A removed file that undoing may change and give back its name. One journal can be undone in several ways, each from the same file."""
    copy = f"{kept}.now"
    if os.path.exists(copy):
        os.unlink(copy)
    shutil.copyfile(kept, copy)
    return copy


def move_inside(paths, old, new):
    """A folder got a new name, so everything in it has a new path."""
    for path in [p for p in paths if p.startswith(old + "/") or p == old]:
        paths[new + path[len(old):]] = paths.pop(path)


def read_journal(journal):
    """What wasn't flushed: the changes to each file's contents, and to the names in each folder. Oldest first. Then every change of
    a name, flushed or not."""
    ids, next_id = {}, 0  # what file each path is, now
    contents, names = collections.defaultdict(list), collections.defaultdict(list)
    kept, kept_names = collections.Counter(), collections.Counter()
    last_path, renames = {}, []
    with open(journal, "rb") as f:
        never = {number for _, kind, *_, number in records(f) if kind == NEVER}
        for at, kind, path, offset, rest, length, number in records(f):
            if kind in (NEVER, FAILED) or kind in (MADE, RENAMED, REMOVED) and number in never:
                continue
            if path not in ids:
                ids[path] = next_id = next_id + 1
                last_path[next_id] = path
            file = ids[path]
            folder = os.path.dirname(path)
            if kind == FLUSH:
                kept[file] = max(kept[file], offset)
                kept_names[path] = max(kept_names[path], offset)
                continue
            if kind in (WRITE, ZEROS, CUT):
                contents[file].append(Change(at, WRITE, path, offset, (rest, length, kind), file))
                continue
            if kind == SIZE:
                contents[file].append(Change(at, kind, path, offset, None, file))
                continue
            f.seek(rest)
            text = f.read(length).decode()
            if kind == REMOVED and text:
                text = copy_of(text)
            names[folder].append(Change(at, kind, path, 0, text, file))
            if kind == RENAMED:
                renames.append(names[folder][-1])
                for paths in (ids, names, kept_names):
                    move_inside(paths, path, text)
                last_path.update({number: now for now, number in ids.items()})
            if kind == REMOVED:
                ids.pop(path)
                last_path[file] = text or None
        left = {}
        for file, changes in contents.items():
            changes = [c for c in changes if c.at >= kept[file]]
            if changes and last_path[file] and os.path.exists(last_path[file]):
                for i, c in enumerate(changes):
                    if c.kind == WRITE:
                        f.seek(c.rest[0])
                        old = f.read(c.rest[1])
                        changes[i] = c._replace(rest=old if c.rest[2] != ZEROS else bytes(struct.unpack("<Q", old)[0]))
                left[last_path[file]] = changes
    return left, {folder: [c for c in changes if c.at >= kept_names[folder]] for folder, changes in names.items()}, renames


def undo_contents(path, changes, how, rng):
    gone, before, sizes = 0, {}, [os.path.getsize(path)]
    for c in reversed(changes):
        if c.kind == SIZE:
            sizes.append(c.offset)
            continue
        for start in range(c.offset - c.offset % SECTOR, c.offset + len(c.rest), SECTOR):
            a, b = max(start, c.offset), min(start + SECTOR, c.offset + len(c.rest))
            before.setdefault(start, []).append((a, c.rest[a - c.offset:b - c.offset]))
    with open(path, "r+b") as f:
        for start, pieces in before.items():
            if how == "some" and rng.random() < 0.5:
                continue
            gone += 1
            for a, old in pieces:
                f.seek(a)
                f.write(old)
        f.truncate(sizes[-1] if how == "all" else rng.choice(sizes))
    return gone


def undo_name(c, renames):
    """Undoes one change. `renames` are the ones that stay, oldest first. They say where the folder it was in is now."""
    folder, name = os.path.split(c.path)
    for r in renames:
        if r.at > c.at and (folder + "/").startswith(r.path + "/"):
            folder = r.rest + folder[len(r.path):]
    c = c._replace(path=os.path.join(folder, name))
    if c.kind == MADE:
        if os.path.isdir(c.path):
            shutil.rmtree(c.path)
        elif os.path.exists(c.path):
            os.unlink(c.path)
    elif c.kind == RENAMED and os.path.exists(c.rest):
        os.rename(c.rest, c.path)
    elif c.kind == REMOVED and os.path.isdir(os.path.dirname(c.path)) and not os.path.exists(c.path):
        os.rename(c.rest, c.path) if c.rest else os.mkdir(c.path)


def pull(journal, rng, how=None):
    """Undoes all of what wasn't flushed, or none, or any mix of it. Gives back how many sectors and names that changed."""
    how = how or rng.choice(("all", "none", "some", "some"))
    if how == "none":
        return 0
    contents, names, renames = read_journal(journal)
    gone = sum(undo_contents(path, changes, how, rng) for path, changes in contents.items())
    undone = []
    for changes in names.values():
        undone += changes if how == "all" else changes[rng.randrange(len(changes) + 1):]
    gone_too = {c.at for c in undone}
    for c in sorted(undone, key=lambda c: -c.at):
        undo_name(c, [r for r in renames if r.at not in gone_too])
    return gone + len(undone)
