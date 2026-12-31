"""One short history for each hard case, so that none of them hangs on luck. Each story names the counts it has to raise."""

import json

from runner import BELOW, GONE, WENT_BACK

DAY = 86_400_000
STORIES = {}


def story(*raises, needs=None, also=()):
    """Adds a story. `needs` is something only some layers have, from `LAYERS` in `check.py`. `also` is what to expect on top."""
    def add(make):
        STORIES[make.__name__] = raises, needs, make, also
        return make
    return add


# Short ways to write events

def table(name, *fields, unique=(), ends=None):
    return {"CreateTable": {"name": name, "fields": list(fields), "uniques": [list(u) for u in unique], "ends": ends}}


def index(name, *fields):
    """`-x` is x with the highest first."""
    return {"CreateIndex": {"table": name, "fields": [{"name": f.lstrip("-"), "descending": f[0] == "-"} for f in fields]}}


def field(name, kind="text", optional=True, **more):
    return {"name": name, "kind": {"name": kind} | {k: v for k, v in more.items() if k in ("list", "places")}, "optional": optional} \
        | {k: v for k, v in more.items() if k == "default"}


def ref(name, *tables, delete="restrict", optional=True):
    return {"name": name, "kind": {"name": "references", "list": list(tables)}, "optional": optional, "on_delete": delete}


def pair(both_ways=False):
    return {"first": "a", "second": "b", "both_ways": both_ways}


def to(row, name):
    return {"row": row, "table": name}


def put(row, name, /, own=True, **values):
    return ["insert", {"row": row, "table": name, "own": own, "values": values}]


def change(row, /, **values):
    return ["update", {"row": row, "values": values}]


def delete(*rows, most=0):
    return ["delete", {"rows": list(rows), "most": most}]


def request(*steps, end="finish", **said):
    return [["begin", said], *steps, [end]]


def restructure(*changes):
    return request(["restructure", {"changes": list(changes)}])


# Links

@story("a link from a row to itself", "two links between the same pair", "both orders of a pair that goes both ways")
def links_of_every_sort():
    events = restructure(table("Person", field("name")),
                         table("Knows", ref("a", "Person", delete="cascade", optional=False), ref("b", "Person", optional=False), field("n", "int"),
                               ends=pair(True)),
                         table("Trip", ref("a", "Person", optional=False), ref("b", "Person", delete="cascade", optional=False), ends=pair()),
                         index("Knows", "b", "a"), index("Knows", "-a", "n"), index("Trip", "a", "-b"))
    people = [put(f"p{i}", "Person", name="ab"[i % 2]) for i in range(5)]
    events += request(*people)
    both = [("p0", "p0"), ("p0", "p1"), ("p0", "p1"), ("p1", "p0"), ("p2", "p1"), ("p3", "p0"), ("p3", "p3"), ("p3", "p3")]
    for name in ("Knows", "Trip"):
        for i, (a, b) in enumerate(both):
            events += request(put(f"{name}{i}", name, a=to(a, "Person"), b=to(b, "Person")))
    # A link moves one end, then the other, then turns round. Another becomes a link to itself, and stops being one.
    events += request(change("Knows4", a=to("p3", "Person")), change("Knows4", b=to("p2", "Person")))
    events += request(change("Knows1", a=to("p1", "Person"), b=to("p0", "Person")))
    events += request(change("Trip1", b=to("p0", "Person")))
    events += request(change("Trip0", b=to("p4", "Person")), change("Knows0", a=to("p4", "Person")))
    events += request(delete("Knows1"), delete("Trip1"))
    # One end cascades and the other restricts, so the side a row is on matters.
    events += request(delete("p3"))
    events += request(delete("Trip5", "Trip6", "Trip7"), delete("p3"))
    events += request(delete("Knows4"), delete("p3"))
    return events + request(delete("p0")) + request(delete("p1"))


@story("a pair that clashes with itself the other way round")
def one_link_for_each_pair():
    events = restructure(table("Person", field("name")),
                         table("Friend", ref("a", "Person", optional=False), ref("b", "Person", optional=False), field("n", "int"), ends=pair(True),
                               unique=[("b", "n", "a"), ("n",)]))
    events += request(*[put(f"p{i}", "Person", name="x") for i in range(3)])
    events += request(put("f1", "Friend", a=to("p0", "Person"), b=to("p1", "Person"), n="1"))
    events += request(put("f2", "Friend", a=to("p1", "Person"), b=to("p0", "Person"), n="1"))
    events += request(put("f3", "Friend", a=to("p1", "Person"), b=to("p0", "Person"), n="2"))
    events += request(put("f4", "Friend", a=to("p2", "Person"), b=to("p2", "Person"), n=None), put("f5", "Friend", a=to("p2", "Person"),
                                                                                                   b=to("p2", "Person"), n=None))
    # Turning one round changes nothing for the rule. The ends going one way sets both orders free, and going back brings the clash back.
    events += request(change("f1", a=to("p1", "Person"), b=to("p0", "Person")))
    events += restructure({"SetEnds": {"table": "Friend", "ends": pair()}}, {"DropUnique": {"table": "Friend", "fields": ["n"]}})
    events += request(put("f6", "Friend", a=to("p0", "Person"), b=to("p1", "Person"), n="1"))
    events += restructure({"SetEnds": {"table": "Friend", "ends": pair(True)}})
    events += request(delete("f6"))
    return events + restructure({"SetEnds": {"table": "Friend", "ends": pair(True)}}) + restructure({"SetEnds": {"table": "Friend", "ends": None}})


@story("a row that points at itself", "two rows that point at each other", "a target inserted after the row that points at it",
       "a target deleted, then pointed at")
def rows_that_point():
    events = restructure(table("A", field("n", "int"), ref("r", "A"), ref("s", "A", delete="set null")), index("A", "r", "n"))
    events += request(put("me", "A", n="1", r=to("me", "A"), s=to("me", "A")))
    events += request(delete("me"))
    events += request(put("x", "A", n="1", r=to("y", "A")), put("y", "A", n="2", r=to("x", "A"), s=to("y", "A")))
    events += request(delete("x"))
    events += request(change("x", r=to("late", "A")), change("y", s=to("late", "A")), ["look"], put("late", "A", n="3"), ["look"])
    events += request(delete("late"), change("y", r=to("late", "A")), ["look"])
    events += request(delete("late"), change("x", r=None), change("y", r=to("late", "A")), change("y", r=None))
    events += request(change("x", r=to("nobody", "A")), ["look"])
    events += request(delete("x"), delete("y"))
    return events + request(put("only", "A", r=to("only", "A")), delete("only")) + request(delete("y", "x", "y"))


