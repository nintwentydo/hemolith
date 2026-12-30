#!/usr/bin/env python3
"""Shows that only `hemolith.value` can make a `Json`, so unchecked text can't be saved as JSON.

A test can't show that something doesn't compile. So this copies the repo, puts each way of forging
one in `hemolith.schema`, and expects Blood to refuse it. Run it from the root, and again each time
Blood is upgraded.
"""
import concurrent.futures, os, pathlib, re, shutil, subprocess, sys, tempfile

START = 'let v = hemolith.value.read_json("[1]")?\n    let .Json(j) = v else { assert false; return }\n    let k = j.clone()\n    '
WAYS = {
    # The first has to compile, or the others prove nothing.
    "reading one": ('assert k.text() == "[1]"', True),
    "building one": ('k = hemolith.value.Json { text: "not json" }', False),
    "building one inside a value": ('let made: hemolith.value.Value = .Json("not json")', False),
    "copying one with other text": ('k = hemolith.value.Json { text: "not json", ..j }', False),
    "changing the text": ('k.text = "not json"', False),
    "adding to the text": ('k.text.push("not json")', False),
    "adding through its method": ('k.text().push("not json")', False),
    "swapping the text": ('let other = "not json"\n    std.mem.swap(mut k.text, mut other)', False),
}


def compiles(root, name, body):
    with tempfile.TemporaryDirectory() as folder:
        copy = pathlib.Path(folder) / "repo"
        shutil.copytree(root, copy, ignore=shutil.ignore_patterns(".git", ".blood", "__pycache__"))
        test = copy / "hemolith/schema/forged_tests.blood"
        test.write_text('namespace hemolith.schema\n\ntest "forged" {\n    %s%s\n}\n' % (START, body))
        run = subprocess.run(["blood", "test", "hemolith.schema", "-k", "forged"], cwd=copy, capture_output=True, text=True)
        said = run.stdout + run.stderr
        reasons = [line.strip() for line in said.splitlines() if re.search(r"\b[EW]?\d{3,}\b|error|priv", line)]
        return name, run.returncode == 0, reasons[:2] or said.splitlines()[-3:]


def main():
    root = pathlib.Path.cwd()
    wrong = 0
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for name, worked, said in pool.map(lambda way: compiles(root, way, WAYS[way][0]), WAYS):
            expected = WAYS[name][1]
            wrong += worked != expected
            print("%s  %s: %s" % ("ok " if worked == expected else "BAD", name, "compiles" if worked else " / ".join(said)))
    sys.exit(1 if wrong else 0)


main()
