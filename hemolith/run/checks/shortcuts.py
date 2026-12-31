#!/usr/bin/env python3
"""Checks that a shortcut never changes an answer, a refusal or what's saved.

It makes random tables, rows and requests, all of them shaped so that a shortcut is likely to be used, and asks each one four ways:

  - Hemolith with its shortcuts
  - Hemolith giving up on every shortcut as soon as it can, which otherwise only happens in big tables
  - Hemolith without them, so it looks at every row and follows every route
  - the reference in `conformance/`, which is written in Python and has no shortcuts

All of them have to agree. The rows have missing values, links from a row to itself, several links between the same two rows, links that go
both ways, tables with nothing in them, and a few rows with nearly all of the links. Many requests have several steps, and leave a reference to a
missing row for a while, or until the end.

    blood build hemolith.conform.main --release -o ./conform
    python3 hemolith/run/checks/shortcuts.py ./conform --count 25000 --seed 1

Requests that group and add up can be held against SQL as well, with --sql sqlite or --sql postgres.

    python3 hemolith/run/checks/shortcuts.py ./conform --only grouped --sql sqlite --count 5000

`conformance/generate.py` makes requests of every kind. This one only makes the kinds that a shortcut is for.
"""

import argparse
import collections
import json
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[3]))

from conformance import generate                                                                        # noqa: E402
from conformance.generate import VALUES, Asked, Case, Checks, Database, Different, Refused, Trouble, as_question, row_id, shrink, t  # noqa: E402
from conformance.reader import Codes                                                                    # noqa: E402
from conformance.reference.structure_text import Alter                                                  # noqa: E402


# A field of each kind, for grouping and adding up, with some values that are easy to mix up. An empty text isn't a missing one, 1.0 is 1.00, and
# 0 is -0.
GOODS = {
    "kind": ("text", ["a", "a", "ab", "b", "", "1", "'"]),
    "size": ("int", ["0", "1", "1", "2", "3", "-1", "9223372036854775807", "-9223372036854775808"]),
    "price": ("decimal(2)", ["0", "1", "1.00", "1.5", "-1.50", "2.25"]),
    "rate": ("float", [0.0, -0.0, 0.5, 0.5, 1.0, 2.25, -1.5]),
    "flag": ("boolean", [True, False]),
    "colour": ("enum ('red', 'green', 'blue')", ["red", "green", "blue"]),
    "day": ("date", VALUES["date"]),
    "moment": ("timestamp", VALUES["timestamp"]),
    "clock": ("time", VALUES["time"]),
    "raw": ("bytes", VALUES["bytes"]),
    "data": ("json", VALUES["json"]),
}
NUMBERS = ("size", "price", "rate")

# The ones that are named more often are made more often.
SHAPES = (*["grouped"] * 3, *["found_groups"] * 2, *["of_friends"] * 2, *["joined"] * 2, "reaching", *["feed"] * 3, *["newest"] * 2, "pair_of_ends", *["searched"] * 6, *["lists"] * 2, *["through"] * 3, *["afterwards"] * 2,
          *["deleted"] * 2, *["beside"] * 2, *["several"] * 5, *["mended"] * 3, *["paged"] * 3)


LOWER = 50


