#!/usr/bin/env python3
"""Checks that a date, a time or a timestamp is written the same way everywhere.

Three things read them: the parser, for `time '09:30:00'`; this package, for `'09:30:00'` beside a time
field, a parameter and a value on the wire; and the Python reference in conformance. This makes a lot of
text that's right or nearly right, asks all three, and shows where they differ. Run it from the root:

    python3 hemolith/value/checks/times_agree.py
    python3 hemolith/value/checks/times_agree.py --seed 7 --count 200000

It takes about a minute. It works on a copy of the repo, because the question is a test that shouldn't stay
in `hemolith.query`, whose tests are the only ones that can see both packages.
"""
import argparse, collections, datetime, os, pathlib, random, shutil, subprocess, sys, tempfile

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from conformance.reference.values import read_date, read_time, read_timestamp  # noqa: E402

QUESTION = r'''namespace hemolith.query

test "times agree" {
    provide { std.sys.SystemFs, std.sys.SystemEnv } {
        let .Some(folder) = std.sys.Env.var("TIMES_AGREE") else { assert false; return }
        let out: Vec<u8> = []
        for line in std.sys.Fs.read_text("$folder/texts")?.lines() {
            let words = line.split("\t")
            let text = std.text.from_utf8_lossy(std.enc.hex_decode_vec(words[1])?)
            let parser: str = "refused"
            if (try hemolith.query.parse("select ${words[0]} '${text.replace("'", "''")}' from T")) is .Ok(request) {
                if request.statements[0] is .Select(select) {
                    match request.expr(select.columns[0].value) {
                        .Literal(.Date(d)) => parser = "${std.time.days_from_civil(d)}",
                        .Literal(.Time(t)) => parser = "${clock_micros(t)}",
                        .Literal(.Timestamp { micros }) => parser = "$micros",
                        _ => parser = "something else",
                    }
                }
            }
            let kind: hemolith.value.FieldType = if words[0] == "date" { .Date } else if words[0] == "time" { .Time } else { .Timestamp }
            let value: str = match (try hemolith.value.read_text(text, kind)) {
                .Ok(.Date(x)) => "$x",
                .Ok(.Time(x)) => "$x",
                .Ok(.Timestamp(x)) => "$x",
                .Ok(_) => "something else",
                .Err(_) => "refused",
            }
            out.push_str("$parser\t$value\n")
        }
        std.sys.Fs.write("$folder/answers", out)?
    }
}
'''