@story("a row with thousands of links", "most passed by one", "most reached exactly")
def a_hub():
    events = restructure(table("Hub", field("n", "int")),
                         table("Spoke", ref("a", "Hub", delete="cascade", optional=False), ref("b", "Hub", delete="cascade", optional=False),
                               field("n", "int"), ends=pair(True)),
                         table("Note", ref("hub", "Hub", delete="set null")))
    events += request(put("hub", "Hub", n="0"), put("rim", "Hub", n="1"))
    events += request(*[put(f"s{i}", "Spoke", own=i % 3 == 0, a=to("hub" if i % 2 else "rim", "Hub"), b=to("rim" if i % 2 else "hub", "Hub"), n=str(i))
                        for i in range(2500)])
    events += request(*[put(f"n{i}", "Note", own=False, hub=to("hub", "Hub")) for i in range(300)])
    events += request(delete("hub", most=-1)) + request(delete(*[f"s{i}" for i in range(0, 2500, 7)]))
    return events + [["reopen"]] + request(delete("hub", most=-1)) + request(delete("hub")) + [["reopen"]]


# Rules

@story("a row changed three times in one request", "unique values swapped between two rows", "the same values with one missing in a unique rule")
def unique_rules():
    events = restructure(table("A", field("x"), field("y", "int"), unique=[("x", "y"), ("y",)]))
    events += request(put("r1", "A", x="a", y="1"), put("r2", "A", x="b", y="2"), put("r3", "A", x="c", y=None), put("r4", "A", x="c", y=None))
    events += request(change("r1", y="2"), ["look"], change("r2", y="1"))
    events += request(change("r1", x="b", y="1"), change("r2", x="a", y="2"))
    events += request(change("r1", y="7"), change("r1", y="8"), change("r1", y="1"))
    events += request(change("r1", y="7"), change("r1", x=None), change("r1", y="9"))
    events += request(change("r3", y="2")) + request(change("r3", y="2"), delete("r2")) + request(put("r5", "A", x="q", y="2"))
    events += request(delete("r3"), put("r6", "A", x="c", y="2")) + request(put("r7", "A", x="c", y="5"), put("r8", "A", x="d", y="5"))
    # Three rows with one key: the two oldest are named.
    return events + request(put("r9", "A", x="z", y="30"), put("r10", "A", x="z", y="30"), put("r11", "A", x="z", y="30"))


@story("a chain of three cascades or more", "a loop of cascades")
def long_chains():
    events = restructure(table("A", field("n", "int"), ref("up", "A", delete="cascade")))
    events += request(*[put(f"c{i}", "A", n=str(i), up=to(f"c{i - 1}", "A") if i else None) for i in range(800)])
    events += request(delete("c700", most=-1)) + request(delete("c700"))
    events += request(change("c0", up=to("c699", "A"))) + request(delete("c350", most=-1)) + request(delete("c350"))
    return events + request(put("l1", "A", up=to("l2", "A")), put("l2", "A", up=to("l1", "A"))) + request(delete("l1", "l2"))


@story("a row that goes for two reasons", "a row asked for twice in one delete", "a delete that cleared something")
def rows_that_only_count_once():
    """What a delete says it removed. Each row counts once, however many ways lead to it, and a row that's cleared doesn't count."""
    events = restructure(table("Top", field("n", "int")),
                         table("Low", ref("a", "Top", delete="cascade"), ref("b", "Top", delete="cascade"), ref("low", "Low", delete="cascade"),
                               ref("c", "Top", delete="set null"), field("n", "int")))
    events += request(*[put(f"t{i}", "Top", n=str(i)) for i in range(6)])
    # Two ways from one row, a way from each of two rows, one that's also below another, and three that are only cleared.
    events += request(put("same", "Low", a=to("t0", "Top"), b=to("t0", "Top")), put("both", "Low", a=to("t1", "Top"), b=to("t2", "Top")),
                      put("under", "Low", a=to("t2", "Top"), low=to("both", "Low")), *[put(f"w{i}", "Low", c=to("t1", "Top"), n=str(i)) for i in range(3)])
    events += request(delete("t0", "t0")) + request(delete("t1", "t2", "t1", "t2")) + request(delete("w0", "w0", "w1"))
    # A row that's gone already doesn't count again, in the same request or a later one.
    return events + request(delete("t3"), delete("t3", "t4"), delete("t3", "t4")) + request(delete("t3", "t5", "t5")) + request(delete("t0", "t5"))


@story("a cascade that meets a restrict", "set null on a row that also cascades")
def rules_that_meet():
    events = restructure(table("Top", field("n", "int")),
                         table("Mid", ref("top", "Top", delete="cascade"), ref("also", "Top", delete="set null")),
                         table("Low", ref("mid", "Mid"), ref("top", "Top", delete="set null"), field("n", "int")))
    events += request(put("t1", "Top", n="1"), put("t2", "Top", n="2"),
                      put("m1", "Mid", top=to("t1", "Top"), also=to("t1", "Top")), put("m2", "Mid", top=to("t2", "Top"), also=to("t1", "Top")),
                      *[put(f"w{i}", "Low", mid=to("m1", "Mid"), top=to("t1", "Top"), n=str(i)) for i in range(7)])
    events += request(delete("t1"), key="k", print=1)
    events += request(delete("t1"), key="k", print=1)
    events += request(delete("t1"), *[change(f"w{i}", mid=None) for i in range(6)])
    events += request(delete("t1"), ["look"], *[change(f"w{i}", mid=to("m2", "Mid")) for i in range(7)])
    return events + request(delete("t2"), delete(*[f"w{i}" for i in range(7)]))


