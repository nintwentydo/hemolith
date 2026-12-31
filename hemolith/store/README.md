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
4. **Call `Session.upkeep` about ten times a second, from a thread and session of its own.** It does the tidy-ups, and leaves a note in the log that everything so far is safe. Without that note, damage to just the last save looks like a power cut. About once a second it also lets writes try a disk that was full again. When there's nothing new to say, it writes nothing.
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

The memory that a write made its pages in goes to the next write, but only while an earlier write isn't safe yet. It's never more than those writes have pages, more than 1 MB, or more than one write may use. So a database that nobody is writing to holds none.

A **tidy-up** moves what's in memory to the data file, so that the log can start again. Reads and writes carry on. The order matters:

1. Flush the log, and send new records to the log's other file.
2. Write the new pages to places that nothing uses, and flush.
3. Write a **root**, which says where everything is, in the oldest of eight places, and flush.
4. Only now can the old pages and the old log file be used again.

A crash at any point leaves the last root and everything it needs.

A tidy-up is due when the log reaches `log_limit`, or when the pages that aren't in the data file yet take up three quarters of the memory they can have. Whichever comes first depends on the writes. Changes all over a big table fill memory long before they fill the log.

The data file is flushed after every 8 MB as well (`burst`), so that a tidy-up doesn't leave the disk with everything to do at once. `upkeep` does the same after the file has grown, because the new part is full of zeros that have to be flushed too.

### When writes come faster than the disk

**Writes slow down a little at a time, so that they seldom have to stop for a whole tidy-up.** While one runs, the log can only grow in step with it: once a third of the work is done, writes can use a third of the room. A write that's too early waits before it starts, without its turn. So nobody waits behind it, and `begin_within` can still give up, if a little late.

- **With room to spare, nobody waits.** That goes for a lone writer, and for a short burst.
- **Waiting helps, but it's no promise.** The last quarter of a limit is only for sessions that have waited, and the longer they have, the more of it they can use. But there's no queue. Whenever there's room, whoever comes first can take all of it. So with enough other writers, one session can be unlucky for as long as they keep coming.
- **After a large record, everyone waits longer.** It takes the room of many small ones. If it goes far past the line, the line moves up, so that others can go on more slowly. By the time the tidy-up's last page is written, the log has room again for anyone who has waited for a second, unless it's over twice its limit. Then everyone waits until the tidy-up ends. Nobody knows how large a record is until it's there, so a single one can be enough for that.
- **Memory holds writes back too**, once pages that aren't in the file yet fill nearly all of it. There's more room after each batch of pages.
- **The log stops at about twice its limit.**
- **Nobody is refused**, not even on a full disk. A write only waits while a tidy-up is running. If none is, it goes ahead after a second, and from then on writes do the tidy-ups themselves until somebody calls `upkeep` again.

If memory fills up all the same, or one write is bigger than all of it, the write that has the turn writes 8 MB to the file and goes on. Everyone waits for that, so it should hardly ever happen. `Stats.squeezes` counts it, and `Stats.held_back` counts the writes that waited before they started.

Sometimes a save has to change what the root says about the log. It then saves the last root again, in between two of a tidy-up's flushes, before anyone hears about the save. That happens for three saves: the first after a tidy-up, the first after opening, and the first that goes in a part that has been added to the log's file. The file grows a little ahead of time, so that last one often comes after the save that made it grow. Every other save flushes only the log.

After a crash, opening makes each change in the log again in a write of its own, as it was the first time. Several in one write would be faster, but could need more room than the disk has.

