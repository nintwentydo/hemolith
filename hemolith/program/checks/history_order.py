"""What a history says: which transactions happened, when, and whether any order fits them.

A history is a file with one JSON object on each line. `what` says what the line is:

  settings  the seed, the workload and what else the run was given. It's the first line.
  server    `did` is began, up or ended, with the time and the server's number. Each start has a new number.
  try       one request: its unit, its client, which copy it was, what it was meant to do, the exact body, the write ID, when it was
            sent, when the whole answer was in, and the raw answer or what went wrong. `server` is the one its connection was made to.
            `named` is whether the answer had the name of this request. One without it settles nothing, whatever it says.
  client    `did` is finished: this client got to its end by itself.
  problem   something the run saw by itself, such as a client that crashed.
  finished  the run got to its end, and `lines` is how many there are before this one. It's the last line.

**A unit is one transaction that the app wanted.** It has every try with the same write ID and the same contents, or one try without an
ID. What its answers say about it:

  happened  A whole answer came.
  refused   An error with `settled`, or every try got an error that says it changed nothing. Nobody may ever see its values.
  unknown   Anything else. Both are allowed.

**A unit can only have run while one of its tries could be running.** So it has a window for each try that could have done it: from when it
was sent, until its answer came or its server ended. Between two servers there's a gap, and nothing runs in there. A try that surely
changed nothing has no window, and after the first final answer there aren't any more.

All times are in nanoseconds from one clock, `time.monotonic_ns`.
"""

import bisect
import collections
import json
import re

NO_ORDER = "no order fits"
NOT_IN_TIME = "an order fits, but not in real time"
WRONG = "wrong"  # It doesn't take an order to see that this can't be.
TOO_LITTLE = "too little"  # The run didn't stress what it's meant to.

# All that a server says about one try when it's well, and somebody ends it now and then. Any other error is news.
HEALTHY = {"stopping"}
PADS = (0, 0, 500, 2500, 7000)  # bytes
# Errors about one try, which say nothing about the write.
SOON = {"stopping", "too_busy", "too_many_connections", "too_many_bodies", "out_of_time", "cancelled", "database_unavailable", "structure_changed"}
WHOLE = '"complete":true}'
# Anything in an answer that isn't a whole number, a text or nothing. Neither workload ever asks for one, and Python thinks that 0 is false.
ODD = re.compile(r"[\[,:]\s*(?:true|false|-?\d+[.eE])")
NEVER = float("inf")


class Found:
    """The problems and the numbers that a check came up with."""

    def __init__(self):
        self.problems, self.counts = [], collections.Counter()
        self.busy = set()  # the clients that did something

    def problem(self, verdict, kind, text):
        self.problems.append((verdict, kind, text))

    def kinds(self):
        return {(verdict, kind) for verdict, kind, _ in self.problems}

    def verdicts(self):
        return {verdict for verdict, _, _ in self.problems}

    def show(self, most=3):
        """A few of each kind, with the evidence, and how many there were."""
        together = collections.defaultdict(list)
        for verdict, kind, text in self.problems:
            together[verdict, kind].append(text)
        for (verdict, kind), texts in together.items():
            for text in texts[:most]:
                print(f"PROBLEM  {verdict}: {kind}. {text}", flush=True)
            if len(texts) > most:
                print(f"PROBLEM  {verdict}: {kind}, {len(texts) - most} more like it", flush=True)


class Try:
    __slots__ = ("unit", "client", "copy", "wants", "body", "write_id", "server", "sent", "answered", "answer", "went", "error", "wrong", "over")

    def __init__(self, line):
        for name in ("unit", "client", "copy", "wants", "body", "write_id", "server", "sent", "answered", "answer"):
            setattr(self, name, line[name])
        self.wrong = line.get("wrong")
        self.went, self.error = how_it_went(self.answer, self.wrong == CUT, line.get("named", True))
        self.over = self.answered  # Or when its server ended, if that was earlier. `judge` sees to that.