@story("a delete that something still points at", "a target deleted, then pointed at", "a deleted row that was pointed at, and let go by the end")
def what_points_at_a_row_that_went():
    """A delete looks for what still points at the rows that it took, and `finish` only looks again at the ones where it found something. So each
    way that a row can come to point at one has a request here."""
    events = restructure(table("Top", field("n", "int"), ref("up", "Top"), ref("over", "Top", delete="cascade")),
                         table("Side", ref("top", "Top", delete="cascade")),
                         table("Low", ref("top", "Top"), ref("also", "Top"), ref("side", "Side"), field("n", "int")))
    low = lambda name, top, **more: put(name, "Low", top=to(top, "Top"), **more)
    events += request(*[put(f"t{i}", "Top", n=str(i)) for i in range(16)], low("a", "t1"), low("b", "t2"), low("c", "t3"), low("d", "t4", also=to("t5", "Top")),
                      put("own", "Top", up=to("own", "Top")), put("s1", "Side", top=to("t6", "Top")), put("e", "Low", side=to("s1", "Side")),
                      put("t20", "Top", over=to("t7", "Top")), low("f", "t20"), low("g", "t8"), low("h", "t8"))
    # Nothing points at it: nobody ever did, a new row does later, an old row does later, and one does and stops.
    events += request(delete("t0")) + request(delete("t9"), low("n1", "t9")) + request(delete("t9"), change("a", top=to("t9", "Top")))
    events += request(delete("t9"), change("a", top=to("t9", "Top")), change("a", top=to("t1", "Top")))
    # Something points at it: to the end, until it changes, until it goes, and until it only seems to have changed.
    events += request(delete("t1")) + request(delete("t2"), change("b", top=None)) + request(delete("t3"), delete("c")) + request(delete("t1"), change("a", n="5"))
    events += request(delete("t1"), change("a", top=to("t10", "Top")), change("a", top=to("t1", "Top"))) + request(delete("t4", "t5"), change("d", top=None))
    # Two do, and one stops. A delete that finds nothing comes after one that did, and before one that does.
    events += request(delete("t8"), change("g", top=None)) + request(delete("t11"), delete("t8"), delete("t12"))
    # It points at itself, and a cascade gets there from another side.
    events += request(delete("own")) + request(delete("t6")) + request(delete("t7")) + request(delete("t6"), change("e", side=None)) + request(delete("f"), delete("t7"))
    # The row that points at it isn't saved yet, or waited for it.
    events += request(put("t30", "Top"), low("i", "t30"), delete("t30")) + request(low("j", "t31"), put("t31", "Top"), delete("t31")) + request(low("k", "t32"), put("t32", "Top"), delete("t32"), delete("k"))
    # An undo forgets all of it.
    events += request(delete("t8"), end="undo") + request(delete("t13")) + request(low("m", "t13", n="1")) + request(low("m", "t14")) + request(delete("t14"))
    # The rule changes after the delete.
    drop = lambda name: {"DropField": {"table": "Low", "field": name}}
    events += request(delete("t8"), ["restructure", {"changes": [drop("top")]}])
    return events + request(delete("t15"), ["restructure", {"changes": [index("Low", "also")]}], put("o", "Low", also=to("t15", "Top")))


@story("a delete that cleared something")
def several_references_to_clear():
    """One row has two or three to clear at once, to one row that goes or to several."""
    events = restructure(table("Top", field("n", "int")),
                         table("Low", *[ref(name, "Top", delete="set null") for name in "abc"], ref("low", "Low", delete="set null"), field("n", "int")))
    events += request(*[put(f"t{i}", "Top", n=str(i)) for i in range(6)])
    events += request(put("one", "Low", a=to("t0", "Top"), b=to("t0", "Top"), c=to("t1", "Top"), n="1"), put("two", "Low", a=to("t1", "Top"), b=to("t2", "Top"), c=to("t3", "Top"), n="2"),
                      put("three", "Low", a=to("t4", "Top"), low=to("two", "Low"), n="3"), put("four", "Low", c=to("t5", "Top"), low=to("four", "Low"), n="4"))
    return events + request(delete("t0")) + request(delete("t1", "t2", "t3")) + [["reopen"]] + request(delete("two"), delete("t4")) + request(delete("four"), delete("t5"))


@story("a reference that can go to several tables")
def several_tables():
    events = restructure(table("A", field("n", "int")), table("B", field("n", "int")),
                         table("C", ref("any", "A", "B", "C", delete="cascade"), ref("other", "B", "A", delete="set null"), ref("last", "B", "C"),
                               unique=[("any", "last")]),
                         index("C", "any", "-other"), index("C", "-any"))
    events += request(*[put(f"{t.lower()}{i}", t, n=str(i)) for t in "AB" for i in range(4)])
    events += request(*[put(f"c{i}", "C", any=to(f"{'ab'[i % 2]}{i // 2}", "AB"[i % 2]), other=to(f"{'ba'[i % 2]}{i // 2}", "BA"[i % 2]))
                        for i in range(8)], put("c8", "C", any=to("c0", "C"), last=to("c9", "C")), put("c9", "C", any=to("c8", "C"), last=to("b3", "B")))
    events += request(delete("a1")) + request(delete("b1")) + request(delete("b3")) + request(delete("a0"))
    events += restructure({"SetType": {"table": "C", "field": "other", "kind": {"name": "references", "list": ["A"]}}})
    events += request(change("c5", other=None), change("c4", other=None), change("c6", other=None))
    events += restructure({"SetType": {"table": "C", "field": "other", "kind": {"name": "references", "list": ["A"]}}})
    return events + restructure({"RenameTable": {"table": "A", "to": "Z"}}) + request(delete("c9")) + request(delete("a2"), delete("b2"))


# Numbers and IDs

@story("a new row after the highest one was deleted", "a new row after the highest one was deleted, once opened again")
def row_numbers():
    events = restructure(table("A", field("n", "int")))
    events += request(*[put(f"r{i}", "A", own=False, n=str(i)) for i in range(5)])
    events += request(delete("r4")) + request(put("s1", "A", n="1")) + request(delete("s1", "r3")) + [["reopen"]]
    events += request(put("s2", "A", n="2")) + request(put("gone", "A", n="3"), end="undo") + request(put("s3", "A", n="3")) + request(delete("s3"))
    return events + [["reopen"], ["reopen"]] + request(put("s4", "A", n="4"), delete("s4")) + [["reopen"]] + request(put("s5", "A", n="5"))


@story("an ID used again after its row was deleted", "an ID used again after its row was deleted and the database opened again")
def used_ids():
    again = lambda row, old: ["insert", {"row": row, "table": "A", "values": {"n": "2"}, "id_of": old}]
    events = restructure(table("A", field("n", "int")), table("B", field("n", "int")))
    events += request(put("mine", "A", n="1"), put("theirs", "A", own=False, n="1"), put("live", "A", n="3"))
    events += request(again("x1", "live")) + request(delete("mine", "theirs"), again("x2", "mine")) + request(delete("mine", "theirs"))
    events += request(again("x3", "mine")) + request(again("x4", "theirs")) + [["reopen"]]
    events += request(again("x5", "mine")) + request(again("x6", "theirs"))
    events += request(put("brief", "A", n="9"), delete("brief")) + request(again("x7", "brief")) + [["reopen"]] + request(again("x8", "brief"))
    # The same ID is fine in another table, and after a request that was undone.
    events += request(put("made", "A", own=False, n="5"))
    for name in ("mine", "theirs", "made"):
        events += request(["insert", {"row": f"{name} too", "table": "B", "values": {"n": "1"}, "id_of": name}])
    events += request(put("never", "A", n="4"), end="undo")
    return events + request(put("never", "A", n="4")) + restructure({"DropTable": {"table": "B"}}) + restructure(table("B", field("n", "int")))


