# Search rules

What `matches`, `matches_all`, `score` and `distance` have to answer, in enough detail to write them again without seeing Hemolith's code. **George hasn't confirmed any of this.** The names in brackets, such as `search-words`, are in [readings.md](readings.md).

## What people write

```sql
create table Article (
  title text,
  body text optional,
  embedding vector(3) optional
);
create text index on Article (body)
```

```sql
select title, score(body, $words) as score
from Article
where matches(body, $words)
order by score desc
limit 10
```

```sql
select title from Article where embedding is not null order by distance(embedding, $near) limit 10
```

| Write | Type | Means |
| --- | --- | --- |
| `matches(body, $words)` | `boolean` | The text has any of the words |
| `matches_all(body, $words)` | `boolean` | The text has everything that was typed |
| `score(body, $words)` | `float` | How well it matches. Higher is better, and 0 is no match. |
| `distance(embedding, $near)` | `float` | How far apart they are. Smaller is nearer. |

**They work anywhere another function on a row does:** in columns, `where`, `order by`, `group by`, a total, a small table's `where`, and the `set` and `where` of a change. Each adds one level to the depth of what's inside it. In a `check` or a starting value they're refused (`bad_rule`).

**The first part is a field**, by name or through dots, such as `author.bio` or `end.body`. `one(…).body` works too. Inside these brackets a name always means the field, never a heading. If the text is grouped by, that field works in a column or `having`. Anything that isn't a text or vector field, a reference included, is `type_mismatch`. The wrong number of parts is `syntax`. A field read through a dot counts as read through a dot, so `sum(score(author.bio, 'x'))` needs `all`.

**The second part is quoted text or a parameter.** A field or a sum is `type_mismatch`.

**Missing values.** If the row's text or vector is missing, the answer is missing. So `not matches(body, 'x')` leaves out rows with no body. If the *second* part is missing, or is a written `null`, the request is refused: `no_words` for words, and `bad_value` for a vector. Every row would otherwise come back in an order that means nothing.

**Ties.** When `order by` uses `score` or `distance`, rows that tie come back oldest first, in the order they were added. This holds for a plain table. It isn't promised for groups, `distinct`, lists or routes.

## Text indexes

`create text index on Article (body)`, on its own and after its table. It can have a name before `on`, as an ordinary index can, and the two kinds share their names.

| What | Code |
| --- | --- |
| Searching a text field that has no text index | `no_text_index` |
| Two fields, or `asc` or `desc` | `syntax` |
| A field that isn't text, `id`, or a field that already has a text index | `bad_rule` |

`drop text index on Article (body)` drops it, and so does `drop index` with its name. The field can't be dropped before it (`field_in_use`), and a new name for the field changes nothing.

A search has at most 65,536 bytes of UTF-8 text, looked at first, and at most 1,000 different words, joined forms included. Past either it's `too_many_words`. A search with no words, such as `'!!'`, is refused (`no_words`). All of these are found before any row is read.

## Splitting text into words

The same steps split a row's text and a search. Go through the characters in order.

1. **Skip** these completely: U+00AD, U+034F, U+061C, U+0640, U+180E, U+200D to U+200F, U+202A to U+202E, U+2060 to U+206F, U+FE00 to U+FE0F, U+FEFF, U+E0100 to U+E01EF.
2. **A joiner** is one of `-` `'` `.` `_` `&`, or U+00B7, U+02BC, U+05F3, U+05F4, U+200C, U+2010, U+2011, U+2019. This comes before the next step.
3. **A letter** is anything in Unicode's categories L, N and M, and the circled letters U+24B6 to U+24E9, U+1F130 to U+1F149, U+1F150 to U+1F169 and U+1F170 to U+1F189.
4. **Everything else ends a word.**

A **run** is letters with nothing but skipped characters between them. A **chain** is runs with exactly one joiner between each pair. Two joiners in a row end a chain, and so does anything from step 4.

**Fold each letter:**

1. U+FF01 to U+FF5E become the character 0xFEE0 lower. Half-width kana, U+FF66 to U+FF9F, become their ordinary kana, with the two voicing marks as U+3099 and U+309A. U+FB00 to U+FB06 become `ff fi fl ffi ffl st st`. Superscript and subscript digits become the digit.
2. Take it apart (NFD). Drop each accent: a mark whose combining class is 1, 10 to 36, or 200 and up, or whose category is Me.
3. Change case: use the case fold if it's one character, or else the lower case if that's one character, or else leave it.
4. Then spell out `ß ss`, `æ ae`, `œ oe`, `ø o`, `ł l`, `đ d`, `ð d`, `þ th`, `ħ h`, `ŧ t`, `ı i`, `ĳ ij`.

Put the finished run back together (NFC). If nothing is left, it was never there, so the joiners on each side of it are two in a row.

**Make words from a chain:**

- Split each run into stretches of **unspaced** letters and stretches of others. A mark stays with the letter before it. With none before it, it counts as a letter of its own.
- A stretch of ordinary letters is one word.
- An unspaced stretch gives each letter, with its marks, and each neighbouring pair. `東京都` gives `東`, `京`, `都`, `東京`, `京都`. One letter alone gives one word.
- If the chain has two or more runs and no unspaced letters, all of it run together is one more word, the **joined** form. `SKU-1042` gives `sku`, `1042` and `sku1042`.
- A word over 200 bytes of UTF-8 becomes its first 160 bytes, cut back to a whole character, then the byte 0x01, then the first 32 hex digits of the SHA-256 of the whole word.

