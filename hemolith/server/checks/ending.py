"""Ends a program together with everything it started, for checks with a time limit.

Python's own limit only kills the program itself. If that's a check, its servers run on. If it's `blood`, its test program does, and that
one is in a group of its own, so killing the whole group misses it too. A test that never ends then takes a processor until someone sees it.
"""

import contextlib
import os
import signal
import subprocess
from pathlib import Path


def end_all(pid):
    """Each one is stopped before it's killed, so that it can't start another meanwhile."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGSTOP)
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
            end_all(started.pid)
            raise
    return subprocess.CompletedProcess(command, started.returncode, out, err)