class Shapes:
    """Makes one kind of table and many requests about it. `only` names the one shape that's wanted."""

    def __init__(self, seed, only=None):
        self.rng = random.Random(seed)
        self.params = {}
        self.only = only

    def chance(self, x):
        return self.rng.random() < x

    def pick(self, *items):
        return self.rng.choice(items)

    # Tables and rows

    def data(self):
        r = self.rng
        self.both = self.chance(0.6)
        self.one_link = self.chance(0.45)
        self.loose = self.chance(0.4)        # whether a post can have no author
        self.measure = self.pick("cosine", "euclidean", "dot")
        self.named = self.chance(0.3)        # whether every name is another one

        def rule(can_be_missing):
            """What happens to a reference when its row is deleted. Without a rule, the delete is refused at the end."""
            return self.pick("", "", "", " on delete cascade", " on delete set null" if can_be_missing else " on delete cascade")
        between = "between a and b inverse friends" if self.both else "from a to b"
        ends = (f"a references Person{rule(False)}, b references Person{rule(False)}" if self.both else
                f"a references Person{rule(False)} inverse following, b references Person{rule(False)} inverse followers")
        unique = self.pick("unique (a, b)", "unique (b, a)") if self.one_link else ""
        tables = [
            f"create table Person (name text{' unique' if self.named else ''}, n int optional, boss references Person optional{rule(True)} inverse staff)",
            f"create table Link ({ends}, w int optional, by references Person optional{rule(True)}, {', '.join(x for x in (unique, between) if x)})",
            f"create table Post (author references Person{' optional' if self.loose else ''}{rule(self.loose)} inverse posts, at int{' optional' if self.chance(0.4) else ''}, "
            f"score int optional, kind text, about references Person optional{rule(True)}, body text{' optional' if self.chance(0.4) else ''}, near vector(2, {self.measure}) optional)",
            f"create table Liked (post references Post{rule(False)} inverse likes, person references Person{rule(False)} inverse liked, m int{', unique (post, person)' if self.chance(0.6) else ''})",
            "create table Seen (k int, n int optional)",      # for what a step in the middle of a request reads
            # It never stands in the way of a delete, so that requests about deleting are still mostly about the other tables.
            f"create table Goods ({', '.join(f'{name} {kind} optional' for name, (kind, _) in GOODS.items())}, maker references Person optional on delete set null, "
            "about references Person | Post optional on delete set null)",
        ]
        indexes = []
        for index in ["Post (author, at desc)", "Post (author, at)", "Post (at)", "Post (at desc, score)", "Post (kind, at)", "Post (author, kind, at desc)",
                      "Post (about, at)", "Person (name)", "Person (n)", "Goods (kind)", "Goods (size desc)", "Liked (person, m desc)", "Liked (m)", "Link (w)"]:
            if self.chance(0.3):
                table, fields = index[:-1].split(" (")
                indexes.append(t.CreateIndex(0, 0, None, 0, table, 0, tuple(fields.split(", "))))
        indexes += [t.CreateIndex(0, 0, None, 0, table, 0, (field,), text=True) for table, field in (("Post", "body"), ("Person", "name"))]
        self.at_missing = "at int optional" in tables[2]
        self.body_missing = "body text optional" in tables[2]
        self.body = "" if self.body_missing else ", body = 'cat'"      # what a new post has to have
        size = self.pick(0, 1, 2, 4, 7, 12, 12, 20)
        n = LOWER       # so that a request can add rows whose IDs come before all of these

        def ids(count):
            nonlocal n
            n += count
            return [row_id(i) for i in range(n - count + 1, n + 1)]

        # Text long enough to cost work and memory by itself, now and then.
        cat, z = ("cat" * 500, "z" * 1_500) if self.chance(0.15) else ("cat", "z")
        people = ids(size)
        busy = people[:2]

        def anyone():
            return r.choice(busy) if busy and self.chance(0.35) else r.choice(people)
        rows = {"Person": [], "Link": [], "Post": [], "Liked": [], "Seen": [], "Goods": []}
        for i, id in enumerate(people):
            rows["Person"].append({"id": id, "name": ("ann", "bob", cat, f"p{i}")[min(i, 3)] if self.named else self.pick("ann", "bob", cat, f"p{i}", f"p{i}"), "n": self.pick(None, "0", "1", "2", "3"),
                                   "boss": None if self.chance(0.4) else r.choice(people)})
        if people:
            pairs = set()
            for id in ids(self.pick(0, 1, 3, 8, 20, 20, 45, 90) if size > 2 else self.pick(0, 1, 3)):
                a, b = anyone(), anyone()
                if self.chance(0.1):
                    b = a
                key = (min(a, b), max(a, b)) if self.both else (a, b)
                if self.one_link and key in pairs:
                    continue
                pairs.add(key)
                rows["Link"].append({"id": id, "a": a, "b": b, "w": self.pick(None, "0", "1", "2", "5"), "by": self.pick(None, r.choice(people))})
            for id in ids(self.pick(0, 1, 5, 15, 40, 80)):
                rows["Post"].append({"id": id, "author": None if self.loose and self.chance(0.2) else anyone(),
                                     "at": None if self.at_missing and self.chance(0.2) else str(r.randrange(self.pick(3, 12, 60))),
                                     "score": self.pick(None, "0", "1", "2", "3"), "kind": self.pick("x", "y", z), "about": self.pick(None, anyone()),
                                     "body": None if self.body_missing and self.chance(0.2) else self.pick("cat", "cat", "dog", "cat dog", "a cat and a dog", "bird"),
                                     "near": self.pick(None, [1, 0], [1, 0], [0, 1], [1, 1], [2, 0], [-1, 0])})
            r.shuffle(rows["Post"])
            pairs = set()
            for id in ids(self.pick(0, 2, 10, 40, 80) if rows["Post"] else 0):
                key = (r.choice(rows["Post"])["id"], anyone())
                if key in pairs:
                    continue
                pairs.add(key)
                rows["Liked"].append({"id": id, "post": key[0], "person": key[1], "m": str(r.randrange(6))})
        # Few values, so that most rows have company, or many. Some fields are missing nearly everywhere.
        some = {name: r.sample(values, self.pick(1, 2, len(values))) for name, (_, values) in GOODS.items()}
        gaps = {name: self.pick(0, 0.2, 0.2, 0.9) for name in GOODS}
        ends = [*people, *(p["id"] for p in rows["Post"])]
        for id in ids(self.pick(0, 1, 2, 5, 12, 12, 30, 30)):
            row = {name: None if self.chance(gaps[name]) else r.choice(values) for name, values in some.items()}
            about = r.choice(ends) if ends and self.chance(0.8) else None
            rows["Goods"].append({"id": id, **row, "maker": anyone() if people and self.chance(0.8) else None,
                                  "about": about and {"table": "Person" if about in people else "Post", "id": about}})
        # An app can make its own IDs, so a table's rows needn't come in the order of theirs.
        for name in ("Person", "Link", "Liked", "Goods"):
            if self.chance(0.6):
                r.shuffle(rows[name])
        self.rows = rows
        self.people = people
        return (*(x for text in tables for x in t.parse(text)), *indexes), rows

    # Parts of a request

    def param(self, value):
        word = f"p{len(self.params) + 1}"
        self.params[word] = value
        return f"${word}"

    def id_of(self, table):
        rows = self.rows[table]
        id = self.rng.choice(rows)["id"] if rows and self.chance(0.93) else row_id(9_999)
        if table == "Person" and self.people and self.chance(0.4):
            id = self.people[0]
        if self.chance(0.04):
            return self.param(None)
        return self.param(id) if self.chance(0.6) else f"'{id}'"

    def person(self, *near, whole=False):
        """Something that says which person: a fixed one, or one that a row nearby leads to. `whole` is for comparing with a row, not an ID."""
        dot = "" if whole else ".id"
        near = [f"{x}{dot}" for x in near if x]
        roll = self.rng.random()
        if near and roll < 0.25:
            return self.pick(*near)
        if roll < 0.33 and self.rows["Person"]:
            names = collections.Counter(p["name"] for p in self.rows["Person"])
            alone = [x for x, count in names.items() if count == 1]
            if alone:
                return f"one(Person where name = '{self.rng.choice(alone)}'){dot}"
        return self.id_of("Person")

    def risky(self, *numbers):
        """A condition that can be refused, or be missing."""
        x = self.pick(*numbers)
        return self.pick(f"6 / {x} > 1", f"{x} + 1 > 1", f"{x} is null", f"{x} * 4000000000000000000 > 0", f"6 / {x} > 1")

    # Searches. There are few different texts and vectors, so that many rows tie.

    def said(self, *words):
        """Some words to look for."""
        what = self.pick(*words)
        return self.param(what) if self.chance(0.3) else f"'{what}'"

    def matching(self, field="body"):
        words = ("ann", "bob", "ann bob", "p3", "nobody") if field.endswith("name") else ("cat", "dog", "cat dog", "bird", "fish", "cat fish")
        return f"{self.pick('matches', 'matches', 'matches_all')}({field}, {self.said(*words)})"

    def measured(self, dot=""):
        """A number that a row gets from a search. It's never refused."""
        if self.chance(0.55):
            return f"score({dot}body, {self.said('cat', 'dog', 'cat dog', 'fish')})"
        return f"distance({dot}near, {self.said('[1, 0]', '[0, 2]', '[3, 1]')})"

    def simple(self, x):
        return f"{x} {self.pick('=', '!=', '<', '<=', '>', '>=')} {self.pick('0', '1', '2', '3', self.param(self.rng.randrange(4)))}"

    def wheres(self, *parts, likely=0.35, extra=()):
        """Some conditions in any order, with one or two more now and then."""
        parts = [p for p in parts if p]
        while extra and self.chance(likely):
            parts.append(self.rng.choice(extra)())
            likely /= 2
        self.rng.shuffle(parts)
        return " and ".join(parts)

    def where(self, *parts, **more):
        found = self.wheres(*parts, **more)
        return f" where {found}" if found else ""

    def tail(self, *keys, likely=0.8):
        """order by, limit and offset."""
        said = ""
        if keys and self.chance(likely):
            some = self.rng.sample(keys, min(len(keys), self.pick(1, 2, 2, 3)))
            said += " order by " + ", ".join(k + self.pick("", " desc", " desc") for k in some)
        if self.chance(0.7):
            said += f" limit {self.pick(0, 1, 1, 2, 3, 5, 10, 40)}"
            if self.chance(0.25):
                said += f" offset {self.pick(0, 1, 3, 20)}"
        return said

    # Requests

    def request(self):
        self.params = {}
        make = getattr(self, self.only or self.pick(*SHAPES))
        text = make()
        return tuple(t.parse(text))

    def linked(self, base, *near, alias="f"):
        """A small table of the links or people beside a person, with what picks one of them out."""
        dot = f"{base}." if base else ""
        extra = [lambda: self.risky(f"{alias}.n" if self.both else f"{alias}.w"), lambda: self.simple(f"{alias}.n" if self.both else f"{alias}.w")]
        if self.both:
            how = self.pick(f"{alias}.id = {self.person(*near)}", f"{alias} = {self.person(*near, whole=True)}", f"{self.person(*near)} = {alias}.id")
            return f"{dot}friends as {alias}{self.where(how, likely=0.2, extra=extra)}"
        way, other = self.pick(("following", "b"), ("followers", "a"))
        return f"{dot}{way} as {alias}{self.where(f'{alias}.{other} = {self.person(*near, whole=True)}', likely=0.2, extra=extra)}"

    def of_friends(self):
        """Friends of friends, who aren't friends already."""
        steps = self.pick(1, 2, 2, 2, 3) if len(self.rows["Link"]) < 25 else self.pick(1, 2)
        me = self.id_of("Person")
        extra = [lambda: self.simple("hops"), lambda: self.risky("hops", "end.n"), lambda: "end != start", lambda: f"end.id < {me}", lambda: "end.boss = start",
                 lambda: "end.boss is not null", lambda: f"{self.pick('', 'not ')}exists({self.linked('end', 'r.start', 'r.start.boss')})"]
        where = self.where(self.pick(f"start.id = {me}", f"start.id = {me}", f"end.id = {me}", ""), self.pick(f"end.id != {me}", f"end.id != {me}", ""), extra=extra)
        if self.chance(0.3):
            columns = self.pick("start.id as a, end.id as b, hops", "end.name as n", "count(*) as n", "count(distinct end) as n, count(distinct start.id) as m",
                                "end.id as b, count(end.posts) as n, exists(%s) as e" % self.linked("end", "r.start"))
            order = [] if "count(*)" in columns or "distinct" in columns else ["end.id", "end.name", "hops", "start.id"]
            return f"select {columns} from paths(Link, {steps}) as r{where}" + (self.tail(*order) if order else "")
        keys = self.pick("end", "end", "end, start", "start", "end, hops")
        group = [k.strip() for k in keys.split(",")]
        row = group[0]
        beside = [f"r.{x}" for x in group[1:] if x != "hops"]
        totals = self.pick("count(*) as shared", "count(*) as shared, min(hops) as h", "count(*) as shared, sum(all end.n) as s", "count(distinct first) as shared")
        having = ""
        if self.chance(0.7):
            having = " having " + self.wheres(f"{self.pick('not ', 'not ', '')}exists({self.linked(row, *beside)})", likely=0.3,
                                              extra=[lambda: self.simple("count(*)"), lambda: f"{row}.n is not null", lambda: self.risky(f"{row}.n", "count(*)"),
                                                     lambda: f"{self.simple(f'count({self.linked(row, *beside)})')}"])
        order = self.pick(["shared", f"{row}.id"], ["shared", f"{row}.name", f"{row}.id"], ["shared"], [f"{row}.id"], ["person"])
        return f"select {row}.id as person, {row}.name as name, {totals} from paths(Link, {steps}) as r{where} group by {keys}{having}{self.tail(*order, likely=0.9)}"

    def joined(self):
        """People and whether they're linked with somebody."""
        def one():
            inside = self.linked(self.pick("", "", "boss"), "p", "p.boss")
            return self.pick(f"exists({inside})", f"count({inside})", f"count(distinct {inside})" if self.both else f"count({inside})", f"list(f.id from {inside})", f"exists({inside})")
        columns = ", ".join(f"{one()} as c{i}" for i in range(self.pick(1, 1, 2)))
        extra = [lambda: f"{self.pick('', 'not ')}exists({self.linked('p', 'p', 'p.boss')})", lambda: self.simple("n"), lambda: self.risky("n"), lambda: "boss is null"]
        return f"select p.id as i, {columns} from Person as p{self.where(extra=extra, likely=0.6)}{self.tail('p.id', 'name', 'n', likely=0.5)}"

    def reaching(self):
        """Walks that a number of steps cuts short."""
        ask = self.pick("reachable", "reachable", "reachable", "shortest") if len(self.rows["Link"]) < 25 else "reachable"
        most = self.pick("0", "1", "2", "3", "4", "-1", "2.5", self.param(self.pick(0, 1, 2, 3, None)))
        cut = self.pick(f"hops <= {most}", f"hops <= {most}", f"hops < {most}", f"hops = {most}", f"{most} >= hops", f"{most} > hops", f"hops >= {most}", f"hops != {most}")
        me = self.id_of("Person")
        extra = [lambda: self.risky("hops", "end.n"), lambda: f"end.id != {me}", lambda: "start != end", lambda: "end.name != 'ann'", lambda: self.simple("hops"),
                 lambda: f"{self.pick('', 'not ')}exists({self.linked('end', 'r.start')})"]
        where = self.where(cut, self.pick(f"start.id = {me}", f"start.id = {me}", f"end.id = {me}", f"start.id = {me} and end.id = {self.id_of('Person')}", ""), extra=extra)
        if self.chance(0.5):
            return f"select count(*) as people from {ask}(Link) as r{where}"
        return f"select start.id as a, end.id as b, hops from {ask}(Link) as r{where}{self.tail('hops', 'end.id', 'start.id')}"

    def columns(self, *worked):
        """Columns of a post. Some of them can be refused, and then no row can be left out."""
        some = ["at", "score", "kind", self.measured(), self.matching(), "author.name", "author.id", "count(likes)", "exists(%s)" % self.liked("post"), "list(person.name from likes order by m, id limit 2)", *worked]
        made = self.rng.sample(some, self.pick(1, 2, 3))
        if self.chance(0.25):
            made.append(self.pick("6 / score", "score * 4000000000000000000", "one(Person where name = 'ann').n", "sum(m from likes)", "avg(m from likes)", "6 / count(likes)"))
        return ", ".join(["id as i", *(f"{c} as c{k}" for k, c in enumerate(made))])

    def liked(self, end):
        """Likes that fix a post or a person."""
        near = "person" if end == "post" else "post"
        what = self.person(whole=True) if near == "person" else self.id_of("Post")
        return f"likes{self.where(f'{near} = {what}', likely=0.25, extra=[lambda: self.simple('m'), lambda: self.risky('m')])}"

    def feed(self):
        """The newest posts by the people somebody's linked with."""
        extra = [lambda: self.simple("score"), lambda: self.risky("score"), lambda: f"kind = {self.pick(chr(39) + 'x' + chr(39), chr(39) + 'y' + chr(39))}",
                 lambda: self.simple("at"), lambda: f"exists({self.liked('post')})", lambda: f"not exists({self.linked('author', 'o.about')})", self.matching]
        by = self.pick(self.matching("author.name"), f"exists({self.linked('author', 'o.about')})", f"exists({self.linked('author', 'o.about')})", f"exists({self.linked('author', 'o.about')})", f"exists({self.linked('about', 'o.author')})",
                       f"author.boss = {self.person(whole=True)}", f"author.name = {self.pick(repr('ann'), repr('bob'), repr('p3'))}", f"author.n = {self.pick('0', '1', '2')}", f"author = {self.person(whole=True)}")
        return f"select {self.columns()} from Post as o{self.where(by, likely=0.3, extra=extra)}{self.tail(*self.pick(['at', 'id'], ['at'], ['at', 'score', 'id'], ['count(likes)', 'at'], ['kind', 'at', 'id']))}"

    def newest(self):
        """The first few rows in some order, of every post or of one person's."""
        order = self.pick(["at", "id"], ["at"], ["at", "score", "id"], ["score", "at"], ["at", "count(likes)"], ["kind", "at", "id"], ["at", "6 / score"], ["author.name", "at"], [self.measured(), "at"], [self.measured()])
        extra = [lambda: self.simple("score"), lambda: self.risky("score", "at"), lambda: "kind = 'x'", lambda: self.simple("at"), self.matching]
        if self.chance(0.4):
            return f"select {self.columns()} from Post{self.where(self.pick(f'author = {self.person(whole=True)}', ''), extra=extra)}{self.tail(*order, likely=0.95)}"
        values = ", ".join(self.rng.sample(["id", "at", "score", "kind", "count(likes)", "6 / score", "author.n", self.measured(), "exists(%s)" % self.liked("post")], self.pick(1, 2, 3)))
        base = self.pick("posts", "posts", "boss.posts")
        few = self.tail(*order, likely=0.95)
        return f"select id as i, list({values} from {base}{self.where(extra=extra)}{few}) as newest from Person{self.where(self.pick(f'id = {self.person()}', ''))}"

    def paged(self):
        return self.page(self.pick(0, 0, 0, 0, 1, 1, 2, 3))

    def page(self, changes=0):
        """The first few rows in order of ID, from anywhere, as someone does who reads a table page by page. The request can change the table first."""
        table, number, words = self.pick(("Person", "n", "name"), ("Post", "at", "kind"), ("Post", "score", "author.name"), ("Liked", "m", "person.name"), ("Liked", "m", "post.kind"),
                                         ("Link", "w", "by.name"))
        there = [x["id"] for x in self.rows[table]]

        def edge():
            id = self.rng.choice(there) if there and self.chance(0.7) else row_id(self.pick(1, LOWER, LOWER + 1, self.rng.randrange(LOWER, LOWER + 200), 9_999))
            return self.param(None if self.chance(0.03) else id) if self.chance(0.5) else f"'{id}'"

        def stretch(name=""):
            op, turned = self.pick((">", "<"), (">", "<"), (">=", "<="), ("<", ">"), ("<=", ">="))
            return self.pick(f"{name}id {op} {edge()}", f"{name}id {op} {edge()}", f"{edge()} {turned} {name}id")

        def order(name=""):
            last = self.pick("", "", "", number, words, f"6 / {number}", "id")
            first = self.pick("id", "id", "id", "id", "id", number) + self.pick("", "", " desc")
            return f" order by {name}{first}" + (f", {last}{self.pick('', ' desc')}" if last else "") + ("" if self.chance(0.05) else f" limit {self.pick(0, 1, 2, 3, 5, 15, 16, 17, 40)}") + \
                (f" offset {self.pick(1, 2, 15, 30)}" if self.chance(0.2) else "")
        extra = [lambda: self.simple(number), lambda: self.risky(number), lambda: f"{words} = 'x'", lambda: f"{words} = 'ann'", stretch]
        columns = self.pick(number, number, words, f"{number}, {words}", f"6 / {number}")
        if self.chance(0.25):
            # The end of the stretch can come from another row.
            other, path = self.pick(*{"Person": [("Person", "p.id"), ("Person", "p.boss.id"), ("Post", "p.author.id")], "Post": [("Liked", "p.post.id")]}.get(table, [("Person", "")]))
            near = self.pick("", stretch(), *([f"id > {path}", f"id <= {path}", f"{path} <= id"] if path else []))
            seen = f"select p.id as i, list(id, {columns} from {table}{self.where(near, extra=extra)}{order()}) as l from {other} as p{order('p.') if self.chance(0.4) and number == 'n' and other == 'Person' else ''}"
        else:
            named = ", ".join(f"{c} as c{k}" for k, c in enumerate(columns.split(", ")))
            seen = f"select id as i, {named} from {table}{self.where(self.pick('', stretch(), stretch()), extra=extra)}{order()}"
        return "; ".join([*(self.changed(table, number, there, stretch) for _ in range(changes)), seen])

    def changed(self, table, number, there, stretch):
        """Changes a table a little. Nothing points at a like or a link, so any of those can go."""
        roll = self.rng.random()
        if roll < 0.4 and self.people and (table != "Liked" or self.rows["Post"]):
            id = row_id(self.rng.randrange(1, LOWER) if self.chance(0.5) else self.rng.randrange(9_100, 9_200))
            someone, other = self.rng.choice(self.people), self.rng.choice(self.people)
            sets = {"Person": "name = 'new'", "Post": f"author = '{someone}', at = 2, kind = 'x'", "Link": f"a = '{someone}', b = '{other}', w = 1",
                    "Liked": f"post = '{self.rng.choice(self.rows['Post'])['id'] if self.rows['Post'] else ''}', person = '{someone}', m = 2"}[table]
            return f"insert into {table} set id = '{id}', {sets}"
        if roll < 0.8 and table in ("Liked", "Link"):
            return f"delete from {table} where " + self.pick(f"id = '{self.rng.choice(there)}'" if there else "true", self.simple(number), stretch(), stretch(), "true")
        return f"update {table} set {number} = {self.pick(0, 1, 9)} where {self.pick(stretch(), self.simple(number))}"

    def searched(self):
        """Posts by how well they match, with many ties. A shortcut can find them in any order, and the oldest still comes first."""
        first, second = self.measured(), self.measured()
        by = self.pick("", self.matching(), self.matching(), f"exists({self.linked('author', 'o.about')})", f"author = {self.person(whole=True)}", "at >= 2", f"author.name = {self.pick(repr('ann'), repr('bob'))}",
                       f"exists({self.liked('post')})", self.matching("author.name"))
        extra = [lambda: self.simple("at"), lambda: self.risky("score"), lambda: "kind = 'x'", self.matching, lambda: self.simple("score"), lambda: f"{first} > {self.pick('0', '0.3', '1.2')}"]
        where = self.where(by, extra=extra)
        if self.chance(0.25):       # Which of the rows that look the same is kept decides the order.
            return f"select distinct kind, {first} as s from Post as o{where}{self.tail(*self.pick(['s'], ['s'], ['s', 'kind']), likely=0.95)}"
        if self.chance(0.2):
            return f"select id as i, list(o.id from posts as o{where.replace('author', 'about')}{self.tail(first, *self.pick([], ['at'], ['kind']), likely=0.95)}) as c from Person"
        orders = [["s"], ["-s"], ["s + 1"], ["1 - s"], ["s * 0"], ["s", "d"], ["at", "s"], ["kind", "d"], ["kind", "at", "-d"], ["at", "s + d"], [first], [first, "at"], ["d", "id"], ["s is null", "kind"]]
        return f"select id as i, {first} as s, {second} as d{self.pick('', ', 6 / score as r', ', kind as k')} from Post as o{where}{self.tail(*self.rng.choice(orders), likely=0.95)}"

    def pair_of_ends(self):
        """Links picked out by both of their ends."""
        if self.both:       # Then nothing but a route can say which ends.
            where = self.wheres(f"start.id = {self.person()}", f"end.id = {self.person()}", likely=0.3, extra=[lambda: self.simple("first.w"), lambda: self.risky("first.w")])
            return f"select first.id as i, first.w as w from paths(Link, 1) where {where}{self.tail('first.id', 'w', likely=0.6)}"
        both = self.wheres(f"a = {self.person(whole=True)}", f"b = {self.person(whole=True)}", likely=0.3, extra=[lambda: self.simple("w"), lambda: self.risky("w"), lambda: f"by = {self.person(whole=True)}"])
        one = self.wheres(self.pick(f"a = {self.person(whole=True)}", f"b = {self.person(whole=True)}", f"{self.person(whole=True)} = a"), likely=0.4, extra=[lambda: self.simple("w"), lambda: self.risky("w")])
        where = self.pick(both, both, one)
        return self.pick(f"select id as i, a.id as x, b.id as y, w from Link where {where}{self.tail('id', 'w', likely=0.6)}", f"select count(*) as n from Link where {where}",
                         f"select id as i, exists(Link where {where}) as e from Person", f"update Link set w = 3 where {where}; select id as i, w from Link", f"delete from Link where {where}; select id as i from Link")

    def lists(self):
        """Small tables with a row picked out by its ID or by another reference."""
        table, base, id, extra = self.pick(
            ("Person", "posts", "Post", [lambda: self.simple("at"), lambda: self.risky("score"), self.matching]), ("Person", "staff", "Person", [lambda: self.simple("n"), lambda: self.risky("n")]),
            ("Post", "likes", "Liked", [lambda: self.simple("m"), lambda: self.risky("m")]), ("Person", "liked", "Liked", [lambda: self.simple("m")]))
        what = self.pick(f"id = {self.id_of(id)}", f"id = {self.id_of(id)}", {"posts": f"about = {self.person(whole=True)}", "staff": f"boss.id = {self.person()}", "likes": f"person = {self.person(whole=True)}",
                                                                                "liked": f"post = {self.id_of('Post')}"}[base])
        small = f"{base}{self.where(what, likely=0.3, extra=extra)}"
        asked = self.pick(f"exists({small})", f"count({small})", f"list(id from {small} order by id)", f"exists({small})")
        if self.chance(0.3):
            return f"select id as i from {table} where {self.wheres(asked if 'exists' in asked else f'exists({small})', likely=0.3, extra=[lambda: 'id is not null'])}{self.tail('id')}"
        return f"select id as i, {asked} as c from {table}{self.tail('id', likely=0.4)}"

    def beside(self):
        """Several small tables for each row. They look in a whole table, so each can start from another one, and none of them can disturb the rest."""
        def one(name):
            table, value, number, path = self.pick(("Post", "kind", "at", "author"), ("Post", "kind", "score", "about"), ("Post", "author.name", "at", "author"), ("Liked", "person.name", "m", "person"),
                                                   ("Liked", "post.kind", "m", "post.author"), ("Person", "name", "n", "boss"))
            tests = [f"{path}.name = {self.pick(repr('ann'), repr('bob'), repr('p3'))}", f"{path}.boss = {self.person('p.boss', whole=True)}", f"exists({self.linked(path, 'p')})", f"{path}.id = {self.person('p')}",
                     f"exists({path}.posts where at < {self.pick(2, 5)})"]
            where = self.where(self.rng.choice(tests), likely=0.4, extra=[lambda: f"{name}.{number} {self.pick('<', '>=')} p.n", lambda: self.simple(f"{name}.{number}"), lambda: self.risky(f"{name}.{number}")])
            order = self.tail(number, value, "id", likely=0.9)
            source = f"{table} as {name}{where}"
            return self.pick(f"list({value} from {source}{order})", f"list({number}, {value} from {source}{order})", f"list(distinct {value} from {source} order by {value})", f"count({source})",
                             f"exists({source})", f"max({value} from {source})", f"sum({number} from {source})")
        columns = ", ".join(f"{one(f's{k}')} as c{k}" for k in range(self.pick(2, 2, 3)))
        return f"select p.id as i, {columns} from Person as p{self.where(likely=0.5, extra=[lambda: self.simple('p.n')])}{self.tail('p.id', likely=0.6)}"

    def through(self):
        """Rows picked out by what a reference leads to."""
        table, path, extra, columns = self.pick(
            ("Post", self.pick("author", "about", "author.boss"), [lambda: self.simple("score"), lambda: self.risky("score"), lambda: "kind = 'x'", self.matching], "at"),
            ("Liked", self.pick("person", "post.author", "post"), [lambda: self.simple("m"), lambda: self.risky("m")], "m"),
            ("Link", self.pick("by") if self.both else self.pick("a", "b", "by"), [lambda: self.simple("w")], "w"), ("Person", "boss", [lambda: self.simple("n"), lambda: self.risky("n")], "n"))
        if path == "post":
            tests = [f"post.at = {self.pick(1, 2, 3)}", f"post.author = {self.person(whole=True)}", f"post.kind = 'x'", f"post.id = {self.id_of('Post')}", "post.score is null"]
        else:
            tests = [self.matching(f"{path}.name"), f"{path}.name = {self.pick(repr('ann'), repr('bob'), repr('p4'))}", f"{path}.n = {self.pick(0, 1, 2)}", f"{path}.boss = {self.person(whole=True)}", f"{path}.id = {self.person()}",
                     f"exists({self.linked(path)})", f"not exists({self.linked(path)})", f"not {path}.n = {self.pick(0, 1)}", f"{path}.n is null", f"exists({path}.staff where id = {self.person()})", f"exists({path}.posts where id = {self.id_of('Post')})"]
        where = self.wheres(self.rng.choice(tests), self.rng.choice(tests) if self.chance(0.25) else "", likely=0.35, extra=[*extra, lambda: self.risky(f"{path}.n" if path != "post" else "post.at")])
        order = self.tail(columns, "id")
        return self.pick(f"select id as i, {columns} from {table} where {where}{order}", f"select count(*) as n from {table} where {where}", f"select sum({columns}) as s, count(*) as n from {table} where {where}",
                         f"update {table} set {columns} = 4 where {where}; select id as i, {columns} from {table}")

    def total(self, name):
        """A total of one field."""
        if name == "data":
            return "count(data)"
        ways = [f"count(distinct {name})"]
        if name not in ("maker", "about"):
            ways += [f"count({name})", f"min({name})", f"max({name})"]
        if name in NUMBERS or name == "extra":
            ways += [f"sum({name})", f"sum({name})", f"avg({name})"]
        return self.rng.choice(ways)

    def grouped(self):
        """Groups and totals of plain fields, sometimes beside something that has to be worked out."""
        fields = [*GOODS, "maker", "about"]
        before = []
        if self.chance(0.25):       # Rows that this request has changed, or that are older than a field.
            before = self.rng.sample(["update Goods set size = 4, kind = 'ab' where flag", "delete from Goods where size = 1", f"insert into Goods set id = '{row_id(9_100)}', kind = 'a', size = 2, price = 1.5",
                                      "update Goods set maker = null where size is null"], self.pick(1, 2))
            if self.chance(0.5):
                before = [f"alter table Goods add column extra {self.pick('int default 3', 'int optional', 'int optional default 1')}", f"insert into Goods set id = '{row_id(9_101)}', kind = 'b', extra = 1", *before]
                fields += ["extra"] * 4
        keys = self.rng.sample([x for x in dict.fromkeys(fields) if x != "data"], self.pick(0, 1, 1, 1, 2, 2, 3))
        if "extra" in fields and "extra" not in keys and self.chance(0.6):
            keys.append("extra")
        if keys and self.chance(0.2):
            keys.append(self.pick("size + 1", "maker.name", "size is null", "6 / size", "kind < 'b'", keys[0]))
        totals = [self.total(self.rng.choice(fields)) for _ in range(self.pick(1, 2, 3, 4))]
        if self.chance(0.5):
            totals.append("count(*)")
        if self.chance(0.3):
            totals.append(self.pick("sum(size * 2)", "sum(price * size)", "sum(6 / size)", "max(size + 1)", "count(distinct maker.name)", "sum(all maker.n)", "count(distinct kind < 'b')"))
        self.rng.shuffle(totals)
        columns = [f"{k}.id" if k in ("maker", "about") else k for k in keys if self.chance(0.9)] + totals
        extra = [lambda: self.simple("size"), lambda: self.risky("size"), lambda: "flag", lambda: "kind != ''", lambda: "maker.n > 0", lambda: "rate >= 0.5"]
        having = ""
        if keys and self.chance(0.3):
            having = " having " + self.wheres(self.pick("count(*) > 1", "max(size) > 0", "count(distinct kind) = 1", "sum(size) > 0 or count(*) > 0", "count(*) > 0 or sum(6 / size) > 0"))
        order = [f"c{i}" for i, c in enumerate(columns) if not c.startswith("about")]
        text = (f"select {', '.join(f'{c} as c{i}' for i, c in enumerate(columns))} from Goods{self.where(extra=extra)}"
                + (f" group by {', '.join(keys)}" if keys else "") + having + (self.tail(*order, likely=0.5) if keys else ""))
        return "; ".join([*before, text])

    def found_groups(self):
        """Groups and totals of the posts that a search finds, sometimes with what the search says about each of them."""
        said = self.measured()
        keys = self.rng.sample(["kind", "at", "score", "body", "about"], self.pick(0, 1, 1, 2))
        if self.chance(0.2):
            keys.append(self.pick(self.matching(), said))
        totals = self.rng.sample(["count(*)", "sum(at)", "max(body)", "min(score)", "count(near)", "count(distinct kind)", f"max({said})", f"count(distinct {said})"], self.pick(1, 2, 3))
        columns = [f"{k}.id" if k == "about" else k for k in keys] + totals
        where = self.where(self.pick(self.matching(), self.matching(), f"{said} > {self.pick('0', '0.3', '1.2')}", ""), extra=[self.matching, lambda: self.simple("at"), lambda: self.risky("score")])
        order = [f"c{i}" for i, c in enumerate(columns) if not c.startswith("about")]
        return (f"select {', '.join(f'{c} as c{i}' for i, c in enumerate(columns))} from Post{where}"
                + (f" group by {', '.join(keys)}{self.tail(*order, likely=0.5)}" if keys else ""))

    def afterwards(self):
        """Something that reads what earlier steps of the same request did, before they've been made good."""
        gone = self.id_of("Person")
        news = [row_id(9_000 + i) for i in range(3)]
        someone = self.id_of("Person")
        breaks = self.pick(
            (f"insert into Link set id = '{news[0]}', a = {someone}, b = {gone}, w = 1; insert into Link set id = '{news[1]}', a = {gone}, b = {someone}, w = 2",
             f"delete from Link where id = '{news[1]}'"),
            (f"delete from Person where id = {gone}", ""),
            (f"delete from Link where {'by' if self.both else 'a'} = {gone}; update Post set at = 7 where author = {gone}", ""),
            (f"insert into Person set id = '{news[2]}', name = 'new'; insert into Link set id = '{news[0]}', a = '{news[2]}', b = {someone}, w = 1", ""),
            (f"insert into Link set id = '{news[0]}', a = '{news[2]}', b = {someone}, w = 1", f"insert into Person set id = '{news[2]}', name = 'late'"),
            (f"update Post set author = {gone}, at = 5 where at < 3", ""))
        looks = self.pick(f"update Person set n = count({self.linked('')}) where true",
                          f"update Person set n = 9 where exists({self.linked('')})", f"update Post set score = 8 where exists({self.linked('author')})", "update Person set n = count(posts where at > 4) where true")
        seen = self.pick("select id as i, n from Person", "select id as i, score, at from Post", self.of_friends(), self.feed(), self.joined())
        return "; ".join(x for x in (breaks[0], looks, breaks[1], seen) if x)

    def several(self):
        """Several changes, with something between them that a shortcut is for. Now and then one leaves a reference to a missing row, and a later step
        may put that right. If none does, every step has to find the same rows as it would by itself."""
        new = [row_id(9_000 + i) for i in range(3)]
        added, wanted, gone, n = set(), set(), [], 9_100
        trouble = self.pick(0, 0, 0.1, 0.25)         # how often a step points at someone who isn't there

        def who():
            if self.chance(trouble) or not self.people:
                id = self.pick(*new, *gone)
                wanted.add(id)
                return f"'{id}'"
            return f"'{self.pick(*sorted(added))}'" if added and self.chance(0.3) else self.pick(f"'{self.pick(*self.people)}'", f"'{self.pick(*self.people)}'", self.param(self.pick(*self.people)))

        def fresh():
            nonlocal n
            n += 1
            return row_id(n)

        def add_person():
            left = [x for x in new if x not in added and x not in gone]      # An ID can't be used again, even once its row is gone.
            if not left:
                return add_post()
            id = self.pick(*left)
            boss = self.pick("", f", boss = '{id}'", f", boss = {who()}", f", boss = {who()}")
            added.add(id)
            return f"insert into Person set id = '{id}', name = {self.pick(repr('ann'), repr('p3'), repr('new'))}, n = {self.pick(1, 2, 3)}{boss}"

        def add_post():
            return f"insert into Post set id = '{fresh()}', author = {who()}, at = {self.pick(1, 2, 3, 99)}, kind = 'x'{self.body}{self.pick('', f', about = {who()}')}"

        def delete_person():
            id = self.pick(*(self.people or new), *sorted(added))      # Python orders a set differently each time it runs.
            gone.append(id)
            added.discard(id)
            return f"delete from Person where id = '{id}'"

        def structure():
            return self.pick(f"create table Extra{fresh()[-4:]} (person references Person optional)", f"create index on Post ({self.pick('kind', 'score', 'at, kind')})")

        def change():
            make = self.pick(add_person, add_post, add_post, lambda: f"insert into Link set id = '{fresh()}', a = {who()}, b = {who()}, w = {self.pick(1, 2)}",
                             lambda: f"insert into Liked set id = '{fresh()}', post = {self.id_of('Post')}, person = {who()}, m = 2",
                             lambda: f"update Post set author = {who()} where at < {self.pick(1, 3, 9)}", lambda: f"update Post set about = {who()} where {self.simple('score')}",
                             lambda: f"update Person set boss = {self.pick(who(), who(), 'boss.boss')} where {self.simple('n')}", lambda: f"update Link set b = {who()} where a = {self.person(whole=True)}" if not self.both else
                             f"update Link set b = {who()} where w = {self.pick(1, 2)}", lambda: f"update Person set n = 2 where name = 'ann'", lambda: f"delete from Liked where m = {self.pick(1, 2, 3)}",
                             lambda: f"delete from Link where w = {self.pick(1, 2)}", lambda: f"delete from Post where at = {self.pick(1, 2, 3)}", *([delete_person] if self.chance(max(trouble, 0.1) * 2) else []),
                             *([structure] if self.chance(0.2) else []))
            return make()

        def look():
            how = self.pick(self.of_friends, self.joined, self.reaching, self.feed, self.feed, self.newest, self.newest, self.through, self.through, self.lists, self.beside, self.busy_change, self.busy_change, self.page, self.page)
            return how()
        steps = []
        for _ in range(self.pick(1, 1, 2, 2, 3)):
            steps += [change() for _ in range(self.pick(1, 1, 2))]
            if self.chance(0.6):
                steps.append(look())
        # Most requests that leave something pointing at a missing row are refused at the end, and then there's little to compare.
        if self.chance(0.7):
            other = f"'{self.people[-1]}'" if self.people else f"'{new[0]}'"
            for id in sorted(wanted - added):
                if id not in gone and id not in self.people:
                    steps.append(f"insert into Person set id = '{id}', name = 'late', n = 1")
            for id in gone if self.chance(0.6) else []:
                steps += [f"update {name} set {to} = {other} where {to} = '{id}'" for name, to in (("Post", "author"), ("Post", "about"), ("Person", "boss"), ("Liked", "person"), ("Link", "a"), ("Link", "b"), ("Link", "by"))]
        steps.append(look())
        return "; ".join(steps)

    def mended(self):
        """Breaks a rule that only has to hold at the end of a request, and mends it before that. Unique rules and references are the only two.
        What the steps in between read is saved in rows, or nobody would see it."""
        n, late = 9_200, row_id(9_100)

        def fresh():
            nonlocal n
            n += 1
            return row_id(n)

        def someone():
            return f"'{self.pick(*self.people)}'" if self.people else f"'{late}'"

        def twice(table, change):
            """Rows that clash, or would if the table had the rule."""
            return [change], [f"delete from {table} where true"]

        def same_pair():
            a, b = someone(), someone()
            pairs = [(a, b) if self.chance(0.7) else (b, a) for _ in range(self.pick(2, 3, 5))]
            return ([f"insert into Link set id = '{fresh()}', a = {x}, b = {y}, w = 7" for x, y in pairs],
                    ["delete from Link where w = 7"])

        def same_name():
            back = [f"update Person set name = 'q{i}' where id = '{id}'" for i, id in enumerate(self.people)]
            return [f"update Person set name = {self.pick(repr('ann'), repr('p3'))} where {self.pick('true', self.simple('n'))}"], back

        def not_yet():
            ways = [f"insert into Post set id = '{fresh()}', author = '{late}', at = {self.pick(1, 99)}, kind = 'x'{self.body}", f"update Post set {self.pick('author', 'about')} = '{late}' where {self.simple('at')}",
                    f"update Person set boss = '{late}' where {self.pick('true', self.simple('n'))}", f"update Link set {self.pick('a', 'b', 'by')} = '{late}' where {self.simple('w')}",
                    f"insert into Link set id = '{fresh()}', a = {someone()}, b = '{late}', w = 1"]
            mend = [f"insert into Person set id = '{late}', name = 'late', n = 1, boss = {self.pick('null', someone())}"]
            return self.rng.sample(ways, self.pick(1, 1, 2)), mend + (["delete from Link where true"] if self.one_link else [])

        def let_go(id):
            other = f"'{self.people[-1]}'" if self.people else id
            own = [f"update {table} set {to} = {other} where {to} = {id}" for table, to in (("Post", "author"), ("Post", "about"), ("Person", "boss"), ("Link", "by"))]
            return own + ["delete from Link where true" if self.both else f"delete from Link where a = {id} or b = {id}", f"delete from Liked where person = {id}"]

        def gone():
            id = someone()
            return [f"delete from Person where id = {id}"], let_go(id)

        def gone_quietly():
            """Nothing points at the row by the time it goes, or next to nothing. Then something may point at it all the same."""
            id = someone()
            own = let_go(id)
            if self.chance(0.2):
                own.pop(self.rng.randrange(len(own)))
            again = self.pick("", "", f"update Post set {self.pick('author', 'about')} = {id} where {self.simple('at')}", f"insert into Post set id = '{fresh()}', author = {id}, at = 5, kind = 'x'{self.body}")
            return ["; ".join(own + [f"delete from Person where id = {id}"])] + [again] * bool(again), let_go(id) if again or self.chance(0.5) else []
        broken, mend = [], []
        for make in self.rng.sample([lambda: twice("Link", f"update Link set {self.pick('a', 'b')} = {someone()} where {self.pick('true', self.simple('w'))}"), same_pair, same_name, not_yet, gone, gone_quietly, gone_quietly,
                                     lambda: twice("Liked", f"update Liked set {self.pick('post = ' + self.id_of('Post'), 'person = ' + someone())} where true")], self.pick(1, 1, 2)):
            a, b = make()
            broken += a
            mend += b

        def read(k):
            """A number that depends on what's there at the time."""
            by = self.pick(f"exists({self.linked('author')})", f"author.name = {self.pick(repr('ann'), repr('bob'), repr('p3'))}", f"author.boss = {self.person(whole=True)}", f"author.n = {self.pick(0, 1, 2)}",
                           f"author = {self.pick(self.person(whole=True), repr(late))}", f"author.id = {self.person()}", f"exists(likes where person = {self.person(whole=True)})", f"about = {self.pick(someone(), repr(late))}")
            who = self.pick(f"exists({self.linked('p')})", f"boss.name = {self.pick(repr('ann'), repr('p3'))}", f"exists(p.posts where {self.simple('at')})", f"count({self.linked('p')}) > {self.pick(0, 1, 2)}",
                            f"name = {self.pick(repr('ann'), repr('p3'))}", f"exists(p.staff where {self.simple('n')})")
            more = self.pick("", "", f" and {self.simple('o.at')}")
            what = self.pick(f"count(Post as o where {by}{more})", f"max(at from Post as o where {by}{more})", f"sum(score from Post as o where {by}{more})", f"count(Person as p where {who})",
                             f"count(Liked as l where l.post.{self.pick('author.name = ' + repr('ann'), 'author = ' + someone())})", f"count(Link as l where l.{'by' if self.both else self.pick('a', 'b', 'by')} = {self.pick(someone(), repr(late))})",
                             f"one(Person where {'name = ' + repr('ann') if self.chance(0.2) else 'id = ' + someone()}).n")
            return f"insert into Seen set id = '{fresh()}', k = {k}, n = {what}"
        steps = list(broken)
        self.rng.shuffle(steps)
        reads = [read(k) for k in range(self.pick(1, 2, 3))]
        if self.chance(0.6):
            reads.append(f"update Person set n = count({self.linked('')}) where {self.pick('true', self.simple('n'), 'id = ' + someone(), 'boss.n < 3 and id = ' + someone())}")
        self.rng.shuffle(reads)
        # A read before the rule is broken, or between two breaks, can have its shortcuts.
        for x in reads:
            steps.insert(self.rng.randrange(1, len(steps) + 1) if self.chance(0.9) else 0, x)
        return "; ".join(steps + mend + [self.pick("select k, n from Seen order by k", "select k, n from Seen order by k", "select id as i, n from Person")])

    def busy_change(self):
        """A change that finds its rows through a reference."""
        by = self.pick(f"author.name = {self.pick(repr('ann'), repr('p3'), repr('new'))}", f"exists({self.linked('author', 'about')})", f"author.boss = {self.person(whole=True)}", f"author.n = {self.pick(1, 2)}")
        values = self.pick("score = 3", "score = author.n", "about = author.boss", "score = count(author.posts)", "about = author")
        return self.pick(f"update Post set {values} where {by}", f"update Post set {values} where {by}", f"delete from Post where {by}",
                         f"delete from Liked where post.author.name = {self.pick(repr('ann'), repr('p3'))}")

    def deleted(self):
        """Deletes some rows in one of many ways, and goes on to use the same IDs. Until the request ends, other rows can still point at them."""
        table, uses = self.pick(
            ("Person", [("Post", "author"), ("Post", "author"), ("Post", "about"), ("Link", "a"), ("Link", "b"), ("Link", "by"), ("Person", "boss"), ("Liked", "person")]),
            ("Post", [("Liked", "post")]))
        gone = self.rng.choice(self.rows[table])["id"] if self.rows[table] else row_id(9_999)
        other = self.rng.choice(self.rows[table])["id"] if self.rows[table] else row_id(9_999)
        gone, other = f"'{gone}'", f"'{other}'"
        field = {"Post": "score", "Link": "w", "Person": "n", "Liked": "m"}
        smalls = {"Person": [("posts", "Post", "author"), ("staff", "Person", "boss"), ("liked", "Liked", "person")], "Post": [("likes", "Liked", "post")]}[table]
        small, inner, back = self.rng.choice(smalls)
        beside = [x["id"] for x in self.rows[inner] if x[back] and f"'{x[back]}'" == gone]
        ways = [f"id = {gone}", f"id = {gone} or id = {other}", self.simple("n" if table == "Person" else "score")]
        if beside:
            ways += [f"exists({small} where id = '{self.rng.choice(beside)}')"] * 3
        if table == "Person":
            ways += [f"exists({self.linked('')})", f"name = {self.pick(repr('ann'), repr('bob'), repr('p2'))}"]
        steps = [f"delete from {table} where {self.rng.choice(ways)}"]
        if self.chance(0.04):
            steps.append(f"insert into Person set id = {gone}, name = 'again'" if table == "Person" else f"insert into Post set id = {gone}, author = {self.id_of('Person')}, at = 1, kind = 'x'{self.body}")

        def follow(name, to):
            where = f"{to} = {gone}"
            if self.chance(0.2):
                where = self.wheres(where, likely=0.5, extra=[lambda: self.simple(field[name])])
            return self.pick(f"update {name} set {field[name]} = 4 where {where}", f"update {name} set {to} = {other} where {where}", f"delete from {name} where {where}",
                             f"update {name} set {field[name]} = 4 where {where}")
        for name, to in self.rng.sample(uses, min(len(uses), self.pick(1, 1, 2, 3))):
            steps.append(follow(name, to))
        # Most requests that leave something pointing at a row that's gone are refused, and then there's little to compare.
        if self.chance(0.75):
            for name, to in dict.fromkeys(uses):
                steps.append(self.pick(f"update {name} set {to} = {other} where true", f"update {name} set {to} = {other} where true", f"delete from {name} where true"))
        name, to = self.rng.choice(uses)
        steps.append(self.pick(f"select id as i, {field[name]} as x, {to}.id as t from {name}", f"select count(*) as n from {name} where {to} = {gone}", self.joined()))
        return "; ".join(steps)


