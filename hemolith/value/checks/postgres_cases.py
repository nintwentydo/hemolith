#!/usr/bin/env python3
"""Asks Postgres the same questions, and writes its answers in the form make_cases.py uses.

    docker run -d --rm --name hemolith-values -e POSTGRES_PASSWORD=x -p 127.0.0.1::5432 postgres:18-alpine
    python3 postgres_cases.py FILE [seed] [size]
    HEMOLITH_VALUE_CASES=FILE blood test hemolith/value -k Python

Where Hemolith differs from Postgres on purpose, there's a comment here saying so, and the case is
turned into what Hemolith promises or left out.
"""

import subprocess
import sys

from make_cases import DAY, Dec, Picker, dec_text, date_text, hexed, text_near, time_near, time_text, tok, ts_text

SETUP = """
set timezone = 'UTC'; set datestyle = 'ISO, YMD'; set extra_float_digits = 1;
create or replace function pg_temp.ask(q text) returns text language plpgsql as $$
declare r text; m text;
begin
  execute q into r;
  return coalesce(r, '-');
exception when others then
  get stacked diagnostics m = message_text;
  return '!' || case when sqlstate = '22012' then 'divide_by_zero'
                     when m like '%underflow%' then 'underflow'
                     when sqlstate = '22003' then 'overflow'
                     when sqlstate = '22008' or sqlstate = '22009' then 'out_of_range'
                     else 'bad_text' end;
end $$;
"""


def postgres(sql):
    done = subprocess.run(["docker", "exec", "-i", "hemolith-values", "psql", "-U", "postgres", "-AtqX", "-v", "ON_ERROR_STOP=1"],
                          input=SETUP + sql, capture_output=True, text=True)
    if done.returncode:
        sys.exit(done.stderr[:2000])
    return done.stdout.split("\n")[:-1]


SQL_TYPES = {"int": "bigint", "dec": "numeric", "flt": "float8", "txt": 'text collate "C"', "byt": "bytea", "bool": "boolean",
             "date": "date", "time": "time", "ts": "timestamptz", "ref": "uuid"}


def literal(v, kind):
    if v is None:
        return "null::" + SQL_TYPES[kind]
    x = v[1]
    text = {"dec": lambda: dec_text(x), "flt": lambda: repr(x), "txt": lambda: x, "byt": lambda: "\\x" + x.hex(),
            "date": lambda: date_text(x), "time": lambda: time_text(x), "ts": lambda: ts_text(x), "ref": lambda: str(x[1])}
    text = text.get(kind, lambda: str(x))()
    return "'%s'::%s" % (text.replace("'", "''"), SQL_TYPES[kind])


def quoted(sql):
    return "'" + sql.replace("'", "''") + "'"


