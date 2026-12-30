# The store

One database in one folder. It keeps trees of bytes that go by a number, saves changes safely, and comes back right after a crash. It knows nothing about tables.

It puts three packages together: [pages](../pages) has the trees, [cache](../cache) keeps busy pages in memory, and [log](../log) makes saves safe quickly.

## What it promises

- **When `finish` returns, the write is on the disk.** All of a write is there after a crash, or none of it is.
- **Nobody sees a change before it's safe**, and nobody is told anything that a power cut could undo. That includes refusals.
- **Reading never waits for writing.** A snapshot stays the same for as long as it's open.
- **Damage gives an error, never a wrong answer.** A damaged page only affects whatever needs that page. A damaged log stops the database from opening.
- **After a failed write or flush, the database stops.** Everything says `database_stopped` until it's opened again.

## How to use it

1. `create(folder, options)` once.
2. `open(folder, options, apply)`. After a crash, `apply` gets each saved record that isn't in the data file yet, oldest first, and has to make the same changes again. Only one program can have a database open.
3. **Give each thread its own `Session`.** Close it when the thread is done. Every session has to be closed before the database can be, and Blood won't compile code that forgets.
4. **Call `Session.upkeep` about ten times a second, from a thread and session of its own.** It does the tidy-ups, and leaves a note in the log that everything so far is safe. Without that note, damage to the last few saves looks just like a power cut. About once a second it also lets writes try a disk that was full again. When there's nothing new to say, it writes nothing.
5. To read, take a `Snapshot` with `read`, look at its trees, and close it. While it's open the data file keeps every page it might need, so the file can grow.
6. To write, call `begin`, change what you like, then end it in one of three ways:

| End it with | When |
| --- | --- |
| `finish(session, time, record, room)` | Nearly always. `record` has to hold enough to make the change again. Use `.Frees` for a write that gives back room, such as a delete, and it can use what's kept back for that |
| `finish_without_log(session)` | Slow structure changes. Other writes wait, readers carry on with the old version, and a crash leaves the old version |
| `give_up(session, answer)` | It's refused, or there's nothing to change. Then call `wait` to get the answer out |

`begin` waits for its turn for as long as that takes. `begin_within` waits for a time you choose and then says `.None`, so you can look at a time limit or a stop button and ask again. There's no queue, so asking again doesn't lose your place.

**Why `give_up` makes you wait:** a write starts from the newest state, even if that isn't on the disk yet. So "that name is taken" can be based on a save that the power is about to undo. `wait` returns once whatever the answer was based on is safe.

After a read fails, close that session and open another. Otherwise some pages come from the disk every time.

## How it works

One write runs at a time. `finish` puts its new pages in memory and its record in the log, then lets the next write start before the flush. So many writes share one flush. Only then do readers get the new state.

A **tidy-up** moves what's in memory to the data file, so that the log can start again. Reads and writes carry on. The order matters:

1. Flush the log, and send new records to the log's other file.
2. Write the new pages to places that nothing uses, and flush.
3. Write a **root**, which says where everything is, in the oldest of eight places, and flush.
4. Only now can the old pages and the old log file be used again.

A crash at any point leaves the last root and everything it needs.

The data file is flushed after every 8 MB as well (`burst`), so that a tidy-up never leaves the disk with everything to do at once. If a write makes the log's file longer meanwhile, it saves the last root again with the new size, in between two of those flushes.

| Rule | Why |
| --- | --- |
| Pages are free once no snapshot, and no root that a crash could bring back, needs them | Otherwise something still in use gets written over |
| Only one thread at a time flushes the data file. If that fails, it stops the database before anyone else can flush | Linux only reports a failed flush once, so the next one would look fine |
| A flush that failed is never tried again | Linux forgets what it couldn't write, so a second try looks fine and isn't |
| After a failed flush, opening keeps the older roots' pages until a new root is safe, and refuses once six openings in a row have failed | The newest root may only be in memory. More tries would write over the last one that's really there |
| A structure change gets two copies of its root, and a mark in the log | It isn't in the log, so an older root would bring the database back without it. If both copies are damaged, the mark makes opening refuse |
| The root has the sizes of both log files | The log can't tell when the end of a file is missing |

Locks are always taken in this order: the write's turn, the data file's turn, flushing it, growing it, the desk (the list of pages), then what readers see.

## When things go wrong

| Error | What to do |
| --- | --- |
| `database_stopped` | Close it and open it again. A write that got this may or may not be there |
| `disk_full` | Free some space, or delete something. Reading still works. Saving works again about a second after there's room, or straight after `Session.tidy`. If nobody calls `upkeep`, it takes 100 refusals |
| `write_too_large` | Split the write, or raise `write_bytes` |
| `disk_keeps_failing` | Check the disk and restart the computer. Then open it once with `machine_restarted` |
| `log_damaged` or `bad_root` | Restore a backup. Opening would mean losing saves without saying so |
| `not_enough_memory` | `cache_bytes` is more than the computer or container has |

`Session.check` reads every page and checks that all of it makes sense together. It can run while the database is in use.

## Checking it

From the workspace root:

```
blood test hemolith/store --release
python3 hemolith/store/checks/mistakes.py FOLDER                    # plants mistakes, and checks that the tests notice
blood build hemolith.store_check.main --release -o ./store_check
python3 hemolith/store/checks/kill.py ./store_check 1600 FOLDER...  # kills a real program, and reads its files without Blood
```

`FOLDER` is an empty folder on the disk to use. Don't use `/tmp` if it's kept in memory.

| Tests | What they do |
| --- | --- |
| `power:` | Cut the power at every write and flush of made-up days, keep any mix of the unflushed pieces, and cut it again while opening |
| `errors:` | Fail each write, flush and read in turn, and fail the same flush again and again |
| `full:` | Fill the disk at 96 different sizes. Reads and deletes have to carry on, and so does everything else once there's room |
| `damage:` | Damage every page and every block of the log, and cut the log's files short |
| `threads:` | Many writers and readers on real threads, with power cuts and failed flushes, and with far less memory than data |
| `model:` | Try every order of events in the design, with two writers sharing flushes |

## What it doesn't do

- No test has cut the power to a real computer. The tests use a pretend disk that keeps any mix of unflushed 512-byte pieces.
- If a log file grows and is cut back to its old size before the write that made it grow returns, that isn't noticed.
- The data file never gets shorter.
- It can't tell that the computer has restarted, so `machine_restarted` has to come from a person.
