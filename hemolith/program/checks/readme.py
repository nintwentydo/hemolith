#!/usr/bin/env python3
"""Runs everything in hemolith/program/README.md, in one shell, just as someone would paste it.

Each json block has to be exactly what the sh block before it printed. Two things are changed, so it can run beside other
things: the folder in the home folder, and the port.

Usage: readme.py [--program HEMOLITH]   (without one, it builds the server, as the README says)
"""

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from real import need_tested_disk

WORKSPACE = Path(__file__).resolve().parents[3]
MARK = "== end of block"


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program", type=Path)
    program = options.parse_args().program
    need_tested_disk()
    text = (WORKSPACE / "hemolith/program/README.md").read_text()
    blocks = re.findall(r"^```(sh|json)\n(.*?)^```$", text, re.M | re.S)
    commands = [body for kind, body in blocks if kind == "sh"]
    wanted, i = {}, -1
    for kind, body in blocks:
        if kind == "sh":
            i += 1
        else:
            wanted[i] = body
    if len(commands) < 10 or len(wanted) < 6:
        sys.exit("PROBLEM  the README's blocks weren't found")

    home = Path(tempfile.mkdtemp(prefix="hemolith-readme-", dir=os.environ.get("CHECK_FOLDER")))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    script = "\n".join(f"{c}echo '{MARK}'" for c in commands).replace("7654", str(port))
    script = re.sub("serve (data|copy)", rf"serve \1 port={port}", script)
    if program:
        script = re.sub(r"^blood build .*$", f"cp '{program.resolve()}' ~/hemolith-trial/hemolith", script, flags=re.M)
    try:
        ran = subprocess.run(["bash", "-s"], input=script, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=WORKSPACE,
                             env={**os.environ, "HOME": str(home), "BLOOD_HOME": os.environ.get("BLOOD_HOME", str(Path.home() / ".blood"))}, timeout=600)
        printed = ran.stdout.split(MARK + "\n")
        problems = 0
        for n, answer in wanted.items():
            got = printed[n] if n < len(printed) else "nothing"
            if got != answer:
                problems += 1
                print(f"PROBLEM  after:\n{commands[n]}\nthe README has:\n{answer}\nand it printed:\n{got}")
        if (home / "hemolith-trial").exists():
            problems += 1
            print("PROBLEM  the example didn't remove its folder")
        if problems:
            sys.exit(f"{problems} problems. What went to stderr:\n{ran.stderr}")
        print(f"The README's {len(commands)} blocks ran, and all {len(wanted)} answers match.")
    finally:
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