@story("an ID that Hemolith made, on a clock that went back")
def many_made_ids():
    """Thousands in one millisecond, across tables, on a clock that jumps back, after an undo, and after opening again."""
    events = restructure(table("A", field("n", "int")), table("B", field("n", "int")))
    some = lambda letter, n: [put(f"{letter}{i}", "AB"[i % 2], own=False, n=str(i)) for i in range(n)]
    events += request(*some("a", 3000)) + request(*some("b", 1500), end="undo") + request(*some("c", 10)) + request(*some("d", 700), end="leave")
    events += request(*some("e", 10)) + [["clock", {"ms": -365 * DAY}]] + request(*some("f", 700)) + [["reopen"]] + request(*some("g", 700))
    return events + [["clock", {"ms": 400 * DAY}]] + request(*some("h", 5)) + [["reopen"]] + request(*some("i", 5))


@story("an ID that Hemolith made, on a clock that went back", "refusals kept", needs="tags")
def ids_that_a_kept_refusal_can_name():
    """None of the rows was saved, but the refusal was, and it names their IDs. So later IDs have to come after them."""
    events = restructure(table("A", field("n", "int"), unique=[("n",)]))
    for i, end in enumerate((["reopen"], ["kill"])):
        events += request(put(f"a{i}", "A", own=False, n="1"), put(f"b{i}", "A", own=False, n="1"), key=f"k{i}", print=1)
        events += [end, ["clock", {"ms": -3_600_000}]] + request(put(f"c{i}", "A", own=False, n="1")) + request(put(f"d{i}", "A", own=False)) + request(delete(f"c{i}"))
    return events


# Keys

@story("a key of the longest length", "a key one byte too long", "refused: saved_keys_too_long", needs="key_limit")
def longest_keys():
    """Text of n bytes takes n + 3 bytes of a key, and the row number takes 8, so 1,013 bytes is the most for text alone."""
    events = restructure(table("A", field("t"), field("u"), field("n", "int"), field("free"), unique=[("u",)]), index("A", "t"), index("A", "-t", "n"))
    events += request(put("r1", "A", t="x" * 1004, u="y" * 1013, n="1")) + request(put("r2", "A", t="x" * 1005, u="z", n="1"))
    events += request(put("r3", "A", t="x" * 1004 + "é", u="z", n="1")) + request(put("r4", "A", t="a" + "\0" * 501, u="\0" * 506 + "a", n="1"))
    events += request(put("r5", "A", t="a", u="\0" * 507, n="1")) + request(put("r6", "A", t="x" * 1012, u="q", n=None)) + request(change("r1", t="x" * 1014))
    events += request(put("r7", "A", t="x" * 1003 + "a", u="7", n="0", free="f" * 1014), put("r8", "A", t="x" * 1003 + "b", u="8", n="0", free="f" * 1013))
    events += restructure(index("A", "free")) + request(change("r7", free="f" * 1013)) + restructure(index("A", "free"))
    events += restructure({"DropIndex": {"table": "A", "fields": [{"name": "t", "descending": True}, {"name": "n", "descending": False}]}})
    return events + request(change("r1", t="x" * 1013)) + [["reopen"]] + request(change("r1", t="x" * 1014)) + request(delete("r1", "r4"))


# Structure

@story("a field added after rows were saved", "structure: DropTable", "structure: DropField")
def later_fields():
    add = lambda name, f: {"AddField": {"table": name, "field": f}}
    events = restructure(table("A", field("n", "int"), field("c", "enum", list=["red", "blue"]), ref("r", "A", delete="cascade")), index("A", "n"))
    events += request(*[put(f"r{i}", "A", n=str(i), c=["red", "blue", None][i % 3], r=to(f"r{i // 2}", "A")) for i in range(6)])
    events += restructure(add("A", field("d", "int", optional=False, default="7")), index("A", "d", "-n"))
    events += request(put("s1", "A", n="1", d="3"), change("r1", d="8")) + restructure(add("A", field("e")), index("A", "e", "d"))
    events += restructure({"AddUnique": {"table": "A", "fields": ["d"]}}) + restructure({"AddUnique": {"table": "A", "fields": ["e"]}})
    events += restructure(add("A", field("f", "int", optional=False))) + restructure({"SetOptional": {"table": "A", "field": "e", "optional": False}})
    events += request(change("r2", n="50"), ["restructure", {"changes": [add("A", ref("late", "A", delete="set null")), index("A", "late")]}],
                      change("r2", late=to("r3", "A")), ["look"], delete("r3"))
    events += restructure({"SetType": {"table": "A", "field": "n", "kind": {"name": "decimal", "places": 2}}}) + request(change("r2", n="1.25"))
    events += restructure({"SetType": {"table": "A", "field": "n", "kind": {"name": "int"}}}) + request(change("r2", n="2.00"))
    events += restructure({"SetType": {"table": "A", "field": "n", "kind": {"name": "int"}}}) + [["reopen"]]
    events += restructure({"DropChoice": {"table": "A", "field": "c", "choice": "blue"}}) + request(change("r1", c=None), change("r4", c="red"))
    events += restructure({"DropChoice": {"table": "A", "field": "c", "choice": "blue"}})
    events += restructure({"DropField": {"table": "A", "field": "r"}}) + request(delete("r0")) + restructure(add("A", field("r")))
    events += request(["restructure", {"changes": [table("B", ref("a", "A"))]}], put("b1", "B", a=to("r1", "A")), end="undo")
    events += request(["restructure", {"changes": [table("B", ref("a", "A"))]}], put("b1", "B", a=to("r1", "A"))) + request(delete("r1"))
    events += restructure({"DropTable": {"table": "B"}}) + request(delete("r1")) + [["reopen"]]
    return events + restructure({"DropTable": {"table": "A"}}) + restructure(table("A", field("n"))) + [["reopen"]]


@story("structure: SetType", "structure: DropChoice", "structure: AddUnique", "structure changed under rows", "refused: does_not_fit")
def changes_that_read_every_row():
    events = later_fields()
    return events[:next(i for i, e in enumerate(events) if "DropField" in json.dumps(e))] + [["finish"]]


