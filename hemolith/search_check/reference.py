"""How Hemolith splits text into words and ranks rows, written separately in plain Python.

It shares no code with the Blood version. If the two disagree, one of them is wrong: find out which.
"""
import bisect
import hashlib
import math
import unicodedata

K1, B = 1.2, 0.5
LONGEST, KEPT = 200, 160

SPELLED = {'ß': 'ss', 'æ': 'ae', 'œ': 'oe', 'ø': 'o', 'ł': 'l', 'đ': 'd', 'ð': 'd', 'þ': 'th', 'ħ': 'h', 'ŧ': 't', 'ı': 'i', 'ĳ': 'ij'}
LIGATURES = {0xFB00: 'ff', 0xFB01: 'fi', 0xFB02: 'fl', 0xFB03: 'ffi', 0xFB04: 'ffl', 0xFB05: 'st', 0xFB06: 'st'}
SMALL_DIGITS = {0xB2: '2', 0xB3: '3', 0xB9: '1', 0x2070: '0', **{0x2070 + n: str(n) for n in range(4, 10)}, **{0x2080 + n: str(n) for n in range(10)}}
HALF_KANA = 'ヲァィゥェォャュョッーアイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワン\u3099\u309a'
JOINERS = set("-'._&\u00b7\u02bc\u05f3\u05f4\u200c\u2010\u2011\u2019")


def spans(*pairs):
    flat = sorted(pairs)
    starts = [a for a, _ in flat]
    return lambda o: (i := bisect.bisect_right(starts, o) - 1) >= 0 and o <= flat[i][1]


is_ignored = spans((0xAD, 0xAD), (0x34F, 0x34F), (0x61C, 0x61C), (0x640, 0x640), (0x180E, 0x180E), (0x200D, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xE0100, 0xE01EF))
circled = spans((0x24B6, 0x24E9), (0x1F130, 0x1F149), (0x1F150, 0x1F169), (0x1F170, 0x1F189))
unspaced = spans(
    (0xE00, 0xEFF), (0x1000, 0x109F), (0x1100, 0x11FF), (0x1780, 0x17FF), (0x1950, 0x19DF), (0x1A20, 0x1AAF),
    (0x3005, 0x3007), (0x3021, 0x3029), (0x3031, 0x3035), (0x3038, 0x30FF), (0x3130, 0x318F), (0x31F0, 0x31FF),
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xA960, 0xA97F), (0xA9E0, 0xA9FF), (0xAA60, 0xAADF), (0xAC00, 0xD7FF), (0xF900, 0xFAFF),
    (0x1AFF0, 0x1B16F),
    # Balinese, Batak, Bopomofo (two blocks), Yi, Javanese, Cham
    (0x1B00, 0x1B7F), (0x1BC0, 0x1BFF), (0x3100, 0x312F), (0x31A0, 0x31BF), (0xA000, 0xA4CF), (0xA980, 0xA9DF), (0xAA00, 0xAA5F),
    # Brahmi, Grantha and Tulu-Tigalari, Burmese numbers, Ahom, Dives Akuru, Makasar and Kawi, Gurung Khema
    (0x11000, 0x1107F), (0x11300, 0x113FF), (0x116D0, 0x116FF), (0x11700, 0x1174F), (0x11900, 0x1195F), (0x11EE0, 0x11F5F), (0x16100, 0x1613F),
    # Tangut and Jurchen (two stretches), Nushu, and all the rare Han and Seal
    (0x16FE0, 0x18AFF), (0x18D00, 0x191FF), (0x1B170, 0x1B2FF), (0x20000, 0x3FFFF),
    # Half-width Hangul
    (0xFFA0, 0xFFDC))


def is_mark(c):
    return unicodedata.category(c)[0] == 'M'


def is_letter(c):
    return unicodedata.category(c)[0] in 'LNM' or circled(ord(c))


def is_accent(c):
    n = unicodedata.combining(c)
    return unicodedata.category(c) == 'Me' or (is_mark(c) and (n == 1 or 10 <= n <= 36 or n >= 200))


def fold(c):
    """One character with its case and accents removed. It can become none, one or several."""
    o = ord(c)
    if 0xFF01 <= o <= 0xFF5E:
        c = chr(o - 0xFEE0)
    elif 0xFF66 <= o <= 0xFF9F:
        c = HALF_KANA[o - 0xFF66]
    else:
        c = LIGATURES.get(o) or SMALL_DIGITS.get(o) or c
    out = ''
    for d in unicodedata.normalize('NFD', c):
        if is_accent(d):
            continue
        for low in (d.casefold(), d.lower()):
            if len(low) == 1:
                d = low
                break
        out += SPELLED.get(d, d)
    return out


def shorten(word):
    raw = word.encode()
    if len(raw) <= LONGEST:
        return raw
    head = raw[:KEPT]
    while head and raw[len(head)] & 0xC0 == 0x80:
        head = head[:-1]
    return head + b'\x01' + hashlib.sha256(raw).hexdigest()[:32].encode()


def groups(text):
    """Text as a list of (parts, joined). Each is one thing typed: its parts, and the parts run together if a joiner sat between them."""
    chains, chain, run, joining = [], [], '', False
    for c in text + ' ':
        if is_ignored(ord(c)):
            continue
        if c not in JOINERS and is_letter(c):
            run += fold(c)
            joining = False
            continue
        run = unicodedata.normalize('NFC', run)
        if run:
            chain.append(run)
            run = ''
            joining = c in JOINERS
            if joining:
                continue
        # anything else, or a second joiner in a row, ends the chain
        joining = False
        if chain:
            chains.append(chain)
            chain = []
    out = []
    for chain in chains:
        parts, plain = [], True
        for run in chain:
            at = 0
            while at < len(run):
                kind = unspaced(ord(run[at]))
                end = at + 1
                while end < len(run) and (is_mark(run[end]) or unspaced(ord(run[end])) == kind):
                    end += 1
                if kind:
                    plain = False
                    letters = []
                    for c in run[at:end]:
                        if letters and is_mark(c):
                            letters[-1] += c
                        else:
                            letters.append(c)
                    parts += letters + [a + b for a, b in zip(letters, letters[1:])]
                else:
                    parts.append(run[at:end])
                at = end
        joined = ''.join(chain) if plain and len(chain) > 1 else None
        out.append(([shorten(p) for p in parts], joined and shorten(joined)))
    return out


def words(text):
    """Every word a row is found by, in order, with repeats."""
    return [w for parts, joined in groups(text) for w in parts + ([joined] if joined else [])]


def score(times, row_words, rows_with_word, rows, all_words):
    """What one word adds to a row's score."""
    rarity = math.log1p((rows - rows_with_word + 0.5) / (rows_with_word + 0.5))
    return rarity * (times * (K1 + 1.0)) / (times + K1 * (1.0 - B + B * (row_words * rows / all_words)))
