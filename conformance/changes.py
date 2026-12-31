"""Makes random tables and rows, changes their structure at random, and looks for two answers that differ.

python3 conformance/changes.py --against postgres
python3 conformance/changes.py --against "command"

Each case is a few requests in a row. They mix changes to the structure with inserts, updates, deletes and reads. generate.py
does the same for reads, and most of the tools here come from there.
"""
import argparse
import json
import random
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from conformance import generate  # noqa: E402  This has to come first, because it can put another reference in place.
from conformance.changes_case import RUNNING, Outcome, Places, ask, by_rows, facts, opened, said, used, what, what_differs  # noqa: E402
from conformance.changes_make import KINDS, NEVER_WORKS, Maker  # noqa: E402
from conformance.changes_sql import COPIED, NEVER_THERE, Side  # noqa: E402
from conformance.compare import difference, key  # noqa: E402
from conformance.databases import SqlError  # noqa: E402
from conformance.generate import Different, columns, in_the_way, kind_of, loose, nodes, saved, show_answer, shrink  # noqa: E402
from conformance.reader import BadQuestion, Codes  # noqa: E402
from conformance.reference import structure_text as s  # noqa: E402
from conformance.reference import text as t  # noqa: E402
from conformance.reference.database import Database, reply  # noqa: E402
from conformance.reference.serve import cap_memory  # noqa: E402
from conformance.reference.structure import ARITHMETIC  # noqa: E402
from conformance.shape import Shape, atoms, is_change, write  # noqa: E402
from conformance.targets import Trouble  # noqa: E402

ENOUGH = 1000       # with this many cases, every kind should have turned up both ways
WORKED_OUT = ARITHMETIC | {"bad_value", "missing_row", "not_one"}       # what can be wrong with a value on its way into a row


# Checking one case

