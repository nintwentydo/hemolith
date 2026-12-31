#!/usr/bin/env python3
"""Everything in a request goes together, on the real server.

    python3 hemolith/program/checks/together.py [--program HEMOLITH] [--only WORDS] [--seconds 15]

  permissions   While they change, a request goes by one version of them. Nobody can read two tables at once if no version ever allowed
                both, and nobody is refused what every version allows. Once a change is answered, the next request goes by it.
  structure     While two fields swap their names over and over, every part of a request sees them the same way round. Once a swap is
                answered, the next request sees it.
  made again    A table is dropped, and another one is made with its name. Permissions on the old one don't count for the new one, and the
                new one can be given to a role as soon as it's there.
  just then     A write begins while a change to the structure is being saved. It has to start again with the new structure, and nobody
                hears about it.
  no answer     If the answer can't be made, because it's too long or takes too much, then nothing that came before it happened.
"""

import argparse
import collections
import sys
import threading
import time
import traceback

from real import Real, Refused, build, uuid7


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def code(ask, *given, **more):
    try:
        return None, ask(*given, **more)
    except Refused as e:
        return e.code, e


def while_others_ask(server, askers, change, seconds):
    """Runs `change` over and over while each of `askers`, a login's name and what to do with its client, does the same."""
    done, wrong = threading.Event(), []

    def keep_asking(name, ask):
        client = server.client(name)
        try:
            while not done.is_set():
                ask(client)
        except Exception as e:
            wrong.append(str(e) if isinstance(e, Bad) else f"{e!r}\n{traceback.format_exc()[-900:]}")
            done.set()

    threads = [threading.Thread(target=keep_asking, args=a) for a in askers]
    for t in threads:
        t.start()
    until, times = time.monotonic() + seconds, 0
    try:
        while time.monotonic() < until and not done.is_set():
            change()
            times += 1
    finally:
        done.set()
        for t in threads:
            t.join(60)
    need(not wrong, wrong[0] if wrong else "")
    return times


def permissions(program, seconds):
    with Real(program) as server:
        server.start()
        admin = server.client()
        admin.ask("create table A (n int); create table B (n int); create table Always (n int); insert into A set n = 1; insert into B set n = 2; insert into Always set n = 3")
        for name in ("cat", "eve"):
            server.passwords[name] = f"the password of {name}, long enough"
            admin.manage("create_user", user=name, password=server.passwords[name])
        read = {t: [{"allow": "read", "database": "shop", "table": t}] for t in ("A", "B", "Always")}
        for role in ("moving", "first", "second"):
            admin.manage("create_role", role=role)
        admin.manage("give_role", user="cat", role="moving")
        for role in ("first", "second"):
            admin.manage("grant", role=role, permissions=read["Always"])
        admin.manage("give_role", user="eve", role="first")
        counts, lock, cat = collections.Counter(), threading.Lock(), server.client("cat")

        def ask_both(client):
            for what, query in (("both", "select n, one(B where n = 2).n as m from A"), ("both, in a list", "select list(n from B) as m, count(*) as n from A"), ("A", "select n from A"), ("B", "select n from B")):
                refused, got = code(client.ask, query)
                need(refused in (None, "unknown_table", "unknown_database", "missing_permission"), f"{what}: {got}")
                need(refused or not what.startswith("both"), f"cat read both tables at once, and never could read more than one of them: {got}")
                with lock:
                    counts[what, "refused" if refused else "read"] += 1

        def ask_always(client):
            refused, got = code(client.ask, "select n from Always")
            need(not refused, f"eve always has one of the two roles, and was refused: {got}")
            with lock:
                counts["always", "read"] += 1

        def change():
            for table in ("A", "B"):
                admin.manage("grant", role="moving", permissions=read[table])
                refused, got = code(cat.ask, f"select n from {table}")
                need(not refused, f"cat was just given {table}, and is refused: {got}")
                admin.manage("revoke", role="moving", permissions=read[table])
                refused, got = code(cat.ask, f"select n from {table}")
                need(refused, f"cat just lost {table}, and still reads it: {got}")
            for given, taken in (("second", "first"), ("first", "second")):
                admin.manage("give_role", user="eve", role=given)
                admin.manage("take_role", user="eve", role=taken)

        times = while_others_ask(server, [("cat", ask_both)] * 4 + [("eve", ask_always)] * 2, change, seconds)
        print(f"  the permissions went round {times} times: {({' '.join(k): n for k, n in sorted(counts.items())})}")
        need(counts["A", "read"] > 5 and counts["B", "read"] > 5 and times > 3, "cat hardly ever read either table, so this shows nothing")