# These always come up. Everything else is random.
FIXED = {
    "date": ["2026-12-31", "0001-01-01", "9999-12-31", "0000-12-31", "10000-01-01", "2026-02-29", "2024-02-29", "1900-02-29", "2026-1-1", "today", ""],
    "time": ["09:30:00", "00:00:00", "23:59:59.999999", "09:30:00.1234560", "24:00:00", "23:59:60", "09:30", "24:00", "9:30:00", "now", ""],
    "timestamp": ["2026-12-31T09:30:00Z", "2026-12-31 09:30:00Z", "2026-12-31t09:30:00Z", "2026-12-31T09:30:00z", "2026-12-31T09:30:00", "2026-12-31",
                  "2026-12-31T09:30:00+15:59", "2026-12-31T09:30:00-15:59", "2026-12-31T09:30:00+16:00", "2026-12-31T09:30:00-16:00", "2026-12-31T09:30:00+23:59",
                  "2026-12-31T09:30:00+10", "2026-12-31T09:30:00+1000", "2026-12-31T24:00:00Z", "2026-06-30T23:59:60Z", "infinity", "",
                  "0001-01-01T00:00:00+00:01", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59.999999Z", "9999-12-31T23:59:59.999999-00:01"],
}


class Maker:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def part(self, good, odd):
        return self.r.choice(good) if self.r.random() < .9 else self.r.choice(odd)

    def date(self):
        r = self.r
        dash = "-" if r.random() < .96 else r.choice(["/", ".", "", " ", "\u2013"])
        return dash.join([
            self.part(["2026", "2024", "1970", "0001", "9999", "2000", "1900", "%04d" % r.randrange(1, 10000)], ["0000", "26", "02026", "10000", "-001", "+2026", "202", "\u0662\u0660\u0662\u0666"]),
            self.part(["%02d" % r.randrange(1, 13), "02", "12"], ["1", "00", "13", "012", "Dec", " 1"]),
            self.part(["%02d" % r.randrange(1, 32), "28", "29", "30", "31"], ["1", "00", "32", "031", " 1", "1 "])])

    def time(self):
        r = self.r
        hour = self.part(["%02d" % r.randrange(24), "00", "23"], ["9", "24", "25", "009", "", " 9", "\u0660\u0669"])
        minute = self.part(["%02d" % r.randrange(60), "00", "59"], ["5", "60", "99", "030", ""])
        second = self.part(["%02d" % r.randrange(60), "00", "59"], ["5", "60", "61", "007", ""])
        rest = self.part(["", "", ".5", ".25", ".000001", ".999999", ".%06d" % r.randrange(10**6)], [".1234567", ".1234560", ".0000000", ".", ",5", ".12a", ".\u0665", " AM", "pm"])
        kind = r.random()
        if kind < .05:
            return hour + ":" + minute
        if kind < .07:
            return hour + minute + second
        return hour + ":" + minute + ":" + second + rest

    def zone(self):
        r = self.r
        return self.part(["Z", "Z", "%s%02d:%02d" % (r.choice("+-"), r.randrange(16), r.choice([0, 0, 30, 45, 59]))],
                         ["", "z", "+10", "+1000", "-0330", "+1:00", "+10:0", "+10:00:00", "+10:60", " Z", " +10:00", "UTC", "GMT", "+", "-", "\u221210:00", "ZZ",
                          "+24:00", "[Australia/Sydney]", "%s%02d:%02d" % (r.choice("+-"), r.randrange(14, 25), r.choice([0, 59]))])

    def timestamp(self):
        return self.date() + self.part(["T"], [" ", " ", "t", "", "  ", "_", "T "]) + self.time() + self.zone()

    def text(self, kind):
        """Now and then with something added at an end, or one letter put in, changed or taken out."""
        r, text = self.r, getattr(self, kind)()
        if r.random() < .9:
            return text
        i, odd = r.randrange(len(text) + 1), r.choice("0123456789:-+TZ. tz\n\0")
        return r.choice([" " + text, text + r.choice(" \n\t\0."), text[:i], text[:i] + odd + text[i:], text[:i] + odd + text[i + 1:], text[:i] + text[i + 1:]])


def reference(kind, text):
    """What the reference reads: whole days, or microseconds."""
    found = {"date": read_date, "time": read_time, "timestamp": read_timestamp}[kind](text)
    if found is None:
        return "refused"
    if kind == "date":
        return str((found - datetime.date(1970, 1, 1)).days)
    if kind == "time":
        return str(((found.hour * 60 + found.minute) * 60 + found.second) * 10**6 + found.microsecond)
    since = found - datetime.datetime(1970, 1, 1)
    return str((since.days * 86400 + since.seconds) * 10**6 + since.microseconds)


def ask_blood(texts):
    """What the parser and this package read, for each text."""
    with tempfile.TemporaryDirectory(prefix="times-agree-") as folder:
        copy = pathlib.Path(folder, "repo")
        shutil.copytree(ROOT / "hemolith", copy / "hemolith", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("workspace.blood", "package.lock"):
            shutil.copy(ROOT / name, copy / name)
        (copy / "hemolith/query/times_agree_tests.blood").write_text(QUESTION)
        pathlib.Path(folder, "texts").write_text("".join(f"{kind}\t{text.encode().hex()}\n" for kind, text in texts))
        ran = subprocess.run(["blood", "test", "hemolith/query/times_agree_tests.blood"], cwd=copy, env={**os.environ, "TIMES_AGREE": folder}, capture_output=True, text=True)
        if ran.returncode:
            sys.exit(ran.stdout[-3000:] + ran.stderr[-3000:])
        return [line.split("\t") for line in pathlib.Path(folder, "answers").read_text().splitlines()]


def main():
    args = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    args.add_argument("--seed", type=int, default=20261231)
    args.add_argument("--count", type=int, default=60000)
    args = args.parse_args()

    maker, texts = Maker(args.seed), [(kind, text) for kind, all_of in FIXED.items() for text in all_of]
    texts += [(kind, maker.text(kind)) for kind in ("date", "time", "timestamp", "timestamp") for _ in range(args.count // 4)]
    texts = list(dict.fromkeys(texts))
    answers = ask_blood(texts)
    if len(answers) != len(texts):
        sys.exit(f"{len(texts)} texts went in and {len(answers)} answers came out.")

    good, differ = collections.Counter(), collections.defaultdict(list)
    for (kind, text), (parser, value) in zip(texts, answers):
        right = reference(kind, text)
        good[kind, right != "refused"] += 1
        for name, found in (("the parser", parser), ("hemolith.value", value)):
            if found != right:
                differ[name, kind, "refuses" if found == "refused" else "takes" if right == "refused" else "reads differently"].append(text)
    for kind in FIXED:
        print(f"{kind}: {good[kind, True]} right, {good[kind, False]} wrong")
        if min(good[kind, True], good[kind, False]) < max(1, args.count // 50):
            sys.exit(f"That's too few of one sort of {kind} to show much.")
    for (name, kind, what), found in differ.items():
        print(f"\nBeside the reference, {name} {what} {len(found)} of these. The shortest are:")
        print("".join(f"    {kind} {text!r}\n" for text in sorted(found, key=lambda t: (len(t), t))[:8]), end="")
    print(f"\n{sum(map(len, differ.values()))} differences in {len(texts)} texts.")
    return 1 if differ else 0


if __name__ == "__main__":
    sys.exit(main())
