"""Works out what a checked request means, one rule at a time. It's slow and plain on purpose.

Three-part logic: a condition is True, False or None, and only True matches.
Where the request doesn't fix an order, the answer says which rows tie instead of picking one.
"""
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cmp_to_key

from . import search
from .check import (All, Back, Both, Get, Heading, Local, Minus, Missing, Opposite, Routes, Row, Same, Search, Sum, Total,
                    Turn, Value, everything, outer_levels)
from .errors import Refused
from .values import (ANY_DECIMAL, FLOAT, INT, Ref, check_vector, clean_float, exact, fits_decimal, to_float, to_json)

MOST_WORK = 1_000_000


@dataclass
class Frame:
    """What an expression can see: the row at each level, the group being added up, and the answer row so far."""
    rows: dict
    group: list | None = None
    out: list = field(default_factory=list)

    def inside(self, level, row):
        return Frame({**self.rows, level: row}, self.group, self.out)


@dataclass(frozen=True)
class Route:
    values: dict


@dataclass(frozen=True)
class Ranked:
    """Rows or list items in order. Each group ties, so its members can come in any order.
    `take` says how many of a group are kept, when a limit cuts through it."""
    groups: tuple       # (members, take)

    def first(self):
        """One right order out of the many."""
        return [m for members, take in self.groups for m in members[:take]]


@dataclass(frozen=True)
class Answer:
    headings: tuple
    types: tuple
    rows: Ranked


def compare(sign, a, b):
    if a is None or b is None:
        return None
    match sign:
        case "=":
            return a == b
        case "!=":
            return a != b
        case "<":
            return a < b
        case "<=":
            return a <= b
        case ">":
            return a > b
        case ">=":
            return a >= b


def arithmetic(sign, a, b, type, at):
    if a is None or b is None:
        return None
    if sign == "/" and b == 0:
        raise Refused("divide_by_zero", "This divides by zero.", at)
    if type == FLOAT:
        a, b = Fraction(a), Fraction(b)
        return to_float(a / b if sign == "/" else {"+": a + b, "-": a - b, "*": a * b}[sign], at)
    if sign == "/":
        return exact(Fraction(a) / Fraction(b), type, at)
    return exact({"+": a + b, "-": a - b, "*": a * b}[sign], type, at)


def total(function, how, values, type, at):
    """Adds up values. Missing ones are skipped. A sum of no rows is 0, but one of only missing values is missing."""
    known = [v for v in values if v is not None]
    if how == "distinct":
        known = list(dict.fromkeys(known))
    if function == "count":
        return len(known)
    if function == "sum" and not values:
        return 0.0 if type == FLOAT else exact(0, type)
    if not known:
        return None
    if function == "min":
        return min(known)
    if function == "max":
        return max(known)
    whole = sum(map(Fraction, known))
    if function == "avg":
        whole /= len(known)
    if type == FLOAT:
        return to_float(whole, at)
    return exact(int(whole) if type == INT else whole, type, at)


def rank(units, keys):
    """Sorts by keys and keeps ties together. `keys` holds (how to read a value, whether it's desc).
    Missing values come last in both directions."""
    if not keys:
        return [units] if units else []
    values = [[read(unit) for read, _ in keys] for unit in units]

    def order(i, j):
        for a, b, (_, down) in zip(values[i], values[j], keys):
            if a is None or b is None:
                if (a is None) != (b is None):
                    return 1 if a is None else -1
            elif a != b:
                return (1 if a > b else -1) * (-1 if down else 1)
        return 0
    groups = []
    for i in sorted(range(len(units)), key=cmp_to_key(order)):
        if groups and order(groups[-1][-1], i) == 0:
            groups[-1].append(i)
        else:
            groups.append([i])
    return [[units[i] for i in group] for group in groups]


def cut(groups, limit, offset):
    """Applies offset, then limit. A tie that's cut through keeps all its members and says how many to take."""
    kept, at = [], 0
    end = None if limit is None else offset + limit
    for members in groups:
        stop = at + len(members)
        take = (stop if end is None else min(stop, end)) - max(at, offset)
        if take > 0:
            kept.append((tuple(members), take))
        at = stop
    return Ranked(tuple(kept))


