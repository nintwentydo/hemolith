"""A small proxy that sits between a client and the stand-in, and spoils things on purpose.

It reads each request whole, looks up what should go wrong with it, and only then talks to the server. So it
always knows which requests the server had all of, and what the server said to them.

A check marks each request with a number: a parameter called `tag`. A request to `/manage` has no parameters, so its tag is
`managed_by(user)`, and each user can only have one of those at a time. `plan(tag, faults)` gives one fault for the first
copy of that request, one for the second, and so on. Copies past the end of the plan go through untouched.
"""

import base64
import json
import re
import select
import socket
import struct
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Fault:
    """What goes wrong with one copy of a request.

    kind          what the client sees                                          the server gets
    pass          the reply                                                     the request
    cut_request   the connection ends without a reply                           its first `at` bytes
    cut_reply     the reply's first `at` bytes, then the connection ends        the request
    drop          nothing at all                                                the request
    late          the reply, but the request waited `ms` first                  the request, late
    slow          the reply, with a wait of `ms` after its first `at` bytes     the request
    short         a good HTTP reply around the first `at` bytes of the body     the request
    longer        the reply, in HTTP that says there's more, then it ends       the request
    unended       the reply in chunks, without HTTP's last one, then it ends    the request
    twice         the reply two times                                           the request
    leftover      the reply, then an old reply                                  the request
    old           an old reply, to another request                              the request if `reaches`
    swap          the reply to another request that's waiting too               the request
    page          `page`, which the proxy made up                               the request if `reaches`
    """

    kind: str = "pass"
    at: int = 0
    ms: int = 0
    reset: bool = False         # End the connection with a reset, not an ordinary close.
    reaches: bool = False
    page: bytes = b""
    names: bool = True          # Leave the Hemolith-Request header in the reply. Something in between could take it out.


PASS = Fault()


@dataclass
class Seen:
    """One copy of a request that the proxy read whole."""

    tag: object
    copy: int
    path: str
    name: str | None            # Its Hemolith-Request header.
    write_id: str | None
    body: bytes
    fault: Fault
    at: float
    connection: int = 0
    length: int = 0             # Of the whole request, headers and all.
    reached: bool = False       # The server had all of it.
    reply: bytes | None = None  # What the server said, if it said all of it.
    took: float | None = None   # How long after `at` that was, in seconds.
    given: bytes = b""          # What the client was sent.

    @property
    def what(self):
        """The same for every copy of one request, and for nothing else."""
        return self.body if self.path == "/manage" else self.tag


@dataclass
class Swap:
    reply: bytes
    other: bytes | None = None
    met: threading.Event = field(default_factory=threading.Event)


def http(status, body, kind="application/json", *more):
    """A whole HTTP reply."""
    body = body.encode() if isinstance(body, str) else body
    lines = [f"HTTP/1.1 {status} Whatever", f"Content-Type: {kind}", f"Content-Length: {len(body)}", *more]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


def refusal(status, code, *more, settled=False, maybe_done=False):
    """A refusal like the server's own. Without the marks, it says that this try changed nothing."""
    marks = {k: v for k, v in (("settled", settled), ("maybe_done", maybe_done)) if v is not None}
    if status == 503 and not maybe_done and not more:
        more = ["Retry-After: 0"]     # The server's own 503 has this if the same request may work soon.
    return http(status, json.dumps({"error": {"code": code, "message": f"The proxy made up this {code}.", **marks}}), "application/json", *more)


def header(head, name):
    found = re.search(rb"\r\n" + name + rb":[ \t]*([^\r\n]*?)[ \t]*(?=\r\n)", head, re.I)
    return found[1].decode("latin-1") if found else None


def user_in(head):
    """Who sent a request, from its login."""
    name = base64.b64decode((header(head, b"Authorization") or "Basic ").split(" ")[1]).split(b":")[0].decode()
    return name.replace("%3A", ":").replace("%25", "%")