def write(tree):
    """`generate.write`, which can't write a field that's added to a table."""
    if isinstance(tree, Alter):
        return f"alter table {tree.table} " + ", ".join(f"{e.what} {generate.write(e.value)}" for e in tree.edits)
    return generate.write(tree)


@dataclass(frozen=True)
class Asking(Case):
    @property
    def text(self):
        return ";\n".join(map(write, self.request))


SAID = ("columns", "rows", "changed")


def code_of(reply):
    return reply["error"].get("code") if isinstance(reply.get("error"), dict) else None


def without_indexes(case):
    """A text index stays, because nothing can be searched without one."""
    return replace(case, tables=tuple(x for x in case.tables if not isinstance(x, t.CreateIndex) or x.text))


def with_fitting_indexes(case):
    """While a case is made smaller, a table or a field can go before its indexes do."""
    fields = {x.table: {f.name for f in x.fields} for x in case.tables if isinstance(x, t.Create)}
    return replace(case, tables=tuple(x for x in case.tables if not isinstance(x, t.CreateIndex) or {f.split()[0] for f in x.fields} <= fields.get(x.table, set())))


# What has to be in a request before it can be refused for each reason that depends on the rows. `any-one-error` in
# `conformance/readings.md` lets a request that breaks two rules be refused for either, but not for one that it couldn't break.
COULD_BE = {
    "not_one": r"\bone\b",
    "divide_by_zero": r"[/%]",
    "inexact": r"[/*]|\bavg\b|\bsum\b",
    "underflow": r"[*/]|\b(sum|avg)\b",
    "number_overflow": r"[-+*/%]|\b(sum|avg|cheapest)\b",
    "missing_row": r"\bdelete\b|\binsert\b|\bupdate\b",
    "delete_blocked": r"\bdelete\b",
    "unique_clash": r"\b(insert|update)\b",
    "check_failed": r"\b(insert|update)\b",
    "needs_value": r"\b(insert|update|delete)\b",
    "id_taken": r"\binsert\b",
}


