"""Splits text into words, and works out scores and distances. Each step is one from search.md, in the same order."""
import hashlib
import math
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby, pairwise

MOST_WORDS = 1000       # different ones, in a search
MOST_TEXT = 65_536      # bytes of text in a search
MOST_BYTES = 200        # in a word. A longer one is cut, and gets a mark that's different for each whole word.
KEPT_BYTES = 160
K1, B = 1.2, 0.5


def characters(text):
    """The characters in a list of code points and ranges, in hex."""
    found = set()
    for part in text.split():
        first, _, last = part.partition("-")
        found.update(map(chr, range(int(first, 16), int(last or first, 16) + 1)))
    return frozenset(found)


SKIPPED = characters("00AD 034F 061C 0640 180E 200D-200F 202A-202E 2060-206F FE00-FE0F FEFF E0100-E01EF")
JOINERS = characters("2D 27 2E 5F 26 00B7 02BC 05F3 05F4 200C 2010 2011 2019")
CIRCLED = characters("24B6-24E9 1F130-1F149 1F150-1F169 1F170-1F189")
UNSPACED = characters("""
    E00-EFF 1000-109F 1100-11FF 1780-17FF 1950-19DF 1A20-1AAF 1B00-1B7F 1BC0-1BFF
    3005-3007 3021-3029 3031-3035 3038-318F 31A0-31BF 31F0-31FF 3400-4DBF 4E00-9FFF
    A000-A4CF A960-A9FF AA00-AADF AC00-D7FF F900-FAFF FFA0-FFDC
    11000-1107F 11300-113FF 116D0-116FF 11700-1174F 11900-1195F 11EE0-11F5F 16100-1613F
    16FE0-18AFF 18D00-191FF 1AFF0-1B2FF 20000-3FFFF""")

# The first step of folding: other ways to write the same letters.
REWRITTEN = {chr(c): chr(c - 0xFEE0) for c in range(0xFF01, 0xFF5F)}
REWRITTEN |= dict(zip(map(chr, range(0xFF66, 0xFFA0)),
                      "ヲァィゥェォャュョッーアイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワン\u3099\u309a"))
REWRITTEN |= dict(zip(map(chr, range(0xFB00, 0xFB07)), ["ff", "fi", "fl", "ffi", "ffl", "st", "st"]))
REWRITTEN |= dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉", "0123456789" * 2))
# The last step: letters that are often typed as others.
SPELT_OUT = dict(pair.split() for pair in "ß ss, æ ae, œ oe, ø o, ł l, đ d, ð d, þ th, ħ h, ŧ t, ı i, ĳ ij".split(", "))
JOIN, END = "-", " "    # What stands between runs. No run holds either.


def is_mark(c):
    return unicodedata.category(c)[0] == "M"


def is_letter(c):
    return unicodedata.category(c)[0] in "LNM" or c in CIRCLED


def is_accent(c):
    place = unicodedata.combining(c)
    return is_mark(c) and (place == 1 or 10 <= place <= 36 or place >= 200 or unicodedata.category(c) == "Me")


def lower(c):
    """One character for one character, so `ß` is still there to spell out."""
    return next((x for x in (c.casefold(), c.lower()) if len(x) == 1), c)


def fold(run):
    apart = unicodedata.normalize("NFD", "".join(REWRITTEN.get(c, c) for c in run))
    small = [lower(c) for c in apart if not is_accent(c)]
    return unicodedata.normalize("NFC", "".join(SPELT_OUT.get(c, c) for c in small))


def chains(text):
    """The folded runs of letters in each chain. Exactly one joiner holds two runs together."""
    parts, run = [], ""
    for c in [*text, END]:
        if c in SKIPPED:
            continue
        if c not in JOINERS and is_letter(c):
            run += c
            continue
        parts += filter(None, [fold(run)])      # A run with nothing left was never there.
        parts.append(JOIN if c in JOINERS else END)
        run = ""
    found = []
    for i, part in enumerate(parts):
        if part in (JOIN, END):
            continue
        if i > 1 and parts[i - 1] == JOIN and parts[i - 2] not in (JOIN, END):
            found[-1].append(part)
        else:
            found.append([part])
    return found


def shorten(word):
    """A word as bytes, cut if it's too long."""
    whole = word.encode()
    if len(whole) <= MOST_BYTES:
        return whole
    start = whole[:KEPT_BYTES].decode(errors="ignore").encode()     # A character that was cut in half goes.
    return start + b"\x01" + hashlib.sha256(whole).hexdigest()[:32].encode()


@dataclass(frozen=True)
class Chain:
    words: tuple            # with repeats, and without the joined form
    joined: bytes | None


def make_words(runs):
    words, spaced = [], True
    for run in runs:
        letters = []        # each with its marks
        for c in run:
            if letters and is_mark(c):
                letters[-1] += c
            else:
                letters.append(c)
        for unspaced, stretch in groupby(letters, key=lambda letter: letter[0] in UNSPACED):
            stretch = list(stretch)
            if unspaced:
                spaced = False
                words += stretch + [a + b for a, b in pairwise(stretch)]
            else:
                words.append("".join(stretch))
    joined = shorten("".join(runs)) if len(runs) > 1 and spaced else None
    return Chain(tuple(map(shorten, words)), joined)


@lru_cache(10_000)
def split(text):
    return tuple(map(make_words, chains(text)))


@lru_cache(10_000)
def count_words(text):
    """How many times a text has each word, joined forms included."""
    return Counter(w for chain in split(text) for w in (*chain.words, *([chain.joined] if chain.joined else [])))


@dataclass
class Counts:
    """What a score needs to know about a whole table."""
    rows: int = 0           # with a text that isn't missing
    words: int = 0          # in all of them, with repeats
    having: Counter = None  # word to how many rows have it


def count_table(texts):
    found = Counts(having=Counter())
    for text in texts:
        if text is not None:
            words = count_words(text)
            found.rows += 1
            found.words += words.total()
            found.having.update(words.keys())
    return found


def matches(text, search):
    words = count_words(text)
    return any(w in words for w in count_words(search))


def matches_all(text, search):
    words = count_words(text)
    return all(all(w in words for w in chain.words) or chain.joined in words for chain in split(search))


def score(text, search, table):
    """BM25. The words go in the order of their bytes, so every program adds them up the same way."""
    words, total = count_words(text), 0.0
    for word in sorted(count_words(search)):
        times, having = words[word], table.having[word]
        if times:
            rarity = math.log(1 + (table.rows - having + 0.5) / (having + 0.5))
            length = 1 - B + B * words.total() * table.rows / table.words
            total += rarity * times * (K1 + 1) / (times + K1 * length)
    return total


def dot(a, b):
    """Added from the left. Python's own sum() rounds in another way."""
    total = 0.0
    for x, y in zip(a, b, strict=True):
        total += x * y
    return total


def distance(measure, a, b):
    if measure == "cosine":
        return min(max(1 - dot(a, b) / math.sqrt(dot(a, a) * dot(b, b)), 0.0), 2.0)
    if measure == "euclidean":
        apart = [x - y for x, y in zip(a, b, strict=True)]
        return math.sqrt(dot(apart, apart))
    return -dot(a, b) + 0.0