@story("refused: one of several things that didn't fit", "refused: not_empty")
def several_things_that_do_not_fit():
    """Each request has a few changes that the rows break in their own ways, and only one of them is the right one to refuse for."""
    needs = lambda t, f: {"SetOptional": {"table": t, "field": f, "optional": False}}
    loses = lambda t, f, choice: {"DropChoice": {"table": t, "field": f, "choice": choice}}
    turns = lambda t, f, name, **more: {"SetType": {"table": t, "field": f, "kind": {"name": name} | more}}
    renames = lambda t, f, new: {"RenameField": {"table": t, "field": f, "to": new}}
    new = lambda t, f: {"AddField": {"table": t, "field": field(f, optional=False)}}
    fields = lambda: [field("c", "enum", list=["red", "green", "blue", "grey"]), field("n", "decimal", places=1), ref("r", "A", "B", "C", "D"), field("t")]
    points = lambda *tables: turns("A", "r", "references", list=list(tables))
    events = restructure(table("A", *fields()), table("B", *fields()), table("C", field("t")), table("D", field("t")))
    events += request(put("c1", "C", t="c"), put("d1", "D", t="d"), *[put(f"{t}{i}", t.upper(), c=["red", "green", "blue", None][i % 4], n=["1.0", "1.5", None][i % 3],
                                                 r=[to("a0", "A"), to("b0", "B"), None, to("c1", "C"), to("d1", "D")][i % 5], t=["x", None][i % 2])
                                               for t in "ab" for i in range(14)])
    tries = [
        # Two choices go in two changes, with something else in between or on either side.
        [loses("A", "c", "red"), needs("A", "t"), loses("A", "c", "blue")], [needs("A", "t"), loses("A", "c", "blue"), loses("A", "c", "red")],
        [loses("A", "c", "grey"), loses("A", "c", "green"), loses("A", "c", "red")],
        # One field, and two reasons.
        [loses("A", "c", "red"), needs("A", "c")], [needs("A", "c"), loses("A", "c", "red")],
        [turns("A", "n", "int"), needs("A", "n")], [needs("A", "n"), turns("A", "n", "int")],
        [points("A", "C"), needs("A", "r")], [needs("A", "r"), points("B")], [points("B", "C"), turns("A", "n", "int")], [turns("A", "n", "int"), points("C")],
        # Two tables go in two changes, and in the second of these one comes back.
        [points("A", "B", "C"), points("A", "B")], [points("A", "C", "D"), needs("A", "c"), points("A", "B", "C")],
        # The table that was made first, even if its change comes last. The names don't matter.
        [needs("B", "t"), loses("A", "c", "red")], [loses("B", "c", "red"), turns("B", "n", "int"), loses("A", "c", "grey")],
        [{"RenameTable": {"table": "B", "to": "E"}}, renames("E", "t", "a"), needs("E", "a"), renames("A", "c", "z"), loses("A", "z", "green")],
        # Only the last time that a field was made required counts.
        [needs("A", "t"), {"SetOptional": {"table": "A", "field": "t", "optional": True}}, loses("A", "c", "red"), needs("A", "t")],
        # What's wrong went away again.
        [loses("A", "c", "red"), {"DropField": {"table": "A", "field": "c"}}, needs("A", "t")], 
        [needs("B", "t"), points("A", "C"), {"DropTable": {"table": "B"}}, needs("A", "t")],
        # A new field that needs something comes before any of it.
        [needs("A", "t"), new("B", "e")], [new("B", "e"), new("A", "e")],
        [{"AddField": {"table": "B", "field": field("e")}}, new("A", "e"), needs("B", "e")],
    ]
    return events + [e for changes in tries for e in restructure(*changes)] + [["reopen"], ["look"]]


@story("structure: AddUnique", "structure: CreateIndex", "structure: SetType", "structure: SetOptional", "refused: saved_rows_clash", "mixed: rows, then structure")
def every_row_read_in_the_middle_of_a_request():
    """Each change goes through rows that the same request has just added or changed."""
    two = {"AddUnique": {"table": "A", "fields": ["n"]}}
    events = restructure(table("A", field("n", "int"), ref("r", "A", delete="cascade")), index("A", "n")) + request(put("a", "A", n="1", r=to("a", "A")))
    for i, change_ in enumerate((two, index("A", "-n"), {"AddField": {"table": "A", "field": ref("s", "A")}}, {"SetOptional": {"table": "A", "field": "n", "optional": False}},
                    {"SetType": {"table": "A", "field": "n", "kind": {"name": "decimal", "places": 2}}})):
        # Each of these is kept, so each table has its own name.
        events += request(put(f"b{i}", "A", n=str(i + 5), r=to("a", "A")), change("a", n="3"), ["restructure", {"changes": [table(f"B{i}", ref("a", "A")), change_]}])
        events += [["reopen"]]
    # Rows that clash, some saved before and some from this request, and then they don't any more.
    events += restructure({"DropUnique": {"table": "A", "fields": ["n"]}}) + request(put("c", "A", n="1.00"), put("d", "A", n="1.00"))
    events += request(put("e", "A", n="1.00"), change("c", n="3.00"), ["restructure", {"changes": [two]}]) + [["reopen"]]
    return events + request(change("c", n="8.50"), change("a", n="7.50"), delete("d"), ["restructure", {"changes": [two]}], put("f", "A", n="1.00"))


@story("a field added after rows were saved", "a delete that cleared something")
def older_rows_that_are_cleared():
    """Clearing a reference writes the row again, and fields it was older than keep what they counted as."""
    add = lambda f: {"AddField": {"table": "A", "field": f}}
    events = restructure(table("T", field("n", "int")), table("A", ref("r", "T", delete="set null"), field("n", "int")))
    events += request(*[put(f"t{i}", "T", n=str(i)) for i in range(3)], *[put(f"a{i}", "A", r=to(f"t{i % 3}", "T"), n=str(i)) for i in range(6)])
    events += restructure(add(field("d", "int", optional=False, default="7")), add(field("e"))) + request(delete("t0"))
    events += request(delete("t1"), restructure_with(add(field("f", "text", optional=False, default="new"))), delete("t2"), ["look"])
    return events + [["reopen"], ["look"]] + request(change("a0", d="8"))


@story("refused: delete_blocked", "refused: missing_row")
def a_reference_that_older_rows_never_had():
    """The field is missing in every row there was, and one of them can point at something from then on."""
    events = restructure(table("A", field("n", "int"))) + request(put("a1", "A", n="1"), put("a2", "A", n="2"), put("a3", "A", n="3"))
    events += request(delete("a3"), restructure_with({"AddField": {"table": "A", "field": ref("r", "A", delete="restrict")}}), ["look"], change("a1", r=to("a2", "A")))
    events += [["reopen"], ["look"]] + request(delete("a2")) + request(change("a2", r=to("a3", "A"))) + request(change("a2", n="4", r=to("a2", "A")))
    events += request(delete("a1")) + request(rule("set null", "A", "r"), put("a4", "A", r=to("a2", "A"), n="5"), delete("a2")) + [["reopen"], ["look"]]
    return events