class Checks(generate.Checks):
    def __init__(self, against=None, keep=False, timeout=20, codes=None, allow_unsupported=False):
        super().__init__(against, keep, timeout, codes)
        self.allow_unsupported = allow_unsupported
        self.side = Side(self) if self.engine else None

    def check(self, case):
        """Runs every comparison. Gives what the reference said and an Outcome for each request, or raises Different."""
        asked = self.play(case)
        self.stored_another_way(case, asked)
        self.made_in_one_go(case, asked)
        self.one_at_a_time(case, asked)
        outcomes = [Outcome()] * len(asked)
        if self.program:
            outcomes = self.compare_program(case, asked)
        if self.side:
            outcomes = self.side.compare(case, asked)
        return asked, outcomes

    def play(self, case, rows=None):
        db = Database(most_work=30_000)
        db.open(case.schema, rows or case.rows)
        return [ask(db, request, case.params) for request in case.requests]

    @staticmethod
    def same(ours, theirs, floats, where):
        """Compares two of the reference's own answers."""
        if ours.code != theirs.code:
            raise Different(f"{where} it gives {theirs.code or 'an answer'}, not {ours.code or 'an answer'}.")
        if ours.misfits != theirs.misfits:
            raise Different(f"{where} it lists {json.dumps(theirs.misfits)}, not {json.dumps(ours.misfits)}.")
        wrong = ours.answer and difference(columns(ours.answer), loose(ours.answer), reply(theirs.answer, 0))
        if wrong:
            raise Different(f"{where} the answer changes. {wrong}", wrong.kind)
        if saved(ours.dump, floats) != saved(theirs.dump, floats):
            raise Different(f"{where} it saves something else.")
        wrong = what_differs(ours.facts, theirs.facts)
        if wrong:
            raise Different(f"{where} it leaves another structure. {wrong}")

    def stored_another_way(self, case, asked):
        """The order rows are stored in changes nothing. Only an insert, update or delete can be refused for the first of two
        reasons it comes to."""
        rng = random.Random(len(case.text))
        again = self.play(case, {k: rng.sample(v, len(v)) for k, v in case.rows.items()})
        for i, (request, one, two) in enumerate(zip(case.requests, asked, again), 1):
            if not is_change(request[-1]) and {one.code, two.code} <= RUNNING:
                two.code = one.code
            self.same(one, two, set(), f"With its rows stored in another order, request {i} changes:")

    def made_in_one_go(self, case, asked):
        """The structure that the changes leave is the one shape.py works out. So a new database made that way has to give the
        same answers from there on. It only forgets the IDs of deleted rows, and which of two unique rules was made first."""
        shape, db = Shape.of(case.tables), None
        for i, (request, one) in enumerate(zip(case.requests, asked), 1):
            if db and one.code != "id_taken":
                again = ask(db, request, case.params)
                if one.code == again.code == "unique_clash":
                    again.misfits = one.misfits
                self.same(one, again, shape.floats, f"In a new database with the same structure and rows, request {i} differs:")
            if one.code is None:
                for tree in filter(is_change, request):
                    shape = shape.after(tree)
            db = opened(shape, one.dump)
            wrong = what_differs(one.facts, facts(db.state.schema))
            if wrong:
                raise Different(f"Request {i} should leave another structure. {wrong}")

    def one_at_a_time(self, case, asked):
        """Changes that work one by one also work as a list, unless they convert a field twice or take away tables that need
        each other. The other way round, a list can be fine where a step on the way isn't. For one, it can leave a table without
        fields for a while."""
        shape, rows = Shape.of(case.tables), case.rows
        for i, (request, one) in enumerate(zip(case.requests, asked), 1):
            parts = atoms(request)
            if len(parts) > 1:
                db, last, changed = opened(shape, rows), None, 0
                for part in parts:
                    last = ask(db, (part,), case.params)
                    changed += last.changed
                    if last.code:
                        break
                where = f"With its changes sent one by one, request {i} differs:"
                if last.code is None and one.code is None:
                    last.changed = changed
                    self.same(one, last, set(), where)
                    if changed != one.changed:
                        raise Different(f"{where} it changes {changed} rows, not {one.changed}.")
                elif last.code is None and one.code != "converted_twice":
                    raise Different(f"{where} each one works, and together they give {one.code}.")
                elif one.code is None and last.code not in RUNNING and not can_come_right(part, last.code) and not only_a_check(db, part, last.code, case.params):
                    raise Different(f"{where} one of them gives {last.code}, and together they work.")
            if one.code is None:
                for tree in filter(is_change, request):
                    shape = shape.after(tree)
            rows = one.dump

    def compare_program(self, case, asked):
        outcomes, shape, rows = [], Shape.of(case.tables), case.rows
        try:
            refused = self.program.open(case.schema, case.rows)
            if refused:
                raise Different(f"The program refused the data: {json.dumps(refused)}")
            for i, (request, one) in enumerate(zip(case.requests, asked), 1):
                got = self.program.ask(said(request), used(request, case.params))
                try:
                    outcomes.append(self.compare_reply(request, one, got, lambda: other_reasons(opened(shape, rows), request, case.params, one)))
                    if outcomes[-1].skipped:        # The program has other rows from here on.
                        return outcomes + [Outcome("an earlier request was skipped")] * (len(asked) - i)
                    if one.code is None:
                        for tree in filter(is_change, request):
                            shape = shape.after(tree)
                    rows = one.dump
                    if saved(self.program.dump(), shape.floats) != saved(rows, shape.floats):
                        raise Different("The program was refused and still saved something." if one.code else "The program saved something else.")
                except Different as error:
                    raise Different(f"Request {i}: {error}", kind_of(error)) from None
        except Trouble as error:
            raise Different(str(error).splitlines()[0]) from None       # It starts again for the next case.
        return outcomes

    def compare_reply(self, request, asked, got, others=dict):
        """One request's reply. `others` gives what else the reference could refuse a row for."""
        shown = json.dumps(got, ensure_ascii=False)[:600]
        error = got.get("error") if isinstance(got.get("error"), dict) else {}
        code = str(error.get("code")) if "error" in got else None
        if code == "not_built":
            return Outcome("the program hasn't built it")
        if code == "unsupported" != asked.code and self.allow_unsupported:
            return Outcome("the program says it's unsupported, and --allow-unsupported lets it")
        if code and set(self.codes.meanings(code)) - self.known:
            raise Different(f"{code!r} isn't one of the codes in format.md. If it's the program's own name for one, translate it with --codes.")
        if bool(code) != bool(asked.code):
            raise Different(f"The reference gives {asked.code or show_answer(asked.answer)}, and the program gives {shown}")
        if code:
            return self.compare_refusal(request, asked, error, others, shown)
        if asked.answer is None and {"columns", "rows"} & set(got):
            raise Different(f"The last statement was a change, and the program gave columns: {shown}")
        wrong = asked.answer and difference(columns(asked.answer), loose(asked.answer), got)
        if wrong:
            raise Different(f"{wrong} The program gives {shown}", wrong.kind)
        if type(got.get("changed")) is not int or got["changed"] != asked.changed:
            raise Different(f"The reference changed {asked.changed} rows, and the program gives {shown}")
        return Outcome()

    def compare_refusal(self, request, asked, error, others, shown):
        """A refused request has one thing wrong with it. So both sides have to refuse the same statement or change, for the same reason. Only
        a row can have a second one, because nothing says which of its fields or rules comes first."""
        code, places = error["code"], Places(request)
        at, ours = places.given(error), places.refused(asked)
        if at is not None and not ours & places.about(at):
            raise Different(f"The reference gives {asked.code} for {self.listed(places, ours)}. The program gives {shown}, which points at {self.listed(places, places.about(at))}")
        meanings = self.codes.meanings(code, () if at is None else places.kinds(at))
        found, placeless = asked, code if at is None else ""
        if asked.code not in meanings:
            found = next((other for other in others().values() if other.code in meanings), None)
            row = at is not None and not any(is_change(places.atoms[n]) for n in ours)
            if not found and not (row and {asked.code, *meanings} <= WORKED_OUT):
                raise Different(f"The reference gives {asked.code}, and the program gives {shown}")
        if found and in_the_way(error.get("blockers")) != in_the_way(found.blockers):
            raise Different(f"The rows in the way should be {json.dumps(found.blockers)}, and the program gives {shown}")
        if key("", error.get("misfits")) != key("", found and found.misfits):
            raise Different(f"The rows that don't fit should be {json.dumps(found and found.misfits)}, and the program gives {shown}")
        if found is asked:
            if code != asked.code and len(meanings) > 1:
                self.codes.needed[code, asked.code] += 1
            return Outcome(placeless=placeless)
        return Outcome(other=(asked.code, code), placeless=placeless)

    @staticmethod
    def listed(places, numbers):
        return " or ".join(f"`{write(places.atoms[n])}`" for n in sorted(numbers))