class Evaluator:
    """Reads one version of the data. `state.rows` holds every row, by table and then by ID."""
    any_total = False       # generate.py has an evaluator that looks at totals an int can't hold.

    def __init__(self, state, most_work=MOST_WORK):
        self.state, self.left, self.ones, self.counts = state, most_work, {}, {}

    def spend(self):
        self.left -= 1
        if self.left < 0:
            raise Refused("work_limit", "This request needs too much work. Nothing was changed or returned.")

    def look_up_ones(self, *nodes):
        """Finds each `one` that doesn't mention an outer row, before the statement runs. Inner ones come first.
        Words are counted afresh for each statement, because an earlier one might have changed them."""
        self.ones, self.counts = {}, {}
        for node in nodes:
            for n in reversed(list(everything(node))):
                if isinstance(n, Local) and n.function == "one" and not outer_levels(n):
                    self.ones[id(n)] = self.local(n, Frame({}))

    # Expressions

    def value(self, node, frame):
        match node:
            case Value():
                return node.value
            case Row():
                return frame.rows[node.level]
            case Get():
                base = self.value(node.base, frame)
                if base is None:
                    return None
                found = base.values if isinstance(base, Route) else self.stored(base, node.at)
                return base if node.type.name == "table_and_id" else found[node.name]
            case Heading():
                return frame.out[node.index]
            case Sum():
                result = self.value(node.first, frame)
                for sign, right, type in node.rest:
                    result = arithmetic(sign, result, self.value(right, frame), type, node.at)
                return result
            case Minus():
                value = self.value(node.value, frame)
                if value is None:
                    return None
                return clean_float(-value) if node.type == FLOAT else exact(-value, node.type, node.at)
            case Same():
                return compare(node.sign, self.value(node.left, frame), self.value(node.right, frame))
            case Missing():
                return (self.value(node.value, frame) is None) == node.wanted
            case Opposite():
                value = self.value(node.value, frame)
                return None if value is None else not value
            case Both():
                return self.logic(node, frame)
            case Turn():
                return self.turn(node, self.value(node.value, frame))
            case Search():
                found = self.value(node.field, frame)
                return None if found is None else self.search(node, found)
            case Total():
                values = [True if node.arg is None else self.value(node.arg, f) for f in frame.group]
                return total(node.function, node.how, values, node.type, node.at)
            case Local():
                return self.ones[id(node)] if id(node) in self.ones else self.local(node, frame)
        raise AssertionError(node)

    def logic(self, node, frame):
        """Works from the left and stops once the answer is certain."""
        certain, result = node.word == "or", node.word == "and"
        for part in node.parts:
            value = self.value(part, frame)
            if value is certain:
                return certain
            if value is None:
                result = None
        return result

    def turn(self, node, value):
        if value is None:
            return None
        if node.type == FLOAT:
            return to_float(Fraction(value), node.at)
        if node.type.name == "vector":
            return check_vector(value, node.type, node.at)
        if node.type.name in ("row", "table_and_id"):
            return Ref(node.value.type.tables[0], value)     # The ID's own table. The field might allow several.
        if not fits_decimal(value, node.type.places):
            raise Refused("bad_value", f"The value of {node.said!r} doesn't fit a {node.type}. Hemolith doesn't round.",
                          node.at)
        return Fraction(value)

    def search(self, node, found):
        """Looks in one row's text or vector. A score needs the words of the whole table, whatever the request leaves out."""
        wanted, table = node.wanted.value, node.field.base.type.tables[0]
        match node.function:
            case "matches":
                return search.matches(found, wanted)
            case "matches_all":
                return search.matches_all(found, wanted)
            case "distance":
                return search.distance(node.field.type.measure, found, wanted)
        place = table, node.field.name
        if place not in self.counts:
            self.counts[place] = search.count_table(self.stored(row)[node.field.name] for row in self.table(table))
        return search.score(found, wanted, self.counts[place])

    def stored(self, ref, at=None):
        row = self.state.rows.get(ref.table, {}).get(ref.id)
        if row is None:
            raise Refused("missing_row", f"This reads a {ref.table} that isn't there. An earlier step may have deleted "
                          "it, or a later one may still have to add it.", at)
        return row

    def table(self, name):
        found = [Ref(name, id) for id in self.state.rows.get(name, {})]
        for _ in found:
            self.spend()
        return found

    def rows(self, node, frame):
        """The rows of a small table, or of a whole one."""
        if isinstance(node, All):
            return self.table(node.table)
        base = self.value(node.base, frame)
        if base is None:
            return []
        if isinstance(node, Get):
            return list(base.values[node.name])     # `edges` or `nodes`, in travel order
        self.stored(base, node.at)
        if node.field:
            return [r for r in self.table(node.table) if self.stored(r)[node.field] == base]
        return [b if a == base else a for _, a, b in self.links(node.table) if base in (a, b)]

    def links(self, name):
        """Every link with both its ends. Until the request ends, one of them can be a row that isn't there."""
        ends = self.state.schema.tables[name].ends
        for link in self.table(name):
            a, b = self.stored(link)[ends.a], self.stored(link)[ends.b]
            if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):
                yield link, a, b

    def local(self, node, frame):
        frames = [frame.inside(node.level, row) for row in self.rows(node.source, frame)]
        for _ in frames:
            self.spend()
        if node.where:
            frames = [f for f in frames if self.value(node.where, f) is True]
        match node.function:
            case "exists":
                return bool(frames)
            case "one":
                if len(frames) != 1:
                    raise Refused("not_one", f"{node.said} has to find exactly one row, and it found {len(frames)}.",
                                  node.at)
                return frames[0].rows[node.level]
            case "list":
                return self.list(node, frames)
        if not node.args:
            found = [f.rows[node.level] for f in frames]
            return len(set(found) if node.how else found)
        return total(node.function, node.how, [self.value(node.args[0], f) for f in frames], node.type, node.at)

    def list(self, node, frames):
        for f in frames:
            f.out = [self.value(a, f) for a in node.args]
        if node.how:
            frames = self.different(frames)
        if node.order:
            groups = self.arrange(frames, node.order)
        elif isinstance(node.source, Get):
            groups = [[f] for f in frames]
        else:
            groups = [frames] if frames else []
        groups = [[f.out[0] if len(node.args) == 1 else tuple(f.out) for f in g] for g in groups]
        return cut(groups, node.limit, node.offset)

    def keys(self, order):
        return [(lambda f, node=node: self.value(node, f), down) for node, down in order]

    def different(self, frames):
        seen = {}
        for f in frames:
            seen.setdefault(tuple(f.out), f)
        return list(seen.values())

    # A whole read: source, where, group, having, columns, distinct, order, then offset and limit

    def read(self, plan):
        every = [*filter(None, (plan.where, plan.having)), *plan.group, *plan.columns, *(n for n, _ in plan.order)]
        self.look_up_ones(*every)
        source = self.routes(plan.source) if isinstance(plan.source, Routes) else self.table(plan.source.table)
        frames = [Frame({0: row}) for row in source]
        if plan.where:
            frames = [f for f in frames if self.value(plan.where, f) is True]
        if plan.total:
            frames = self.gather(plan, frames)
        if plan.having:
            frames = [f for f in frames if self.value(plan.having, f) is True]
        for f in frames:
            f.out = [self.value(c, f) for c in plan.columns]
        if plan.distinct:
            frames = self.different(frames)
        groups = [[f.out for f in g] for g in self.arrange(frames, plan.order, plan.oldest)]
        return Answer(plan.headings, tuple(c.type for c in plan.columns), cut(groups, plan.limit, plan.offset))

    def arrange(self, frames, order, oldest=False):
        """Sorts frames and keeps ties together. With `oldest` each row has a place of its own, because rows that tie
        on a score or a distance come back in the order they were added, which is the order they're kept in."""
        groups = rank(frames, self.keys(order))
        return [[f] for g in groups for f in g] if oldest else groups

    def gather(self, plan, frames):
        """Makes groups. With no `group by` there's always one, even with no rows in it."""
        if not plan.group:
            return [Frame(frames[0].rows if frames else {}, frames)]
        groups = {}
        for f in frames:
            groups.setdefault(tuple(self.value(k, f) for k in plan.group), []).append(f)
        return [Frame(g[0].rows, g) for g in groups.values()]

    # Graph sources

    def routes(self, source):
        """Tries every route that doesn't use a link twice, then keeps the ones asked for."""
        ends = self.state.schema.tables[source.table].ends
        links = {}
        for link, a, b in self.links(source.table):
            links.setdefault(a, []).append((link, b))
            if ends.both_ways and a != b:
                links.setdefault(b, []).append((link, a))
        if source.kind == "paths":
            return [self.route(n, e) for start in links for n, e in self.trails(links, start, source.steps)
                    if len(e) == source.steps]
        best = {}
        for start in links:
            for nodes, edges in self.trails(links, start, None):
                size = len(edges)
                if source.cost:
                    size = sum(self.stored(link)[source.cost] for link in edges)
                pair = start, nodes[-1]
                if pair not in best or size < best[pair][0]:
                    best[pair] = size, []
                if size == best[pair][0]:
                    best[pair][1].append((nodes, edges))
        for size, _ in () if self.any_total else best.values():
            exact(size, INT, source.at)
        if source.kind == "reachable":
            return [Route({"start": a, "end": b, "hops": size}) for (a, b), (size, _) in best.items()]
        return [self.route(n, e) for _, found in best.values() for n, e in found]

    def trails(self, links, start, most):
        waiting = [((start,), ())]
        while waiting:
            nodes, edges = waiting.pop()
            for link, end in links.get(nodes[-1], ()):
                self.spend()
                if link in edges:
                    continue
                longer = (*nodes, end), (*edges, link)
                yield longer
                if most is None or len(longer[1]) < most:
                    waiting.append(longer)

    def route(self, nodes, edges):
        return Route({"start": nodes[0], "end": nodes[-1], "hops": len(edges), "nodes": nodes, "edges": edges,
                      "first": edges[0], "last": edges[-1]})


def show(value, type):
    """A value as JSON. Where a list's order isn't fixed, this picks one."""
    if type.name != "list" or value is None:
        return to_json(value, type)
    if len(type.items) == 1:
        return [show(v, type.items[0]) for v in value.first()]
    return [[show(v, t) for v, t in zip(item, type.items)] for item in value.first()]
