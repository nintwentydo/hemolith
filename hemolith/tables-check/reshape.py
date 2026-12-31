"""What a structure change does to the rows that are already there, worked out on plain Python rows."""
from dataclasses import dataclass, field
from fractions import Fraction

from truth import LONGEST_KEY, Truth, part_length

# How many rows, or pairs of rows, a refusal shows. Hemolith calls it MOST_MISFITS_SHOWN.
MOST_SHOWN = 10


@dataclass(frozen=True)
class Unfit:
    """What's left of a value that can't be in its field's new type. `change` is the one that gave the field that type."""
    change: int


@dataclass
class Owing:
    """Which change is to blame if a field's rows don't fit, by its place in the request."""
    is_added: bool = False
    is_moved: bool = False                      # it changed type in a way that writes every row again, which gives it a new slot
    required: int | None = None                 # the last one that said it can't be missing
    taken: dict = field(default_factory=dict)   # a choice, or a table's number: the last one that took it away


def convert(value, was, f, change):
    """A value in its field's new type. Only whole numbers and decimals change type here."""
    if value is None or isinstance(value, Unfit) or was.kind == f.kind and was.places == f.places:
        return value
    if f.kind == "int":
        exact = Fraction(value)
        return str(exact.numerator) if exact.denominator == 1 and -2**63 <= exact < 2**63 else Unfit(change)
    if f.kind == "decimal":
        exact = Fraction(value) * 10**f.places
        if exact.denominator != 1 or abs(exact) >= 2**96:
            return Unfit(change)
        digits = str(abs(exact.numerator)).rjust(f.places + 1, "0")
        return ("-" if exact < 0 else "") + (f"{digits[:-f.places]}.{digits[-f.places:]}" if f.places else digits)
    raise ValueError((was, f))


def reshape(truth, changes):
    """Gives the new shape, the new rows by table name, and the refusal that would be right, in a list. It's empty if the rows fit."""
    shape, rows = truth.shape, {t.name: truth.rows(t) for t in truth.shape.tables}
    owing = {(t.name, f.name): Owing() for t in shape.tables for f in t.fields}
    for at, change in enumerate(changes):
        (what, said), = change.items()
        after = shape.changed([change])
        name = said.get("table") or said.get("name")
        own = owing.get((name, said.get("field"))) if isinstance(said.get("field"), str) else None
        match what:
            case "CreateTable":
                rows[name] = []
                owing |= {(name, f["name"]): Owing(is_added=True) for f in said["fields"]}
            case "DropTable":
                if any(t.name != name for t, _ in shape.pointing_at(shape.table(name))):
                    raise ValueError("other tables still point at it")
                del rows[name]
            case "RenameTable":
                rows[said["to"]] = rows.pop(name)
                owing = {(said["to"] if t == name else t, f): o for (t, f), o in owing.items()}
            case "AddField":
                new = after.table(name).field(said["field"]["name"])
                rows[name] = [(n, id, {**v, new.name: new.default}) for n, id, v in rows[name]]
                owing[name, new.name] = Owing(is_added=True, required=None if new.optional else at)
            case "DropField":
                rows[name] = [(n, id, {k: x for k, x in v.items() if k != said["field"]}) for n, id, v in rows[name]]
            case "RenameField":
                owing[name, said["to"]] = owing.pop((name, said["field"]))
                rows[name] = [(n, id, {said["to"] if k == said["field"] else k: x for k, x in v.items()}) for n, id, v in rows[name]]
            case "SetOptional":
                if shape.table(name).field(said["field"]).optional and not said["optional"]:
                    own.required = at
            case "DropChoice":
                own.taken[said["choice"]] = at
            case "SetType":
                was, f = shape.table(name).field(said["field"]), after.table(name).field(said["field"])
                own.is_moved |= is_written_again(was, f)
                own.taken |= {shape.table(t).number: at for t in was.list if was.points and t not in f.list}
                rows[name] = [(n, id, {**v, f.name: convert(v[f.name], was, f, at)}) for n, id, v in rows[name]]
        shape = after
    return shape, rows, misfits(shape, rows, owing, truth.shape)


