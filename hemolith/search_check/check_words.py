"""Compares how Hemolith splits text into words with reference.py, byte for byte.

    blood build hemolith.search_check.main --release -o search_check
    python3 hemolith/search_check/check_words.py ./search_check characters
    python3 hemolith/search_check/check_words.py ./search_check random [SEED]

Blood's Unicode tables are newer than Python's, so this only uses characters Python knows.
"""

import functools
import random
import struct
import subprocess
import sys
import unicodedata

import reference

# The rules don't change. This only remembers answers, because the same letters come up over and over.
reference.fold = functools.cache(reference.fold)


def known(o):
    return not 0xD800 <= o <= 0xDFFF and unicodedata.category(chr(o)) != "Cn"


# Characters that have special handling, or that mix badly with their neighbours.
AWKWARD = [
    "-'._&\u00b7\u02bc\u05f3\u05f4\u200c\u2010\u2011\u2019",  # joiners
    " ,/@#$%()!?\n\t\0\x01\U0001f525\u3001\u3002\uff0d",  # things that end a word
    "\u00ad\u034f\u061c\u0640\u180e\u200d\u200e\u200f\u202a\u2060\u2066\ufe0f\ufeff\U000e0100",  # ignored
    "\u0300\u0301\u0302\u0307\u0308\u0323\u0327\u0328\u0338\u0342\u0345\u035c\u0360\u20dd\u20e3\u0489",  # accents
    "\u05b0\u05b7\u05bc\u05c1\u064b\u0650\u0651\u0670\u0711",  # Hebrew and Arabic marks
    "\u093c\u094d\u09bc\u09be\u09c7\u09d7\u0b3e\u0b47\u0b56\u0b57\u0bbe\u0bc6\u0bd7\u0dcf\u0dd9\u0dca",  # Indic
    "\u0e31\u0e34\u0e38\u0e48\u0e49\u0eb8\u0ec8\u0f71\u0f72\u0f74\u0f80\u0f39\u1025\u102e\u1037\u1039\u17d2\u17b6",
    "\u3099\u309a\u302a\u302e\uff9e\uff9f\u1dce\u1df9\U00016ff0\U0001d165\U0001d16d\U000110ba\U00011099",  # more marks
    "\u1100\u1112\u1113\u1161\u1175\u1176\u11a7\u11a8\u11c2\u11c3\uac00\uac01\ud7a3\u3131\uffa0\uffa1\uffbe\uffc2\uffdc",  # Hangul
    "かがはばぱウヴカガヽゞーｶﾊｳ々〆〇〡㋐㌀ㇰ",
    "東京都台灣湾北\u3400\u4dbf\u9fff\uf900\ufa0e\U00020000\U0002f800",
    "กขฉันภาษาລາວខ្មែរမြန်မာ",
    "\ua9b2\ua98f\ua9b1\ua9ba\ua9c0\ua9b3\u1b13\u1b33\u1b35\u1b44\u1bc2\u1bc7\u1bf2\uaa00\uaa1d\uaa29\uaa43",  # Javanese, Balinese, Batak, Cham
    "\ua188\ua320\ua259\ua015\u3105\u311a\u31a0\u02ca\U00017000\U00018d00\U00016fe0\U0001b170\U00031350",  # Yi, Bopomofo, Tangut, Nushu
    "\U00011013\U00011038\U00011046\U00011315\U0001133c\U0001133e\U00011347\U00011357\U00011700\U0001171d\U00011900\U00011930\U00011ee0\U00011f04\U00011f34",
    "\u1b83\u1bab\u1c00\u0f40\u0f72\ua840\U00018b00\U00011480\U00011680",  # spaced ones with neighbouring numbers
    "ßẞæÆœøØłŁđĐðþħŧıİĳĲǆǅŉǰſﬀﬁﬂﬃﬄﬅﬆ",
    "ΣσςΐΰὈᾈῼΌКйЙёЁїъ",
    "àÁéëñöÜçşģÅ\u212b\u212a\u2126ǭặ",
    "०९٠٩²³¹⁰⁴₀₉½Ⅷⅷ①⑩Ⓐⓩ\U0001f130\U0001f150\U0001f170\U0001d400\U0001d7d8",
    "ＡＺａｚ０９＿＇",
    "abcXYZ019",
    "\ue000\U000f0000\U0010fffd\u2118\u212e\u1885\u19da\u0387\u00aa\u00ba\ua66e\ua670",
    "\u13a0\u13f5\uab70\uabbf\u10a0\u1c90\U00010400\u0587\u1e9b\u1e9e\u03f4\u2c2f\ua64a",
]
AWKWARD = [[c for c in group if known(ord(c))] for group in AWKWARD]


def random_text(r):
    groups = r.sample(AWKWARD, r.randint(1, 4))
    if r.random() < 0.6:
        groups += [AWKWARD[0], AWKWARD[-3]]
    out = "".join(r.choice(r.choice(groups)) for _ in range(r.choice([1, 2, 3, 5, 8, 13, 30])))
    if r.random() < 0.02:
        # Long enough to be cut and hashed, on either side of the limit.
        out += r.choice(groups[0]) + "".join(r.choice(groups[-1]) for _ in range(r.randint(45, 260)))
    return out


def compare(program, texts):
    sent = b"".join(struct.pack("<QQ", 4, len(raw)) + raw for raw in (t.encode() for t in texts))
    run = subprocess.run([program, "answer"], input=sent, stdout=subprocess.PIPE, check=True)
    got = run.stdout.split(b"\n")
    assert got.pop() == b"" and len(got) == len(texts), (len(got), len(texts))
    wrong = found = 0
    for text, line in zip(texts, got):
        want = b"".join(w + b"\0" for w in reference.words(text))
        found += want.count(b"\0")
        if line != want:
            wrong += 1
            if wrong <= 8:
                print(f"{text!a} [{' '.join(f'{ord(c):04X}' for c in text[:12])}]\n  want {want[:200]}\n  got  {line[:200]}")
    return wrong, found


def main():
    program, what = sys.argv[1:3]
    if what == "characters":
        texts = [t for o in range(0x110000) if known(o) for t in (chr(o), f"a{chr(o)}b")]
        note = f"every character in Unicode {unicodedata.unidata_version}, alone and between letters"
    else:
        r = random.Random(int(sys.argv[3]) if len(sys.argv) > 3 else 1)
        texts = [random_text(r) for _ in range(60000)]
        note = "random awkward texts"
    wrong, found = compare(program, texts)
    print(f"{note}: compared {len(texts)} texts and {found} words, {wrong} wrong")
    if wrong:
        sys.exit(1)


if __name__ == "__main__":
    main()