def main():
    path, seed, size = sys.argv[1], int((sys.argv + ["7"])[2]), int((sys.argv + ["", "4"])[3 if len(sys.argv) > 3 else -1])
    p, out = Picker(seed), []
    r = p.r

    def value(kind):
        # Postgres text can't hold a zero byte. Hemolith's can.
        t = {"dec": "dec:%d" % p.places(), "ref": "ref:4"}.get(kind, kind)
        v = p.value(t, 0.1)
        return ("txt", v[1].replace("\0", "\x01")) if v and kind == "txt" else v

    # The order of one or two fields, in every direction, with missing values last. Postgres needs
    # `nulls last` to say so for descending.
    asked, blocks = [], []
    for kind in list(SQL_TYPES) * 3 * size:
        other = r.choice(list(SQL_TYPES))
        kinds, downs = [kind, other], [r.random() < 0.5, r.random() < 0.5]
        rows = [[value(kind), value(other)] for _ in range(6)]
        rows += [[r.choice(rows)[0], value(other)] for _ in range(18)]
        order = ", ".join("%s %s nulls last" % (c, "desc" if d else "asc") for c, d in zip("ab", downs))
        asked.append("select string_agg(i || ':' || k, ' ' order by k, i) from (select i, dense_rank() over (order by %s) k from (values %s) t(i, a, b)) s;"
                     % (order, ", ".join("(%d, %s, %s)" % (i, literal(a, kind), literal(b, other)) for i, (a, b) in enumerate(rows))))
        blocks.append((kinds, downs, rows))
    for (kinds, downs, rows), line in zip(blocks, postgres("\n".join(asked))):
        types = [{"dec": "dec:28", "ref": "ref:4"}.get(k, k) for k in kinds]
        out.append("sorted " + " ".join(t + ("/down" if d else "/up") for t, d in zip(types, downs)))
        last = None
        for part in line.split(" "):
            i, rank = part.split(":")
            out.append("%s %s" % ("same" if rank == last else "next", " ".join(map(tok, rows[int(i)]))))
            last = rank

    # Comparisons with a missing side, and int against decimal. Postgres turns an int into a float
    # before it compares them, which calls 2^53 + 1 equal to 2^53, so int against float is left out.
    asked, pairs = [], []
    for _ in range(300 * size):
        kind = r.choice(list(SQL_TYPES))
        a, b, other = value(kind), value(kind), kind
        if kind == "int" and r.random() < 0.5:
            b, other = value("dec"), "dec"
        x, y = literal(a, kind), literal(b, other)
        asked.append("select case when {0} < {1} then 'less' when {0} = {1} then 'equal' when {0} > {1} then 'greater' else 'unknown' end;".format(x, y))
        pairs.append("compare %s %s" % (tok(a), tok(b)))
    out += ["%s = %s" % x for x in zip(pairs, postgres("\n".join(asked)))]

    # Three-way logic.
    words = {"true": "true", "false": "false", "unknown": "null::boolean"}
    asked, pairs = [], []
    for a in words:
        for b in words:
            for op in ("and", "or"):
                asked.append("select coalesce((%s %s %s)::text, 'unknown');" % (words[a], op, words[b]))
                pairs.append("logic %s %s %s" % (op, a, b))
        asked.append("select coalesce((not %s)::text, 'unknown');" % words[a])
        pairs.append("logic not %s" % a)
    out += ["%s = %s" % x for x in zip(pairs, postgres("\n".join(asked)))]

    # Arithmetic. Postgres truncates `5 / 2` and rounds a long quotient, so only `+ - *` are asked for
    # as they are. A quotient is asked for with 60 spare places and then rounded, which is
    # `divide_rounded`. Its numeric can hold more digits than ours. A rounded answer that's too long
    # for us is an overflow, and the other ones that are too long are left to make_cases.py.
    asked, pairs = [], []
    symbols = {"add": "+", "sub": "-", "mul": "*", "div": "/"}
    for _ in range(400 * size):
        kind = r.choice(["int", "dec", "flt"])
        op = r.choice(["add", "sub", "mul"] + ["div"] * (kind == "flt"))
        a, b = value(kind), value(kind)
        asked.append("select pg_temp.ask(%s);" % quoted("select %s %s %s" % (literal(a, kind), symbols[op], literal(b, kind))))
        pairs.append((kind, "math %s %s %s" % (op, tok(a), tok(b))))
    for _ in range(200 * size):
        a, b, places = ("dec", p.dec()), ("dec", p.dec()), p.places()
        if r.random() < 0.4:
            a, b = ("dec", Dec(r.choice((1, -1)) * (r.randint(0, 9999) * 10 + 5), min(28, places + 1))), ("dec", Dec(1, 0))
        asked.append("select pg_temp.ask(%s);" % quoted("select round(%s * 1e60::numeric / %s * 1e-60::numeric, %d)" % (literal(a, "dec"), literal(b, "dec"), places)))
        pairs.append(("dec", "round %d %s %s" % (places, tok(a), tok(b))))
    for (kind, question), said in zip(pairs, postgres("\n".join(asked))):
        if said[0] not in "!-" or len(said) > 1 and said[0] == "-":
            if kind == "dec":
                digits = said.lstrip("-").replace(".", "")
                if int(digits) >= 2**96 and question.startswith("round"):
                    out.append("%s = !overflow" % question)
                    continue
                if int(digits) >= 2**96 or len(said.partition(".")[2]) > 28:
                    continue
                # Postgres keeps no sign on a zero either, so the text matches as it is.
            said = tok(("flt", float(said) + 0.0)) if kind == "flt" else "%s:%s" % (kind, said)
        out.append("%s = %s" % (question, said))

    # Totals. Postgres says null for a sum of no rows and Hemolith says 0, so there's always a row.
    asked, pairs = [], []
    for _ in range(150 * size):
        kind, rule = r.choice(["int", "dec"]), r.choice(["sum", "count", "min", "max"])
        values = [value(kind) for _ in range(r.randint(1, 8))]
        if r.random() < 0.1:
            values = [None] * 3
        asked.append("select pg_temp.ask(%s);" % quoted("select %s(x) from (values %s) t(x)" % (rule, ", ".join("(%s)" % literal(v, kind) for v in values))))
        pairs.append((kind, rule, "%s %s %s" % (rule, "dec:0" if kind == "dec" else kind, " ".join(map(tok, values)))))
    for (kind, rule, question), said in zip(pairs, postgres("\n".join(asked))):
        if said != "-":
            digits = said.lstrip("-").replace(".", "")
            if kind == "dec" and int(digits) >= 2**96 and rule == "sum":
                continue
            if kind == "int" and rule == "sum" and not -(2**63) <= int(said) < 2**63:
                # Postgres gives a sum of ints as a numeric. Ours is an int, so it has to fit.
                said = "!overflow"
            else:
                said = "%s:%s" % ("int" if rule == "count" else kind, said)
        # Postgres keeps whichever of two equal numerics came first, so its places depend on the order
        # of the rows. Ours don't, so min and max are compared as numbers.
        if rule in ("min", "max") and kind == "dec":
            continue
        out.append("%s = %s" % (question, said))

    # Dates, times and timestamps that Postgres reads and Hemolith should too. Postgres rounds a
    # seventh digit, takes `24:00`, `:60`, a time with no seconds and a missing time zone, and reads many
    # other spellings. We refuse all of those, so only the ones we accept are compared, and a count of the
    # rest is shown.
    from make_cases import read, Refused

    asked, pairs, stricter = [], [], 0
    for _ in range(500 * size):
        t = r.choice(["date", "time", "ts", "ts"])
        text = r.choice([text_near, time_near])(p, t)
        try:
            read(t, text)
            ours = True
        except Refused:
            ours = False
        sql = {"date": "select (%s::date - date '1970-01-01')::text", "time": "select (extract(epoch from %s::time) * 1000000)::bigint::text",
               "ts": "select (extract(epoch from %s::timestamptz) * 1000000)::bigint::text"}[t] % quoted(text)
        asked.append("select pg_temp.ask(%s);" % quoted(sql))
        pairs.append((t, text, ours))
    show = {"date": date_text, "time": time_text, "ts": ts_text}
    for (t, text, ours), said in zip(pairs, postgres("\n".join(asked))):
        if ours:
            out.append("read %s %s = %s" % (t, hexed(text), said if said[0] == "!" else "%s:%s" % (t, show[t](int(said)))))
        elif said[0] != "!":
            stricter += 1

    # How a moment prints.
    asked, moments = [], []
    for _ in range(200 * size):
        us = max(-62135596800000000, min(253402300799999999, p.days() * DAY + p.micros()))
        moments.append(us)
        # Multiplying an interval by a number goes through a float in Postgres, so it's added up from text.
        asked.append("""select to_char(to_timestamp(0) + '%d days %d microseconds'::interval, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"');""" % divmod(us, DAY))
    for us, said in zip(moments, postgres("\n".join(asked))):
        # Hemolith drops zeros at the end of the fraction.
        head, fraction = said[:-1].split(".")
        out.append("moment %d = %s" % (us, head + ("." + fraction.rstrip("0") if fraction.strip("0") else "") + "Z"))

    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")
    print(len(out), "lines,", stricter, "dates and times that Postgres accepts and Hemolith refuses")


main()