def managed_by(user):
    return "manage", user


def length_of(data):
    """How long the message at the start of `data` is, or None if there isn't a whole one yet."""
    end = data.find(b"\r\n\r\n")
    if end < 0:
        return None
    head, at = data[:end + 2], end + 4
    if (header(head, b"Transfer-Encoding") or "").lower() != "chunked":
        at += int(header(head, b"Content-Length") or 0)
        return at if len(data) >= at else None
    while True:
        line = data.find(b"\r\n", at)
        if line < 0:
            return None
        size = int(data[at:line].split(b";")[0], 16)
        at = line + 2 + size + 2
        if len(data) < at:
            return None
        if size == 0:
            return at


def end(sock, reset):
    """Ends a connection. A reset throws away anything that's still on its way."""
    try:
        if reset:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        else:
            sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    sock.close()


class Proxy:
    def __init__(self, server_port):
        self.server_port, self.lock = server_port, threading.Condition()
        self.plans, self.seen, self.old = {}, [], deque(maxlen=20)
        self.copies, self.since = defaultdict(int), {}
        # For each new connection: None, or (how much to read before ending it, whether to reset it, what to say first).
        # A fourth part that's true means that it stays open after that, like a server that skips the rest of the request.
        self.arrivals = deque()
        self.mixed_up = 0           # How many requests went out as part of the one before.
        self.waiting, self.busy, self.handling, self.letting_through = [], 0, 0, True
        self.open_now, self.connections, self.problems = {}, 0, []
        self.listener, self.port, self.closed = None, 0, False
        self.listen()

    # What a check calls.

    def plan(self, tag, faults):
        """What to do to the next copies of a request. If there were some already, they don't count any more."""
        with self.lock:
            self.plans[tag] = list(faults)
            self.copies[tag], self.since[tag] = 0, len(self.seen)

    def refuse(self):
        """Refuses every new connection from now on. The ones that are open stay open."""
        if self.listener is not None:
            listener, self.listener = self.listener, None
            listener.shutdown(socket.SHUT_RDWR)
            listener.close()

    def listen(self):
        """Takes connections, again if need be, on the same port."""
        if self.listener is None:
            made = socket.socket()
            made.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            made.bind(("127.0.0.1", self.port))
            made.listen(64)
            self.port, self.listener = made.getsockname()[1], made
            threading.Thread(target=self.accept, args=(made,), daemon=True).start()

    def close_all(self, reset=False):
        """Ends every connection, once nothing is being asked. The client can have its reply before the proxy's own thread
        has noticed that the connection is idle, so this waits for that."""
        until = time.monotonic() + 30
        while time.monotonic() < until:
            with self.lock:
                if all(self.open_now.values()):
                    break
            time.sleep(0.001)
        self.close_idle(reset)

    def close_idle(self, reset=False):
        """Ends every connection that's waiting for its next request."""
        with self.lock:
            idle = [s for s, is_idle in self.open_now.items() if is_idle]
        for sock in idle:
            try:
                if reset:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    # Its own thread is still reading it, so only a dup'd close would wait. Unblock that thread instead.
                    with self.lock:
                        if sock in self.open_now:
                            self.open_now[sock] = "reset"
                sock.shutdown(socket.SHUT_RD if reset else socket.SHUT_RDWR)
            except OSError:
                pass
        until = time.monotonic() + 2
        while time.monotonic() < until:
            with self.lock:
                if not any(s in self.open_now for s in idle):
                    return
            time.sleep(0.001)

    def stop_and_wait(self, timeout=30):
        """Lets nothing more through, and waits until the server has dealt with what it already has."""
        with self.lock:
            self.letting_through = False
            if not self.lock.wait_for(lambda: self.busy == 0, timeout):
                raise SystemExit("The proxy is still waiting for the server")

    def wait_for_copies(self, tag, number, timeout=20):
        """Waits until that many copies of a request have been read."""
        until = time.monotonic() + timeout
        while len(self.copies_of(tag)) < number and time.monotonic() < until:
            time.sleep(0.001)

    def wait_for_all(self, timeout=40):
        """Waits until every request has been dealt with, even one that's late and that nobody waits for any more."""
        with self.lock:
            if not self.lock.wait_for(lambda: self.handling == 0, timeout):
                raise SystemExit("The proxy is still busy with a request")

    def go_on(self):
        with self.lock:
            self.letting_through = True

    def forget(self):
        """Starts again with no plans and nothing seen. Old replies are kept, to be sent again."""
        with self.lock:
            self.plans, self.seen = {}, []
            self.copies.clear()
            self.since.clear()
            self.arrivals.clear()

    def copies_of(self, tag):
        with self.lock:
            return [s for s in self.seen[self.since.get(tag, 0):] if s.tag == tag]

    def close(self):
        self.closed = True
        self.refuse()
        with self.lock:
            sockets = list(self.open_now)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # One thread for each connection.

    def accept(self, listener):
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                self.connections += 1
                number, arrival = self.connections, self.arrivals.popleft() if self.arrivals else None
                self.open_now[sock] = False
            threading.Thread(target=self.serve, args=(sock, number, arrival), daemon=True).start()

    def serve(self, sock, number, arrival):
        reset = False
        try:
            held = b""
            if arrival is not None:
                at, reset, page, *stays = arrival
                held = self.read_a_few(sock, at)
                page = page and named(page, header(held.split(b"\r\n\r\n")[0] + b"\r\n", b"Hemolith-Request"))
                if page and stays:
                    sock.sendall(page)
                    time.sleep(0.2)         # Long enough for the client to run out of room, with some of it still to send.
                    held, length = self.read_request(sock, held)
                    if b"\r\nhost:" in held[held.find(b"\r\n\r\n"):length].lower():
                        self.mixed_up += 1
                    if length is None:
                        return
                    held = held[length:]
                elif page:
                    # Like the server, it says no without reading the rest, then lets the client finish.
                    sock.sendall(page)
                    sock.shutdown(socket.SHUT_WR)
                    self.read_a_few(sock, 1 << 30)
                    return
                else:
                    return
            while True:
                with self.lock:
                    if self.open_now.get(sock) is False:
                        self.open_now[sock] = True
                held, length = self.read_request(sock, held)
                with self.lock:
                    if self.open_now[sock] == "reset":
                        reset = True
                        return
                    self.open_now[sock] = False
                if length is None:
                    return
                whole, held = held[:length], held[length:]
                go_on, reset = self.one(sock, whole, number)
                if not go_on:
                    return
        except OSError:
            pass
        except Exception as e:      # A mistake in the proxy has to fail the check, not look like a cut.
            self.problems.append(repr(e))
        finally:
            # In this order, because close_idle takes a connection that's off the list for one that has ended. A client that sends
            # something in between loses it, and no plan says so.
            end(sock, reset)
            with self.lock:
                self.open_now.pop(sock, None)

    def read_a_few(self, sock, most):
        """Up to `most` bytes, or fewer if the client leaves. It gives back the first piece or so, which has the headers."""
        sock.settimeout(1)
        first = b""
        while most > 0:
            piece = sock.recv(min(most, 65_536))
            if not piece:
                break
            most -= len(piece)
            if len(first) < 65_536:
                first += piece
        return first

    def read_request(self, sock, held):
        """More bytes until there's a whole request, and how long it is. None if the client left first."""
        sock.settimeout(None)
        while True:
            length = length_of(held)
            if length is not None:
                return held, length
            piece = sock.recv(65_536)
            if not piece:
                return held, None
            held += piece

    def one(self, sock, whole, number):
        """Deals with one request. Gives whether the connection can go on, and whether to reset it if not."""
        head, body = whole.split(b"\r\n\r\n", 1)
        head += b"\r\n"
        try:
            asked = json.loads(body)
        except ValueError:
            asked = {}
        path = head.split(b" ")[1].decode("latin-1")
        tag = managed_by(user_in(head)) if path == "/manage" else (asked.get("parameters") or {}).get("tag")
        with self.lock:
            self.handling += 1
        try:
            return self.spoil(*self.noted(sock, whole, head, body, asked, path, tag, number))
        finally:
            with self.lock:
                self.handling -= 1
                self.lock.notify_all()

    def noted(self, sock, whole, head, body, asked, path, tag, number):
        """Writes down that a request came, and finds out what has to go wrong with it."""
        with self.lock:
            copy = self.copies[tag]
            self.copies[tag] += 1
            plan = self.plans.get(tag, ())
            fault = plan[copy] if copy < len(plan) else PASS
            seen = Seen(tag, copy, path, header(head, b"Hemolith-Request"), asked.get("write_id"),
                        body, fault, time.monotonic(), number, len(whole))
            self.seen.append(seen)
        return sock, fault, seen, whole

    def spoil(self, sock, fault, seen, whole):
        kind, page = fault.kind, named(fault.page, seen.name if fault.names else None)
        if kind == "cut_request":
            self.server(seen, whole[:fault.at], len(whole))
            return False, fault.reset
        if kind == "page" and not fault.reaches:
            return self.say(sock, seen, page)
        if kind == "late":
            time.sleep(fault.ms / 1000)
        if kind == "old":
            with self.lock:
                others = [r for t, r in self.old if t != seen.what]
            if others and not fault.reaches:
                other = others[fault.at % len(others)]
                return self.say(sock, seen, other if fault.names else unnamed(other))
        reply = self.server(seen, whole, len(whole))
        if reply is None:
            return False, fault.reset
        if length_of(reply) is None:        # The server ended it partway, so that's what went wrong with this one.
            self.give(sock, seen, reply)
            return False, fault.reset
        whole_reply, reply = reply, reply if fault.names else unnamed(reply)
        with self.lock:
            others = [r for t, r in self.old if t != seen.what]
            # Nobody could tell that an old reply with no name isn't for this list, so managing.py always wants the name.
            self.old.append((seen.what, whole_reply if seen.path == "/manage" else reply))
        if kind == "drop":
            select.select([sock], [], [], 30)       # Until the client leaves, or says something.
            return False, fault.reset
        if kind == "cut_reply":
            self.give(sock, seen, reply[:fault.at])
            return False, fault.reset
        if kind == "slow":
            self.give(sock, seen, reply[:fault.at])
            time.sleep(fault.ms / 1000)
            return self.say(sock, seen, reply[fault.at:])
        if kind == "short":
            return self.say(sock, seen, shortened(reply, fault.at))
        if kind == "twice":
            return self.say(sock, seen, reply + reply)
        if kind == "leftover":
            return self.say(sock, seen, reply + (others[fault.at % len(others)] if others else reply))
        if kind == "old" and others:
            other = others[fault.at % len(others)]
            return self.say(sock, seen, other if fault.names else unnamed(other))
        if kind in ("longer", "unended"):
            self.give(sock, seen, in_cut_http(reply, kind == "unended"))
            return False, fault.reset
        if kind == "page":
            return self.say(sock, seen, page)
        if kind == "swap":
            reply = self.swapped(reply, fault.ms)
        return self.say(sock, seen, reply)

    def give(self, sock, seen, data):
        seen.given += data
        sock.sendall(data)

    def say(self, sock, seen, reply):
        self.give(sock, seen, reply)
        # A page that isn't a whole reply can only mean something if the connection ends.
        try:
            whole = length_of(reply)
        except ValueError:
            whole = None
        return whole is not None, False

    def swapped(self, reply, ms):
        """Trades this reply for one that's waiting to be traded. After `ms` with nobody there, it keeps its own."""
        with self.lock:
            if self.waiting:
                other = self.waiting.pop()
                other.other = reply
                other.met.set()
                return other.reply
            mine = Swap(reply)
            self.waiting.append(mine)
        mine.met.wait(ms / 1000)
        with self.lock:
            if mine in self.waiting:
                self.waiting.remove(mine)
        return mine.other or reply

    def server(self, seen, data, length):
        """Sends the server some of a request, or all of it, and gives its reply if it made a whole one."""
        with self.lock:
            if not self.letting_through:
                return None
            self.busy += 1
        try:
            with socket.create_connection(("127.0.0.1", self.server_port), timeout=20) as up:
                seen.reached = len(data) >= length
                up.sendall(data)
                if len(data) < length:
                    up.shutdown(socket.SHUT_WR)
                reply = b""
                while True:
                    piece = up.recv(1 << 20)
                    reply += piece
                    if not piece or (seen.reached and length_of(reply) is not None):
                        break
                if seen.reached and reply:
                    seen.reply, seen.took = reply, time.monotonic() - seen.at
                return seen.reply
        except OSError:
            return None
        finally:
            with self.lock:
                self.busy -= 1
                self.lock.notify_all()