def could_be(code, text):
    words = re.sub(r"'(?:[^']|'')*'", "''", text)
    return code in COULD_BE and re.search(COULD_BE[code], words) is not None


def only_reads(case):
    return all(isinstance(s, t.Select) for s in case.request)


def by_measure(case):
    """Whether a request puts rows in order of a score or a distance. Then `hemolith/run` settles every tie by age, `distinct` included, so
    its answers are the same to the letter. `conformance/search.md` promises less than that, and so does the reference."""
    def measures(tree, headings):
        return any(isinstance(x, t.Call) and x.name in ("score", "distance") or isinstance(x, t.Name) and headings.get(x.name) for x in generate.nodes(tree))

    def is_one(s):
        if not isinstance(s, t.Select) or s.source.kind != "table" or s.group or any(isinstance(x, t.Call) and x.name in ("count", "sum", "min", "max", "avg") for x in generate.nodes(s)):
            return False
        return any(measures(key, {c.heading: measures(c.value, {}) for c in s.columns}) for key, _ in s.order)
    return only_reads(case) and all(is_one(s) for s in case.request)


class Kept:
    """A program that isn't given the same rows again after a request that only reads. Before it gets other rows, it has to show that
    none of those reads changed anything."""

    def __init__(self, program):
        self.program, self.schema, self.rows, self.held, self.reads, self.last = program, None, None, None, False, {}

    def open(self, schema, rows):
        if rows is self.rows and schema == self.schema:
            return None
        self.confirm()
        self.rows = self.held = None
        refused = self.program.open(schema, rows)
        if not refused:
            self.schema, self.rows = schema, rows
        return refused

    def confirm(self):
        """The rows are looked at after the first read. This looks again, after the last one."""
        held, self.held = self.held, None
        if held is not None and self.program.dump() != held:
            self.rows = None
            raise Different("One of the last few requests changed something, and all of them only read.")

    def ask(self, text, params):
        try:
            if not self.reads:
                self.confirm()
            self.last = self.program.ask(text, params)
            return self.last
        except Trouble:
            self.rows = self.held = None
            raise

    def dump(self):
        if not self.reads:
            self.rows = self.held = None
            return self.program.dump()
        if self.held is None:
            self.held = self.program.dump()
        return self.held

    def close(self):
        self.program.close()


