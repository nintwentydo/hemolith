"""A small client, and a way to run the stand-in, for the checks in this folder.

It only uses Python's standard library and what the format promises. It shares nothing with Hemolith's own
code, so a mistake there can't hide here.
"""

import base64
import http.client
import json
import os
import random
import re
import shutil
import signal
import string
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]


class Digits(str):
    """A number with a point or an exponent, as it was written. It's a type of its own, so that a check can tell it from text in quotes."""


class Refused(Exception):
    """The server answered with an error. If the answer didn't name the request, nobody knows whether a write happened,
    so then the marks say that, whatever is in `error`."""

    def __init__(self, status, error, named=True):
        super().__init__(f"{status} {error.get('code')}: {error.get('message')}")
        self.status, self.error, self.code = status, error, error.get("code")
        self.settled, self.maybe_done = (error.get("settled"), error.get("maybe_done")) if named else (False, True)


class Incomplete(Exception):
    """An answer that stopped before its end."""


def basic(name, password):
    """HTTP Basic, with the name written the way Hemolith wants it."""
    plain = name.replace("%", "%25").replace(":", "%3A")
    return "Basic " + base64.b64encode(f"{plain}:{password}".encode()).decode()


def check_marks(body, sent=b"write_id"):
    """Every error has to say `settled` and `maybe_done`, never both true. Only a write with an ID can be settled."""
    if not body.startswith(b'{"error"') and b',"error":' not in body:
        return
    # A cut-off answer has rows before its error.
    error = json.loads(body if body.startswith(b'{"error"') else b"{" + body[body.rindex(b'"error":'):])["error"]
    marks = [error.get("settled"), error.get("maybe_done")]
    if any(type(mark) is not bool for mark in marks) or all(marks):
        raise AssertionError(f"an error with bad marks: {error}")
    if marks[0] and b"write_id" not in (sent.encode() if isinstance(sent, str) else sent):
        raise AssertionError(f"settled, for something that wasn't a write with an ID: {error}")


def check_status(status, retry_after, body):
    """A 500 means that nobody knows what happened, and nothing else does."""
    error = json.loads(body)["error"] if body.startswith(b'{"error"') else {}
    unknown = error.get("maybe_done") is True and error["code"] != "write_id_too_old"
    if (status == 500) != unknown:
        raise AssertionError(f"a {status} for {error}")
    if retry_after is not None and (status != 503 or unknown):
        raise AssertionError(f"Retry-After on a {status} for {error}")


# What the stand-in starts with, by number.
DATABASES = {1: "shop", 2: "vault"}
TABLES = {1: {1: "Order", 2: "Customer", 9: "Old"}, 2: {1: "Secret", 2: "Audit", 9: "Old"}}


def permission(text):
    """What to send for a permission written the short way: `read:1`, `change:1.9`, `structure:1` or `export:*`."""
    allow, place = text.split(":")
    database, _, table = place.partition(".")
    if database == "*":
        return {"allow": allow, "all_databases": True}
    sent = {"allow": allow, "database": DATABASES[int(database)]}
    if table:
        return {**sent, "table": TABLES[int(database)][int(table)]}
    return sent if allow in ("structure", "export") else {**sent, "all_tables": True}


