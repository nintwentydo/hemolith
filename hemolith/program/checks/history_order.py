"""What a history says: which transactions happened, when, and whether any order fits them.

A history is a file with one JSON object on each line. `what` says what the line is:

  settings  the seed, the workload and what else the run was given. It's the first line.
  server    `did` is began, up or ended, with the time and the server's number. Each start has a new number.
  try       one request: its unit, its client, which copy it was, what it was meant to do, the exact body, the write ID, when it was
            sent, when the whole answer was in, and the raw answer or what went wrong. `server` is the newest server that can have got it.
  problem   something the run saw by itself, such as a client that crashed.

**A unit is one transaction that the app wanted.** It has every try with the same write ID and the same contents, or one try without an
ID. What its answers say about it:

  happened  A whole answer came. It ran between its first try and the end of its first whole answer.
  refused   An error with `settled`, or every try got an error that says it changed nothing. Nobody may ever see its values.
  unknown   Anything else. Both are allowed. It can't have started after the server that got its last try had ended.

All times are in nanoseconds from one clock, `time.monotonic_ns`.
"""

import bisect
import collections
import json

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
NEVER = float("inf")


class Found:
    """The problems and the numbers that a check came up with."""

    def __init__(self):
        self.problems, self.counts = [], collections.Counter()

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
    __slots__ = ("unit", "client", "copy", "wants", "body", "write_id", "server", "sent", "answered", "answer", "went", "error")

    def __init__(self, line):
        for name in ("unit", "client", "copy", "wants", "body", "write_id", "server", "sent", "answered", "answer"):
            setattr(self, name, line[name])
        self.went, self.error = how_it_went(self.answer)


def how_it_went(answer):
    """"whole", "settled", "nothing" (this try changed nothing) or "maybe", and the error if there is one."""
    if answer is None:
        return "maybe", None
    error = None
    if answer.startswith('{"error"'):
        try:
            error = json.loads(answer)["error"]
        except (ValueError, KeyError):
            return "maybe", None
    elif answer.endswith(WHOLE):
        return "whole", None
    elif ',"error":' in answer:  # The rows stopped, and this says why.
        try:
            error = json.loads("{" + answer[answer.rindex('"error":'):])["error"]
        except ValueError:
            return "maybe", None
    if not isinstance(error, dict) or error.get("maybe_done") is not False:
        return "maybe", error
    return ("settled" if error.get("settled") is True else "nothing"), error


class Unit:
    __slots__ = ("number", "client", "wants", "write_id", "body", "tries", "state", "sent", "ended", "answer", "error", "was_seen", "node", "is_final")

    def __init__(self, first):
        self.number, self.client, self.wants, self.write_id, self.body = first.unit, first.client, first.wants, first.write_id, first.body
        self.tries, self.state, self.sent, self.ended, self.answer, self.error = [], None, None, None, None, None
        self.was_seen, self.node, self.is_final = False, None, False

    def __repr__(self):
        return f"unit {self.number}"


