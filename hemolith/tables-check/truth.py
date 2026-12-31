"""What a right answer is, according to SQLite.

Each Hemolith table is a SQLite table with the row's number, its ID and its fields. A reference is one column for each table it can
point to, and each column is a real foreign key, `deferrable initially deferred`. So SQLite itself cascades, clears and refuses.

SQLite does two things differently, and those are worked out with queries: it looks at unique rules straight away, and it doesn't say
which rows are in the way. Every such query is held against what SQLite then really does, so a mistake in one shows up here.

Values are text in the form `wire.blood` describes, or None.
"""
import sqlite3
import struct
import uuid

LONGEST_KEY = 1024


class TruthIsWrong(Exception):
    """Two ways of working out the same answer differ, so the mistake is in here."""


def raw_id(text):
    return uuid.UUID(text).bytes


def id_text(raw):
    return str(uuid.UUID(bytes=raw))


def to_sql(f, value):
    """A value of anything but a reference, in a form that SQLite sorts the way Hemolith should."""
    if value is None:
        return None
    match f.kind:
        case "text" | "json":
            return value
        case "boolean":
            return int(value == "true")
        case "bytes":
            return bytes.fromhex(value)
        case "enum":
            return f.list.index(value)
        case "decimal":
            # Up to 29 digits, which is more than a whole number in SQLite holds. As text of one length they sort the same.
            whole, _, part = value.partition(".")
            return f"{int(whole + part) + 10**30:031}"
        case "float":
            return struct.unpack(">d", int(value).to_bytes(8, "big"))[0]
    return int(value)


def from_sql(f, value):
    if value is None:
        return None
    match f.kind:
        case "text" | "json":
            return value
        case "boolean":
            return "true" if value else "false"
        case "bytes":
            return value.hex()
        case "enum":
            return f.list[value]
        case "decimal":
            value = int(value) - 10**30
            digits = str(abs(value)).rjust(f.places + 1, "0")
            return ("-" if value < 0 else "") + (f"{digits[:-f.places]}.{digits[-f.places:]}" if f.places else digits)
        case "float":
            return str(int.from_bytes(struct.pack(">d", value), "big"))
    return str(value)


def part_length(f, value):
    """How many bytes a field takes in a key, from the table at the top of `hemolith/value/key.blood`."""
    if value is None:
        return 1
    match f.kind:
        case "text" | "bytes":
            raw = value.encode() if f.kind == "text" else bytes.fromhex(value)
            return 1 + len(raw) + raw.count(0) + 2
        case "boolean":
            return 2
        case "enum":
            return 3
        case "date":
            return 5
        case "time":
            return 6
        case "references":
            return 17 if len(f.list) == 1 else 21
        case "decimal":
            digits = value.lstrip("-").replace(".", "")
            if not digits.strip("0"):
                return 2
            places = len(value.partition(".")[2])
            digits += "0" * (places % 2)
            pairs = str(int(digits)).rjust(len(digits) + 1, "0")
            pairs = pairs if len(pairs) % 2 == 0 else "0" + pairs
            found = [pairs[i:i + 2] for i in range(0, len(pairs), 2)]
            while found[0] == "00":
                found.pop(0)
            while found[-1] == "00":
                found.pop()
            return 2 + len(found)
    return 9


def quote(names):
    return ", ".join(names)