def other_reasons(db, request, params, one):
    """What else the reference refuses the same statement for once it lets the first reason go, and the ones after that. A structure
    change never has any."""
    found = {one.code: one}
    while True:
        db.forgiven = {*found}
        again = ask(db, request, params)
        if again.code is None or again.code in found or again.at != one.at:
            return {code: other for code, other in found.items() if other is not one}
        found[again.code] = again


def can_come_right(change, code):
    """Whether a longer list can put right what a change is refused for by itself. Whether a structure is allowed is only asked at the
    end. For what its checks say, see `only_a_check`."""
    made = "create table", "add column", "type"     # A new type for a field can't wait for a table, and a new field can.
    return what(change).removeprefix("alter type ") in {
                    "table_in_use": ("drop table",), "type_in_use": ("drop type",), "unknown_table": ("create table", "add column"),
                    "bad_rule": (*made, "drop column", "drop value", "add unique", "add check", "create index"),
                    "bad_ends": (*made, "add ends", "set optional"), "one_end_unique": (*made, "add ends", "add unique"),
                    "end_inverse": (*made, "add ends", "set inverse"), "bad_field_option": (*made, "drop optional", "set on delete"),
                    "duplicate_name": (*made, "add ends", "set inverse", "rename to")}.get(code, ())


def only_a_check(db, change, code, params):
    """Whether a check is all that's in the way of a change. Checks are read once a list ends, and by then a later change might have
    dropped this one, or changed what it's about. So it asks again with no checks in `db`, which nobody needs any more, and with one
    that's always true in the change. Finding a field or a choice in a check is different: that's refused straight away."""
    if code in ("field_in_use", "choice_in_check"):
        return False
    for table in db.state.schema.tables.values():
        table.checks.clear()

    def without(tree):
        return replace(tree, checks=(), **({"fields": tuple(map(without, tree.fields))} if isinstance(tree, t.Create) else {}))
    if isinstance(change, t.Create):
        change = without(change)
    elif isinstance(change, s.Alter) and change.edits[0].what in ("add column", "add check"):
        e = change.edits[0]
        change = replace(change, edits=(replace(e, value=without(e.value) if e.what == "add column" else t.Literal(0, 0, "boolean", True)),))
    return ask(db, (change,), params).code is None


