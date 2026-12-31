"""Splitting text, scores and vectors in the reference. Expected answers are worked out by hand from search.md."""
import hashlib
import json
import math
import random
import struct
import unicodedata
import unittest
from fractions import Fraction

from conformance.reference import search
from conformance.reference.serve import Server
from conformance.reference.values import shortest_32, to_32_bits


def words(text):
    """Every word of a text in order, with a joined form after its own chain."""
    return [w.decode() for chain in search.split(text) for w in (*chain.words, *([chain.joined] if chain.joined else []))]


class Words(unittest.TestCase):
    def splits(self, *pairs):
        for text, found in pairs:
            with self.subTest(text):
                self.assertEqual(words(text), found.split())

    def test_joiners(self):
        self.splits(("SKU-1042", "sku 1042 sku1042"), ("O'Brien", "o brien obrien"), ("O\u2019Brien", "o brien obrien"), ("a-b-c", "a b c abc"),
                    ("a--b", "a b"), ("a--b-c", "a b c bc"), ("-a-", "a"), ("a- b", "a b"), ("a -b", "a b"), ("a_b.c&d", "a b c d abcd"), ("a/b", "a b"),
                    ("a@b.c", "a b c bc"), ("a\u00b7b", "a b ab"), ("a\u2010b", "a b ab"), ("a\u2013b", "a b"), ("a\u200cb", "a b ab"), ("red", "red"), ("3.14", "3 14 314"))

    def test_characters_that_are_skipped(self):
        self.splits(("a\u00adb", "ab"), ("a\u200db", "ab"), ("a\u2060-\u2060b", "a b ab"), ("a-\u00ad-b", "a b"), ("\ufeffred", "red"), ("\u0645\u0640\u0646", "\u0645\u0646"),
                    ("a\u200b", "a"), ("a\u200bb", "a b"))      # U+200B isn't on the list, so it ends a word.

    def test_folding(self):
        self.splits(("Café", "cafe"), ("Cafe\u0301", "cafe"), ("STRASSE Straße STRA\u1e9eE", "strasse strasse strasse"), ("Æsir œuvre Øre Łódź Đà ð Þór ħ ŧ", "aesir oeuvre ore lodz da d thor h t"),
                    ("İstanbul ISPARTA ıı", "istanbul isparta ii"), ("ＡＢＣ１２", "abc12"), ("ﬁne eﬃcient ﬅ", "fine efficient st"), ("x² H₂O", "x2 h2o"), ("Σίσυφος", "σισυφοσ"),
                    ("ĳs Ĳs", "ijs ijs"), ("\u212bngström \u212a", "angstrom k"), ("ſo", "so"), ("Ⓐ", "ⓐ"), ("№5", "5"), ("①", "①"))

    def test_marks_that_stay(self):
        # The nukta (7) and the virama (9) stay. A Hebrew point (10 to 26) and an Arabic one (27 to 35) go.
        self.splits(("\u0915\u093c", "\u0915\u093c"), ("\u0915\u094d\u0937", "\u0915\u094d\u0937"), ("\u05e9\u05c1\u05b8", "\u05e9"), ("\u0645\u064e", "\u0645"), ("a\u0338", "a"), ("1\ufe0f\u20e3", "1"))
        self.splits(("\u0301", ""), ("a \u0301 b", "a b"), ("か\u3099", "が"), ("ｶﾞ", "が".replace("が", "ガ")), ("ﾊﾟ", "パ"))

    def test_unspaced_letters(self):
        self.splits(("東京都", "東 京 都 東京 京都"), ("東", "東"), ("東-京", "東 京"), ("東京 都", "東 京 東京 都"), ("한국어", "한 국 어 한국 국어"), ("iPhone15用", "iphone15 用"), ("2024年5月", "2024 年 5 月"),
                    ("abc-東", "abc 東"), ("カフェ", "カ フ ェ カフ フェ"), ("กิน", "กิ น กิน"), ("a東b", "a 東 b"))
        self.assertEqual(words("ไทย"), ["ไ", "ท", "ย", "ไท", "ทย"])
        self.assertEqual(words("\u1112\u1161\u11ab"), ["한"])        # Three jamo that make one syllable.

    def test_long_words(self):
        self.assertEqual(words("a" * 200), ["a" * 200])
        self.assertEqual(words("a" * 201), ["a" * 160 + "\x01" + hashlib.sha256(b"a" * 201).hexdigest()[:32]])
        self.assertEqual(words("B" + "é" * 200), ["b" + "e" * 159 + "\x01" + hashlib.sha256(b"b" + b"e" * 200).hexdigest()[:32]])
        # `д` is two bytes, so byte 160 falls inside one.
        self.assertEqual(words("a" + "д" * 100), ["a" + "д" * 79 + "\x01" + hashlib.sha256(("a" + "д" * 100).encode()).hexdigest()[:32]])
        first, second, joined = words("a" * 150 + "-" + "b" * 150)
        self.assertEqual((first, second), ("a" * 150, "b" * 150))
        self.assertEqual(joined, "a" * 150 + "b" * 10 + "\x01" + hashlib.sha256(b"a" * 150 + b"b" * 150).hexdigest()[:32])

    def test_folding_twice_changes_nothing(self):
        """Every letter Python knows. A search for a word that's shown has to find it again."""
        odd = []
        for c in map(chr, range(0x110000)):
            if not "\ud800" <= c <= "\udfff" and search.is_letter(c) and c not in search.SKIPPED and c not in search.JOINERS:
                once = search.fold(c)
                if search.fold(once) != once or unicodedata.normalize("NFC", once) != once:
                    odd.append((hex(ord(c)), once))
        self.assertEqual(odd, [])

    def test_the_list_of_unspaced_letters_holds_the_scripts_it_should(self):
        for c in "กลາကខᄀ한가あアㄱ一㐀𠀀":
            self.assertIn(c, search.UNSPACED)
        for c in "aдא\u0645\u09150":
            self.assertNotIn(c, search.UNSPACED)


