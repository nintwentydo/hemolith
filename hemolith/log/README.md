# The log

A save goes here first. Once the log says a record is safe, it's still there after a crash or a power cut.

The log knows nothing about tables or graphs. A record is some bytes with a number and a time. The store above it decides what the
bytes mean, and keeps a small **root** that says which records its data file already holds.

## What it promises

- When `wait` returns, that record and every one before it has been flushed to the disk.
- After a crash, `open` hands back every safe record that the root doesn't cover, in order. It may also hand back a few newer ones
  that were still on their way to the disk. Each record is either whole or not there.
- If the files are damaged, `open` refuses and says where. The limits below say what it can't notice. `next` checks each block again,
  and once it has refused one, it hands over nothing more.
- After a failed write or flush, the log stops and refuses everything until it's opened again. It never tries the flush again,
  because Linux can say yes the second time without having saved anything.
- There's one exception. If a file can't grow because the disk or a quota is full, only that record is refused, with `DiskFull`, and the
  log carries on. The file goes back to its old size first, and if that fails, the log stops. A flush that says the disk is full also
  stops it, because that flush may have lost blocks from before.

## How to use it, in order

```blood
// Once, to make the files. The folder has to exist.
hemolith.log.create(folder, options) { mark => write_root(mark)? }?

// Each time the store opens. Read every record before `start`.
let opening = hemolith.log.open(folder, database, root.mark, options)?
while opening.next()? is .Some(record) { apply(record) }
let log = opening.start() { mark => write_root(mark)? }?

// To save something. Many callers can do this at once, and they share flushes.
let number = log.append(time, bytes)?
log.wait(number)?

// When things go quiet.
log.note()?

// When the data file is ready to take over what's in the log.
let switched = log.switch()?
log.finish(move switched) { mark => write_root(mark)? }?

log.close()
```

`database` is the ID of the database that the log belongs to. Every block has it, so `open` refuses if somebody put another database's
`log0` or `log1` there, and says whose it is.

**Give `options.opening` a new random number each time.** Two copies of a database have the same ID, and that number is what tells their
logs apart. It goes in the mark and in every block. If they differ, `open` refuses, and it never takes that for the end of the log. Without
one, it only differs from every other that this program has made. So two programs that each opened a copy could have logs that fit each other.

`write_root` stands for the store's own code, and it has to do two things before it returns:

1. Make sure the data file holds every record up to and including `mark.number`, and flush that.
2. Write a root with `mark` in it, and flush that too.

If it fails, the log won't let go of the old records. While it runs in `finish`, other callers can keep saving.

`finish` has to be called on the log that the `Switch` came from. If a program with several logs mixes them up, the log it calls stops,
`write_root` isn't called, and nothing is lost. The log that the `Switch` came from still saves records, but it can't switch again until
it has been opened again.

After a flush that failed, the newest root might only be in memory. `opening.root_proven()` is true if the log shows that it reached the
disk. If that's false, the older root has to stay until another one is safe. The store doesn't rely on this: it reads its roots straight
from the disk, and saves the newest one again every time it opens.

`close` doesn't flush. A record that nobody waited for may be gone.

`create` won't write over files that are already there. If the program dies partway through `create`, there's no root yet, so the store
has to delete `log0` and `log1` before it tries again.

Only one program can use a folder at a time. The log doesn't check that, so the store has to.

## How it works

There are two files, `log0` and `log1`. Records go into one of them. `switch` sends new records to the other, and once a new root is
safe, the first can be used again from the start. Each turn at a file is a **generation**, and generation 5 goes in `log1` because 5 is
odd. Opening always starts a new generation, two on from the root's, so nothing left on the disk can pass for it.

It also has a number of its own, and that's in the new root before any block is written. So after a crash at any moment, every block from
the root's generation or a later one has the root's number. A block that doesn't is from another copy of the database, or goes with a
newer root than this one. Older blocks can have any number. They're only there because nothing has been written over them yet.

One caller at a time works on the files. While it's flushing, everyone else's records gather in memory, and one of the callers who
are waiting takes them all in the next flush.

A **note** is a block with no records. It says how much of the log is already safe. Without one, damage to the very last flush looks
just like a power cut that came before it. `note` costs a write and no flush.

## Space

Each file starts at 16 MB and grows by 16 MB when it's full. It never shrinks. New space is filled with zeros and flushed first,
because saving into a file that's still growing takes about twice as long. Saves wait while that happens.

**After `DiskFull`, the store should free some space and then switch files.** Trying to grow takes the last free space on the disk for a
moment, just when the data file needs it to tidy up. So once a file couldn't grow to some size, the log refuses anything that needs that
size straight away, until a switch or until it's opened again. Records that fit in the file as it is, or that need it to grow by less,
still work.

It can't tell when something else has freed some space. `try_again` lets it find out. Call that about once a second at most, and not for
every record.

