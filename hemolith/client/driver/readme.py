#!/usr/bin/env python3
"""Runs every example in hemolith/client/README.md, and checks what the page says about the code.

  - the whole program is built as it stands, and has to print what the page says
  - each shorter example becomes a function with a client called `db`, and has to print what follows it
  - the tables of settings and codes have to match the source
  - the library's own codes can't be ones that the server has too
  - code that would print a password, or lose a client without closing it, has to be refused by Blood

Usage: readme.py [--stand-in PATH]
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(WORKSPACE / "hemolith/server/checks"))
import client  # noqa: E402

PAGE = (WORKSPACE / "hemolith/client/README.md").read_text()
SERVICES = "std.sys.Env, std.sys.Stdio, std.sys.Random, std.sys.Clock, std.sys.Net, std.sys.Dns, std.sys.Poll"
# What Blood has to refuse, and a word from its reason.
REFUSED = [
    ("a password in text", 'let p = hemolith.client.Password.new("x")\nprint("$p")', "Show"),
    ("settings in text", 'let s = hemolith.client.Settings { user: "a", password: hemolith.client.Password.new("x"), database: "d" }\nprint("$s")', "Show"),
    ("the text of a password", 'let p = hemolith.client.Password.new("x")\nprint(p.text)', "priv"),
    ("a client in text", 'print("$db")', "Show"),
    ("what a client holds", "print(db.same_lines)", "priv"),
    ("a client that's never closed", 'let other = hemolith.client.Client.new(hemolith.client.Settings { user: "a", password: hemolith.client.Password.new("x"), database: "d" })?\nlet _ = other.read(hemolith.client.Ask { query: "select a" })?', "consume"),
]


def blood(folder, *args):
    """What Blood said, or nothing if it was happy."""
    env = {**os.environ, "BLOOD_JOBS": os.environ.get("BLOOD_JOBS", "4")}
    done = subprocess.run(["blood", *args], cwd=folder, env=env, capture_output=True, text=True)
    return done.stdout + done.stderr if done.returncode else ""


def make_workspace(folder, package, programs):
    """A copy of the workspace, with a package in it for each program."""
    copy = Path(folder) / "copy"
    copy.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(WORKSPACE / f, copy)
    shutil.copytree(WORKSPACE / "hemolith", copy / "hemolith", ignore=shutil.ignore_patterns("__pycache__"))
    for name, text in programs.items():
        (copy / name).mkdir()
        (copy / name / "package.blood").write_text(package.replace('"shop"', f'"{name}"').replace('"shop.main"', f'"{name}.main"'))
        (copy / name / "main.blood").write_text(text.replace("namespace shop", f"namespace {name}"))
    members = (copy / "workspace.blood").read_text()
    assert members.count("members: [") == 1
    (copy / "workspace.blood").write_text(members.replace("members: [", "members: [" + "".join(f'"{name}", ' for name in programs)))
    trouble = blood(copy, "pkg", "lock")
    assert not trouble, trouble
    return copy


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stand-in", help="the stand-in, if it's already built")
    a = parser.parse_args()
    problems = []
    blocks = re.findall(r"```blood\n(.*?)```(?:\n\n```\n(.*?)```)?", PAGE, re.S)
    package, whole, wanted = blocks[0][0], *blocks[1]
    examples = blocks[2:]

    def with_port(text):
        assert text.count('database: "shop" }') == 1
        return text.replace('database: "shop" }', f'database: "shop", port: {server.port} }}')

    def example_program(bodies):
        """Each example in a function of its own, with a line between their outputs."""
        head = f"needs {{ {SERVICES} }}"
        parts = ["namespace shop", 'priv fn print(text: str) needs { std.sys.Stdio } { std.sys.Stdio.write_out("$text\\n") ?? () }']
        parts += [f"priv fn example_{i}(db: hemolith.client.Client) {head} fails {{ hemolith.client.Error }} {{\n{b}\n}}" for i, b in enumerate(bodies)]
        calls = "\n".join(f'    if (try example_{i}(db)) is .Err(e) {{ print("failed: ${{e.message}}") }}\n    print("--")' for i in range(len(bodies)))
        setup = with_port('hemolith.client.Settings { user: "ann", password: hemolith.client.Password.new(std.sys.Env.var("SHOP_PASSWORD") ?? ""), database: "shop" }')
        parts.append(f"pub fn main() {head} {{\n    let db = hemolith.client.Client.new({setup}) catch {{ e => {{ print(e.message); return }} }}\n{calls}\n    hemolith.client.Client.close(move db)\n}}")
        return "\n\n".join(parts)

    with tempfile.TemporaryDirectory(prefix="hemolith-page-") as folder:
        stand_in = a.stand_in or client.build(into=folder)
        with client.Server(stand_in) as server, ThreadPoolExecutor(4) as pool:
            env = {**os.environ, "SHOP_PASSWORD": server.passwords["ann"]}
            programs = {"shop": with_port(whole), "examples": example_program([b for b, _ in examples])}
            programs.update({f"refused{i}": example_program([body]) for i, (_, body, _) in enumerate(REFUSED)})
            copy = make_workspace(folder, package, programs)
            # The first fills the store that the rest share.
            said = {"shop": blood(copy, "build", "shop", "-o", "shop.program"), "examples": blood(copy, "build", "examples", "-o", "examples.program")}
            said.update(zip(list(programs)[2:], pool.map(lambda name: blood(copy, "check", name), list(programs)[2:])))
            for name in ("shop", "examples"):
                if said[name]:
                    problems.append(f"{name} doesn't build:\n{said[name][:3000]}")
                    continue
                done = subprocess.run([copy / f"{name}.program"], env=env, capture_output=True, text=True, timeout=60)
                got = done.stdout + done.stderr
                if name == "shop":
                    if got != wanted:
                        problems.append(f"the whole program printed {got!r}, and the page says {wanted!r}")
                    continue
                parts = got.split("--\n")
                for (body, says), part in zip(examples, parts):
                    if part != says:
                        problems.append(f"this printed {part!r}, and the page says {says!r}:\n{body}")
                if len(parts) != len(examples) + 1:
                    problems.append(f"{len(parts) - 1} of {len(examples)} examples ran: {got[-600:]}")
            for i, (what, _, why) in enumerate(REFUSED):
                trouble = said[f"refused{i}"]
                if not trouble:
                    problems.append(f"Blood lets through {what}")
                elif why not in trouble:
                    problems.append(f"{what} was refused for another reason: {trouble[:800]}")

    source = "".join(p.read_text() for p in (WORKSPACE / "hemolith/client").glob("*.blood") if not p.name.endswith("_tests.blood"))
    table = re.search(r"### Codes\n.*?((?:^\|[^\n]*\n)+)", PAGE, re.S | re.M)[1]
    named = set(re.findall(r"^\| `(\w+)`", table, re.M))
    used = set(re.findall(r'(?:refuse\(|trouble\(|Error\.new\(\.BadRequest, |UNKNOWN_REFUSAL: str = )"(\w+)"', source)) | {"bad_answer"}
    if named != used:
        problems.append(f"only one of the page and the code has these codes: {sorted(named ^ used)}")
    servers = set(re.findall(r"^\| \d+ \| `(\w+)`", (WORKSPACE / "hemolith/wire/README.md").read_text(), re.M))
    assert len(servers) > 50, "the server's page has another layout now"
    # Someone who looks a code up has to find one meaning for it.
    if named & servers:
        problems.append(f"the server has these codes too, for something else: {sorted(named & servers)}")
    settings = re.search(r"pub struct Settings \{(.*?)\n\}", source, re.S)[1]
    starts = {name: value for name, value in re.findall(r"^    pub (\w+): [\w.]+(?: = (\S+))?", settings, re.M)}
    table = re.search(r"## Settings\n.*?((?:^\|[^\n]*\n)+)", PAGE, re.S | re.M)[1]
    said = {}
    for names, values in re.findall(r"^\| (`.*?) \| (.*?) \|", table, re.M):
        said.update(zip(re.findall(r"`(\w+)`", names), re.split(r", (?=\S)", values) if ", " in values else [values]))
    clean = lambda v: re.sub(r"[_,`]", "", v)
    given = {k: clean(v) for k, v in starts.items() if v}
    if given != {k: clean(v) for k, v in said.items()}:
        problems.append(f"the settings differ:\n  code {given}\n  page {said}")
    for p in problems:
        print(f"PROBLEM  {p}")
    print(f"{len(examples) + 1} examples ran, Blood refused {len(REFUSED)} mistakes, and the page has {len(named)} codes and {len(said)} settings. {len(problems)} problems.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
