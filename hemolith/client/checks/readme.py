#!/usr/bin/env python3
"""Runs every example in README.md, just as it's written there, and checks that each does what the page says.

    readme.py [--stand-in PROGRAM] [--server PROGRAM] [--driver COMMAND]
"""

import argparse
import contextlib
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from programs import WORKSPACE, add_arguments, ready

sys.path.insert(0, str(WORKSPACE / "hemolith/program/checks"))
from real import need_tested_disk  # noqa: E402

HERE = Path(__file__).resolve().parent
# To save time, these get more words after them. They still run the script, the parts and the options that the page has.
SHORTER = {"python3 histories.py": "--few --histories 60", "python3 histories.py --mistakes": "--histories 30 --only-mistake new_id",
           "python3 managing.py": "--histories 10", "python3 restarts.py": "--seconds 15"}
ONE_FILE = "09-order-and-limits"


def with_a_real_server(commands, server=None):
    """Runs the commands for a real server in one shell, as someone would paste them. Three things are different: the home
    folder, the port, and that it only asks the questions in one file."""
    with socket.socket() as s, tempfile.TemporaryDirectory(prefix="hemolith-readme-", dir=os.environ.get("CHECK_FOLDER")) as home:
        s.bind(("127.0.0.1", 0))
        port = str(s.getsockname()[1])
        s.close()
        script = commands.replace("7654", port).replace("/data &", f"/data port={port} &").replace("run.py ", f"run.py --file {ONE_FILE} ")
        if server:
            script = re.sub(r"(?m)^blood build .*$", f"cp '{Path(server).resolve()}' ~/hemolith-trial/hemolith", script)
        # The shell has a group of its own, so that the server goes too if something fails before the `kill`.
        shell = subprocess.Popen(["bash", "-e", "-c", script.replace("wait $!", "wait $! || true")], cwd=WORKSPACE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                                 env={**os.environ, "HOME": home, "BLOOD_HOME": os.environ.get("BLOOD_HOME", str(Path.home() / ".blood"))})
        try:
            said = shell.communicate(timeout=1_800)[0]
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(shell.pid, signal.SIGKILL)
        good = shell.returncode == 0 and re.search(r"^[1-9][0-9]* passed, 0 failed", said, re.M) and not (Path(home) / "hemolith-trial").exists()
        print(f"{'✓' if good else '✗'} the commands for a real server" + ("" if good else f"\n{said[-3000:]}"), flush=True)
        return bool(good)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    parser.add_argument("--server", metavar="PROGRAM", help="a real server that's already built")
    options = parser.parse_args()
    page, wrong, ran = (HERE / "README.md").read_text(), 0, 0
    # The one for a private network is a script that's on the list already.
    blocks = re.findall(r"```sh\n(.*?)```", page, re.S)
    real = [block for block in blocks if "~/hemolith-trial" in block]
    examples = [line for block in blocks if block not in real for line in block.splitlines() if not line.startswith("unshare ")]
    named = set(re.findall(r"`(\w+\.py)`", page)) | {word for line in examples for word in shlex.split(line) if word.endswith(".py")}
    for name in sorted(p.name for p in HERE.glob("*.py")):
        if name not in named and name not in ("typed.py", "programs.py", "proxy.py"):
            wrong += 1
            print(f"✗ The page doesn't mention {name}")
    for name in sorted(named):
        if not (HERE / name).exists() and name != "run.py":
            wrong += 1
            print(f"✗ The page mentions {name}, and it isn't here")
    has_questions = (Path(os.environ.get("CONFORMANCE", WORKSPACE)) / "conformance" / "run.py").exists()
    if has_questions:
        need_tested_disk()
    with ready(options) as (stand_in, command, _):
        for example in examples:
            words = shlex.split(example)
            if words[1].startswith("conformance") and not has_questions:
                print(f"- {example}: skipped, because there's no conformance/ here")
                continue
            if words[1] in ("histories.py", "same_answers.py", "managing.py", "restarts.py"):
                words += ["--driver", "stub" if options.driver == "stub" else " ".join(map(str, command)), *SHORTER.get(example, "").split()]
                if words[1] != "restarts.py":
                    words += ["--stand-in", str(stand_in)]
                elif options.server:
                    words += ["--server", str(Path(options.server).resolve())]
            ended = subprocess.run([sys.executable, *words[1:]], cwd=HERE, capture_output=True, text=True, timeout=1_800)
            ran += 1
            good = ended.returncode == 0
            wrong += not good
            print(f"{'✓' if good else '✗'} {example}" + ("" if good else f"\n{ended.stdout[-1500:]}{ended.stderr[-1500:]}"), flush=True)
    if has_questions:
        ran += 1
        wrong += not with_a_real_server("".join(real), options.server)
    print(f"\n{ran} examples ran, and {wrong} things are wrong")
    return 1 if wrong or not ran else 0


if __name__ == "__main__":
    sys.exit(main())