def cuts(case):
    """Smaller cases, for `shrink`. One with an empty list in it isn't a request any more. An insert has to keep its ID, because
    two programs would each make another one, and that looks like a mistake."""
    def broken(tree):
        return isinstance(tree, s.Alter) and not tree.edits or isinstance(tree, s.CreateType) and not tree.choices or \
            isinstance(tree, s.Edit) and tree.what in ("add unique", "drop unique") and not tree.names or \
            isinstance(tree, t.Insert) and "id" not in [field for field, *_ in tree.sets]
    for new in generate.smaller_cases(case):
        if new.requests and not any(map(broken, nodes((new.tables, new.request)))):
            yield new


def as_question(case, why, seed, number):
    """A question ready to paste. Its `why:` is empty, so the runner refuses it until someone works out the answers."""
    labels = {row["id"]: f"{table[0].lower()}{i}" for table, rows in case.rows.items() for i, row in enumerate(rows, 1)}

    def shown(v):
        if isinstance(v, dict):
            return {k: shown(x) for k, x in v.items()}
        if isinstance(v, list):
            return [shown(x) for x in v]
        if not isinstance(v, str):
            return v
        return f"@{labels[v]}" if v in labels else f"@{v}" if v.startswith("@") else v
    lines = [f"=== Found by changes.py with seed {seed}, in case {number}", *(f"# {line}" for line in why.splitlines()), "why:", "--- schema", case.schema, "--- rows"]
    for table, rows in case.rows.items():
        if rows:
            fields = [k for k in rows[0] if k != "id"]
            lines.append(" ".join(["table", table, *fields]))
            lines += [f"{labels[r['id']]} {json.dumps([shown(r[f]) for f in fields], ensure_ascii=False)}" for r in rows]
    try:
        asked = Checks().play(case)
    except Different:
        asked = [None] * len(case.requests)
    for request, one in zip(case.requests, asked):
        lines += ["--- ask", said(request)]
        params = used(request, case.params)
        if params:
            lines += ["--- params", json.dumps({k: shown(v) for k, v in params.items()}, ensure_ascii=False)]
        lines.append("# What the reference says, which might be wrong")
        if one is None:
            lines.append("# It breaks.")
        elif one.code:
            lines.append(f"--- refuse {one.code}")
            if one.misfits:
                rows = one.misfits.get("first") or one.misfits["pairs"]
                lines.append(f"misfits {one.misfits['table']} {one.misfits['count']} "
                             + " ".join("+".join(map(shown, row)) if isinstance(row, list) else shown(row) for row in rows))
        else:
            if one.answer:
                found = reply(one.answer, 0)
                lines += ["--- answer", json.dumps(dict(found["columns"]), ensure_ascii=False)]
                lines += [json.dumps([shown(v) for v in row], ensure_ascii=False) for row in found["rows"]]
            if one.changed or not one.answer:
                lines.append(f"--- changed {one.changed}")
            if any(map(is_change, request)) or one.changed:
                lines += ["--- after", "# Fill in what changed. These are all the rows now:"]
                lines += [f"# {table} {json.dumps(shown(row), ensure_ascii=False)}" for table, rows in one.dump.items() for row in rows]
    return "\n".join(lines)