class Truth:
    def __init__(self, shape):
        self.shape = shape
        self.db = self.make(shape)
        self.used = {}              # table number: every ID that a finished request used
        self.highest = {}           # table number: the highest row number that a finished request used
        self.old = None
        self.request = None

    # Tables

    @staticmethod
    def make(shape):
        db = sqlite3.connect(":memory:", isolation_level=None, cached_statements=1000)
        db.execute("pragma foreign_keys = on")
        for t in shape.tables:
            columns = ["number integer primary key", "id blob not null unique"]
            for f in t.fields:
                for column, target in Truth.columns(shape, f):
                    rule = f" references t{target.number} (id) on delete {(f.on_delete or 'restrict').replace('restrict', 'no action')} " \
                           "deferrable initially deferred" if target else ""
                    columns.append(column + rule)
            db.execute(f"create table t{t.number} ({', '.join(columns)})")
            for f in t.fields:
                if f.points:
                    for column, _ in Truth.columns(shape, f):
                        db.execute(f"create index i{t.number}_{column} on t{t.number} ({column})")
        db.execute("create temp table gone (t integer, id blob, number integer, primary key (t, id))")
        return db

    @staticmethod
    def columns(shape, f):
        """The columns of a field, each with the table it points to if it's a reference."""
        if not f.points:
            return [(f"f{f.slot}", None)]
        targets = [shape.table(name) for name in f.list]
        return [(f"f{f.slot}_{t.number}", t) for t in targets]

    def order(self, t, f):
        """What to sort by for one field, so that the order is the one keys have."""
        columns = self.columns(self.shape, f)
        if len(columns) == 1:
            return [columns[0][0]]
        which = " ".join(f"when {c} is not null then {target.number}" for c, target in columns)
        return [f"case {which} end", f"coalesce({quote(c for c, _ in columns)})"]

    def encode(self, t, values):
        found = {}
        for f in t.fields:
            value = values[f.name]
            for column, target in self.columns(self.shape, f):
                if target is None:
                    found[column] = to_sql(f, value)
                else:
                    number, _, id = (value or "/").partition("/")
                    found[column] = raw_id(id) if number == str(target.number) else None
        return found

    def decode(self, t, row):
        """`row` has the number, the ID and then every column."""
        values, at = {}, 2
        for f in t.fields:
            values[f.name] = None
            for _, target in self.columns(self.shape, f):
                if row[at] is not None:
                    values[f.name] = f"{target.number}/{id_text(row[at])}" if target else from_sql(f, row[at])
                at += 1
        return values

    def rows(self, t):
        """Every row in order of number, as (number, ID, values)."""
        return [(r[0], id_text(r[1]), self.decode(t, r)) for r in self.db.execute(f"select * from t{t.number} order by number")]

    def row(self, t, number):
        found = self.db.execute(f"select * from t{t.number} where number = ?", (number,)).fetchone()
        return found and (found[0], id_text(found[1]), self.decode(t, found))

    def count(self, t):
        return self.db.execute(f"select count(*) from t{t.number}").fetchone()[0]

    # A request

    def begin(self):
        self.db.execute("begin")
        self.request = {"touched": {}, "gone": {}, "used": {}, "highest": {}, "moved": set(), "stirred": set()}

    def add(self, t, number, id, values):
        columns = self.encode(t, values)
        self.db.execute(f"insert into t{t.number} (number, id{''.join(', ' + c for c in columns)}) "
                        f"values (?, ?{', ?' * len(columns)})", (number, raw_id(id), *columns.values()))

    def insert(self, t, number, id, values):
        self.add(t, number, id, values)
        r = self.request
        r["touched"][t.number, number] = None
        r["stirred"].add((t.number, number))
        r["used"].setdefault(t.number, set()).add(id)
        r["highest"][t.number] = number
        for index in t.unique_numbers:
            r["moved"].add((t.number, number, index))

    def update(self, t, number, values):
        before = self.touch(t, number)
        columns = self.encode(t, values)
        self.db.execute(f"update t{t.number} set {', '.join(c + ' = ?' for c in columns)} where number = ?",
                        (*columns.values(), number))
        self.note_moves(t, number, before, values)

    def touch(self, t, number):
        """Notes what a row had before this request. Gives what it has now."""
        now = self.row(t, number)[2]
        self.request["touched"].setdefault((t.number, number), (t.name, now))
        return now

    def note_moves(self, t, number, before, after):
        if before != after:
            self.request["stirred"].add((t.number, number))
        for names, index in zip(t.uniques, t.unique_numbers):
            if self.whole_key(t, names, before) != self.whole_key(t, names, after):
                self.request["moved"].add((t.number, number, index))

    @staticmethod
    def whole_key(t, names, values):
        key = [values[n] for n in names]
        if t.either_way(names):
            x, y = sorted((names.index(t.ends["first"]), names.index(t.ends["second"])))
            key[x], key[y] = sorted((key[x], key[y]))
        return key

    def is_used(self, t, id):
        return id in self.used.get(t.number, ()) or id in self.request["used"].get(t.number, ())

    def last_number(self, t):
        return max(self.highest.get(t.number, 0), self.request["highest"].get(t.number, 0) if self.request else 0)

    def reach(self, t, numbers):
        """What a delete takes with it and what it clears, both as (table number, row number). It changes nothing."""
        db = self.db
        db.execute("delete from gone")
        marks = ", ".join(map(str, numbers)) or "null"
        steps = [f"select {c.number}, x.id, x.number from w join t{c.number} x on w.t = {target.number} and x.{column} = w.id"
                 for c, f in self.shape.references() if f.on_delete == "cascade"
                 for column, target in self.columns(self.shape, f)]
        db.execute(f"with recursive w (t, id, number) as (select {t.number}, id, number from t{t.number} where number in ({marks})"
                   + "".join(f" union {s}" for s in steps) + ") insert into gone select * from w")
        gone = db.execute("select t, number from gone order by t, number").fetchall()
        cleared = []
        for c in self.shape.tables:
            tests = [f"{column} in (select id from gone where t = {target.number})"
                     for f in c.fields if f.points and f.on_delete == "set null" for column, target in self.columns(self.shape, f)]
            if tests:
                cleared += [(c.number, n) for n, in db.execute(
                    f"select number from t{c.number} where ({' or '.join(tests)}) and id not in (select id from gone where t = {c.number}) "
                    "order by number")]
        return gone, sorted(cleared)

    def delete(self, t, numbers, gone, cleared):
        """Deletes, and lets SQLite do what the delete rules say. `gone` and `cleared` are from `reach`."""
        r, tables = self.request, {x.number: x for x in self.shape.tables}
        before = {spot: self.touch(tables[spot[0]], spot[1]) for spot in cleared}
        for number, id, row in self.db.execute("select t, id, number from gone").fetchall():
            self.touch(tables[number], row)
            r["gone"][number, row] = id_text(id)
        counts = {x.number: self.count(x) for x in self.shape.tables}
        self.db.execute(f"delete from t{t.number} where number in ({', '.join(map(str, numbers)) or 'null'})")
        for x in self.shape.tables:
            if self.count(x) != counts[x.number] - sum(1 for n, _ in gone if n == x.number):
                raise TruthIsWrong(f"SQLite deleted {counts[x.number] - self.count(x)} rows of {x.name}, and the query said otherwise")
        for spot in cleared:
            after = self.row(tables[spot[0]], spot[1])[2]
            if after == before[spot]:
                raise TruthIsWrong(f"SQLite cleared nothing in {spot}")
            self.note_moves(tables[spot[0]], spot[1], before[spot], after)

    def pointed_from(self):
        """The tables that still have a row pointing at something in `gone`, through a reference that refuses that. Ask right after the delete."""
        return [c.number for c in self.shape.tables if any(
            self.db.execute(f"select exists (select 1 from t{c.number} where {column} in (select id from gone where t = {target.number}))").fetchone()[0]
            for f in c.fields if f.points and (f.on_delete or "restrict") == "restrict" for column, target in self.columns(self.shape, f))]

    def restructure(self, shape, tables):
        """Moves to a new shape. `tables` has the rows of each table, by its number, in the form `rows` gives."""
        if self.old is None:
            self.old = self.db, self.shape
        self.shape, self.db = shape, self.make(shape)
        self.db.execute("begin")
        for t in shape.tables:
            for number, id, values in tables.get(t.number, ()):
                self.add(t, number, id, values)

    def undo(self):
        self.db.execute("rollback")
        if self.old:
            self.db, self.shape = self.old
            self.db.execute("rollback")
            self.old = None
        self.request = None

    def commit(self):
        """Makes the request real. SQLite has to agree that no reference is broken."""
        try:
            self.db.execute("commit")
        except sqlite3.IntegrityError as error:
            raise TruthIsWrong(f"nothing should have refused this, and SQLite says {error}") from None
        for name in ("used", "highest"):
            for number, found in self.request[name].items():
                if name == "used":
                    self.used.setdefault(number, set()).update(found)
                else:
                    self.highest[number] = found
        self.request = self.old = None

    # What finish should say

    def verdict(self):
        """None if the request can finish. Otherwise a list of the refusals that would be right."""
        clashes, blockers, missing = self.clashes(), self.blockers(), self.missing()
        broken = bool(self.db.execute("pragma foreign_key_check").fetchone())
        if broken != bool(blockers or missing):
            raise TruthIsWrong(f"SQLite says broken references: {broken}, and the queries found {blockers} and {missing}")
        if clashes:
            return clashes
        if blockers:
            return [{"code": "delete_blocked", "blockers": blockers}]
        return missing or None

    def here(self):
        """Rows that this request touched and that are still there, in order."""
        tables = {t.number: t for t in self.shape.tables}
        return [(tables[n], row) for n, row in sorted(self.request["touched"]) if n in tables and (n, row) not in self.request["gone"]]

    def groups(self, t, names):
        """Each set of rows that have the same whole key, as row numbers in order."""
        exprs, given = [], []
        for name in names:
            f = t.field(name)
            exprs.append(self.order(t, f))
            given += [f"{e} is not null" for e in self.order(t, f)]
        if t.either_way(names):
            x, y = sorted((names.index(t.ends["first"]), names.index(t.ends["second"])))
            (a,), (b,) = exprs[x], exprs[y]
            exprs[x], exprs[y] = [f"min({a}, {b})"], [f"max({a}, {b})"]
        by = quote(e for part in exprs for e in part)
        found = self.db.execute(f"select group_concat(number) from t{t.number} where {' and '.join(given)} group by {by} having count(*) > 1")
        return [sorted(map(int, numbers.split(","))) for numbers, in found]

    def clashes(self):
        """Every clash that `finish` can name. The rule is the first one in order of table, row, then rule.

        A request can leave several clashes, and "a row whose key changed" can be read a few ways, so this accepts the first clash
        among any of these:

        - every row the request touched
        - rows whose key changed at some point
        - rows whose key isn't what it was when the request began
        - rows where anything changed at some point
        - rows where anything isn't what it was when the request began

        That's all that's loose. The two rows named are always the lowest two with that key. A clash that isn't there, or one that's
        missed, still fails.
        """
        found = {}
        for t in self.shape.tables:
            for names, index in zip(t.uniques, t.unique_numbers):
                for numbers in self.groups(t, names):
                    for number in numbers:
                        found.setdefault((t.number, number), []).append((index, numbers[:2]))
        if not found:
            return []
        request, answers = self.request, []
        ways = [lambda t, n, i: True, lambda t, n, i: (t.number, n, i) in request["moved"], self.is_different,
                lambda t, n, i: (t.number, n) in request["stirred"], lambda t, n, i: self.is_different_row(t, n)]
        for counts in ways:
            for t, number in self.here():
                hits = [h for h in sorted(found.get((t.number, number), [])) if counts(t, number, h[0])]
                if hits:
                    index, pair = hits[0]
                    ids = [self.row(t, n)[1] for n in pair]
                    answers.append({"code": "unique_clash", "table": t.number, "index": index, "ids": ids})
                    break
        if not answers:
            raise TruthIsWrong(f"rows clash, and this request touched none of them: {found}")
        return answers

    def is_different(self, t, number, index):
        """Whether a row's key isn't the one it had when the request began."""
        before = self.request["touched"][t.number, number]
        if before is None or self.old:
            return (t.number, number, index) in self.request["moved"]
        names = t.uniques[t.unique_numbers.index(index)]
        return self.whole_key(t, names, before[1]) != self.whole_key(t, names, self.row(t, number)[2])

    def is_different_row(self, t, number):
        """Whether anything in a row isn't what it was when the request began."""
        before = self.request["touched"][t.number, number]
        if before is None or self.old:
            return (t.number, number) in self.request["stirred"]
        return before[1] != self.row(t, number)[2]

    def gone_ids(self, target):
        return [id for (n, _), id in self.request["gone"].items() if n == target.number]

    def blockers(self):
        found = []
        for t, f in self.shape.references():
            ids = []
            for column, target in self.columns(self.shape, f):
                gone = [raw_id(id) for id in self.gone_ids(target)]
                for at in range(0, len(gone), 500):
                    some = gone[at:at + 500]
                    ids += self.db.execute(f"select number, id from t{t.number} where {column} in ({quote('?' * len(some))})", some).fetchall()
            if ids:
                ids.sort()
                found.append({"table": t.number, "slot": f.slot, "count": len(ids), "first": [id_text(id) for _, id in ids[:5]]})
        return sorted(found, key=lambda b: (b["table"], b["slot"]))

    def missing(self):
        """What the first row with a reference to nowhere should say. If it has several, any of them will do."""
        broken = []
        for t, f in self.shape.references():
            for column, target in self.columns(self.shape, f):
                gone = set(self.gone_ids(target))
                for number, id, to in self.db.execute(
                        f"select x.number, x.id, x.{column} from t{t.number} x left join t{target.number} y on y.id = x.{column} "
                        f"where x.{column} is not null and y.id is null"):
                    if id_text(to) not in gone:
                        broken.append((t.number, number, f.slot, id_text(id), f"{target.number}/{id_text(to)}"))
        return [{"code": "missing_row", "table": t, "slot": slot, "ids": [id], "target": to}
                for t, number, slot, id, to in broken if (t, number) == min(broken)[:2]]

    # What reads should say

    def index_order(self, t, names, directions, unique):
        parts = [self.order(t, t.field(n)) for n in names]
        if unique and t.either_way(names):
            x, y = sorted((names.index(t.ends["first"]), names.index(t.ends["second"])))
            (a,), (b,) = parts[x], parts[y]
            parts[x], parts[y] = [f"min({a}, {b})"], [f"max({a}, {b})"]
        by = [f"{e} {'desc' if d else 'asc'} nulls last" for part, d in zip(parts, directions) for e in part]
        return [n for n, in self.db.execute(f"select number from t{t.number} order by {quote(by)}, number")]

    def links(self, t, f, target, numbers):
        """The rows that point at each of these rows, each with the row at its other end if the field is an end."""
        found = {n: [] for n in numbers}
        column = f"f{f.slot}_{target.number}"
        far = t.other_end(f.name)
        if far is None:
            for to, n in self.db.execute(f"select y.number, x.number from t{t.number} x join t{target.number} y on y.id = x.{column} order by 2"):
                if to in found:
                    found[to].append((n, None))
            return found
        g = t.field(far)
        (over, beyond), = self.columns(self.shape, g)
        for number, near, other in self.db.execute(
                f"select x.number, y.number, z.number from t{t.number} x left join t{target.number} y on y.id = x.{column} "
                f"left join t{beyond.number} z on z.id = x.{over} order by 1"):
            if near in found:
                found[near].append((number, other or 0))
            if t.ends["both_ways"] and other in found and other != near:
                found[other].append((number, near or 0))
        return found

    def targets(self, t, f, target):
        columns = [f"f{f.slot}_{target.number}"]
        if t.other_end(f.name) and t.ends["both_ways"]:
            columns.append(f"f{t.field(t.other_end(f.name)).slot}_{target.number}")
        tests = " or ".join(f"id in (select {c} from t{t.number})" for c in columns)
        return [n for n, in self.db.execute(f"select number from t{target.number} where {tests} order by number")]