def structure(program, seconds):
    with Real(program) as server:
        server.start()
        admin = server.client()
        admin.ask("create table T (k int unique, a int, b int); create table Seen (x int, y int optional); insert into T set k = 1, a = 1, b = 2")
        ways, lock, now = collections.Counter(), threading.Lock(), [1]

        def look(client):
            refused, got = code(client.ask, "select a, b, one(T as t where t.k = 1).a as c, list(b from T) as d from T where k = 1")
            need(not refused, f"a read was refused: {got}")
            ((a, b, c, d),) = got["rows"]
            need((a, b, c, d) in ((1, 2, 1, [2]), (2, 1, 2, [1])), f"one request saw both versions: {got['rows']}")
            with lock:
                ways[a] += 1

        def write(client):
            refused, got = code(client.ask, "insert into Seen set x = one(T where k = 1).a; update Seen set y = one(T where k = 1).a where y is null", write_id=uuid7())
            need(refused in (None, "structure_changed"), f"a write was refused: {got}")
            with lock:
                ways["written" if not refused else refused] += 1

        def swap():
            admin.ask("alter table T rename column a to c; alter table T rename column b to a; alter table T rename column c to b")
            now[0] = 3 - now[0]
            seen = admin.value("select a from T where k = 1")
            need(seen == now[0], f"after swap {now}, the next request still sees the old names")

        times = while_others_ask(server, [("ann", look)] * 4 + [("ann", write)] * 2, swap, seconds)
        seen = admin.ask("select x, y, count(*) as n from Seen group by x, y")["rows"]
        print(f"  the names were swapped {times} times: {dict(ways)}. Written: {sorted(map(tuple, seen))}")
        need(all(x == y for x, y, _ in seen), f"two statements of one request saw different versions: {seen}")
        need(sum(n for _, _, n in seen) == ways["written"], f"{ways['written']} writes were done, and there are rows for {seen}")
        need(ways[1] > 5 and ways[2] > 5 and times > 3, "only one version was ever seen, so this shows nothing")


def made_again(program, seconds):
    with Real(program) as server:
        server.start()
        admin = server.client()
        server.passwords["cat"] = "the password of cat, long enough"
        admin.manage("create_user", user="cat", password=server.passwords["cat"])
        admin.manage("create_role", role="reader")
        admin.manage("give_role", user="cat", role="reader")
        cat, given, counts, turn = server.client("cat"), [-1], collections.Counter(), [0]
        read = [{"allow": "read", "database": "shop", "table": "T"}]

        def ask(client):
            refused, got = code(client.ask, "select n from T")
            need(refused in (None, "unknown_table", "unknown_database"), f"cat: {got}")
            need(refused or got["rows"] == [] or got["rows"][0][0] <= given[0], f"cat reads {got}, and was only ever given the tables up to {given[0]}")
            counts["refused" if refused else "read"] += 1

        def change():
            n = turn[0]
            make = f"create table T (n int); insert into T set n = {n}"
            if n % 2 or not n:
                if n:
                    admin.ask("drop table T with data")
                admin.ask(make)
            else:
                admin.ask(f"drop table T with data; {make}")
            refused, got = code(cat.ask, "select n from T")
            need(refused in ("unknown_table", "unknown_database"), f"table {n} is new, nobody gave it to cat, and cat got {got}")
            given[0] = n
            refused, got = code(admin.manage, "grant", role="reader", permissions=read)
            need(not refused, f"table {n} was just made, and can't be given to a role: {got}")
            need(cat.value("select n from T") == n, f"cat was just given table {n}, and can't read it")
            turn[0] += 1

        times = while_others_ask(server, [("cat", ask)] * 3, change, seconds)
        print(f"  the table was made {times} times: {dict(counts)}")
        need(times > 10 and counts["read"] > 5 and counts["refused"] > 5, "too little happened for this to show anything")