def named(reply, name):
    """A reply that the proxy made up, with the request's own name on it. A reply from the server has it already."""
    at = reply.find(b"\r\n")
    if name is None or not reply.startswith(b"HTTP/"):
        return reply
    return reply[:at] + b"\r\nHemolith-Request: " + name.encode("latin-1") + reply[at:]


def unnamed(reply):
    end = reply.find(b"\r\n\r\n")
    return re.sub(rb"(?i)\r\nHemolith-Request:[^\r\n]*", b"", reply[:end]) + reply[end:]


def shortened(reply, at):
    """The first `at` bytes of the body, in HTTP that says that's all there is."""
    head, body = reply.split(b"\r\n\r\n", 1)
    if (header(head + b"\r\n", b"Transfer-Encoding") or "").lower() == "chunked":
        whole = b""
        while (size := int(body[:body.find(b"\r\n")], 16)) > 0:
            start = body.find(b"\r\n") + 2
            whole, body = whole + body[start:start + size], body[start + size + 2:]
        part = whole[:at]
        return head + b"\r\n\r\n" + (b"%x\r\n%b\r\n" % (len(part), part) if part else b"") + b"0\r\n\r\n"
    part = body[:at]
    return re.sub(rb"(?i)\r\nContent-Length: *\d+", b"\r\nContent-Length: %d" % len(part), head) + b"\r\n\r\n" + part


