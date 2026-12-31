# Exports

An export is a whole database in a folder of plain files. You can read them without Hemolith, and Hemolith can make the same database from them again. Until there's an easier way, it's also how you [move to a newer version](../../docs/server.md#move-to-a-newer-version).

```sh
hemolith export FOLDER shop monday             # write the database 'shop' to a new folder called 'monday'
hemolith full-check monday                     # load it into a throwaway database, and compare every row
hemolith load NEW_FOLDER shop monday           # make a database from it
```

`FOLDER` is where the server keeps everything. For now, stop the server first. [Running Hemolith](../program/README.md#keep-a-copy) has an example from start to end.

> **An export has every row of every table**, whatever any login is allowed to see. Only you can read the files when they're made. Keep them as private as the database.

## What's in the folder

| File | What it has |
| --- | --- |
| `export.json` | What this is, when it was made, every table and its fields, and a checksum of every other file. It's written last. |
| `structure.txt` | The commands that make the tables, with every rule, link, index and default |
| `rows/1-Person.jsonl` | The rows of one table, one on each line, in the order they were added. The number only keeps the names apart. |
| `used-ids.jsonl` | IDs of rows that are gone, so that no new row can get one |
| `used-write-ids.jsonl` | IDs of writes with a time after the export's |

While an export is being made, the folder is called `monday.partial`. It only gets its name once all of it is on the disk. If the power goes, you can delete the partial one.

If an export fails, it removes what it wrote and nothing else. If something else is in the way by then, or a file can't be removed, it says what's left and where.

Anything else in the folder is ignored, so it doesn't matter if your computer puts files of its own there.

## A row

```json
{"id":"01a2c909-54f6-73f3-b277-02b25c8f8006","code":"b","nick":null,"up":"01a2c909-54f5-7587-a249-0964b32ff415"}
```

| Type | How it's written |
| --- | --- |
| `text`, an enum's choice | text |
| `boolean` | `true` or `false` |
| `int` | a number, or text like `"9007199254740993"` if it's past 9,007,199,254,740,991 either way, because many programs would round it |
| `float` | a number |
| `decimal` | text, with all its places: `"12.50"` |
| `date`, `time` | `"2026-12-31"`, `"09:30:00"` or `"09:30:00.5"` |
| `timestamp` | `"2026-12-31T09:30:00Z"`, always in UTC |
| `bytes` | text, two hex digits for each byte: `"00ff"` |
| `json` | text, with the JSON in it just as it's kept |
| `vector(3)` | a list of numbers: `[0.1,-2.0,3e-5]`. Each is a 32-bit float, in the shortest decimal that gives it back. Read it as a 64-bit float first, and then round it. |
| a reference | the row's ID. If the field can point at several tables: `{"table":"Person","id":"01a2c909-…"}` |
| nothing | `null` |

## Read it without Hemolith

In Python:

```python
import json

for line in open("monday/rows/1-Person.jsonl", encoding="utf-8"):
    row = json.loads(line)
    print(row["code"])
```

In Postgres, with [to_postgres.py](to_postgres.py). It makes the same tables and rows, with the same IDs:

```sh
python3 hemolith/export/to_postgres.py monday | psql -v ON_ERROR_STOP=1 --single-transaction DATABASE
```

## What each check finds

| | `quick-check` | `full-check` | `load` |
| --- | --- | --- | --- |
| A file that's missing, cut short or changed by accident | yes | yes | yes |
| A change on purpose, with new checksums, that breaks a rule or points at a row that isn't there | no | yes | yes |
| A mistake in Hemolith that would give back other rows than it was given | no | yes | no |
| How long it takes | as long as reading the files | a few times as long, and as much room as the database | in between |

- **`export` runs the quick check by itself.** It reads what the computer gives it, and that can come from memory. To know that the disk has it too, copy the export to another computer and run the quick check there.
- **No check can tell that an export is old, or that someone replaced all of it.** Look at the time that each one prints.
- **A failed `load` leaves no database.** Neither does a power cut. The files that an interrupted one left go at the next `load`, or when the server starts. If it was stopped while it made a new server, the next `load` can refuse that folder. Remove it then, because there's nothing in it yet. If the disk fails at the very end, nobody knows whether the database is there. Then it says so, and the next start finds out.
- **`load` makes a new server if the folder isn't there or is empty.** It refuses a folder with anything else in it, unless that's a server already.
- An export can come from someone you don't trust. Nothing in it can stop Hemolith or write outside the new database. It can still have any rows its maker wanted.
- **`load` and `full-check` say so if an export is from later than this computer's clock.** One of the two clocks is wrong. Until that time comes, a database made from it refuses every write that has a `write_id`.

To look for damage in a database itself, and not in an export, use `hemolith check FOLDER`.

## Users and roles

They belong to the server and not to one database, so they have a file of their own:

```sh
hemolith export-users FOLDER users.json
hemolith load-users NEW_FOLDER users.json      # after every database is loaded
```

It has every user, role and permission, and a hash of each password, so everyone can log in as before. **Keep it private.** Databases and tables are in it by name. Permissions for a table that's gone are left out, and it says how many.

They only go in a server with no users or roles. Load the databases first, under the same names. If one that a role needs is missing, nothing is loaded.

**The users can be from another day than a database.** If a table was dropped or renamed since then, or dropped and made again, nobody gets the old permissions for it, because the table with that name can hold something else. `load-users` lists each one it left out. It can't tell that for a whole database: whatever you load as `shop` is what the roles for `shop` can use.

**Take both from the same server.** If you load one export into two servers and make new tables in each, the two servers give out the same table numbers. Users from one of them can then get permissions for a table of the other, if it has the same name too.

## After you load one

- **Every row keeps its ID.** New rows get IDs from a new secret key, so nobody can guess them from the old database.
- **A write that's sent again never happens twice.** What happens instead depends on when its `write_id` was made:

| The ID's time | What the new server says |
| --- | --- |
| Before the export | `write_id_too_old`. It can't tell if the write is in the export. [Look first](../../docs/changes.md#when-you-cant-ask), and remember that not finding it proves nothing. |
| After it, and the write isn't in the export | The write happens, because this database never had it. |
| After it, and the write is in the export. That takes a clock that's ahead. | It's refused, because the write has happened. |

- **First replies aren't kept.** The old server could repeat its first reply to a write. The new one can't.
- **A row that breaks two rules can be told about the other one first.** `structure.txt` puts a rule about one field on that field's line. Both servers refuse the same rows.

## An older or a newer Hemolith

`export.json` says which form the files have. This is form 1. A newer Hemolith has to load every older form. An older one refuses a newer form, and says so.

## What can't be exported

A row can take 1,114,112 bytes. If a field with a long default is added to a table later, an old row can be longer than that once it has the default too. A load would refuse it, so `export` stops and says which row it is. Shorten one of its values, and export again.