# Counting

@dataclass
class Tally:
    """How often each kind of change worked, was refused and was skipped."""
    worked: Counter = field(default_factory=Counter)
    rows: Counter = field(default_factory=Counter)
    words: Counter = field(default_factory=Counter)
    skipped: Counter = field(default_factory=Counter)       # (kind, why)
    requests: Counter = field(default_factory=Counter)
    codes: Counter = field(default_factory=Counter)
    others: dict = field(default_factory=dict)              # (our code, theirs) to how often, and one case
    placeless: Counter = field(default_factory=Counter)     # the program's code for each refusal that didn't say where it was

    def add(self, case, asked, outcomes, number):
        for request, made, one, outcome in zip(case.requests, case.made, asked, outcomes):
            self.codes[one.code] += one.code is not None
            nothing = outcome.skipped or one.code is None and len(outcome.absent) == len(atoms(request))
            self.requests["skipped" if nothing else "copied" if outcome.copied else "refused" if one.code else "agreed"] += 1
            self.placeless[outcome.placeless] += bool(outcome.placeless)
            if outcome.copied:
                self.skipped["delete", COPIED] += outcome.copied
            if outcome.other:
                count, first = self.others.get(outcome.other, (0, number))
                self.others[outcome.other] = count + 1, first
            kinds = made.kinds if one.code is None or outcome.skipped else [made.culprit] if made.culprit else []
            for i, kind in enumerate(kinds):
                why = outcome.skipped or outcome.copied and COPIED or one.code is None and outcome.absent.get(i)
                if why:
                    self.skipped[kind, why] += 1
                else:
                    (self.worked if one.code is None else self.rows if by_rows(one.code, one.misfits) else self.words)[kind] += 1

    def missing(self, sql=False):
        """The kinds that never worked, or were never refused, counting only what was compared. SQL has other rules for the words
        of a request, and has nothing like some kinds at all."""
        found = []
        for kind, looks in KINDS.items():
            refused = self.rows[kind] + self.words[kind] or sql and not looks
            if not self.worked[kind] and kind not in NEVER_WORKS and not (sql and kind in NEVER_THERE):
                found.append(f"{kind} never worked")
            if not refused:
                found.append(f"{kind} was never refused")
            elif looks and not self.rows[kind]:
                found.append(f"{kind} was never refused because of the rows")
        return found

    def show(self):
        copied = f", {self.requests['copied']} only copied a delete" if self.requests["copied"] else ""
        lines = [f"{self.requests.total()} requests: {self.requests['agreed']} worked, {self.requests['refused']} were refused, {self.requests['skipped']} skipped{copied}", "",
                 f"{'Kind of change':26}{'worked':>9}{'refused for rows':>18}{'for its words':>15}{'skipped':>9}"]
        skipped = Counter()
        for (kind, _), count in self.skipped.items():
            skipped[kind] += count
        lines += [f"{kind:26}{self.worked[kind]:>9}{self.rows[kind]:>18}{self.words[kind]:>15}{skipped[kind]:>9}" for kind in KINDS]
        if self.skipped:
            reasons = {}
            for (kind, why), count in self.skipped.items():
                reasons.setdefault(why, Counter())[kind] += count
            lines += ["", "Skipped:"]
            lines += [f"  {kinds.total()} because {why}: {', '.join(f'{kind} {n}' for kind, n in kinds.most_common())}"
                      for why, kinds in sorted(reasons.items(), key=lambda found: -found[1].total())]
        if self.others:
            lines += ["", "Refused with another code. Both can be right if a statement about rows has two mistakes, so look at one of each:"]
            lines += [f"  {ours} here, {theirs} there: {count}, first in case {first}" for (ours, theirs), (count, first) in sorted(self.others.items())]
        if self.placeless.total():
            lines += ["", f"{self.placeless.total()} refusals from the program didn't say where they were, so only the code and the rows were compared: "
                      + ", ".join(f"{code} {count}" for code, count in self.placeless.most_common() if count)]
        lines += ["", "Codes: " + ", ".join(f"{code} {count}" for code, count in self.codes.most_common() if count)]
        return "\n".join(lines)