CUT = "cut off"  # what a try says is wrong if its answer stopped before HTTP's own end


def how_it_went(answer, is_cut=False, is_named=True):
    """"whole", "settled", "nothing" (this try changed nothing), "maybe" (nobody knows) or "broken" (no answer may look like that), and the
    error if there is one. Only an answer that's missing, cut off or about no request in particular leaves anyone in the dark."""
    if answer is None or not is_named:
        return "maybe", None
    answer = answer.rstrip()
    if answer.endswith(WHOLE) and not answer.startswith('{"error"'):
        return "whole", None
    try:
        # Once rows have gone out, an error can only follow them, and then the connection closes early.
        error = json.loads("{" + answer[answer.rindex(',"error":') + 1:] if is_cut and not answer.startswith('{"error"') else answer)["error"]
        marks = error["settled"], error["maybe_done"]
        if type(error["code"]) is not str or any(type(mark) is not bool for mark in marks) or all(marks):
            return "broken", None
    except (ValueError, KeyError, TypeError):
        return ("maybe" if is_cut else "broken"), None
    return ("settled" if marks[0] else "maybe" if marks[1] else "nothing"), error


def first_moment(windows, low):
    """The first moment that's in one of these windows and not before `low`, if there is one."""
    for start, end in windows:
        if end >= low:
            return max(start, low)
    return None


class Unit:
    __slots__ = ("number", "client", "wants", "write_id", "body", "tries", "state", "sent", "ended", "answer", "error", "was_seen", "node", "is_final", "first_server", "windows", "has_id", "rows", "changed")

    def __init__(self, first):
        self.number, self.client, self.wants, self.write_id, self.body = first.unit, first.client, first.wants, first.write_id, first.body
        self.tries, self.state, self.sent, self.ended, self.answer, self.error = [], None, None, None, None, None
        self.was_seen, self.node, self.is_final, self.first_server = False, None, False, None
        self.windows, self.has_id, self.rows, self.changed = [], False, None, None  # `has_id` is whether the write ID is surely this one's

    def __repr__(self):
        return f"unit {self.number}"

    def set_windows(self, windows):
        """Keeps them in order, and makes one of any that overlap."""
        self.windows = []
        for start, end in sorted(windows):
            if self.windows and start <= self.windows[-1][1]:
                self.windows[-1] = self.windows[-1][0], max(end, self.windows[-1][1])
            else:
                self.windows.append((start, end))
        if self.windows:
            self.sent, self.ended = self.windows[0][0], self.windows[-1][1]

    def end_by(self, at):
        """It had surely run by then."""
        self.set_windows([(start, min(end, at)) for start, end in self.windows if start <= at])