class Two(Checks):
    """Asks Hemolith with shortcuts, without them, giving up on them and sticking to them, and compares each with the reference."""

    def __init__(self, program, codes, sql=None):
        super().__init__(program, codes=codes)
        self.plain = Checks(f"{program} --no-shortcuts", codes=codes)
        self.wary = Checks(f"{program} --wary", codes=codes)
        self.stubborn = Checks(f"{program} --stubborn", codes=codes)
        self.ways = {"With shortcuts": self, "Without shortcuts": self.plain, "Giving up on shortcuts": self.wary, "Sticking to shortcuts": self.stubborn}
        for checks in self.ways.values():
            checks.program = Kept(checks.program)
        self.reference = (None, None, None)
        self.troubles = []
        self.sql = Checks(sql) if sql else None

    def close(self):
        super().close()
        if self.sql:
            self.sql.close()
        self.plain.close()
        self.wary.close()
        self.stubborn.close()

    def confirm(self):
        for checks in self.ways.values():
            checks.program.confirm()

    def compare_one(self, how, checks, case, asked):
        """Compares one of the ways with the reference. If it's refused for another reason, that has to be one it could have."""
        try:
            found = checks.compare_program(case, asked)
        except Different as error:
            raise Different(f"{how}: {error}") from None
        if found.startswith("refused for another reason"):
            code = code_of(checks.program.last)
            if not any(could_be(x, case.text) for x in self.codes.meanings(code)):
                raise Different(f"{how}: the reference gives {asked.code}, and nothing in the request could give {code}.")
        return found

    def ask(self, case, text=None, rows=None, evaluator=generate.Near, steps=40_000):
        """The reference has no use for an index, and can't read one that goes backwards. It gets more room than usual."""
        plain = without_indexes(case)
        rows = rows or plain.rows
        if self.reference[0] is not rows or self.reference[1] != plain.schema:
            db = Database()
            db.open(plain.schema, rows)
            self.reference = (rows, plain.schema, (db, db.state, db.dump()))
        db, state, before = self.reference[2]
        db.state = state        # It makes a copy before it changes anything.
        db.evaluator, db.most_work = evaluator, steps
        try:
            answer, changed = db.ask(text or plain.text, plain.params)
        except Refused as error:
            return Asked(error.code, dump=before, blockers=error.blockers)
        return Asked(None, answer, changed, before if only_reads(case) else db.dump())

    def quickly(self, case):
        """Asks Hemolith all four ways, and only asks the reference if they don't say exactly the same."""
        said = []
        for checks in self.ways.values():
            checks.program.reads = only_reads(case)
            try:
                if checks.program.open(case.schema, case.rows):
                    return self.check(case)
                reply = checks.program.ask(case.text, case.params)
                said.append((([reply.get(k) for k in SAID], code_of(reply)), checks.program.dump()))
            except Trouble as error:
                self.troubles.append(str(error).splitlines()[0])
                return self.check(case)
        if any(what != said[0] for what in said):
            return self.check(case)
        return "same, refused" if said[0][0][1] else "same"

    def agree(self, case):
        """Compares the four ways with each other, for when the reference can't say what's right."""
        codes, saved, rows = {}, {}, {}
        for how, checks in self.ways.items():
            if checks.program.open(case.schema, case.rows):
                return
            reply = checks.program.ask(case.text, case.params)
            codes[how], saved[how] = code_of(reply), checks.program.dump()
            rows[how] = sorted(json.dumps(x, sort_keys=True) for x in reply.get("rows") or [])
        # Which refusal comes first can depend on the order it reads rows in, but not whether there is one.
        if len({code is None for code in codes.values()}) > 1:
            raise Different(f"They don't agree, and it's too much for the reference. {codes}")
        if any(x != saved["With shortcuts"] for x in saved.values()):
            raise Different("They don't agree about what to save, and it's too much for the reference.")
        # Which rows come within a limit, and the order of a list, can be up to the program.
        if not any(word in case.text for word in ("limit", "list(")) and None in codes.values() and any(x != rows["With shortcuts"] for x in rows.values()):
            raise Different("They don't agree about the rows, and it's too much for the reference.")

    def check(self, case):
        case = with_fitting_indexes(case)
        asked = self.ask(case)
        for checks in self.ways.values():
            checks.program.reads = only_reads(case)
        if asked.code == "work_limit":
            self.agree(case)
            return "too much for the reference"
        found = {how: self.compare_one(how, checks, case, asked) for how, checks in self.ways.items()}
        # A request can break two rules at once, and which one it meets first depends on the order it reads rows in. Either will do, as
        # `any-one-error` in `conformance/readings.md` says. Each has already been held against the reference.
        if len({"refused" if x.startswith("refused") else x for x in found.values()}) > 1:
            raise Different("They don't agree. " + ". ".join(f"{how}: {what}" for how, what in found.items()))
        if asked.answer and by_measure(case):
            exact = {how: [checks.program.ask(case.text, case.params).get(k) for k in SAID] for how, checks in self.ways.items()}
            if any(x != exact["With shortcuts"] for x in exact.values()):
                raise Different("Every tie should be settled the same way. " + ". ".join(f"{how}: {what}" for how, what in exact.items()))
        return found["With shortcuts"]

    def check_sql(self, case):
        """Whether SQL gives the same answer as the reference, which Hemolith has already been held against."""
        plain = without_indexes(case)
        return self.sql.compare_sql(plain, self.ask(plain))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("program")
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--codes", default=str(HERE.parents[2] / "conform" / "codes.json"))
    parser.add_argument("--stop-after", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=0, help="start no more requests after this long")
    parser.add_argument("--quick", action="store_true", help="only ask the reference when Hemolith's four answers aren't exactly the same")
    parser.add_argument("--only", metavar="SHAPE", choices=sorted(set(SHAPES)), help="only make this shape of request, such as grouped")
    parser.add_argument("--sql", choices=("sqlite", "postgres"), help="hold the answers of grouped requests against this too")
    parser.add_argument("--show", type=int, default=0, help="print this many requests, and ask nothing")
    options = parser.parse_args()
    shapes = Shapes(options.seed, options.only)
    if options.show:
        for n in range(options.show):
            if n % 10 == 0:
                shapes.data()
            print("; ".join(write(s) for s in shapes.request()))
        return 0
    checks = Two(options.program, Codes.read(options.codes), options.sql)
    by_sql = collections.Counter()
    outcomes, codes, filled, found = collections.Counter(), collections.Counter(), 0, 0
    began = time.time()
    try:
        for n in range(options.count):
            if options.seconds and time.time() - began > options.seconds:
                break
            if n % 10 == 0:
                tables, rows = shapes.data()
            case = Asking(tables, rows, shapes.request(), dict(shapes.params))
            try:
                outcome = checks.quickly(case) if options.quick else checks.check(case)
                outcomes[outcome] += 1
                if options.sql and len(case.request) == 1 and "from Goods" in case.text and outcome != "too much for the reference":
                    by_sql[checks.check_sql(case)] += 1
                asked = checks.ask(case) if n % 10 == 0 else None
                if asked:
                    codes[asked.code] += 1
                    filled += bool(asked.answer and asked.answer.rows.groups)
            except Different as error:
                found += 1
                outcomes["differed"] += 1
                print(f"First: {error}\n{case.text}\n{json.dumps(case.params)}")
                try:
                    case, why = shrink(case, checks)
                except Exception as trouble:
                    why = f"{error} (and making it smaller broke: {trouble!r})"
                indexes = [generate.write(x) for x in with_fitting_indexes(case).tables if isinstance(x, t.CreateIndex)]
                print(as_question(without_indexes(case), why or str(error), options.seed), "\n# Indexes:", "; ".join(indexes) or "none", "\n", flush=True)
                if found >= options.stop_after:
                    break
        try:
            checks.confirm()
        except Different as error:
            found += 1
            print(f"First: {error}")
    finally:
        checks.close()
    print(f"{outcomes.total()} requests in {time.time() - began:.0f} s: {dict(outcomes)}")
    if by_sql:
        print(f"{by_sql.total()} of them went to {options.sql}: {dict(by_sql)}")
    if checks.troubles:
        print(f"{len(checks.troubles)} were asked twice, because the program broke the first time: {collections.Counter(checks.troubles)}")
    print(f"Of every tenth one, {filled} gave rows. Refusals: {dict(codes)}")
    return 1 if found or checks.troubles else 0


if __name__ == "__main__":
    sys.exit(main())