class Scores(unittest.TestCase):
    def score(self, texts, wanted):
        table = search.count_table(texts)
        return [None if x is None else search.score(x, wanted, table) for x in texts]

    def near(self, found, wanted):
        for a, b in zip(found, wanted, strict=True):
            self.assertAlmostEqual(a, b, delta=1e-13)

    def test_one_word(self):
        # N = 2, W = 4, n = 1. Row 1 has t = 1 and L = 2, so its length is the average and the gain is rarity * 2.2 / 2.2.
        self.near(self.score(["red x", "y z"], "red"), [math.log(1 + 1.5 / 1.5), 0])

    def test_the_length_and_the_repeats_count(self):
        # N = 2, W = 4, n = 2, so the rarity is ln(1 + 0.5 / 2.5). Row 1: t = 2, L = 3. Row 2: t = 1, L = 1.
        rarity = math.log(1.2)
        self.near(self.score(["red red x", "red"], "RED"), [rarity * 2 * 2.2 / (2 + 1.2 * (0.5 + 0.5 * 3 * 2 / 4)), rarity * 2.2 / (1 + 1.2 * (0.5 + 0.5 * 1 * 2 / 4))])

    def test_an_empty_text_counts_and_a_missing_one_does_not(self):
        self.near(self.score(["red", ""], "red")[:1], [math.log(1 + 1.5 / 1.5) * 2.2 / (1 + 1.2 * (0.5 + 0.5 * 1 * 2 / 1))])
        self.near(self.score(["red", None], "red")[:1], [math.log(1 + 0.5 / 1.5)])
        self.assertEqual(self.score(["", None], "red"), [0.0, None])

    def test_a_word_counts_once_however_often_it_is_asked_for(self):
        self.assertEqual(self.score(["red blue"], "red red RED"), self.score(["red blue"], "red"))
        self.assertEqual(self.score(["red blue"], "blue red"), self.score(["red blue"], "red blue"))

    def test_the_order_of_the_rows_changes_nothing(self):
        rng = random.Random(1)
        for _ in range(200):
            texts = [" ".join(rng.choices(["red", "blue", "SKU-1", "東京", "x", "y"], k=rng.randint(0, 6))) for _ in range(6)]
            found = dict(zip(texts, self.score(texts, "red sku-1 京 x")))
            mixed = rng.sample(texts, 6)
            self.assertEqual([found[x] for x in mixed], self.score(mixed, "x 京 sku-1 red"))