def main(args=None):
    parser = argparse.ArgumentParser(description="Look for two answers that differ, using random changes to the structure.")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--count", type=int, default=ENOUGH, help="how many cases to make")
    parser.add_argument("--against", metavar="WHAT", help="postgres, or a command that runs a program. Without it, only the checks on the reference itself run.")
    parser.add_argument("--case", type=int, metavar="NUMBER", help="only check this one of them")
    parser.add_argument("--stop-after", type=int, default=3, help="how many differences to look for")
    parser.add_argument("--codes", metavar="FILE", help="a JSON object from the program's error codes to ours (see format.md)")
    parser.add_argument("--allow-unsupported", action="store_true", help="for now, count what the program calls unsupported as not built, unless the reference does too")
    parser.add_argument("--timeout", type=float, default=20, help="seconds to wait for a program's reply")
    parser.add_argument("--keep", action="store_true", help="use the shared Postgres container, and leave it running")
    parser.add_argument("--quiet", action="store_true", help="stop at the first difference, and only say what it is")
    parser.add_argument("--reference", metavar="FOLDER", help="use the copy of the reference in here")
    options = parser.parse_args(args)
    if options.against == "sqlite":
        print("SQLite can't change most of a table's structure, so use --against postgres.")
        return 1
    try:
        codes = Codes.read(options.codes) if options.codes else Codes()
        checks = Checks(options.against, options.keep, options.timeout, codes, options.allow_unsupported)
    except (BadQuestion, SqlError, OSError) as error:
        print(f"Can't start. {error}")
        return 1
    maker, tally, found = Maker(options.seed, simple=options.against == "postgres"), Tally(), 0
    if options.reference:
        cap_memory()        # A mistake in it could try routes that never end.
    try:
        for number in range(1, options.count + 1):
            case = maker.case()
            if options.case not in (None, number):
                continue
            try:
                tally.add(case, *checks.check(case), number)
            except (Different, Trouble) as error:
                found += 1
                if options.quiet:
                    print(f"Found: {error}")
                    return 1
                case, why = shrink(case, checks, kind_of(error), cuts=cuts)
                print(as_question(case, why or str(error), options.seed, number) + "\n")
                if found >= options.stop_after:
                    break
    except Different as error:      # The tables and rows themselves, so there's no question to print.
        print(f"Found: {error}")
        return 1
    finally:
        try:
            checks.close()
        except Trouble as error:
            found += 1
            print(f"Found after the last case: {error}")
    missing = tally.missing(options.against == "postgres") if options.case is None and not found else []
    if not found and not tally.requests["agreed"] + tally.requests["refused"]:
        too_little = ["not one request was compared"]
    else:
        too_little = missing if options.count >= ENOUGH else []
    if not options.quiet:
        print(tally.show())
        if checks.side:
            print("\nReads after a change: " + ", ".join(f"{count} {what}" for what, count in checks.side.reads.most_common()))
        if codes.report():
            print("\n" + codes.report())
        if missing and not too_little:
            print(f"\nWith fewer than {ENOUGH} cases, some kinds don't turn up both ways: {', '.join(missing)}")
    if too_little:
        print("\nThis proves too little, because:\n" + "\n".join(f"  {why}" for why in too_little))
    if not options.quiet:
        print(f"\n{found} differed")
    return 1 if found or too_little else 0


if __name__ == "__main__":
    sys.exit(main())
