"""Ends a program together with everything it started, for checks with a time limit.

Python's own limit only kills the program itself. If that's a check, its servers run on. If it's `blood`, its test program does, and that
one is in a group of its own, so killing the whole group misses it too. A test that never ends then takes a processor until someone sees it.
"""

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path


def has_stopped(pid):
    """Whether none of its threads can still be starting a program."""
    states = []
    for stat in Path(f"/proc/{pid}/task").glob("*/stat"):
        with contextlib.suppress(OSError):  # That thread has just ended.
            states.append(stat.read_text().rpartition(")")[2].split()[0])
    return all(state in "TtZX" for state in states)


def end_all(pid):
    """Each one is stopped before it's killed, so that it can't start another meanwhile. One whose parent ended before this isn't found."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGSTOP)
        until = time.monotonic() + 5  # One that waits for a disk can take a while.
        while not has_stopped(pid) and time.monotonic() < until:
            time.sleep(0.005)
        for children in Path(f"/proc/{pid}/task").glob("*/children"):
            with contextlib.suppress(OSError):  # That thread has just ended.
                for child in children.read_text().split():
                    end_all(int(child))
        os.kill(pid, signal.SIGKILL)


def run_with_limit(command, seconds, **more):
    """`subprocess.run` with a time limit that also holds for whatever the command starts."""
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **more) as started:
        try:
            out, err = started.communicate(timeout=seconds)
        except BaseException:
            if started.poll() is None:  # Once it has ended, its number can be someone else's.
                end_all(started.pid)
            raise
    return subprocess.CompletedProcess(command, started.returncode, out, err)
