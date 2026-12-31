"""Sends every request in codes.txt to a real server, and looks at whether it gets the code it's there for."""

import base64
import json
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path

from real import Real, uuid7

CODES = Path(__file__).resolve().parent / "codes.txt"
OPTIONS = {"to", "user", "parameters", "more", "raw", "server", "idle", "none", "mistake", "never"}
REASONS = {"none", "mistake", "never"}
PASSWORDS = {"clerk": "a-password-for-the-clerk", "keeper": "a-password-for-the-keeper", "kept": "a-password-for-the-kept-one"}


@dataclass
class Entry:
    line: int
    code: str
    options: dict = field(default_factory=dict)
    body: str = ""


def read(text):
    """The entries of codes.txt, in order. One that several codes share becomes one for each."""
    found = []
    for n, line in enumerate(text.split("\n"), 1):
        if line.startswith("--- "):
            found.append(Entry(n, line[4:].strip()))
        elif not found or line.startswith("# "):
            if line.strip() and not line.startswith("#"):
                raise ValueError(f"codes.txt:{n} belongs to no code: {line}")
        else:
            option = re.fullmatch(r"([a-z]+): (.*)", line)
            if option and option[1] in OPTIONS:
                found[-1].options[option[1]] = option[2]
            else:
                found[-1].body += line + "\n"
    every = []
    for entry in found:
        entry.body = entry.body.strip("\n")
        codes = entry.code.split(", ")
        if len(entry.options.keys() & REASONS) > 1 or len(codes) > 1 and has_request(entry) or bool(entry.body) != has_request(entry):
            raise ValueError(f"codes.txt:{entry.line} needs either a request for one code, or one reason")
        every += [Entry(entry.line, code, entry.options, entry.body) for code in codes]
    # Two requests can get the same code. With a reason, there can be nothing else.
    codes = [entry.code for entry in every]
    for entry in every:
        if not has_request(entry) and codes.count(entry.code) > 1:
            raise ValueError(f"codes.txt:{entry.line} has a reason for {entry.code}, and it's somewhere else too")
    return every


def has_request(entry):
    return not entry.options.keys() & REASONS


def has_own_server(entry):
    return "server" in entry.options


class Refusals:
    """The server that most of them run on."""

    def __init__(self, server):
        self.server, self.same = server, uuid7()

    def fill_in(self, text):
        # A comma inside LONG's text is written with a backslash.
        text = re.sub(r"LONG\(((?:[^,\\]|\\,)*), ?(\d+)\)", lambda m: m[1].replace("\\,", ",") * int(m[2]), text)
        text = re.sub(r"FIELDS\((\d+)\)", lambda m: "".join(f"f{i} int, " for i in range(int(m[1]))), text)
        text = re.sub(r"MANY\((\d+)\)", lambda m: json.dumps({f"p{i}": i for i in range(int(m[1]))}), text)
        return text.replace("NEW_ID", uuid7()).replace("SAME_ID", self.same)

    def send(self, entry, server):
        """The code that comes back and its message, or ("ok", "")."""
        if "raw" in entry.options:
            return self.send_raw(entry, server)
        name = entry.options.get("user", "ann")
        client = server.client(name)
        if "to" in entry.options:
            _, got = client.post(entry.options["to"], self.fill_in(entry.body).encode())
        else:
            body = f'{{"database":"shipping","query":{json.dumps(self.fill_in(entry.body), ensure_ascii=False)}'
            if "parameters" in entry.options:
                body += f',"parameters":{self.fill_in(entry.options["parameters"])}'
            if "more" in entry.options:
                body += "," + self.fill_in(entry.options["more"]).strip()[1:-1]
            _, got = client.send((body + "}").encode())
        client.close()
        return read_code(got)

    def send_raw(self, entry, server):
        login = "Basic " + base64.b64encode(f"ann:{server.passwords['ann']}".encode()).decode()
        head, _, body = self.fill_in(entry.body).replace("LOGIN", login).partition("\n\n")
        # Three dots at the end mean that the rest of the headers never comes.
        is_whole = not head.endswith("\n...")
        sent = head.removesuffix("\n...").replace("\n", "\r\n").encode() + (b"\r\n\r\n" if is_whole else b"\r\n")
        sent += body.encode().decode("unicode_escape").encode("latin-1") if "\\x" in body else body.replace("\n", "\r\n").encode()
        idle = [socket.create_connection(("127.0.0.1", server.port), 20) for _ in range(int(entry.options.get("idle", 0)))]
        with socket.create_connection(("127.0.0.1", server.port), 20) as s:
            s.sendall(sent)
            got = b""
            while b"\r\n\r\n" not in got or not re.search(rb"\}\s*(0\r\n\r\n)?$", got):
                more = s.recv(65536)
                if not more:
                    break
                got += more
        for other in idle:
            other.close()
        return read_code(got.partition(b"\r\n\r\n")[2])


def read_code(got):
    answer = json.loads(got)
    if "error" in answer:
        return answer["error"]["code"], answer["error"]["message"]
    return "ok", ""


def send_and_look(report, refusals, entry, server):
    """Whether it got its code."""
    try:
        code, message = refusals.send(entry, server)
    except (OSError, ValueError, AssertionError) as e:
        code, message = f"no answer ({type(e).__name__})", str(e)
    if code != entry.code:
        body = (json.dumps(entry.options) + "\n" if entry.options else "") + entry.body[:400]
        report.problem(entry.line, f"this got {code}, and it's there for {entry.code}. {message[:300]}", body)
    elif code != "ok":
        report.count("requests from codes.txt")


def check_shared(report, entries, server):
    """Sends the ones that can share a server, in order."""
    refusals = Refusals(server)
    server.passwords |= PASSWORDS
    for entry in entries:
        if has_request(entry) and not has_own_server(entry):
            send_and_look(report, refusals, entry, server)


def check_alone(report, entry, program, there):
    """Sends one that needs settings of its own. `there` is a copy of the sample data, for its own server."""
    settings = dict(pair.split("=") for pair in entry.options["server"].split())
    with Real(program, there=there, **settings) as server:
        server.is_mine = True  # So it removes its folder at the end.
        server.start()
        send_and_look(report, Refusals(server), entry, server)


def check_all_there(report, entries, known):
    """Every code in the source needs a request or a reason, and nothing else belongs here."""
    here = {entry.code: entry.line for entry in entries if entry.code != "ok"}
    for code in sorted(known - set(here)):
        report.problem(1, f"{code} is in the source, and has neither a request nor a reason here")
    for code in sorted(set(here) - known):
        report.problem(here[code], f"nothing in the source has the code {code}")
    for line in sorted({entry.line for entry in entries if entry.options.keys() & {"none", "mistake"}}):
        shared = [entry for entry in entries if entry.line == line]
        mistake, why = "mistake" in shared[0].options, shared[0].options.get("mistake") or shared[0].options["none"]
        report.note(line, f"no request gets {', '.join(entry.code for entry in shared)}: {'only a mistake in Hemolith can, because ' if mistake else ''}{why}")
        report.count("codes without a request", len(shared))
