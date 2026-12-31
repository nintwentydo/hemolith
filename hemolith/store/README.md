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

A **tidy-up** moves what's in memory to the data file, so that the log can start again. Reads and writes carry on. The order matters:

1. Flush the log, and send new records to the log's other file.
2. Write the new pages to places that nothing uses, and flush.
3. Write a **root**, which says where everything is, in the oldest of eight places, and flush. Then do that again in the next oldest.
4. Only now can the old pages and the old log file be used again.

A crash at any point leaves the last root and everything it needs.

The data file is flushed after every 8 MB as well (`burst`), so that a tidy-up doesn't leave the disk with everything to do at once.

Sometimes a save has to change what the root says about the log. It then saves the last root again, in between two of a tidy-up's flushes, before anyone hears about the save. That happens for three saves: the first after a tidy-up, the first after opening, and the first that goes in a part that has been added to the log's file. The file grows a little ahead of time, so that last one often comes after the save that made it grow. Every other save flushes only the log.

After a crash, opening makes each change in the log again in a write of its own, as it was the first time. Several in one write would be faster, but could need more room than the disk has.

| Rule | Why |
| --- | --- |
| Pages are free once no snapshot, and no root that a crash could bring back, needs them | Otherwise something still in use gets written over |
| Only one thread at a time flushes the data file. If that fails, it stops the database before anyone else can flush | Linux only reports a failed flush once, so the next one would look fine |
| A flush that failed is never tried again | Linux forgets what it couldn't write, so a second try looks fine and isn't |
| If saving the last root again fails, the database stops, though the save that needed it is safe in the log | That flush was of the data file, so pages from a tidy-up that's still running may be lost as well. The next flush would look fine, and a root could then point to pages that aren't there |
| When a page number is used again, the older page goes off the list of pages to write first | Otherwise a tidy-up could look for the older page in memory, find the new one, and stop the database |
| Opening flushes the folder first | Whoever made the database may have been killed before its name was safe. A power cut could then take the name away, and every save with it |
| Every new root goes in two places, one after the other, each with a flush of its own. Until both are safe, nothing uses the old root's pages or its part of the log | The disk may not be able to read one of them later. If there were only one, opening would go on from the root before, whose pages may have other things in them by then |
| Before it relies on the last root, opening writes both copies again and flushes each. The older roots and their pages stay until that has worked | After a kill or a failed flush, Linux can show a root that never reached the disk. Flushing it again proves nothing, and writing it again does |
| Opening never writes over something that could be the only good root. The copies have numbers, and the highest was written last. That's the one to write again first, however often this is tried | The disk may spoil what it's writing when the power goes. A new place for each try would soon reach the last good root |
| If a root can't be flushed while the database opens, it goes in another slot, up to twice. Its copies say which slots are in doubt. A slot that couldn't be read is in doubt too | One bad place on the disk would otherwise keep the database from ever opening. What's in a slot in doubt may not be on the disk, so nothing goes by it |
| A root slot that the disk can't read is passed over, and nothing goes there while three others are good | It may be broken for good, and then every tidy-up would fail |
| If one root slot can't be read, and another can't be read either or is damaged, opening refuses | Those two could be the newest root. An older one might look fine, and saves would be missing without anyone knowing |
| If one root slot can't be read, opening checks every page of the root it found, and saves that root again as a newer one than the slot could have | The first version of the store only saved one copy, so the slot could still have a newer root. And the disk may be able to read it again one day |
| Each root says which rules it was saved by. In one from the first version of the store that's 0. A copy of a root says the same as the root does | That version saved each new root once, so an older one may be the last that's sure to be on the disk. While opening makes copies, it keeps those as well, and takes a slot in doubt before a root that might matter |
| A root with rules that this version doesn't know is refused, whichever slot it's in | It's from a later version, so nothing here can say which roots still matter |
| A structure change leaves a mark in the log | The change itself isn't in the log, so an older root would bring the database back without it. If both copies of its root are damaged, the mark makes opening refuse |
| The root has the sizes of both log files | The log can't tell when the end of a file is missing |
| The root has the number of a save that was certainly on the disk: the first after each tidy-up, and the last when the database is closed | If a log file has been wiped, what's left looks just like a new one. This way, opening knows that something's gone |
| A load makes sure of its room before it takes any, and nobody else can count on that room | A tidy-up that's running needs a few pages as well, and two loads in one write mustn't share the last ones |

Locks are always taken in this order: the write's turn, the data file's turn, flushing it, growing it, the desk (the list of pages), then what readers see.

## When things go wrong

| Error | What to do |
| --- | --- |
| `database_stopped` | Close it and open it again. A write that got this may or may not be there. If the disk is still failing, opening fails with `disk_error`. Try as often as you like, because that does no harm |
| `database_exists`, when you make one | There's a database in the folder, or a file with one of the names that it needs: `data`, `data.new`, `log0` or `log1`. Nothing has been made or changed. Use another folder, or move the file. If there's only a `data.new` and maybe a `lock`, and the power went while you were making a database, then that's all it is, and you can delete it |
| `disk_full` | Free some space, or delete something. Reading still works. Saving works again about a second after there's room, or straight after `Session.tidy`. If nobody calls `upkeep`, it takes 100 refusals |
| `write_too_large` | Split the write, or raise `write_bytes` |
| `log_damaged` or `bad_root` | Restore a backup. Opening would mean losing saves without saying so. If the disk had trouble reading, try again first, because that does no harm |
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
| `errors:` | Fail each write, flush and read in turn, fail the same flush again and again, and kill the program again and again while it opens. Make root slots impossible to read or write for a while, on top of all that |
| `full:` | Fill the disk at 96 different sizes. Reads and deletes have to carry on, and so does everything else once there's room. Whatever fitted has to open again too |
| `damage:` | Damage every page and every block of the log, and cut the log's files short |
| `wiped:` | Fill one or both of the log's files with zeros or rubbish, all of it or from any block on |
| `threads:` | Many writers and readers on real threads, with power cuts and failed flushes, and with far less memory than data |
| `model:` | Try every order of events in the design, with two writers sharing flushes |
| `reuse:` | The same for one page number that's used again while a tidy-up writes |

## What it doesn't do

- No test has cut the power to a real computer. The tests use a pretend disk that keeps any mix of unflushed 512-byte pieces, and sometimes spoils the ones in the data file that didn't land.
- **If the program is killed, and then the log is wiped from some save right to its end, that looks just like a power cut.** Opening doesn't notice that those saves are gone. The note that `upkeep` leaves doesn't help, because it goes too. It does help when only the last save is damaged and the rest is left. After a clean stop, opening notices both. Closing this gap would take one more flush of the data file each time things go quiet.
- The data file never gets shorter.