def is_written_again(was, f):
    """Whether a field's new type means writing it again in every row. A reference to several tables saves which one it is, so it can
    take another list of them where it is. A reference to one table doesn't."""
    if f.points:
        return was.list != f.list and min(len(was.list), len(f.list)) == 1
    return (was.kind, was.places) != (f.kind, f.places)


def misfits(shape, rows, owing, old):
    """The refusal for rows that don't fit what their table says now, if there are any.

    A field that's new and can't be empty comes first, for the earliest change that made one. Then it's the table made first, the
    earliest change that's to blame there, and the field made first, which is its place in the table. The refusal only counts rows
    that this change and this field are to blame for.
    """
    names = {t.number: shape.numbered(t.number).name for t in old.tables if shape.numbered(t.number)}
    empty, found = [], {}
    for t in shape.tables:
        for place, f in enumerate(t.fields):
            own = owing[t.name, f.name]
            for _, id, values in rows[t.name]:
                why = to_blame(f, own, values[f.name], names)
                if why is None:
                    continue
                if own.is_added:
                    empty.append((why, t.number))
                else:
                    found.setdefault((t.number, why, place), []).append(id)
    if empty:
        change, table = min(empty)
        return [{"code": "not_empty", "change": change, "table": table}]
    if not found:
        return []
    table, change, place = first = min(found)
    f = shape.numbered(table).fields[place]
    slot = {"moved_from": {g.slot for g in old.numbered(table).fields}} if owing[shape.numbered(table).name, f.name].is_moved else {"slot": f.slot}
    return [{"code": "does_not_fit", "table": table, "change": change, **slot, **some(found[first]), "among": len(found)}]


def to_blame(f, own, value, names):
    """The change that's to blame for a value that its field can't have now, or None if it can."""
    if value is None:
        why, fits = own.required, f.optional
    elif isinstance(value, Unfit):
        why, fits = value.change, False
    elif f.points:
        table = int(value.partition("/")[0])
        why, fits = own.taken.get(table), names.get(table) in f.list
    else:
        why, fits = own.taken.get(value), f.kind != "enum" or value in f.list
    assert fits or why is not None, f"nothing is to blame for {value!r} in {f}"
    return None if fits else why


def some(ids):
    """How a refusal shows rows: all of them counted, and the lowest few by ID."""
    return {"count": len(ids), "ids": sorted(ids)[:MOST_SHOWN]}


def broken_rules(shape, rows, old, key_limit):
    """Clashes and keys that are too long, once every row fits. `shape` needs numbers, which can be made up.

    Rows can clash for a while in the middle of a request, so a clash under a rule that was already there may also wait for the
    finish. That's what `can_wait` says. A key that's too long comes before any clash.
    """
    clashes, long, truth = [], [], Truth(shape)
    was = {(t.number, *(t.field(n).slot for n in u), t.either_way(u)) for t in old.tables for u in t.uniques}
    known = {t.number: {*t.unique_numbers, *t.index_numbers} for t in old.tables}
    truth.db.execute("begin")
    for t in shape.tables:
        for number, id, values in rows[t.name]:
            truth.add(t, number, id, values)
        for names in t.uniques:
            lots = [sorted(truth.row(t, n)[1] for n in numbers) for numbers in truth.groups(t, names)]
            if lots:
                rule = (t.number, *(t.field(n).slot for n in names), t.either_way(names))
                pairs = sorted([lot[0], id] for lot in lots for id in lot[1:])
                clashes.append({"code": "saved_rows_clash", "table": t.number, "new_index": known.get(t.number, set()), "count": len(pairs),
                                "pairs": pairs[:MOST_SHOWN], "can_wait": rule in was})
        for names in t.uniques + [[n for n, _ in x] for x in t.indexes]:
            ids = [id for _, id, values in rows[t.name] if key_length(t, names, values) > LONGEST_KEY]
            if ids and key_limit:
                long.append({"code": "saved_keys_too_long", "table": t.number, "new_index": known.get(t.number, set()), **some(ids)})
    truth.db.execute("rollback")
    truth.db.close()
    return long or clashes


def key_length(t, names, values):
    """How long a row's key is in one index, with its row number."""
    return 8 + sum(part_length(t.field(n), values[n]) for n in names)
