# Sorting more than memory holds

Building an index means putting every row's entry in order, and there can be more of them than fit in memory. This sorts them with a temporary file. It knows nothing about tables or indexes.

```blood
let s = hemolith.sort.Sorter.open("${folder}/sort", 64 << 20)?
for e in all { s.add(e.index, e.key, e.value, { => true }) catch { why => { s.give_up(); fail why } } }   // in any order
let sorted = s.finish({ => true })?
defer sorted.close()
while sorted.next({ => true })? { use(sorted.group(), sorted.key(), sorted.value()) }
```

- **The order is the group, then the key's bytes.** One sorter can build several indexes at once: give each its own group.
- **Entries with the same group and key stay in the order they were added.** So a broken unique rule shows up as two neighbours, and the second one is the row that broke it.
- **Nothing is written if it all fits in memory.** Otherwise the file is as big as the entries, with 16 bytes more for each. Past 16 GB of entries, at 64 MB of memory, it needs that room twice.
- **A crash leaves nothing behind.** The file's name is removed as soon as it's open, so the disk has its room back once the program ends. The path only has to be somewhere that can hold the file. A crash between those two steps can leave an empty file, and nothing here removes that. It's safe to delete an empty `sort` or `sort.1` yourself.
- **It never touches a file that it didn't make.** If something has the path already, the file gets a number after its name, as in `sort.1`. It tries 100,000 names. If all of those are taken, it stops with `Exists`, and you have to clear some of them away first.
- **You can stop it.** Past 16 GB of entries, `finish` goes through the whole file before it has an answer, and that can take minutes. So `add`, `finish` and `next` ask what you gave them, `{ => true }` above, before each time that they read or write some of the file. That's at most 1 MB at a time, or one entry if that's longer. At the first `false` they fail with `sort_stopped`. It can't stop while it puts what's in memory in order.
- **A file that comes back wrong is an error**, `temporary_file_damaged`, and never a wrong order. `next` can say so at any point up to the end, so don't keep what you built until it has said there's no more.

`Sorter` and `Sorted` hold an open file, so Blood won't compile code that forgets to end them. A `Sorter` ends with `finish` or `give_up`, and a `Sorted` with `close`. If `finish` fails, there's nothing left to end.