def pad_of(number, times=1):
    """The text that goes in a row beside a number, so that anyone can tell which row it's from. Some rows are far bigger than others."""
    return f"{number}." * (PADS[number % len(PADS)] * times // len(f"{number}."))


class History:
    def __init__(self, lines):
        self.settings, self.tries, self.ends, self.servers, self.own_problems, self.start, self.finished, self.ids = {}, [], {}, [], [], None, set(), None
        self.lines, self.finish = 0, None
        for line in lines:
            self.lines += 1
            what = line["what"]
            if what == "try":
                self.tries.append(Try(line))
            elif what == "server":
                self.servers.append(line)
                if line["did"] == "ended":
                    self.ends[line["server"]] = line["at"]
            elif what == "problem":
                self.own_problems.append(line["text"])
            elif what == "client":
                self.finished.add(line["client"])
            elif what == "finished":
                self.finish = line
            else:
                self.settings, self.start = line, line["at"]

    @staticmethod
    def read(path):
        with open(path, encoding="utf-8") as file:
            return History(json.loads(line) for line in file)

    def at(self, when):
        return "never" if when is None or when == NEVER else f"{(when - self.start) / 1e9:.6f} s"

    def about(self, unit):
        """Who a unit is and when it ran, for the evidence."""
        end = f"answered at {self.at(unit.ended)}" if unit.is_final else f"over by {self.at(unit.ended)}, with no answer that says so"
        wants = json.dumps(unit.wants)
        gaps = f", running only {self.when(unit.windows)}" if len(unit.windows) > 1 else ""
        return f"unit {unit.number} (client {unit.client}, {unit.state}, sent at {self.at(unit.sent)}, {end}{gaps}, {len(unit.tries)} tries): {wants[:400]}"

    def when(self, windows):
        return " or ".join(f"from {self.at(start)} to {self.at(end)}" for start, end in windows) or "never"


def make_units(history, found):
    """Works out what happened to each unit from its answers alone, and complains about answers that can't go together."""
    units = {}
    for t in history.tries:
        unit = units.get(t.unit)
        if unit is None:
            unit = units[t.unit] = Unit(t)
        if (unit.write_id, unit.body) != (t.write_id, t.body):
            raise ValueError(f"The history itself is wrong: the tries of unit {t.unit} aren't the same.")
        unit.tries.append(t)
    for unit in units.values():
        judge(history, unit, found)
    history.ids = Ids(units)
    history.ids.settle()
    return units


def open_answer(history, unit, found):
    """Reads a whole answer into `rows` and `changed`. Gives back whether it has the form that every answer here has."""
    answer = unit.answer.rstrip()
    try:
        got = json.loads(answer)
        unit.rows, unit.changed = got["rows"], got["changed"]
        is_right = type(unit.changed) is int and type(unit.rows) is list and all(type(row) is list and row for row in unit.rows) and not ODD.search(answer, 0, len(answer) - len(WHOLE))
    except (ValueError, KeyError, TypeError):
        is_right = False
    if not is_right:
        unit.rows = None
        broken_shape(history, unit, found)
    return is_right


def broken_shape(history, unit, found):
    found.problem(WRONG, "an answer doesn't have the form that was asked for", f"{evidence(history, unit)}\n         It got {unit.answer[-1500:]}")


def judge(history, unit, found):
    tries = unit.tries
    went = collections.Counter(t.went for t in tries)
    final = [t for t in tries if t.went in ("whole", "settled")]
    over = min((t.answered for t in final), default=NEVER)
    windows = []
    for t in tries:
        # A server can't have done anything after it ended, even if its answer was read later.
        t.over = min(NEVER if t.answered is None else t.answered, history.ends.get(t.server, NEVER))
        end = min(t.over if t.went in ("whole", "settled") else history.ends.get(t.server, NEVER), over)
        # A try that gave up on the structure did nothing. With an ID it still says "maybe", because of any copy that was sent before it.
        if t.went != "nothing" and not gave_up(t) and t.sent <= end:
            windows.append((t.sent, end))
    unit.sent, unit.ended = min(t.sent for t in tries), max(t.answered or t.sent for t in tries)
    unit.set_windows(windows)
    if unit.write_id and any(gave_up(t) and t.went == "nothing" for t in tries):
        found.problem(WRONG, "a write with an ID was told that it didn't happen, and nobody had looked", evidence(history, unit))
    if went["broken"]:
        found.problem(WRONG, "an answer that the format doesn't allow", evidence(history, unit))
    for t in tries:
        # A write with an ID can always have run before, so there this is what the server has to say until it has looked for the ID.
        if t.went == "maybe" and t.error and not (gave_up(t) and unit.write_id) and t.error["code"] not in SOON - {"structure_changed"}:
            found.problem(WRONG, "an error says why it was refused, and also that it may have happened", evidence(history, unit))
            break
    if unit.write_id:
        # What running it came to is kept with its ID, refusals too. So one that isn't settled could come out differently next time.
        for t in tries:
            if t.went == "nothing" and t.error["code"] not in SOON | {"write_id_reused"}:
                found.problem(WRONG, "a refusal of a write with an ID wasn't settled", evidence(history, unit))
                break
    elif went["settled"]:
        found.problem(WRONG, "something without a write ID was settled", evidence(history, unit))
    # Being cut short is never what a write came to. If that's kept with its ID, it can never be done.
    if any(t.went == "settled" and t.error["code"] in SOON for t in tries):
        found.problem(WRONG, "an error about one try was settled, so the write can never be sent again", evidence(history, unit))
    if not unit.write_id and len(tries) > 1:
        raise ValueError(f"The history itself is wrong: unit {unit.number} has no write ID, and was sent {len(tries)} times.")
    if final:
        first = min(final, key=lambda t: t.answered)
        unit.is_final, unit.answer, unit.error, unit.first_server = True, first.answer, first.error, first.server
        unit.state = "happened" if first.went == "whole" else "refused"
        unit.has_id = unit.write_id is not None
        if went["whole"] and went["settled"]:
            found.problem(WRONG, "a write was answered as done, and also as never done", evidence(history, unit))
        elif any(t.answer.rstrip() != first.answer.rstrip() for t in final):
            found.problem(WRONG, "a repeat got a different answer", evidence(history, unit))
        for t in tries:
            if t.went == "nothing" and t.error["code"] not in SOON and t.sent > first.answered:
                found.problem(WRONG, "a write had its final answer, and a repeat was refused", evidence(history, unit))
                break
        if not unit.windows:
            found.problem(WRONG, "an answer came from a server that had ended before it was asked", evidence(history, unit))
        return
    last = max((t for t in tries if t.went == "nothing"), key=lambda t: t.answered, default=None)
    unit.error = last and last.error
    # If every server was gone before it was sent, it never got to one.
    unit.state = "unknown" if windows else "refused"
    if not windows and last:
        unit.is_final = True
        unit.set_windows([(last.sent, max(last.sent, last.over))])


def gave_up(t):
    return t.error is not None and t.error["code"] == "structure_changed"


def was_reused(t):
    return t.went == "nothing" and t.error["code"] == "write_id_reused"


class Ids:
    """Whose each write ID is. At most one write can have it: one that happened, or that was refused for good. Everyone else who uses it is
    told `write_id_reused`, and nobody is told that before its owner's answer has been saved."""

    def __init__(self, units):
        same = collections.defaultdict(list)
        for unit in units.values():
            same[unit.write_id if unit.write_id else unit].append(unit)
        self.groups = [those for those in same.values() if len(those) > 1 or any(map(was_reused, those[0].tries))]

    def could_have_it(self, those, unit, t):
        """Who can have had the ID by the time that this try of `unit` was told that someone else did."""
        others = [u for u in those if u is not unit and u.write_id]
        others = [u for u in others if u.has_id] or [u for u in others if u.state != "refused" and not any(map(was_reused, u.tries))]
        return [u for u in others if u.windows and u.windows[0][0] <= t.over]

    def settle(self, must_have_happened=lambda unit: False):
        """Goes by what's known so far. Gives back whether that told anyone's state. `must_have_happened` says whether an unknown write
        that has the ID can only have worked, and wasn't refused."""
        is_news = False
        for those in self.groups:
            for unit in those:
                unit.has_id = unit.has_id or unit.state == "happened" and unit.write_id is not None
            for unit in those:
                for t in filter(was_reused, () if unit.has_id else unit.tries):
                    could = self.could_have_it(those, unit, t)
                    if len(could) == 1:
                        (owner,) = could
                        owner.has_id = True
                        owner.end_by(t.over)
                        if owner.state == "unknown" and must_have_happened(owner):
                            owner.state, owner.was_seen, is_news = "happened", True, True
            for unit in those:
                # The ID is someone else's now, so this never happened and never will.
                if unit.state == "unknown" and not unit.has_id and (any(map(was_reused, unit.tries)) or any(u.has_id for u in those)):
                    unit.state, is_news = "refused", True
        return is_news

    def judge(self, history, found):
        """Once it's known what happened to every unit."""
        def wrong(kind, *units):
            found.problem(WRONG, kind, "\n         ".join(evidence(history, u) for u in units))

        for those in self.groups:
            owners = [u for u in those if u.has_id]
            if len(owners) > 1:
                wrong("two different writes have one write ID", *owners)
            if not owners and sum(u.state == "unknown" for u in those) > 1 and any(was_reused(t) for u in those for t in u.tries):
                found.problem(TOO_LITTLE, "who has a write ID", f"Someone was refused it, and it could be any of {[u for u in those if u.state == 'unknown']}. A run should never give one ID to more than two.")
            for unit in those:
                for t in unit.tries:
                    if was_reused(t):
                        if not unit.write_id:
                            wrong("something without a write ID was told that its ID was used", unit)
                        elif unit.has_id:
                            wrong("the write that has an ID was told that another one has it", unit)
                        elif not self.could_have_it(those, unit, t):
                            wrong("a write ID was refused as used, and nobody else can have had it by then", *those)
                        else:
                            continue
                        break
                    if t.went == "nothing" and t.error["code"] not in SOON and any(u is not unit and u.is_final and u.has_id and u.ended < t.sent for u in owners):
                        wrong("a write ID that another write has already used wasn't refused as reused", unit)
                        break


def evidence(history, unit):
    lines = [history.about(unit)]
    for t in unit.tries:
        lines.append(f"  copy {t.copy}, sent at {history.at(t.sent)}, answered at {history.at(t.answered)}, server {t.server}: {t.went}, {(t.answer or 'no answer')[:300]}")
    return "\n         ".join(lines)


def count_units(units, history, found):
    """The numbers that say what a run rests on."""
    c = found.counts
    for unit in units.values():
        c["units"] += 1
        c["units that " + {"happened": "happened", "refused": "didn't happen", "unknown": "nobody knows about"}[unit.state]] += 1
        c["units with no answer that someone saw"] += unit.was_seen and not unit.is_final
        final = sum(t.went in ("whole", "settled") for t in unit.tries)
        c["repeats that got the first answer again"] += max(0, final - 1)
        c["units with a write ID"] += unit.write_id is not None
        for t in unit.tries:
            c["tries"] += 1
            c["tries with no whole answer"] += t.went == "maybe" and t.error is None
            if t.error:
                c["refusals"] += 1
                c["refused with " + t.error["code"]] += 1
    # A server that hangs breaks no promise about transactions, so it isn't a problem here. It's worth seeing all the same.
    # Whoever got no answer waited until the server ended, unless it hung up by itself.
    waited = ((history.ends.get(t.server, t.sent) if t.answered is None else t.answered) - t.sent for t in history.tries if not (t.wrong or "").startswith("hung up"))
    c["seconds that anyone waited at most"] = max(waited, default=0) // 1_000_000_000
    found.busy = {u.client for u in units.values() if u.state == "happened"} - {0}  # Number 0 only sets up, and looks at the end.
    c["clients"] = len(found.busy)
    for line in history.servers:
        if line["did"] == "ended":
            c["servers that were " + line["how"]] += 1
    latest = 0
    for unit in sorted((u for u in units.values() if u.state == "happened" and u.is_final), key=lambda u: u.sent):
        c["units that overlapped an earlier one"] += unit.sent < latest
        latest = max(latest, unit.ended)


LOST, UNSEEN = "a saved write is missing from what was read later", "something that was seen is missing from what was read later"
# Why one unit has to come before another.
AFTER, SAW, MISSED, TIME = "after", "saw", "missed", "time"


class Order:
    """Which unit has to come before which, and why. A way round in a circle means that no order fits."""

    def __init__(self, history):
        self.history, self.units, self.out = history, [], []

    def node(self, unit):
        if unit.node is None:
            unit.node = len(self.units)
            self.units.append(unit)
            self.out.append({})
        return unit.node

    def before(self, first, second, kind, why):
        """`why` is (words, what to fill in), and is only put together if someone has to read it."""
        if first is second:
            return
        a, b = self.node(first), self.node(second)
        there = self.out[a].get(b)
        if there is None or there[0] == MISSED != kind:
            self.out[a][b] = (kind, *why)

    def judge(self, found):
        """Looks for a circle, first without real time and then with it."""
        plain = [list(out) for out in self.out]
        circles = [self.shortest(part, plain) for part in circular(plain)]
        for circle in circles:
            self.complain(found, NO_ORDER, circle)
        count, timed = len(self.units), [list(out) for out in plain]
        ends = sorted((u.ended, u.node) for u in self.units if u.ended != NEVER)
        # One node for each moment that a unit ended, each before the next one. A unit comes after the last moment before it was sent.
        for i, (_, node) in enumerate(ends):
            timed[node].append(count + i)
            timed.append([count + i + 1] if i + 1 < len(ends) else [])
        moments = [at for at, _ in ends]
        for unit in self.units:
            i = bisect.bisect_left(moments, unit.sent) - 1
            if i >= 0:
                timed[count + i].append(unit.node)
        known, is_late = {node for circle in circles for node in circle}, False
        for part in circular(timed):
            is_late = True
            if known.isdisjoint(part):
                self.complain(found, NOT_IN_TIME, self.shortest(part, timed))
        if not is_late:
            self.look_for_moments(found, plain)
        found.counts["reasons for one to come before another"] += sum(map(len, plain))

    def look_for_moments(self, found, plain):
        """Gives every unit the first moment that's in one of its windows and not before anyone who has to come first. If someone has no such
        moment, no order fits in real time. The circles above only know when each unit first and last could run, and not the gaps."""
        left = [0] * len(plain)
        for out in plain:
            for to in out:
                left[to] += 1
        ready, low, because = [n for n, n_left in enumerate(left) if not n_left], [0] * len(plain), [None] * len(plain)
        while ready:
            at = ready.pop()
            moment = first_moment(self.units[at].windows, low[at])
            if moment is None:
                return self.complain_of_gap(found, at, low, because)
            for to in plain[at]:
                if moment > low[to]:
                    low[to], because[to] = moment, at
                left[to] -= 1
                if not left[to]:
                    ready.append(to)

    def last_moments(self):
        """The last moment that each unit can have had, going by whoever has to come after it. Nothing if they go round in a circle."""
        into, left = [[] for _ in self.out], [len(out) for out in self.out]
        for at, out in enumerate(self.out):
            for to in out:
                into[to].append(at)
        last, ready, done = [u.ended for u in self.units], [n for n, count in enumerate(left) if not count], 0
        while ready:
            at = ready.pop()
            done += 1
            last[at] = max((min(end, last[at]) for start, end in self.units[at].windows if start <= last[at]), default=last[at])
            for before in into[at]:
                last[before] = min(last[before], last[at])
                left[before] -= 1
                if not left[before]:
                    ready.append(before)
        return last if done == len(last) else None

    def complain_of_gap(self, found, at, low, because):
        unit, lines, units = self.units[at], [], [self.units[at]]
        lines.append(f"{unit} can only have run {self.history.when(unit.windows)}, and it can't have been before {self.history.at(low[at])}:")
        while because[at] is not None and len(lines) < 12:
            first, second = because[at], at
            _, words, *given = self.out[first][second]
            lines.append(f"  {self.units[first]} before {self.units[second]}: {words.format(*given, a=self.units[first], b=self.units[second])}. "
                         f"{self.units[first]} can't have run before {self.history.at(first_moment(self.units[first].windows, low[first]))}")
            units.append(self.units[first])
            at = first
        found.problem(NOT_IN_TIME, "a write had to run when no try of it was going on", "\n         ".join([*lines, *(f"  {self.history.about(u)}" for u in units)]))

    def shortest(self, part, out):
        """The shortest circle in this part of the graph, as a list of units' nodes. Going from one moment to the next is free."""
        count, inside, best, best_missed = len(self.units), set(part), None, None
        starts = [n for n in part if n < count]
        starts.sort(key=lambda n: not any(why[0] == MISSED for why in self.out[n].values()))
        for start in starts[:400]:
            came, line, far = {}, collections.deque([(start, 0)]), {start: 0}
            circle = None
            while line and circle is None:
                at, steps = line.popleft()
                if steps > far[at] or best and steps >= len(best):
                    continue
                for to in out[at]:
                    if to == start:
                        circle = [at]
                        while circle[-1] != start:
                            circle.append(came[circle[-1]])
                        break
                    if to not in inside:
                        continue
                    now = steps + (at < count)
                    if now < far.get(to, NEVER):
                        far[to], came[to] = now, at
                        line.append((to, now)) if at < count else line.appendleft((to, now))
            if circle:
                circle = [n for n in reversed(circle) if n < count]
                missed = sum(self.kind(a, b) == MISSED for a, b in zip(circle, circle[1:] + circle[:1]))
                if best is None or (len(circle), missed) < (len(best), best_missed):
                    best, best_missed = circle, missed
        return best

    def kind(self, a, b):
        return self.out[a][b][0] if b in self.out[a] else TIME

    def complain(self, found, verdict, circle):
        steps = list(zip(circle, circle[1:] + circle[:1]))
        kinds = collections.Counter(self.kind(a, b) for a, b in steps)
        if verdict == NOT_IN_TIME:
            if kinds[MISSED] == 1:
                # Whoever was missed was over before the reader began, or it was only seen by someone who was.
                reader, writer = next((a, b) for a, b in steps if self.kind(a, b) == MISSED)
                kind = LOST if (writer, reader) in steps and self.units[writer].is_final else UNSEEN
            else:
                kind = "several missed what others did, and their times show it" if kinds[MISSED] else "something was seen before it was sent"
        elif not kinds[MISSED]:
            kind = "each came after the other"
        elif kinds[MISSED] == 1:
            kind = "one transaction was seen in part"
        else:
            kind = "write skew, where each missed what the other did"
        lines = [f"{len(circle)} units go round in a circle:"]
        for a, b in steps:
            first, second = self.units[a], self.units[b]
            if b in self.out[a]:
                _, words, *given = self.out[a][b]
                why = words.format(*given, a=first, b=second)
            else:
                why = f"{first} was over at {self.history.at(first.ended)}, and {second} was sent after that, at {self.history.at(second.sent)}"
            lines.append(f"  {first} before {second}: {why}")
        lines += [f"  {self.history.about(self.units[n])}" for n in circle]
        found.problem(verdict, kind, "\n         ".join(lines))


def circular(out):
    """Every group of nodes where each can be reached from each other. This is Tarjan's way, without calling itself."""
    number, low, on_stack, stack, groups, seen = [0] * len(out), [0] * len(out), [False] * len(out), [], [], 0
    for root in range(len(out)):
        if number[root]:
            continue
        seen += 1
        number[root] = low[root] = seen
        stack.append(root)
        on_stack[root] = True
        work = [(root, iter(out[root]))]
        while work:
            at, rest = work[-1]
            for to in rest:
                if not number[to]:
                    seen += 1
                    number[to] = low[to] = seen
                    stack.append(to)
                    on_stack[to] = True
                    work.append((to, iter(out[to])))
                    break
                if on_stack[to] and number[to] < low[at]:
                    low[at] = number[to]
            else:
                work.pop()
                if work and low[at] < low[work[-1][0]]:
                    low[work[-1][0]] = low[at]
                if low[at] == number[at]:
                    group = []
                    while True:
                        node = stack.pop()
                        on_stack[node] = False
                        group.append(node)
                        if node == at:
                            break
                    if len(group) > 1:
                        groups.append(group)
    return groups