class Client:
    """One connection. It opens again by itself after the server closes it."""

    def __init__(self, port, name, password, timeout=15, host="127.0.0.1"):
        self.http = http.client.HTTPConnection(host, port, timeout=timeout)
        self.name, self.login = name, basic(name, password)

    def send(self, body, **headers):
        """The status and the body, as they came. If `named` is false after this, it says nothing about a write."""
        return self.post("/query", body, **headers)

    def post(self, path, body, **headers):
        mine = "".join(random.choices(string.ascii_letters + string.digits + "-", k=random.randint(1, 64)))
        sent = {"Authorization": self.login, "Content-Type": "application/json", "Hemolith-Request": mine}
        sent.update({k.replace("_", "-"): v for k, v in headers.items()})
        self.http.request("POST", path, body, sent)
        answer = self.http.getresponse()
        got = answer.read()
        check_marks(got, body)
        check_status(answer.status, answer.getheader("Retry-After"), got)
        named = answer.headers.get_all("Hemolith-Request")
        # These can come before the headers have been read, so they have no name.
        early = any(got.startswith(b'{"error":{"code":"%s"' % code) for code in (b"head_too_slow", b"head_too_big", b"stopping", b"too_many_connections"))
        self.named = named == [mine]
        if not self.named and not (named is None and early):
            raise AssertionError(f"asked as {mine}, and answered as {named}: {answer.status} {got[:200]}")
        return answer.status, got

    def ask(self, query, parameters=None, **more):
        """A whole answer as JSON, with each float still as the digits that were sent."""
        request = {"database": "shop", "query": query, **more}
        if parameters is not None:
            request["parameters"] = parameters
        try:
            status, body = self.send(json.dumps(request))
        except http.client.IncompleteRead as e:
            self.close()
            raise Incomplete(e.partial) from None
        answer = json.loads(body, parse_float=Digits)
        if "error" in answer:
            raise Refused(status, answer["error"], self.named)
        if list(answer)[-1] != "complete" or answer["complete"] is not True:
            raise Incomplete(body)
        return answer

    def manage(self, action, **fields):
        """What came back from /manage, without its `complete`."""
        status, body = self.post("/manage", json.dumps({"action": action, **fields}))
        answer = json.loads(body)
        if "error" in answer:
            raise Refused(status, answer["error"], self.named)
        if list(answer)[-1] != "complete" or answer.pop("complete") is not True:
            raise Incomplete(body)
        return answer

    def value(self, query, *rest, **more):
        """The only value of an answer with one row and one column."""
        ((value,),) = self.ask(query, *rest, **more)["rows"]
        return value

    def close(self):
        self.http.close()