2 MB of each file is kept back. `append` won't use it, and `append_freeing` will. So when the disk is full, there's still room for the
records that free some space, such as deletes. There's also always one block left for a note after each batch.

`used` says how many bytes of the current file are taken. All the sizes are in `Options`.

A record is from 1 byte to 64 MB. It takes 20 bytes more than its own length, and each flush uses at least one 4 KB block.

Every other `append` waits while a record is copied into memory. That took about 20 ms for a 64 MB record on the machine it was timed
on, so split up anything big if other callers are in a hurry.

`note` does nothing if the file is exactly full. The next `append` makes the file bigger, and the flush after it says what the note
would have.

## The bytes

Everything is little-endian, apart from the ID. A file is a row of 4,096-byte blocks, and each has an 88-byte header:

| Bytes | What they are |
| --- | --- |
| 0 to 3 | CRC-32 of the rest of the block, the same sum as zlib's |
| 4 to 7 | The magic number `0x474C4D48`, which is `HMLG` |
| 8 to 9 | The version, 2 |
| 10 to 11 | 1 for records, 2 for a note |
| 12 to 15 | How many bytes of records there are, up to 4,008 |
| 16 to 23 | The generation |
| 24 to 31 | Which block of the file this is, from 0 |
| 32 to 39 | How many blocks of this generation were already flushed when this one was written |
| 40 to 47 | How many blocks the generation before had |
| 48 to 55 | The number of the last record before this generation |
| 56 to 63 | The generation of the newest root that was safe |
| 64 to 79 | The database's ID, in the order that people write it in |
| 80 to 87 | The number of the opening that wrote it |

The rest is records, one after another. A record is its length (4 bytes), its number (8), its time (8, signed) and then its bytes. One
can carry on from block to block, and only the last block of a batch has room to spare. The next batch always starts a new block.

A generation ends at the first block that isn't whole or belongs to another one. Every whole block after that still has to make sense,
and if any block says more was safe than there is, `open` refuses. It also refuses if any whole block has another database's ID, because
nothing ever copies a block from one database to another, and if one that isn't older than the root has another opening's number.

Version 1 had neither of those, and a header of 64 bytes. `open` refuses it with `log_other_version`. To keep what's in an older
database, export it with the old program and [load that with the new one](../../docs/server.md#move-to-a-newer-version).

## What it can't notice

- **A lost last flush with no note after it.** It looks like a power cut, so those records are gone without an error. Call `note` when
  things go quiet.
- **A whole log file replaced by a blank one, or cut short past its last note.** That also looks like a power cut. Keeping the files'
  sizes in the root would catch the second one.
- **An older copy of the log from the same opening, with no switch since.** That's what the log was like at the time, so it opens without the
  records that came later.
- **A disk that says it flushed and didn't.**

## Checks

From the workspace root:

```sh
blood test hemolith/log --release                                    # everything that needs no real disk
blood test hemolith/log --engine native --show-output -k "model"     # how many situations the models tried, and the steps that break each mistake
python3 hemolith/log/checks/mistakes.py FOLDER                       # plants one mistake at a time, and runs the tests that have to notice
python3 hemolith/log/checks/mistakes.py FOLDER --all                 # the same, and shows which other tests notice too

blood build hemolith.log_check.main --release -o ./log_check
python3 hemolith/log/checks/kill.py ./log_check 1600 FOLDER...       # kills a real program, and reads its files without Blood
python3 hemolith/log/checks/timing.py ./log_check FOLDER...
python3 hemolith/log/checks/flush_timing.py FOLDER...               # why files are filled with zeros first, without Blood
```

`FOLDER` is an empty folder on the disk to use. Don't use `/tmp` if it's kept in memory.

| Tests | What they do |
| --- | --- |
| `ordinary` | One caller and a good disk |
| `power` | Cut the power at every write and flush, with 16 different mixes of the unflushed 512-byte pieces landing each time. Then cut it again while it recovers |
| `errors` | Fail every write, flush and read in turn, with a broken disk and a full one, and fill the disk or a quota at 200 sizes a seed |
| `damage` | Spoil every block in 20 ways, swap and shorten the files, and open bytes that no log ever wrote. Change one number at a time in files built by hand, and check that exactly the right block is refused, both in `open` and when `next` reads it again |
| `threads` | Many callers at once on real threads. When `wait` returns, the flushed bytes alone have to hold the record, and nobody waits for ever |
| `model` | Try every order of events in the design, without the code |

What they don't show:

- No real power cut has been tried. The simulated disk lands or loses whole 512-byte pieces, and a real one may do something else.
- `kill.py` only stops the program. Linux still holds what wasn't flushed, so it can't show a missing flush.
- The models are written by hand from the design. They can't tell whether the code still matches it.
- Only Linux has been tried, on ext4 and xfs. Elsewhere the log uses the slower full flush, and the tests only check that it picks it.