class Vectors(unittest.TestCase):
    def test_the_shortest_decimal(self):
        def bits(n):
            return struct.unpack("<f", struct.pack("<I", n))[0]
        for value, said in [(to_32_bits(0.1), 0.1), (to_32_bits(0.123456789), 0.12345679), (1.0, 1.0), (16777216.0, 16777216.0), (bits(1), 1e-45), (bits(0x7F7FFFFF), 3.4028235e38),
                            (bits(0x00800000), 1.1754944e-38), (to_32_bits(1 / 3), 0.33333334), (2.0**-10, 0.0009765625), (0.0, 0.0), (-to_32_bits(0.7), -0.7),
                            (2097152.25, 2097152.2), (2.0**90, 1.2379401e27)]:
            self.assertEqual(repr(shortest_32(value)), repr(said))

    def test_nothing_shorter_would_do(self):
        """At every power of two and its neighbours, and at random, tries every decimal with one digit less."""
        rng = random.Random(1)
        patterns = [n + d for e in range(1, 255) for n in [e << 23] for d in (-1, 0, 1)] + [rng.randrange(1, 0x7F800000) for _ in range(1500)]
        for n in patterns:
            value = struct.unpack("<f", struct.pack("<I", n))[0]
            text = f"{shortest_32(value)!r}"
            self.assertEqual(to_32_bits(float(text)), value)
            digits = len(text.split("e")[0].replace(".", "").strip("0"))
            for size in range(1, digits + 1):
                near = Fraction(f"{value:.{size - 1}e}")
                step = Fraction(10) ** (int(f"{value:.{size - 1}e}".split("e")[1]) - size + 1)
                for other in (near - step, near, near + step):
                    if to_32_bits(float(other)) == value:       # It has as many digits, and it isn't any nearer.
                        self.assertEqual(size, digits, (text, float(other)))
                        self.assertGreaterEqual(abs(other - Fraction(value)), abs(Fraction(text) - Fraction(value)))

    def test_rounding_to_32_bits(self):
        # Halves go to the even neighbour: 2^24 + 1 is halfway, and so is 2^24 + 3.
        self.assertEqual([to_32_bits(2.0**24 + n) for n in (1, 2, 3)], [2.0**24, 2.0**24 + 2, 2.0**24 + 4])
        self.assertEqual([repr(to_32_bits(v)) for v in (-0.0, 1e-46, -1e-46, 7e-46)], ["0.0", "0.0", "0.0", "0.0"])
        # Halfway from the largest one to 2^128 is already too big. Anything below that still fits.
        half = 2.0**128 - 2.0**103
        self.assertIsNone(to_32_bits(half))
        self.assertEqual(to_32_bits(math.nextafter(half, 0)), 2.0**128 - 2.0**104)

    def test_a_vector_never_changes_again(self):
        server, rng = Server(), random.Random(1)
        send = lambda line: server.answer(json.dumps(line).encode())    # noqa: E731
        send({"open": {"schema": "create table A (v vector(50, dot))", "rows": {}}})
        first = [rng.choice([rng.gauss(0, 1), 10 ** rng.uniform(-46, 38), rng.choice([0.1, 0.2, 0.3, 1 / 3])]) for _ in range(50)]
        send({"ask": "insert into A set v = $v", "params": {"v": first}})
        for _ in range(3):
            (saved,), = send({"ask": "select v from A"})["rows"]
            self.assertEqual([to_32_bits(a) for a in first], [to_32_bits(b) for b in saved])
            self.assertEqual(send({"ask": "update A set v = $v where true; select v from A", "params": {"v": saved}})["rows"], [[saved]])
            self.assertEqual(send({"ask": "update A set v = $v where true; select v from A", "params": {"v": json.dumps(saved)}})["rows"], [[saved]])

    def test_distances(self):
        self.assertEqual(search.distance("euclidean", (1.0, 1.0), (4.0, 5.0)), 5.0)
        self.assertEqual(search.distance("dot", (1.0, 2.0), (3.0, -4.0)), 5.0)
        self.assertEqual(repr(search.distance("dot", (0.0, 1.0), (1.0, 0.0))), "0.0")
        for a, b, far in [((1.0, 0.0), (5.0, 0.0), 0), ((1.0, 0.0), (0.0, 2.0), 1), ((1.0, 0.0), (-3.0, 0.0), 2), ((3.0, 4.0), (4.0, 3.0), 0.04)]:
            self.assertAlmostEqual(search.distance("cosine", a, b), far, delta=1e-15)
        rng = random.Random(1)
        for _ in range(2000):       # The same direction, or the opposite one, never goes past the end.
            a = tuple(to_32_bits(rng.gauss(0, 1)) for _ in range(3))
            self.assertGreaterEqual(search.distance("cosine", a, a), 0)
            self.assertLessEqual(search.distance("cosine", a, tuple(-x for x in a)), 2)


if __name__ == "__main__":
    unittest.main()