def owner_and_owned(delete):
    return restructure(table("A", field("n")), table("B", ref("a", "A", delete=delete), field("n", "int"), unique=[("n",)])) \
        + request(put("a1", "A", n="1"), put("a2", "A", n="2"), put("b1", "B", a=to("a1", "A"), n="1"), put("b2", "B", n="2"))


def restructure_with(*changes):
    return ["restructure", {"changes": list(changes)}]


def rule(name, table="B", field="a"):
    return ["restructure", {"changes": [{"SetOnDelete": {"table": table, "field": field, "rule": name}}]}]


@story("structure changed with delete_blocked waiting", "structure changed so that delete_blocked went away", "refused: delete_blocked")
def a_blocked_delete_and_then_the_structure():
    """What still points at a deleted row is in the way, unless the field or the table that pointed is gone."""
    drop_field, drop_table = {"DropField": {"table": "B", "field": "a"}}, {"DropTable": {"table": "B"}}
    events = owner_and_owned("restrict")
    for changes in ([drop_field], [drop_table], [drop_table, {"DropTable": {"table": "A"}}], [drop_field, {"AddField": {"table": "B", "field": field("a", "int")}}]):
        events += request(delete("a1"), ["restructure", {"changes": changes}], ["look"], end="undo")
    # Pointing at another row, or at none, or going too, is as good.
    for step in (change("b1", a=to("a2", "A")), change("b1", a=None), delete("b1")):
        events += request(delete("a1"), rule("cascade"), step, ["look"], end="undo")
        events += request(delete("a1"), rule("cascade"), rule("restrict"), step, rule("set null"), end="undo")
    events += request(delete("a1"), ["restructure", {"changes": [table("C", ref("b", "B"))]}], put("c1", "C", b=to("b1", "B")))
    return events + request(delete("a1"), ["restructure", {"changes": [drop_field]}], put("b3", "B", n="3")) + [["reopen"]] + request(delete("a2"))


@story("structure changed with missing_row waiting", "structure changed so that missing_row went away", "refused: missing_row")
def a_waiting_reference_and_then_the_structure():
    drop_field, drop_table = {"DropField": {"table": "B", "field": "a"}}, {"DropTable": {"table": "B"}}
    events = owner_and_owned("restrict")
    waits = put("b3", "B", a=to("a3", "A"), n="3")
    for name in ("cascade", "set null"):
        events += request(waits, rule(name)) + request(waits, rule(name), put("a3", "A"), delete("a3"), rule("restrict"), ["look"], end="undo")
    # The row it waits for comes after the change, in a table that was renamed in between.
    rename = lambda now, then: ["restructure", {"changes": [{"RenameTable": {"table": now, "to": then}}, {"RenameField": {"table": "B", "field": "a", "to": "z"}}]}]
    events += request(waits, rename("A", "Z"), put("a3", "Z", n="3"), ["look"], end="undo")
    for changes in ([drop_field], [drop_table]):
        events += request(waits, ["restructure", {"changes": changes}], ["look"], end="undo")
    return events + request(waits, ["restructure", {"changes": [table("C", ref("a", "A", delete="cascade"))]}], put("c1", "C", a=to("a3", "A")),
                            put("a3", "A", n="3")) + [["reopen"]] + request(rule("cascade"), delete("a3")) + request(delete("b1"), rule("restrict"), delete("a1"))


@story("structure changed with unique_clash waiting", "structure changed so that unique_clash went away", "refused: unique_clash")
def a_clash_and_then_the_structure():
    again = lambda name: {name: {"table": "B", "fields": ["n"]}}
    events = owner_and_owned("cascade")
    clash = put("b3", "B", n="1")
    events += request(clash, ["restructure", {"changes": [table("C", field("x"))]}])
    events += request(clash, ["restructure", {"changes": [again("DropUnique")]}], ["look"], end="undo")
    events += request(clash, ["restructure", {"changes": [again("DropUnique"), again("AddUnique")]}])
    # The table is empty when the new rule comes, and rows from before and after it clash all the same.
    events += request(delete("b1", "b2"), ["restructure", {"changes": [{"AddUnique": {"table": "B", "fields": ["a"]}}]}], put("b4", "B", n="1", a=to("a1", "A")),
                      put("b5", "B", n="7", a=to("a1", "A")))
    return events + request(clash, ["restructure", {"changes": [again("DropUnique")]}]) + [["reopen"]] + request(put("b6", "B", n="1"))


@story("mixed: two structure changes or more", "structure: SetEnds", "refused: unique_clash")
def ends_that_come_and_go():
    """The two ends are set, then rows, then they're gone again, and both ways round after that."""
    fields = [ref("a", "A", delete="cascade", optional=False), ref("b", "A", optional=False)]
    ends = lambda said: ["restructure", {"changes": [{"SetEnds": {"table": "L", "ends": said}}]}]
    events = restructure(table("A", field("n")), table("L", *fields, unique=[("a", "b")])) + request(put("a1", "A"), put("a2", "A"))
    events += request(ends(pair()), put("l1", "L", a=to("a1", "A"), b=to("a2", "A")), ["look"], delete("l1"), ends(pair(True)),
                      put("l2", "L", a=to("a1", "A"), b=to("a2", "A")), put("l3", "L", a=to("a2", "A"), b=to("a1", "A")))
    events += request(ends(pair(True)), put("l2", "L", a=to("a1", "A"), b=to("a2", "A")), delete("l2"), ends(None), put("l4", "L", a=to("a1", "A"), b=to("a2", "A")),
                      put("l5", "L", a=to("a2", "A"), b=to("a1", "A")), ["look"])
    return events + [["reopen"]] + request(delete("l4", "l5"), ends(pair(True)), put("l6", "L", a=to("a1", "A"), b=to("a2", "A")), delete("a1")) + [["reopen"]]


@story("stopped dead", needs="files")
def a_structure_after_one_that_was_undone():
    """The log only has the second one, and opening has to end up with that."""
    first, second = table("B", field("x"), ref("a", "A")), table("C", field("y", "int"), ref("a", "A"), unique=[("y",)])
    events = restructure(table("A", field("n", "int"))) + [["tidy"]] + request(["restructure", {"changes": [first]}], end="undo")
    events += request(["restructure", {"changes": [second, index("A", "n")]}], put("a1", "A", n="1"), put("c1", "C", y="1", a=to("a1", "A"))) + [["kill"]]
    events += request(put("c2", "C", y="1")) + request(["restructure", {"changes": [first]}], put("b1", "B", x="x", a=to("a1", "A")), ["kill"])
    return events + request(put("c3", "C", y="3")) + restructure(first) + request(put("b2", "B", x="x", a=to("a1", "A"))) + [["kill"]] + request(delete("a1"))


