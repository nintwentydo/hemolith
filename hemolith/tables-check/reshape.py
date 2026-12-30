"""What a structure change does to the rows that are already there, worked out on plain Python rows."""
from fractions import Fraction

from truth import LONGEST_KEY, Truth, part_length

MISFIT = object()


def convert(value, was, f):
    """A value in its field's new type, or MISFIT. Only whole numbers and decimals change type here."""
    if value is None or was.kind == f.kind and was.places == f.places:
        return value
    if f.kind == "int":
        exact = Fraction(value)
        return str(exact.numerator) if exact.denominator == 1 and -2**63 <= exact < 2**63 else MISFIT
    if f.kind == "decimal":
        exact = Fraction(value) * 10**f.places
        if exact.denominator != 1 or abs(exact) >= 2**96:
            return MISFIT
        digits = str(abs(exact.numerator)).rjust(f.places + 1, "0")
        return ("-" if exact < 0 else "") + (f"{digits[:-f.places]}.{digits[-f.places:]}" if f.places else digits)
    raise ValueError((was, f))


def reshape(truth, changes):
    """Gives the new shape, the new rows by table name, and every refusal that would be right."""
    shape, rows, added = truth.shape, {t.name: truth.rows(t) for t in truth.shape.tables}, set()
    for change in changes:
        (what, said), = change.items()
        after = shape.changed([change])
        name = said.get("table") or said.get("name")
        match what:
            case "CreateTable":
                rows[name] = []
            case "DropTable":
                del rows[name]
            case "RenameTable":
                rows[said["to"]] = rows.pop(name)
                added = {(said["to"] if t == name else t, f) for t, f in added}
            case "AddField":
                field = after.table(name).field(said["field"]["name"])
                rows[name] = [(n, id, {**v, field.name: field.default}) for n, id, v in rows[name]]
                added.add((name, field.name))
            case "DropField":
                rows[name] = [(n, id, {k: x for k, x in v.items() if k != said["field"]}) for n, id, v in rows[name]]
            case "RenameField":
                added = {(t, said["to"] if (t, f) == (name, said["field"]) else f) for t, f in added}
                rows[name] = [(n, id, {said["to"] if k == said["field"] else k: x for k, x in v.items()}) for n, id, v in rows[name]]
            case "SetType":
                was, f = shape.table(name).field(said["field"]), after.table(name).field(said["field"])
                rows[name] = [(n, id, {**v, f.name: convert(v[f.name], was, f)}) for n, id, v in rows[name]]
        shape = after
    return shape, rows, misfits(shape, rows, added, truth.shape)


def tables_to_read(truth, changes):
    """The numbers of the tables whose rows have to be read or written again for these changes. A table with no rows is never one.

    It's a generous list: a layer that manages without is fine, and one that says it for any other table is wrong.
    """
    shape, found = truth.shape, set()
    for change in changes:
        (what, said), = change.items()
        field = said.get("field")
        t = shape.table(said.get("table"))
        if what in ("AddUnique", "CreateIndex", "SetEnds", "SetType", "DropChoice") or what == "SetOptional" and not said["optional"] \
                or what == "AddField" and (field["kind"]["name"] == "references" or not field["optional"]):
            found.add(t.number)
        shape = shape.changed([change])
    return {t.number for t in truth.shape.tables if t.number in found and truth.count(t)}


def misfits(shape, rows, added, old):
    """Every row that doesn't fit what its table says now."""
    found, names = [], {t.number: shape.numbered(t.number).name for t in old.tables if shape.numbered(t.number)}
    for t in shape.tables:
        for f in t.fields:
            bad = []
            for _, id, values in rows[t.name]:
                value = values[f.name]
                if value is None:
                    wrong = not f.optional
                elif value is MISFIT:
                    wrong = True
                elif f.points:
                    wrong = names.get(int(value.partition("/")[0])) not in f.list
                else:
                    wrong = f.kind == "enum" and value not in f.list
                if wrong:
                    bad.append(id)
            if bad and (t.name, f.name) in added:
                found.append({"code": "not_empty", "table": t.number})
            if bad:
                found.append({"code": "does_not_fit", "table": t.number, "any_id": bad})
    return found


def broken_rules(shape, rows, old):
    """Clashes and keys that are too long, once every row fits. `shape` needs numbers, which can be made up.

    Rows can clash for a while in the middle of a request, so a clash under a rule that was already there may also wait for the
    finish. That's what `can_wait` says.
    """
    found, truth = [], Truth(shape)
    was = {(t.number, *(t.field(n).slot for n in u), t.either_way(u)) for t in old.tables for u in t.uniques}
    truth.db.execute("begin")
    for t in shape.tables:
        for number, id, values in rows[t.name]:
            truth.add(t, number, id, values)
        for names in t.uniques:
            pairs = [[truth.row(t, n)[1] for n in numbers[:2]] for numbers in truth.groups(t, names)]
            if pairs:
                rule = (t.number, *(t.field(n).slot for n in names), t.either_way(names))
                found.append({"code": "unique_clash", "table": t.number, "any_ids": pairs, "can_wait": rule in was})
        for names in t.uniques + [[n for n, _ in x] for x in t.indexes]:
            long = [id for _, id, values in rows[t.name] if key_length(t, names, values) > LONGEST_KEY]
            if long:
                found.append({"code": "key_too_long", "table": t.number, "any_id": long})
    truth.db.execute("rollback")
    truth.db.close()
    return found


def key_length(t, names, values):
    """How long a row's key is in one index, with its row number."""
    return 8 + sum(part_length(t.field(n), values[n]) for n in names)