| Rule | Why |
| --- | --- |
| Pages are free once no snapshot, and no root that a crash could bring back, needs them | Otherwise something still in use gets written over |
| Only one thread at a time flushes the data file. If that fails, it stops the database before anyone else can flush | Linux only reports a failed flush once, so the next one would look fine |
| A flush that failed is never tried again | Linux forgets what it couldn't write, so a second try looks fine and isn't |
| If saving the last root again fails, the database stops, though the save that needed it is safe in the log | That flush was of the data file, so pages from a tidy-up that's still running may be lost as well. The next flush would look fine, and a root could then point to pages that aren't there |
| When a page number is used again, the older page goes off the list of pages to write first | Otherwise a tidy-up could look for the older page in memory, find the new one, and stop the database |
| After a failed flush, opening keeps the older roots' pages until a new root is safe, and refuses once six openings in a row have failed | The newest root may only be in memory. More tries would write over the last one that's really there |
| A structure change gets two copies of its root, and a mark in the log | It isn't in the log, so an older root would bring the database back without it. If both copies are damaged, the mark makes opening refuse |
| The root has the sizes of both log files | The log can't tell when the end of a file is missing |
| The root has the number of a save that was certainly on the disk: the first after each tidy-up, and the last when the database is closed | If a log file has been wiped, what's left looks just like a new one. This way, opening knows that something's gone |
| A load makes sure of its room before it takes any, and nobody else can count on that room | A tidy-up that's running needs a few pages as well, and two loads in one write mustn't share the last ones |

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

## How fast it is

On a busy computer that shares its disk with other work, where a plain 4 KB write and flush manages about 1,370 a second. `python3 hemolith/store/checks/timing.py` measures all of it.

| What each write saves | 1 caller | 8 callers | 32 callers |
| --- | --- | --- | --- |
| One row of 100 bytes | 1,108 writes a second | 4,461 | 12,563 |
| An order: 5 rows changed and 6 added | 981 | 3,967 | 5,045 |
| 100 rows | 190 | 785 | |

- **With one caller, nearly all of the time is the disk's flush.** Making one row's changes takes about 20 µs of 900.
- **With many callers, it's the turn.** An order has it for about 200 µs, and only one write has it at a time.
- **Reading** does 1.2 million lookups a second with one reader and 9.3 million with eight, when everything fits in memory. A write going on at the same time makes no difference that we could measure.
- **Changes all over a big table are limited by memory.** With 4 million rows, each changed row costs one 8 KB page written with 64 MB of memory, and between 0.03 and 0.4 with 1 GB.
- **Opening after a crash** takes about 46 µs for each write in the log. So 200,000 one-row saves take about 9 seconds. Bigger writes take longer each: 5,300 writes of 100 rows, which is 59 MB of log, took about 6 when the computer was busier. A smaller `log_limit` makes the worst case shorter.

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
| `full:` | Fill the disk at 96 different sizes. Reads and deletes have to carry on, and so does everything else once there's room. Whatever fitted has to open again too |
| `damage:` | Damage every page and every block of the log, and cut the log's files short |
| `wiped:` | Fill one or both of the log's files with zeros or rubbish, all of it or from any block on |
| `memory:` | The memory that goes from one write to the next: how much of it there is, that a write that fails leaves nothing behind, and that the files are the same whatever was in it. The tests with made-up days and crowds put rubbish in it before every write |
| `threads:` | Many writers and readers on real threads, with power cuts and failed flushes, and with far less memory than data |
| `model:` | Try every order of events in the design, with two writers sharing flushes |
| `reuse:` | The same for one page number that's used again while a tidy-up writes |
| `pace:` | Nobody waits for the disk longer than they have to. `model of the pace:` tries every order of writes and tidy-ups, with an `upkeep` that's slow or never called again, writes that are bigger than memory, and a disk that fails |

## What it doesn't do

- No test has cut the power to a real computer. The tests use a pretend disk that keeps any mix of unflushed 512-byte pieces.
- **If the program is killed, and then the log is wiped from some save right to its end, that looks just like a power cut.** Opening doesn't notice that those saves are gone. The note that `upkeep` leaves doesn't help, because it goes too. It does help when only the last save is damaged and the rest is left. After a clean stop, opening notices both. Closing this gap would take one more flush of the data file each time things go quiet.
- The data file never gets shorter.
- It can't tell that the computer has restarted, so `machine_restarted` has to come from a person.