def just_then(program, _):
    # Each flush takes 400 ms longer, so there's plenty of time to begin a write before the new structure is saved.
    with Real(program, slow=(400, "databases/")) as server:
        server.start()
        admin, clerk = server.client(), server.client()
        admin.ask("create table T (n int)")
        begun, turns = 0, 12
        for turn in range(turns):
            ended = []

            def change():
                admin.ask(f"alter table T add column x{turn} int optional")
                ended.append(time.monotonic())

            t = threading.Thread(target=change)
            t.start()
            time.sleep(0.05 + 0.03 * (turn // 2))
            sent = time.monotonic()
            refused, got = code(clerk.ask, f"insert into T set n = {turn}", **({"write_id": uuid7()} if turn % 2 else {}))
            t.join()
            need(not refused, f"the structure changed once, just as a write began, and the write was refused: {got}")
            need(ended, "the structure couldn't be changed")
            begun += ended[0] > sent + 0.05
        need([n for (n,) in admin.ask("select n from T order by n")["rows"]] == list(range(turns)), "a write that began during a change isn't there once")
        print(f"  {begun} of {turns} writes began while a change to the structure was being saved")
        need(begun > turns / 2, "hardly any write began at the right moment, so this shows nothing")


def no_answer(program, _):
    with Real(program, memory_mb=64, work=2_000_000) as server:
        server.start()
        c = server.client()
        c.ask("create table T (n int); create table Long (words text); insert into T set n = 0")
        c.ask(";".join(f"insert into Long set words = $w" for _ in range(300)), {"w": "x" * 6000})
        change = "update T set n = n + 1 where true; "
        cases = [
            # What it asks after the change, what else the request says, and the code.
            ("select words from Long", {"row_limit": 5}, "too_many_rows"),
            ("select words from Long", {}, "reply_too_big"),
("select list(words from Long) as a, list(words from Long) as b, list(words from Long) as c, list(words from Long) as d, list(words from Long) as e from T", {}, "row_too_big"),
            ("select list(b.words from Long as b where b.words = a.words) as w from Long as a", {}, "memory_limit"),
            ("select count(*) as n from Long as a where exists(Long as b where exists(Long as c where a.words = b.words and b.words != c.words))", {}, "work_limit"),
            ("select 1 / (n - n) as n from T", {}, "divide_by_zero"),
        ]
        for query, more, wanted in cases:
            # With an ID, the whole answer is saved. So the limit on that comes first for the two long ones.
            for with_id in {"reply_too_big": (True,), "row_too_big": (False,)}.get(wanted, (False, True)):
                sent = {**more, "write_id": uuid7()} if with_id else more
                refused, got = code(c.ask, change + query, **sent)
                need(refused == wanted, f"{query[:60]}: this should be refused with {wanted}, and it was {got if refused else str(got)[:200]}")
                need(got.maybe_done is False, f"{wanted}: it doesn't know whether it happened")
                need(c.value("select n from T") == 0, f"{wanted}: the answer couldn't be made, and the change before it is there")
                if with_id:
                    again = code(c.ask, change + query, **sent)
                    need(again[0] == wanted and again[1].error == got.error, f"{wanted}: sent again it got {again[1]}")
                    need(got.settled is True, f"{wanted}: it isn't the final answer")
        need(c.ask(change + "select n from T")["rows"] == [[1]], "a write with an answer didn't happen")
        print(f"  {len(cases)} kinds of answers couldn't be made, and nothing changed")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--only", default="")
    options.add_argument("--seconds", type=float, default=15)
    given = options.parse_args()
    checks = (permissions, structure, made_again, just_then, no_answer)
    if not any(given.only in check.__name__.replace("_", " ") for check in checks):
        sys.exit(f"nothing here is called {given.only}")
    program, problems = given.program or build(), 0
    for check in checks:
        name = check.__name__.replace("_", " ")
        if given.only not in name:
            continue
        print(name, flush=True)
        try:
            check(program, given.seconds)
            print("  fine", flush=True)
        except Bad as e:
            problems += 1
            print(f"PROBLEM  {e}", flush=True)
        except (Exception, SystemExit):
            problems += 1
            print(f"PROBLEM  {name} broke: {traceback.format_exc()[-900:]}", flush=True)
    if problems:
        sys.exit(f"{problems} problems")


if __name__ == "__main__":
    main()