class Server:
    """The stand-in, running with its own users in its own folder. Use it in a `with`."""

    is_stand_in = True
    # Three queries that `Given` has too, in Hemolith's own language.
    write, drop_old, make_old = "add 1", "drop Old", "table Old"

    def __init__(self, program, users=("ann",), before=(), piped=False, **settings):
        """With `piped`, its log goes into a pipe, as it does under a service manager or in a container."""
        self.program, self.names, self.before = Path(program).resolve(), list(users), list(before)
        self.settings, self.piped = settings, piped
        # Clear this to stop reading the pipe for a while.
        self.reading = threading.Event()
        self.reading.set()
        self.stopped = False

    def __enter__(self):
        self.folder = Path(tempfile.mkdtemp(prefix="hemolith-check-", dir=os.environ.get("CHECK_FOLDER")))
        self.passwords = {}
        try:
            for name in self.names:
                made = subprocess.run([self.program, "setup", name, self.folder / "users"], capture_output=True, timeout=60, text=True)
                if made.returncode:
                    raise SystemExit(f"setup failed: {made.stderr}")
                self.passwords[name] = made.stdout.strip()
            self.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def start(self):
        self.log_path = self.folder / "log"
        # What the last server saw of its upkeep.
        (self.folder / "users.upkeep").unlink(missing_ok=True)
        command = [*self.before, str(self.program), "serve", str(self.folder / "users"), "port=0"]
        command += [f"{k}={v}" for k, v in self.settings.items()]
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(command, stdout=log, stderr=subprocess.PIPE if self.piped else log)
        if self.piped:
            self.copying = threading.Thread(target=self.copy_log, args=(self.process.stderr,), daemon=True)
            self.copying.start()
        self.port = self.wait_for_port()
        self.address = ("127.0.0.1", self.port)

    def copy_log(self, pipe):
        with pipe, open(self.log_path, "ab", buffering=0) as log:
            while self.reading.wait() and (piece := os.read(pipe.fileno(), 65536)):
                log.write(piece)

    def crash(self):
        """Kills it with no warning, and starts it again with whatever it had saved."""
        self.process.kill()
        self.ended()
        self.start()

    def ended(self, timeout=None):
        """Waits until it has ended and all of its log is there, and gives back its exit code."""
        code = self.process.wait(timeout)
        if self.piped:
            self.copying.join()
        return code

    def wait_for_port(self):
        until = time.monotonic() + 60
        while time.monotonic() < until and self.process.poll() is None:
            found = re.search(r"^Listening on .*:(\d+)$", self.log(), re.M)
            if found:
                return int(found[1])
            time.sleep(0.01)
        raise SystemExit(f"The stand-in didn't start:\n{self.log()}")

    def log(self):
        return self.log_path.read_text(errors="replace")

    def client(self, name=None, timeout=15):
        name = name or self.names[0]
        return Client(self.port, name, self.passwords[name], timeout)

    def log_in(self, name, password):
        return Client(self.port, name, password)

    def held(self):
        """How much of what requests share is in use now, from the line that SIGUSR1 asks for."""
        before = self.log().count("\nHeld: ")
        self.process.send_signal(signal.SIGUSR1)
        until = time.monotonic() + 10
        while time.monotonic() < until:
            lines = re.findall(r"^Held: (.*)$", self.log(), re.M)
            if len(lines) > before:
                return {k: int(v) for k, v in (part.split("=") for part in lines[-1].split())}
            time.sleep(0.002)
        raise AssertionError("The server didn't say what it holds")

    def memory(self, line="VmHWM"):
        """The most memory it has used so far, in bytes."""
        status = Path(f"/proc/{self.process.pid}/status").read_text()
        return int(re.search(line + r":\s+(\d+) kB", status)[1]) * 1024

    def open_files(self):
        return len(os.listdir(f"/proc/{self.process.pid}/fd"))

    def longest_file_table(self):
        """How many open files Linux has made room for. It never gets smaller."""
        status = Path(f"/proc/{self.process.pid}/status").read_text()
        return int(re.search(r"FDSize:\s+(\d+)", status)[1])

    def memory_now(self):
        return self.memory("VmRSS")

    def threads(self):
        return len(os.listdir(f"/proc/{self.process.pid}/task"))

    def alive(self):
        return self.process.poll() is None

    def stop(self, how=signal.SIGTERM, timeout=20):
        """Its exit code, and how long it took to stop."""
        started = time.monotonic()
        self.stopped = True
        self.process.send_signal(how)
        code = self.ended(timeout)
        took = time.monotonic() - started
        # Upkeep always runs on one thread, one at a time, and once more after the last request has ended.
        saw = self.folder / "users.upkeep"
        saw = saw.read_text() if saw.exists() else "nothing"
        found = re.fullmatch(r"calls=[1-9]\d* wrong=0 missed=0 runs=(\d+)\n", saw)
        if code == 0 and not found:
            raise AssertionError(f"upkeep went wrong: {saw}")
        # How many queries it ran in all, for checks that some never did.
        self.ran = int(found[1]) if found else None
        return code, took

    def __exit__(self, *_):
        process = getattr(self, "process", None)
        if process and process.poll() is None:
            process.kill()
            self.reading.set()
            self.ended()
        shutil.rmtree(self.folder, ignore_errors=True)


def build(source=WORKSPACE, into=None, release=True):
    """Builds the stand-in and gives back where it is."""
    into = Path(into or tempfile.mkdtemp(prefix="hemolith-stand-in-", dir=os.environ.get("CHECK_FOLDER"))) / "stand_in"
    how = ["--release"] if release else []
    # A busy machine can need minutes for this. So the time limit that a script gives itself stands still meanwhile.
    left = signal.alarm(0)
    made = subprocess.run(["blood", "--db", str(into.parent / "db"), "build", *how, "hemolith/server/stand_in", "-o", str(into)],
                          cwd=source, capture_output=True, text=True, timeout=300)
    signal.alarm(left)
    if made.returncode:
        raise SystemExit(f"The stand-in didn't build:\n{made.stdout}{made.stderr}")
    return into


def side_by_side(jobs, at_once):
    """Runs the jobs, a few at a time, and gives back what each gave, in order."""
    with ThreadPoolExecutor(at_once) as pool:
        return [f.result() for f in [pool.submit(job) for job in jobs]]