Unspaced letters are these, in hex:

```text
E00-EFF 1000-109F 1100-11FF 1780-17FF 1950-19DF 1A20-1AAF 1B00-1B7F 1BC0-1BFF
3005-3007 3021-3029 3031-3035 3038-318F 31A0-31BF 31F0-31FF 3400-4DBF 4E00-9FFF
A000-A4CF A960-A9FF AA00-AADF AC00-D7FF F900-FAFF FFA0-FFDC
11000-1107F 11300-113FF 116D0-116FF 11700-1174F 11900-1195F 11EE0-11F5F 16100-1613F
16FE0-18AFF 18D00-191FF 1AFF0-1B2FF 20000-3FFFF
```

Hemolith uses Unicode 18. Python 3.13 has 15.1. Questions only use characters that both know and treat alike.

## Matching

- **`matches`** is true if the row's words include any word of the search, joined forms included.
- **`matches_all`** is true if every chain of the search is there. A chain is there if the row has all its words apart from the joined form, or has the joined form.

## Score

BM25, with `k1 = 1.2` and `b = 0.5`. It's the same for `matches` and `matches_all`. Add up this for each *different* word of the search that the row has, joined forms included, in the order of the words' UTF-8 bytes:

```text
rarity = ln(1 + (N - n + 0.5) / (n + 0.5))
gain   = rarity * t * (k1 + 1) / (t + k1 * (1 - b + b * L * N / W))
```

| | |
| --- | --- |
| `N` | rows in the table whose text isn't missing. An empty text counts. |
| `W` | words in all of them, with every repeat |
| `n` | rows that have this word |
| `t` | how many times this row has it |
| `L` | words in this row, with every repeat |

Single letters, pairs and joined forms are all words, and all count. The counts cover the whole table, whatever the request filters out. They include what earlier statements in the same request changed, as things stood when the statement began.

## Vectors

`vector(384)` holds 384 numbers, from 1 to 16,000. `vector(384, euclidean)` and `vector(384, dot)` change the measure. `vector(384, cosine)` is the same as `vector(384)`. A length outside that is `bad_rule`. No length, a length that isn't a whole number, or another word is `syntax`. Capitals don't matter.

**Writing one.** A parameter that's a JSON list of numbers, or a list as text, quoted or in a parameter: `'[0.1, -2, 3e-5]'`. It takes its type from the field it meets, so the same list can be a vector in one place and JSON in another. Text has to be a list as JSON writes it: `[.5]` and `[1,]` are refused.

**Each number is kept as a 32-bit float.** It's read as an ordinary 64-bit float, then rounded to the nearest 32-bit one, halves to even. Minus zero becomes zero. A number too close to zero becomes zero.

**It comes back as the shortest decimal that gives the same 32-bit float when it's read that way.** If several are as short, the nearest one, and then the one that ends in an even digit. So `0.1` comes back as `0.1`, and `0.123456789` comes back as `0.12345679`. Saving what you got back never changes it again.

A number, a boolean or an object where a vector goes is `type_mismatch`. These are `bad_value`: text that isn't a list, the wrong length, anything in the list that isn't a number, a number too big for a 32-bit float, and all zeros when the measure is cosine. Zeros are looked for after rounding.

A vector can be saved, shown, listed, counted and tested with `is null`. Like JSON, it can't be compared, sorted, grouped or used with `distinct`, `min` or `max` (`type_mismatch`), or be unique or in an index (`bad_rule`). It can't have a starting value (`bad_rule`). It can be set from another vector field of the same length. A different length is `type_mismatch`. In an answer its type is `vector(384)`, without the measure.

**Distance**, worked out from the 32-bit numbers in 64-bit floats:

| Measure | Distance |
| --- | --- |
| `cosine` | `1 - a·b / sqrt((a·a) * (b·b))`, held between 0 and 2 |
| `euclidean` | `sqrt(sum((a - b)²))` |
| `dot` | `-(a·b)`, so it can be below zero |

The measure is the one the field declares. The vector it's compared with follows the same rules as one that's saved, so cosine refuses all zeros there too.

## How close two floats have to be

`score` and `distance` can differ in the last digits between two right programs. Logarithms aren't rounded the same everywhere, and sums can be added in another order. Everything else in an answer is still exact.

**Two of them agree if they're within `1e-12 × max(1, the larger size)`.** Each step of the sum can be out by about 1.1e-16 of its size. A score adds at most 1,000 words with about ten steps each, so it can be out by about 1.1e-13 of its size. The limit is about ten times that. A real mistake, such as one word counted twice or `b` at 0.75, moves a score by far more.

**Distances can differ by more when big numbers nearly cancel out**, as in `dot` with `1e30` and `-1e30` in it. Then the order they're added in decides the last digits. Questions and random requests stay away from that.

Questions don't depend on two rows being closer than the limit, unless they tie exactly.