def pad_of(number, times=1):
    """The text that goes in a row beside a number, so that anyone can tell which row it's from. Some rows are far bigger than others."""
    return f"{number}." * (PADS[number % len(PADS)] * times // len(f"{number}."))


class History:
    def __init__(self, lines):
        self.settings, self.tries, self.ends, self.servers, self.own_problems, self.start = {}, [], {}, [], [], None
        for line in lines:
            what = line["what"]
            if what == "try":
                self.tries.append(Try(line))
            elif what == "server":
                self.servers.append(line)
                if line["did"] == "ended":
                    self.ends[line["server"]] = line["at"]
            elif what == "problem":
                self.own_problems.append(line["text"])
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
        return f"unit {unit.number} (client {unit.client}, {unit.state}, sent at {self.at(unit.sent)}, {end}, {len(unit.tries)} tries): {wants[:400]}"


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
    by_id = collections.defaultdict(list)
    for unit in units.values():
        if unit.write_id:
            by_id[unit.write_id].append(unit)
    for same in by_id.values():
        judge_id(history, same, found)
    return units


def judge(history, unit, found):
    tries = unit.tries
    went = collections.Counter(t.went for t in tries)
    final = [t for t in tries if t.went in ("whole", "settled")]
    # A try that surely changed nothing isn't when the unit ran.
    could = [t for t in tries if t.went != "nothing"] or tries
    unit.sent = min(t.sent for t in could)
    if unit.write_id:
        # What running it came to is kept with its ID, refusals too. So one that isn't settled could come out differently next time.
        for t in tries:
            if t.went == "nothing" and t.error["code"] not in SOON | {"write_id_reused"}:
                found.problem(WRONG, "a refusal of a write with an ID wasn't settled", evidence(history, unit))
                break
    if not unit.write_id and len(tries) > 1:
        raise ValueError(f"The history itself is wrong: unit {unit.number} has no write ID, and was sent {len(tries)} times.")
    if final:
        first = min(final, key=lambda t: t.answered)
        unit.is_final, unit.ended, unit.answer, unit.error = True, first.answered, first.answer, first.error
        unit.state = "happened" if first.went == "whole" else "refused"
        if went["whole"] and went["settled"]:
            found.problem(WRONG, "a write was answered as done, and also as never done", evidence(history, unit))
        elif any(t.answer != first.answer for t in final):
            found.problem(WRONG, "a repeat got a different answer", evidence(history, unit))
        for t in tries:
            if t.went == "nothing" and t.error["code"] not in SOON and t.sent > first.answered:
                found.problem(WRONG, "a write had its final answer, and a repeat was refused", evidence(history, unit))
                break
    elif went["maybe"]:
        unit.state = "unknown"
        unit.ended = max(history.ends.get(t.server, NEVER) for t in tries if t.went == "maybe")
    else:
        last = max(tries, key=lambda t: t.answered)
        unit.state, unit.is_final, unit.ended, unit.error = "refused", True, last.answered, last.error


def judge_id(history, same, found):
    """Units with one write ID between them. At most one of them can have happened."""
    final = [u for u in same if any(t.went in ("whole", "settled") for t in u.tries)]
    if len(final) > 1:
        found.problem(WRONG, "one write ID, and two different writes got a final answer", "\n         ".join(evidence(history, u) for u in final))
    reused = [u for u in same if any(t.error and t.error["code"] == "write_id_reused" for t in u.tries)]
    if len(reused) == len(same):
        found.problem(WRONG, "every write with this ID was told that another one has it", "\n         ".join(evidence(history, u) for u in same))
    if len(same) > 1 and final:
        for unit in same:
            if unit in final:
                continue
            # The ID belongs to the other one now, so this never happened and never will.
            unit.state = "refused"
            known = min(t.answered for t in final[0].tries if t.went in ("whole", "settled"))
            for t in unit.tries:
                if t.sent > known and t.went == "nothing" and t.error["code"] not in SOON | {"write_id_reused"}:
                    found.problem(WRONG, "a write ID that another write has already used wasn't refused as reused", evidence(history, unit))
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
            c["tries with no whole answer"] += t.answer is None
            if t.error:
                c["refusals"] += 1
                c["refused with " + t.error["code"]] += 1
    c["clients"] = len({u.client for u in units.values()})
    for line in history.servers:
        if line["did"] == "ended":
            c["servers that were " + line["how"]] += 1
    latest = 0
    for unit in sorted((u for u in units.values() if u.state == "happened" and u.is_final), key=lambda u: u.sent):
        c["units that overlapped an earlier one"] += unit.sent < latest
        latest = max(latest, unit.ended)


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
        known = {node for circle in circles for node in circle}
        for part in circular(timed):
            if known.isdisjoint(part):
                self.complain(found, NOT_IN_TIME, self.shortest(part, timed))
        found.counts["reasons for one to come before another"] += sum(map(len, plain))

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
            kind = ("something was seen before it was sent", "a saved write is missing from what was read later")[kinds[MISSED]] if kinds[MISSED] < 2 else "several missed what others did, and their times show it"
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