@story("stopped dead in the middle of a request", needs="files")
def everything_from_the_log():
    """Every sort of change, with nothing closed, so that opening has to do all of them again."""
    events = restructure(table("Top", field("n", "int")), table("Mid", ref("top", "Top", delete="cascade"), field("n")),
                         table("Low", ref("a", "Mid", delete="cascade", optional=False), ref("b", "Mid", delete="cascade", optional=False),
                               ref("c", "Top", "Mid", delete="set null"), ends=pair(True), unique=[("a", "b")]), index("Mid", "-n", "top"))
    events += request(*[put(f"t{i}", "Top", own=i % 2 == 0, n=str(i)) for i in range(4)], key="k1", print=1) + [["kill"]]
    events += request(*[put(f"m{i}", "Mid", own=i % 2 == 0, top=to(f"t{i % 4}", "Top"), n=f"n{i % 3}") for i in range(12)])
    events += request(*[put(f"l{i}", "Low", a=to(f"m{i}", "Mid"), b=to(f"m{(i * 5 + 1) % 12}", "Mid"), c=to(f"t{i % 4}", "Top") if i % 2 else to(f"m{i}", "Mid"))
                        for i in range(12)]) + [["kill"]]
    events += request(delete("t1"), key="k2", print=1) + request(put("t1b", "Top", n="1"), delete("t1b")) + request(change("m2", n=None))
    events += request(put("dup", "Low", a=to("m2", "Mid"), b=to("m0", "Mid")), put("dup2", "Low", a=to("m0", "Mid"), b=to("m2", "Mid")), key="k3", print=1)
    events += [["kill"]] + [e for k in ("k1", "k2", "k3") for e in request(key=k, print=1)] + request(put("t9", "Top", n="9"), delete("t2"), ["kill"])
    return events + request(delete("t2")) + [["kill"], ["kill"], ["reopen"], ["kill"]] + request(put("t10", "Top", own=False, n="1"))


# Writes with an ID

@story("write ID: same", "write ID: different", "refusals kept", "a write was told again after opening again")
def repeated_writes():
    events = restructure(table("A", field("n", "int"), unique=[("n",)]))
    events += request(put("r1", "A", n="1"), key="k1", print=1) + request(key="k1", print=1) + request(key="k1", print=2)
    events += request(put("r2", "A", n="1"), key="k2", print=1) + request(key="k2", print=1) + request(key="k2", print=2)
    events += request(put("r3", "A", n="3"), key="k3", print=1, end="undo") + request(put("r3", "A", n="3"), key="k3", print=1)
    events += [["begin", {"key": "k4", "print": 1}], put("r4", "A", n="4"), ["finish", {"size": 1_048_576}]] + request(key="k4", print=1)
    # A write that changes nothing still has a reply to keep.
    events += request(key="k5", print=1) + request(key="k5", print=1) + [["reopen"]]
    return events + [e for k in range(1, 6) for e in request(key=f"k{k}", print=1)] + request(key="k5", print=2)


@story("write ID: expired", "write ID: bad_write_id", needs="expiry")
def old_writes():
    events = restructure(table("A", field("n", "int")))
    events += request(put("r1", "A", n="1"), key="k1", print=1)
    for name, at in (("just", -DAY), ("over", -DAY - 1), ("ahead", DAY), ("too_far", DAY + 1), ("ancient", -900 * DAY), ("future", 900 * DAY)):
        events += request(key=name, print=1, at=at) + request(key=name, print=1)
    events += request(key="v4", print=1, id="6f1f7a52-3b1c-4d6e-9a37-0c2d5b8e4f11") + request(key="nil", print=1, id="00000000-0000-0000-0000-000000000000")
    # The clock jumps forwards, records go, and the clock comes back. What's gone can't be told from new, so it has to stay refused.
    events += [["clock", {"ms": DAY - 1000}]] + request(key="k1", print=1) + [["clock", {"ms": 3 * DAY}]] + request(key="k1", print=1)
    events += [e for i in range(40) for e in request(key=f"n{i}", print=1)] + [["clock", {"ms": -4 * DAY + 1000}]]
    events += request(key="k1", print=1) + request(key="early", print=1, at=-1) + [["reopen"]] + request(key="k1", print=1)
    events += request(key="early2", print=1, at=-1) + request(key="late", print=1, at=1) + [["clock", {"ms": 10 * DAY}], ["reopen"]]
    return events + [e for i in range(0, 40, 9) for e in request(key=f"n{i}", print=1)] + request(put("r2", "A", n="2"), key="z", print=1)


@story(*WENT_BACK, needs="expiry")
def a_clock_that_goes_back_past_a_write():
    """Whatever the clock says, a write that was saved is never told that its ID is no good. The app would send it again with another."""
    events = restructure(table("A", field("n", "int"), unique=[("n",)]))
    # One that worked, one that was refused, and one from a clock that was nearly a day ahead.
    events += request(put("r1", "A", n="1"), key="k1", print=1) + request(put("r2", "A", n="1"), key="k2", print=1) + request(key="k3", print=1, at=DAY - 1000)
    again = [e for k in (1, 2, 3) for e in request(key=f"k{k}", print=1) + request(key=f"k{k}", print=2)]
    for i, back in enumerate((2000, DAY + 1000, 400 * DAY)):
        events += [["clock", {"ms": -back}]] + again + request(key=f"never{i}", print=1, at=DAY + 1) + [["reopen"]] + again + [["clock", {"ms": back}]]
    # Their replies go, and then the clock goes back.
    events += [["clock", {"ms": 3 * DAY}]] + request(key="k4", print=1) + request(key="k5", print=1) + again
    for i, back in enumerate((3 * DAY, 4 * DAY + 1000, 400 * DAY)):
        events += [["clock", {"ms": -back}]] + again + request(key="k4", print=1) + request(key=f"nor{i}", print=1, at=9 * DAY) + [["reopen"]] + again
        events += [["clock", {"ms": back}]]
    return events + request(put("r3", "A", n="3"), key="k6", print=1)


@story(BELOW, needs="expiry")
def a_new_id_below_one_that_went():
    """The write could have run and lost its reply. Hearing that its ID is no good would say that it never did."""
    hour = DAY // 24
    events = restructure(table("A", field("n", "int"))) + request(key="went", print=1, at=10 * hour)
    # The next write clears that reply away. Then the clock goes back to more than a day before both IDs.
    events += [["clock", {"ms": 35 * hour}]] + request(key="later", print=1) + request(key="went", print=1) + [["clock", {"ms": -75 * hour}]]
    return events + request(key="below", print=1, at=49 * hour) + [["reopen"]] + request(key="below", print=1) + request(key="lower", print=1, at=48 * hour)