def in_cut_http(reply, in_chunks):
    """All of the body, in HTTP that stops too soon: a length that's 10 too long, or no last chunk."""
    whole = shortened(reply, 1 << 40)
    head, body = whole.split(b"\r\n\r\n", 1)
    if (header(head + b"\r\n", b"Transfer-Encoding") or "").lower() == "chunked":
        return whole.removesuffix(b"0\r\n\r\n")
    if in_chunks:
        return re.sub(rb"(?i)Content-Length: *\d+", b"Transfer-Encoding: chunked", head) + b"\r\n\r\n%x\r\n%b\r\n" % (len(body), body)
    return re.sub(rb"(?i)Content-Length: *\d+", b"Content-Length: %d" % (len(body) + 10), head) + b"\r\n\r\n" + body


PAGE = "<html><head><title>{0}</title></head><body><center><h1>{0}</h1></center><hr><center>a proxy</center></body></html>\r\n"
BAD_GATEWAY = http(502, PAGE.format("502 Bad Gateway"), "text/html")
GATEWAY_TIMEOUT = http(504, PAGE.format("504 Gateway Time-out"), "text/html")
BROKEN_PAGE = http(500, PAGE.format("500 Internal Server Error"), "text/html")
WRONG_PAGE = http(200, PAGE.format("Welcome"), "text/html")
EMPTY = http(200, "")
RUBBISH = bytes(range(256)) * 3