@story(GONE, needs="expiry")
def a_reply_that_went_doesnt_come_back():
    """The clock can go back to when the reply was still there."""
    hour = DAY // 24
    events = restructure(table("A", field("n", "int"))) + request(put("r1", "A", n="1"), key="went", print=1, at=hour)
    # The next write clears that reply away.
    events += [["clock", {"ms": 30 * hour}]] + request(key="later", print=1) + request(key="went", print=1) + [["clock", {"ms": -25 * hour}]]
    return events + request(key="went", print=1) + request(key="went", print=2)


@story("the clock went back", "write ID: expired", needs="expiry")
def a_write_below_a_reply_that_went():
    """A layer that forgets which replies went takes this write as new. It could be one that already ran."""
    events = restructure(table("A", field("n", "int"))) + request(key="above", print=1) + [["clock", {"ms": 2 * DAY}]]
    # This clears the reply away, and then the clock goes back to when it was saved.
    events += request(key="later", print=1) + [["clock", {"ms": -2 * DAY}]] + request(key="below", print=1, at=-1) + [["clock", {"ms": 2 * DAY}]]
    return events + request(key="above", print=1) + request(key="below", print=1)


@story("the clock went back", "write ID: same", "write ID: different", needs="expiry")
def a_write_saved_after_the_clock_went_back():
    """Its reply is new, whatever the clock said before."""
    events = restructure(table("A", field("n", "int"))) + request(key="before", print=1) + [["clock", {"ms": -DAY * 5 // 4}]]
    again = request(key="after", print=1) + request(key="after", print=2)
    return events + again + [["reopen"]] + again


@story(BELOW, GONE, needs="expiry")
def a_new_id_that_hears_about_a_higher_one():
    """One that was never saved can hear that it's too old, because a reply with a higher ID has gone. Then so does every other one below that
    reply, and the write that it was for."""
    hour = DAY // 24
    events = restructure(table("A", field("n", "int"))) + request(key="went", print=1, at=10 * hour) + [["clock", {"ms": 35 * hour}]]
    # Tables on the disk only clear it away with the next write.
    events += request(key="lower", print=1, at=-26 * hour) + request(key="later", print=1) + [["clock", {"ms": -75 * hour}]]
    return events + request(key="lowest", print=1, at=48 * hour) + request(key="between", print=1, at=49 * hour + 1) + request(key="went", print=1)


@story("a row that takes several pages")
def big_rows():
    events = restructure(table("A", field("t"), field("u"), ref("r", "A", delete="set null")))
    events += request(put("r1", "A", t="x" * 3000, u="y" * 9000), put("r2", "A", t="é" * 40_000, r=to("r1", "A")), put("r3", "A", u="z" * 700_000, r=to("r2", "A")))
    events += request(change("r3", u="z" * 700_001), change("r2", t="short")) + [["reopen"]] + request(delete("r2")) + request(change("r1", t=None, u=None))
    return events + [["reopen"]] + request(delete("r1", "r3")) + [["tidy"]]


@story("a cascade that meets a restrict", needs="files")
def a_delete_rule_that_changes_after_the_delete():
    """Rows that were in the way when the delete ran are still in the way, whatever the rule says by the end of the request."""
    rule = lambda what: ["restructure", {"changes": [{"SetOnDelete": {"table": "Low", "field": "mid", "rule": what}}]}]
    events = restructure(table("Top", field("n", "int")), table("Mid", ref("top", "Top", delete="cascade")), table("Low", ref("mid", "Mid")))
    events += request(put("t", "Top", n="1"), put("m", "Mid", top=to("t", "Top")), put("w", "Low", mid=to("m", "Mid")))
    events += request(delete("t")) + request(delete("t"), rule("cascade")) + request(delete("t"), rule("set null"))
    # Another reference is waiting when the rule changes, and what it waits for comes later.
    events += request(delete("t"), put("v", "Low", mid=to("soon", "Mid")), rule("cascade"), put("soon", "Mid"))
    # Moving the reference away first is fine. So is changing the rule first.
    events += request(delete("t"), rule("cascade"), change("w", mid=None), end="undo") + request(rule("set null"), delete("t"))
    return events + [["kill"]]


# Requests that are told to give up

@story(*(f"cut short: {what}, by the {how}" for what in ("begin", "delete", "restructure", "finish") for how in ("flag", "time")),
       "cut short: a write with an ID", "cut short: after a structure change", "cut short: a finish that was going to refuse",
       "told to give up, but only after the last look", needs="gives_up")
def given_up_at_every_look():
    """The same few requests, told to give up at one look after another. Every one of them is sent again, and then it has to go as usual."""
    events = restructure(table("A", field("n", "int"), unique=[("n",)]), table("Goes", ref("a", "A", delete="cascade")),
                         table("Clears", ref("a", "A", delete="set null"), field("n")), table("Stays", ref("a", "A")), index("Clears", "n"))
    cut_at = lambda event, look, how: [event[0], {**(event[1] if len(event) > 1 else {}), "cut": [look, how]}]
    for n, (look, how) in enumerate((look, how) for look in range(1, 9) for how in ("flag", "time")):
        a, rows = f"a{n}", [put(f"a{n}", "A", own=n % 2 == 0, n=str(n)), put(f"more{n}", "A", n=str(1000 + n))]
        rows += [put(f"goes{n}", "Goes", a=to(a, "A")), put(f"clears{n}", "Clears", a=to(a, "A"), n="x"), put(f"stays{n}", "Stays", a=to(f"more{n}", "A"))]
        old = restructure(table(f"Old{n}", field("x"), ref("a", "A"), unique=[("x",)]))
        # It saves something, with an ID.
        events += old + [cut_at(["begin", {"key": f"k{n}", "print": 1}], look, how), *rows, cut_at(["finish"], look, how)]
        # It drops a table and then deletes, so more is waiting for the end.
        events += [["begin", {"key": f"d{n}", "print": 1}], cut_at(["restructure", {"changes": [{"DropTable": {"table": f"Old{n}"}}]}], look, how),
                   cut_at(delete(a), look, how), put(f"b{n}", "A", own=False, n=str(n)), cut_at(["finish"], look, how)]
        # These two are refused in the end, and that goes on record when they're sent again.
        events += [["begin", {"key": f"c{n}", "print": 1}], put(f"c{n}", "A", n=str(n)), cut_at(["finish"], look, how)]
        events += [["begin", {}], delete(f"more{n}"), cut_at(["finish"], look, how)] + request(key=f"c{n}", print=1)
    return events + [["kill"], ["tidy"]]
