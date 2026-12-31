"""Plants one mistake at a time in a copy of the reference, and shows which questions notice.

python3 conformance/mutants.py                    fails if a mistake gets past every question
python3 conformance/mutants.py --with-generator   gives those mistakes to generate.py or changes.py as well
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from conformance.reader import Reader  # noqa: E402
from conformance.run import HERE, ask_all  # noqa: E402
from conformance.structure_mutants import MISTAKES as STRUCTURE  # noqa: E402
from conformance.targets import LATE, Program  # noqa: E402

# (what the mistake is, the file, the exact text, what replaces it)
MISTAKES = [
    # Reading the text
    ("or binds tighter than and", "text.py", 'self.logic("or", lambda: self.logic("and", self.negation))',
     'self.logic("and", lambda: self.logic("or", self.negation))'),
    ("+ and * are worked out left to right", "text.py", 'self.arithmetic(("+", "-"), lambda: self.arithmetic(("*", "/"), self.signed))',
     'self.arithmetic(("+", "-", "*", "/"), self.signed)'),
    ("comparisons can be chained", "text.py", '            if found:\n                self.fail("Comparisons',
     '            if False:\n                self.fail("Comparisons'),
    ("the smallest int can't be written", "text.py", '        if self.now.kind == "number":\n            number', '        if False:\n            number'),
    ("a doubled quote stays doubled", "text.py", 'Literal(token.at, token.end, "text", token.text[1:-1].replace("\'\'", "\'"))',
     'Literal(token.at, token.end, "text", token.text[1:-1])'),
    ("function names need lower case", "text.py", "function, how, args, small = name.word,", "function, how, args, small = name.text,"),
    ("references can name a field", "text.py", "constraint\n    references", "constraint"),
    ("limit can't name a field", "text.py", "select from where having", "select from where limit having"),
    ("nesting goes to 129 levels", "text.py", "MOST_LEVELS = 128", "MOST_LEVELS = 129"),
    ("nesting stops at 127 levels", "text.py", "MOST_LEVELS = 128", "MOST_LEVELS = 127"),
    ("lists go 33 deep", "check.py", "MOST_LISTS = 32 ", "MOST_LISTS = 33 "),
    ("lists stop at 31 deep", "check.py", "MOST_LISTS = 32 ", "MOST_LISTS = 31 "),
    ("only the first thing in a list can make it deeper", "check.py", "max(map(lists_deep, type.items), default=0)", "max(map(lists_deep, type.items[:1]), default=0)"),
    ("every thing in a list makes it deeper", "check.py", "max(map(lists_deep, type.items), default=0)", "sum(map(lists_deep, type.items))"),
    ("a long sum is one level", "text.py", "found = max(found, depth(value)) + 1\n            return found", "found = max(found, depth(value))\n            return found + 1"),
    ("each and is a level", "text.py", "            inside = tree.parts\n", "            return len(tree.parts) + max(map(depth, tree.parts))\n"),
    ("a dot can follow anything", "text.py", "            if not (isinstance(value, (Name, Dot)) or isinstance(value, Call) and value.name == \"one\"):", "            if False:"),
    ("a dot can follow a number", "text.py", "            if not (isinstance(value, (Name, Dot)) or", "            if not (isinstance(value, (Name, Dot)) or isinstance(value, Literal) and value.kind == \"number\" or"),
    ("a dot can follow any function", "text.py", "isinstance(value, Call) and value.name == \"one\"):", "isinstance(value, Call)):"),
    ("a dot can't follow brackets", "text.py", "        at, value = self.now.at, self.simple()\n", "        at, value = self.now.at, self.simple()\n        if self.now.word == \".\" and self.tokens[self.pos - 1].word == \")\" and not isinstance(value, Call):\n            self.fail(\"A dot can't follow brackets.\")\n"),
    ("a small table can be in brackets", "text.py", "        source = source or self.small_table()\n", "        source = source or (self.dots() if self.now.word == \"(\" else self.small_table())\n"),
    ("exists takes the small tables of one(…)", "text.py", "        source = source or self.small_table()\n        base = source\n",
     "        loose = not source and self.now.word == \"one\" and self.ahead().word == \"(\"\n"
     "        source = source or (self.dots() if loose else self.small_table())\n        base = Name(source.at, source.end, \"\") if loose else source\n"),
    ("a quoted name is a table", "text.py", "        name = self.name(\"a table or a small table\")\n        value = Name(name.at, name.end, name.text)",
     "        name = self.take() if self.now.kind == \"text\" else self.name(\"a table or a small table\")\n"
     "        value = Name(name.at, name.end, name.text.strip(\"'\"))"),
    ("count takes the small tables of one(…) with where", "text.py", "        if not isinstance(base, Name):\n", "        if not isinstance(base, (Name, Call)):\n"),
    ("count takes a value with where", "text.py", "        if not isinstance(base, Name):\n", "        if not isinstance(base, (Name, Literal)):\n"),
    ("a dot is a level", "text.py", "                tree = tree.base\n            return depth(tree)", "                return 1 + depth(tree.base)\n            return depth(tree)"),
    ("a comparison isn't a level", "text.py", "            inside = [tree.left, tree.right]", "            return max(depth(tree.left), depth(tree.right))"),
    ("a function isn't a level", "text.py", "            inside = [*tree.args, *([tree.small] if tree.small else [])]", "            return max(map(depth, [*tree.args, *([tree.small] if tree.small else [])]), default=1)"),
    ("not, a minus and is null aren't levels", "text.py", "            inside = [tree.value]", "            return depth(tree.value)"),
    ("a where inside a function adds no levels", "text.py", "[tree.source, *([tree.where] if tree.where else []), *", "[tree.source, *"),
    ("a name can have 64 letters", "text.py", "MOST_NAME = 63", "MOST_NAME = 64"),
    ("a name can have 62 letters", "text.py", "MOST_NAME = 63", "MOST_NAME = 62"),
    ("007 is 7", "text.py", 're.match("0[0-9]", match[0])', "False"),
    ("0.5 has too many zeros", "text.py", 're.match("0[0-9]", match[0])', 're.match("0[0-9.]", match[0])'),
    ("1e3 is an int", "values.py", "return None if math.isinf(value) or lost else (FLOAT, value + 0.0)", "return None if math.isinf(value) or lost else (INT, int(value))"),
    ("1e-400 is 0", "values.py", "math.isinf(value) or lost", "math.isinf(value)"),
    ("1e400 is infinity", "values.py", "math.isinf(value) or lost", "lost"),
    ("a written decimal has 29 digits", "values.py", "MOST_DIGITS = 28", "MOST_DIGITS = 29"),
    ("a written decimal has 27 digits", "values.py", "MOST_DIGITS = 28", "MOST_DIGITS = 27"),
    ("a zero in front counts as a digit", "values.py", 'text).lstrip("0")) > MOST_DIGITS', "text)) > MOST_DIGITS"),
    ("zeros at the end aren't digits", "values.py", 'text).lstrip("0")) > MOST_DIGITS', 'text).strip("0")) > MOST_DIGITS'),
    ("a parameter has 28 digits too", "values.py", "def fits_decimal(value, places):\n", "def fits_decimal(value, places):\n    if abs(value.numerator) >= 10**28:\n        return False\n"),
    ("a typed literal is only text", "check.py", "if tree.kind in t.TYPED:", "if tree.kind in t.TYPED:\n            return Value(TEXT, tree.at, said, 'text', tree.value, 'quoted')\n        if False:"),
    ("a typed ID can't meet a reference", "check.py", 'soft == "uuid" and kind in ("id", "row")', 'soft == "uuid" and kind in ("id",)'),
    ("a typed ID with no table can set a reference to several", "check.py", 'node.type.name == "id" and node.type.tables and', 'node.type.name == "id" and'),
    ("a field can have two checks, and the last one counts", "text.py", "if token.word in seen:", 'if token.word in seen and token.word != "check":'),
    ("an option can be there twice", "text.py", "if token.word in seen:", 'if token.word in seen and token.word == "check":'),
    ("any field can have a delete rule", "text.py", 'if type != "references" and (delete or', "if type != \"references\" and ("),
    ("any field can have a way back", "text.py", '(delete or token.word == "inverse")', "delete"),
    ("an end of a two-way link can have a way back", "schema.py", 'if ends.both_ways and f.back:', 'if False:'),
    ("only the first end can't have a way back", "schema.py", 'if ends.both_ways and f.back:', 'if ends.both_ways and f.back and name == ends.a:'),
    ("only the second end can't have a way back", "schema.py", 'if ends.both_ways and f.back:', 'if ends.both_ways and f.back and name == ends.b:'),
    ("no end can have a way back, even one way", "schema.py", 'if ends.both_ways and f.back:', 'if f.back:'),
    ("no field beside a two-way link can have a way back", "schema.py", 'if ends.both_ways and f.back:', 'if ends.both_ways and any(x.back for x in table.fields.values()):'),
    ("a float too small to hold becomes 0", "values.py", "if value and not nearest:", "if False:"),
    ("any float that comes to 0 is too small", "values.py", "if value and not nearest:", "if not nearest:"),
    ("a small average becomes 0", "evaluate.py", "        return to_float(whole, at)", "        return whole.numerator / whole.denominator + 0.0 if abs(whole) < 1 else to_float(whole, at)"),
    ("a small product becomes 0", "evaluate.py", '{"+": a + b, "-": a - b, "*": a * b}[sign], at)', '{"+": a + b, "-": a - b, "*": Fraction(float(a) * float(b)) if abs(a * b) < 1 else a * b}[sign], at)'),
    ("a small quotient becomes 0", "evaluate.py", 'to_float(a / b if sign == "/"', 'to_float((Fraction(float(a) / float(b)) if abs(a / b) < 1 else a / b) if sign == "/"'),
    ("type words need lower case", "text.py", "if token.word in TYPED and self.ahead()", "if token.text in TYPED and self.ahead()"),
    ("a field can't be called date", "text.py", 'if token.word in TYPED and self.ahead().kind == "text":', "if token.word in TYPED:"),
    ("update one set changes a table called set", "text.py", 'one = one and self.ahead(2).word == "set"', 'one = one or self.ahead(2).word == "set"'),
    ("update one never finds a table called one", "text.py", 'if self.ahead().word == "set":', "if False:"),
    ("create index forgets the rows", "database.py", "self.rows.setdefault(name, {})", "self.rows[name] = {}"),
    ("two indexes can share a name", "schema.py", "if new.name and any(", "if False and any("),
    ("two tables can each have an index with one name", "schema.py", "for t in self.schema.tables.values() for i in (*t.indexes, *t.searched)]", "for t in [table] for i in (*t.indexes, *t.searched)]"),
    ("the same index can be made twice", "schema.py", 'if index in found:', 'if False:'),
    ("indexes on the same fields in another order clash", "schema.py", 'if index in found:', 'if any(set(index[0]) == set(other[0]) for other in found):'),
    ("an index can go inside create table", "text.py", 'self.fail("An index goes on its own, as in create index on Order (customer).")', "self.take()\n                self.names()"),
    ("a unique rule can be there twice", "schema.py", "if any(set(names) == set(other)", "if any(False"),
    ("a unique rule in another order is another rule", "schema.py", "if any(set(names) == set(other)", "if any(tuple(names) == other"),
    ("a check can be there twice", "structure.py", 'if any(same_check(check, other) for other in table.checks[:n]):', 'if False:'),
    ("a check with other spacing is another check", "structure.py", 'if any(same_check(check, other) for other in table.checks[:n]):', 'if any(check[1] == other[1] for other in table.checks[:n]):'),
    ("a rule can use id", "schema.py", '            if name == "id":\n                raise Refused("bad_rule", f"{what}', '            if name == "id":\n                continue\n                raise Refused("bad_rule", f"{what}'),
    ("a choice has 255 letters, not bytes", "schema.py", "len(name.encode())", "len(name)"),
    ("a choice has 254 bytes", "schema.py", "MOST_CHOICE = 255", "MOST_CHOICE = 254"),
    ("a choice can have a line break", "schema.py", 'c < " "', 'c < "\\n"'),
    ("a choice can have the first control characters", "schema.py", 'c < " "', '"\\t" <= c < " "'),
    ("a missing where is only a syntax error", "text.py", 'if self.now.kind == "end" or self.now.word == ";":\n            raise Refused("needs_where"',
     'if False:\n            raise Refused("needs_where"'),
    ("a dotted heading keeps its dots", "text.py", "isinstance(value, (Name, Dot)) and last.kind", "isinstance(value, Name) and last.kind"),
    ("a heading loses its spacing", "text.py", "self.text[self.tokens[first].at:last.end]",
     '" ".join(self.text[self.tokens[first].at:last.end].split())'),
    ("desc does nothing", "text.py", 'down = self.eat("desc")', 'down = self.eat("desc") and False'),
    ("== means =", "text.py", 'self.fail(HINTS["=="])', "self.take()"),
    ("exists takes a limit", "text.py", 'if function == "list":\n            return Small', 'if True:\n            return Small'),
    # Values
    ("an int stops one short of its least", "values.py", "INT_LEAST, INT_MOST = -(2**63),", "INT_LEAST, INT_MOST = -(2**63) + 1,"),
    ("an int goes one past its most", "values.py", "-(2**63), 2**63 - 1", "-(2**63), 2**63"),
    ("a decimal is half the size", "values.py", "DECIMAL_SIZE = 2**96", "DECIMAL_SIZE = 2**95"),
    ("a big int is sent as a number", "values.py", "value if abs(value) <= SAFE_INT else str(value)", "value"),
    ("2^53 is sent as a number", "values.py", "SAFE_INT = 2**53 - 1", "SAFE_INT = 2**53"),
    ("a decimal is cut to fit its field", "values.py", "return scaled.denominator == 1 and abs(scaled) < DECIMAL_SIZE",
     "return abs(scaled) < DECIMAL_SIZE"),
    ("a division keeps its last zeros", "values.py", "places = places_needed(value)\n    whole", "places = max(2, places_needed(value))\n    whole"),
    ("a time zone is added, not taken away", "values.py", 'moment - ahead if found[3] == "+" else moment + ahead',
     'moment + ahead if found[3] == "+" else moment - ahead'),
    ("a time zone is ignored", "values.py", "    if found[3]:\n", "    if False:\n"),
    ("a time keeps its last zeros", "values.py", '.rstrip("0") if value.microsecond', ' if value.microsecond'),
    ("a time zone can be 23:59 from UTC", "values.py", "if hours > 15 or", "if hours > 23 or"),
    ("a time zone can be 16:00 from UTC", "values.py", "if hours > 15 or", "if hours * 60 + minutes > 960 or"),
    ("a time zone's minutes stop at 14 hours", "values.py", "if hours > 15 or", "if hours * 60 + minutes > 14 * 60 or"),
    ("a small z can end a timestamp", "values.py", r"(?:Z|([+-])", r"(?:[Zz]|([+-])"),
    ("a time zone can do without its colon", "values.py", r"([+-])(\d\d):(\d\d))", r"([+-])(\d\d):?(\d\d))"),
    ("a time zone behind UTC can have 60 minutes", "values.py", "or minutes > 59:", "or minutes > 59 and found[3] == '+':"),
    ("-00:00 isn't a time zone", "values.py", "or minutes > 59:", "or minutes > 59 or found[3] == '-' and not (hours or minutes):"),
    ("a space can stand for the T", "values.py", r'r"(\d{4}-\d\d-\d\d)T(', r'r"(\d{4}-\d\d-\d\d)[T ]('),
    ("a time keeps up to 9 digits and cuts them to 6", "values.py", r"(\d{1,6}))?", r"(\d{1,6})\d{0,3})?"),
    ("-0.0 gets out", "values.py", "return value + 0.0\n", "return value\n"),
    ("enums sort by their text", "values.py", "Choice(type.choices.index(text), text)", "Choice(0, text)"),
    ("an ID keeps its capitals", "values.py", "return text.lower() if re.fullmatch(form", "return text if re.fullmatch(form"),
    ("any UUID will do", "values.py", "[0-9a-f]{4}-7[0-9a-f]{3}-", "[0-9a-f]{4}-[0-9a-f]{4}-"),
    ("JSON can be a bare null", "values.py", "if value is None:\n            raise Refused(\"bad_value\", \"A JSON field",
     "if False:\n            raise Refused(\"bad_value\", \"A JSON field"),
    ("JSON keeps the last of two equal names", "values.py", "return found if len(found) == len(pairs) else", "return found if True else"),
    ("JSON rounds a long number", "values.py", "return value if same else", "return value if math.isfinite(value) else"),
    # Tables
    ("a two-way link can have one unique end", "schema.py", "& set(names)) == 1:", "& set(names)) == 9:"),
    ("a required reference can be cleared", "schema.py", 'if f.on_delete == "set null" and not f.optional:', "if False:"),
    ("an end can be optional", "schema.py", 'f.type.name != "row" or f.optional or len', 'f.type.name != "row" or len'),
    ("a two-way link can join two tables", "schema.py", "if ends.both_ways and a != b:", "if False:"),
    ("unique beside a field does nothing", "schema.py", "            if f.unique:\n", "            if False:\n"),
    ("a way back can hide a field", "schema.py", 'name == "id" or name in table.fields or name in table.ways', 'name in table.ways'),
    ("JSON can be unique", "schema.py", 'if table.fields[name].type.name not in SORTABLE | {"row"}:', 'if False:'),
    # Names and types
    ("an outer alias beats an own field", "check.py", "if scope.row and tree.name in self.names(scope.row, scope.fields, tree.at):\n            return",
     "if scope.row and tree.name in self.names(scope.row, scope.fields, tree.at) and not (scope.outer and scope.outer.alias == tree.name):\n            return"),
    ("a field beats a heading in order by", "check.py", "if headings and scope.headings and tree.name in scope.headings[0]:",
     "if headings and scope.headings and tree.name in scope.headings[0] and self.find(tree, scope) is None:"),
    ("a heading only counts on its own in order by", "check.py", 'self.sortable(self.expression(tree, scope), "order by")',
     'self.sortable(self.expression(tree, scope if isinstance(tree, t.Name) else replace(scope, headings=None)), "order by")'),
    ("two headings can be the same", "check.py", "if c.heading in headings:", "if False:"),
    ("statements are checked one at a time", "check.py", "plans = [self.statement(s) for s in statements]", "plans = (self.statement(s) for s in statements)"),
    ("a total can follow a dot", "check.py", "if not tree.how and self.dotted(arg, level):", "if False:"),
    ("sum(all …) is refused through a dot", "check.py", "if not tree.how and self.dotted(arg, level):", "if self.dotted(arg, level):"),
    ("a row can be counted without distinct", "check.py", 'elif arg.type.name == "row":\n                raise Refused("count_row"',
     'elif False:\n                raise Refused("count_row"'),
    ("sum(distinct …) is allowed", "check.py", 'if tree.how == "distinct" and tree.name in ("sum", "avg"):', "if False:"),
    ("a field can be compared with itself", "check.py", "if isinstance(left, (Get, Row)) and left == right:", "if False:"),
    ("a written null can be a condition", "check.py", "if isinstance(node, Value) and node.type == NULL and not node.soft:", "if False:"),
    ("= null is allowed", "check.py", 'if isinstance(side, t.Literal) and side.kind == "null":', "if False:"),
    ("a column can vary in a group", "check.py", "            for node in every:\n                self.fixed(node, group)", "            pass"),
    ("a group key can't start a longer sum", "check.py", "for n in range(len(node.rest) - 1, 0, -1):", "for n in ():"),
    ("a grouped expression can't be selected", "check.py", "if node in group or isinstance(node, (Total, Heading)):",
     "if node in group and isinstance(node, Get) or isinstance(node, (Total, Heading)):"),
    ("having works with no group", "check.py", "if having and not total:", "if False:"),
    ("distinct can be sorted by anything", "check.py", "        if s.distinct:\n            self.selected_only(order, columns)", "        pass"),
    ("a list(distinct …) can be sorted by anything", "check.py", "            if tree.how:\n                self.selected_only(order, args)", "            pass"),
    ("a constant can sort", "check.py", 'if self.constant(node):\n            raise Refused("bad_sort", f"{node.said!r} is the same for every row, so it can\'t sort',
     'if False:\n            raise Refused("bad_sort", f"{node.said!r} is the same for every row, so it can\'t sort'),
    ("a route can have no steps", "check.py", "if value is None or value < least:", "if value is None or value < 0:"),
    ("an optional cost is fine", "check.py", "if f.type != INT or f.optional or not any(", "if f.type != INT or not any("),
    ("a cost needs no check", "check.py", "not any(self.keeps_positive(c, f.name) for c, _ in table.checks)", "False"),
    ("a cost can be -1", "check.py", 'sign == ">" and right.value >= -1', 'sign == ">" and right.value >= -2'),
    ("* keeps the larger number of places", "check.py", 'places = sum(p) if sign == "*" else max(p)', "places = max(p)"),
    ("+ keeps the smaller number of places", "check.py", 'places = sum(p) if sign == "*" else max(p)', 'places = sum(p) if sign == "*" else min(p)'),
    ("floats mix with exact numbers", "check.py", "if {a, b} <= {FLOAT, NULL}:", "if True:"),
    ("quoted text can be a number", "check.py", 'if soft == "param" and kind in ("int", "decimal"):', 'if kind in ("int", "decimal"):'),
    ("a text parameter can't be a number", "check.py", 'if soft == "param" and kind in ("int", "decimal"):', "if False:"),
    ("a stored end of a two-way link can be read", "check.py", "in (ends.a, ends.b) and not scope.rule:", "in (ends.a, ends.b) and False:"),
    ("rows of different tables can be compared", "check.py", "return bool(set(a.tables) & set(b.tables))", "return True"),
    ("enums with different choices can be compared", "check.py", 'return a.name != "enum" or a.choices == b.choices', "return True"),
    ("an alias further out can be used again", "check.py", "if around.alias == alias:", "if False:"),
    ("a route can go on into another table", "check.py", "if start != end and steps != 1:", "if False:"),
    # Conditions
    ("comparing a missing value is false", "evaluate.py", "if a is None or b is None:\n        return None\n    match sign:",
     "if a is None or b is None:\n        return False\n    match sign:"),
    ("not of a missing value is true", "evaluate.py", "return None if value is None else not value", "return not value"),
    ("and/or treat missing as false", "evaluate.py", "            if value is None:\n                result = None", "            if value is None:\n                result = False"),
    ("and/or work from the right", "evaluate.py", "for part in node.parts:", "for part in reversed(node.parts):"),
    ("where keeps rows that aren't certain", "evaluate.py", "self.value(plan.where, f) is True", "self.value(plan.where, f) is not False"),
    ("a small table's where keeps rows that aren't certain", "evaluate.py", "self.value(node.where, f) is True", "self.value(node.where, f) is not False"),
    ("having keeps groups that aren't certain", "evaluate.py", "self.value(plan.having, f) is True", "self.value(plan.having, f) is not False"),
    ("a one(…) is only looked up when it's needed", "evaluate.py", 'if isinstance(n, Local) and n.function == "one" and not outer_levels(n):', "if False:"),
    ("one(…) takes the first of several", "evaluate.py", "if len(frames) != 1:", "if not frames:"),
    # Totals
    ("a sum of no rows is missing", "evaluate.py", 'if function == "sum" and not values:', "if False:"),
    ("a sum of only missing values is 0", "evaluate.py", "if not known:\n        return None", 'if not known:\n        return 0 if function == "sum" else None'),
    ("count includes missing values", "evaluate.py", 'if function == "count":\n        return len(known)', 'if function == "count":\n        return len(values)'),
    ("count(distinct …) counts repeats", "evaluate.py", "known = list(dict.fromkeys(known))", "pass"),
    ("avg divides by every row", "evaluate.py", "whole /= len(known)", "whole /= len(values)"),
    ("a sum has to fit on the way", "evaluate.py", "whole = sum(map(Fraction, known))",
     "whole = Fraction(0)\n    for v in known:\n        whole = exact(whole + v, type, at) if type == INT else whole + Fraction(v)"),
    ("a total of floats is rounded at every step", "evaluate.py", "return to_float(whole, at)\n", 'if function == "avg":\n            return to_float(whole, at)\n        rough = 0.0\n        for v in known:\n            rough += v\n        return rough\n'),
    ("a total of no rows gives no row", "evaluate.py", "if not plan.group:", "if not plan.group and frames:"),
    ("rows with a missing key are apart", "evaluate.py", "tuple(self.value(k, f) for k in plan.group)",
     "tuple(id(f) if (v := self.value(k, f)) is None else v for k in plan.group)"),
    ("columns are worked out before having", "evaluate.py",
     "        if plan.having:\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]",
     "        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]\n        if plan.having:\n            frames = [f for f in frames if self.value(plan.having, f) is True]"),
    # Order, limits and lists
    ("missing values come first", "evaluate.py", "return 1 if a is None else -1", "return -1 if a is None else 1"),
    ("desc puts missing values first", "evaluate.py", "return 1 if a is None else -1", "return (1 if a is None else -1) * (-1 if down else 1)"),
    ("only the first sort key counts", "evaluate.py", "zip(values[i], values[j], keys):", "zip(values[i], values[j], keys[:1]):"),
    ("limit counts from the start, not from offset", "evaluate.py", "None if limit is None else offset + limit", "limit"),
    ("offset does nothing", "evaluate.py", "- max(at, offset)", "- at"),
    ("limit stops columns being worked out", "evaluate.py", "        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]",
     "        if plan.limit is not None and not plan.order and not plan.distinct:\n            frames = frames[:plan.offset + plan.limit]\n        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]"),
    ("a limit of 0 looks at no rows", "evaluate.py", "        source = self.routes(plan.source) if", "        if plan.limit == 0:\n"
     "            return Answer(plan.headings, tuple(c.type for c in plan.columns), cut([], 0, 0))\n        source = self.routes(plan.source) if"),
    ("where stops at the limit when an index gives the start of the order", "evaluate.py",
     "            frames = [f for f in frames if self.value(plan.where, f) is True]\n        if plan.total:",
     "            if plan.limit and len(plan.order) > 1 and isinstance(plan.order[0][0], Get) and not plan.total and not plan.distinct:\n"
     "                found = []\n                for tied in rank(frames, self.keys(plan.order[:1])):\n"
     "                    if len(found) < plan.offset + plan.limit:\n"
     "                        found += [f for f in tied if self.value(plan.where, f) is True]\n                frames = found\n"
     "            else:\n                frames = [f for f in frames if self.value(plan.where, f) is True]\n        if plan.total:"),
    ("columns aren't worked out for rows that offset skips", "evaluate.py", "            f.out = [self.value(c, f) for c in plan.columns]",
     "            f.out = None\n        at, plain = 0, plan.offset and not plan.distinct and all(isinstance(n, Get) for n, _ in plan.order)\n"
     "        for tied in rank(frames, self.keys(plan.order)) if plain else [frames]:\n            at += len(tied)\n"
     "            for f in tied:\n                f.out = [None if plain and at <= plan.offset else self.value(c, f) for c in plan.columns]"),
    ("exists stops at the first row", "evaluate.py", "        if node.where:\n            frames = [f for f in frames if self.value(node.where, f) is True]\n        match",
     "        if node.where and node.function == \"exists\":\n            return any(self.value(node.where, f) is True for f in frames)\n"
     "        if node.where:\n            frames = [f for f in frames if self.value(node.where, f) is True]\n        match"),
    ("a list with a limit of 0 looks at no rows", "evaluate.py", "        frames = [frame.inside(node.level, row) for row in self.rows(node.source, frame)]\n",
     "        if node.limit == 0:\n            return cut([], 0, 0)\n        frames = [frame.inside(node.level, row) for row in self.rows(node.source, frame)]\n"),
    ("a list's limit stops values being worked out", "evaluate.py", "        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]",
     "        if node.limit is not None and not node.how:\n            at, kept = 0, []\n"
     "            for tied in rank(frames, self.keys(node.order)):\n                kept += tied if at < node.offset + node.limit else []\n"
     "                at += len(tied)\n            frames = [f for f in frames if f in kept]\n"
     "        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]"),
    ("where stops at the limit when an index gives the whole order", "evaluate.py", "            frames = [f for f in frames if self.value(plan.where, f) is True]\n        if plan.total:",
     "            order = [(plan.columns[n.index] if isinstance(n, Heading) else n, down) for n, down in plan.order]\n            if plan.limit and len(order) < 2 and all(isinstance(n, Get) for n in (*plan.columns, *(n for n, _ in order))) and not (plan.total or plan.distinct):\n                rows, frames = [f for tied in rank(frames, self.keys(order)) for f in tied], []\n                for f in rows:\n                    if len(frames) < plan.offset + plan.limit and self.value(plan.where, f) is True:\n                        frames.append(f)\n            else:\n                frames = [f for f in frames if self.value(plan.where, f) is True]\n        if plan.total:"),
    ("a limit of 0 skips the columns and the sort", "evaluate.py", "        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]",
     "        if plan.limit == 0:\n            frames = []\n        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]"),
    ("one row isn't sorted", "evaluate.py", "        if plan.distinct:\n            frames = self.different(frames)\n",
     "        if plan.distinct:\n            frames = self.different(frames)\n        if len(frames) == 1:\n            plan = __import__(\"dataclasses\").replace(plan, order=())\n"),
    ("select distinct stops at the limit", "evaluate.py", "        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]",
     "        if plan.distinct and plan.limit is not None and not plan.order:\n            some = []\n            for f in frames:\n                try:\n                    f.out = [self.value(c, f) for c in plan.columns]\n                    some.append(f)\n                except Refused:\n                    if len(self.different(some)) < plan.offset + plan.limit:\n                        raise\n            frames = some\n        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]"),
    ("having stops at the limit", "evaluate.py", "            frames = [f for f in frames if self.value(plan.having, f) is True]\n        for f in frames:",
     "            order = [(plan.columns[n.index] if isinstance(n, Heading) else n, down) for n, down in plan.order]\n            early = plan.limit is not None and not plan.distinct and all(isinstance(n, Get) for n, _ in order)\n            groups, frames = [f for tied in (rank(frames, self.keys(order)) if early else [frames]) for f in tied], []\n            for f in groups:\n                if not early or len(frames) < plan.offset + plan.limit:\n                    frames += [f] if self.value(plan.having, f) is True else []\n        for f in frames:"),
    ("columns stop at the limit for groups", "evaluate.py", "        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]",
     "        order = [(plan.columns[n.index] if isinstance(n, Heading) else n, down) for n, down in plan.order]\n        if plan.group and plan.limit is not None and order and all(isinstance(n, Get) for n, _ in order) and not plan.distinct:\n            frames = [f for tied in rank(frames, self.keys(order)) for f in tied][:plan.offset + plan.limit]\n        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]"),
    ("a total with a limit of 0 looks at no rows", "evaluate.py", "        if plan.where:\n            frames = [f for f in frames if self.value(plan.where, f) is True]",
     "        if plan.limit == 0 and plan.total and not plan.group:\n            return Answer(plan.headings, tuple(c.type for c in plan.columns), cut([], 0, 0))\n        if plan.where:\n            frames = [f for f in frames if self.value(plan.where, f) is True]"),
    ("where in a list stops at the limit", "evaluate.py", "        if node.where:\n            frames = [f for f in frames if self.value(node.where, f) is True]\n        match",
     "        if node.where and node.function == \"list\" and node.limit and not node.how and all(isinstance(n, Get) for n in (*node.args, *(n for n, _ in node.order))):\n            rows, frames = [f for tied in rank(frames, self.keys(node.order)) for f in tied], []\n            for f in rows:\n                if len(frames) < node.offset + node.limit and self.value(node.where, f) is True:\n                    frames.append(f)\n        elif node.where:\n            frames = [f for f in frames if self.value(node.where, f) is True]\n        match"),
    ("a list with a limit of 0 skips its values and its sort", "evaluate.py", "        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]",
     "        if node.limit == 0:\n            return cut([], 0, 0)\n        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]"),
    ("a list of one row isn't sorted", "evaluate.py", "            frames = self.different(frames)\n        if node.order:\n",
     "            frames = self.different(frames)\n        if node.order and len(frames) != 1:\n"),
    ("list(distinct …) stops at the limit", "evaluate.py", "        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]",
     "        if node.how and node.limit is not None and not node.order:\n            some = []\n            for f in frames:\n                try:\n                    f.out = [self.value(a, f) for a in node.args]\n                    some.append(f)\n                except Refused:\n                    if len(self.different(some)) < node.offset + node.limit:\n                        raise\n            frames = some\n        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]"),
    ("later sort keys are only worked out for ties", "evaluate.py", "    values = [[read(unit) for read, _ in keys] for unit in units]\n",
     "    class Late:\n        def __init__(self, unit):\n            self.unit, self.first = unit, keys[0][0](unit)\n\n        def __iter__(self):\n            yield self.first\n            yield from (read(self.unit) for read, _ in keys[1:])\n    values = [Late(unit) for unit in units]\n"),
    ("an offset past the end skips the columns", "evaluate.py", "        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]",
     "        if plan.offset >= len(frames):\n            frames = []\n        for f in frames:\n            f.out = [self.value(c, f) for c in plan.columns]"),
    ("an offset past the end of a list skips its values", "evaluate.py", "        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]",
     "        if node.offset >= len(frames):\n            frames = []\n        for f in frames:\n            f.out = [self.value(a, f) for a in node.args]"),
    ("offset comes before distinct", "evaluate.py", "        if plan.distinct:\n            frames = self.different(frames)",
     "        if plan.distinct:\n            frames = self.different([f for tied in rank(frames, self.keys(plan.order)) for f in tied][plan.offset:])\n            plan = __import__(\"dataclasses\").replace(plan, offset=0)"),
    ("limit comes before distinct", "evaluate.py", "        if plan.distinct:\n            frames = self.different(frames)",
     "        if plan.distinct:\n            frames = self.different([f for tied in rank(frames, self.keys(plan.order)) for f in tied][:None if plan.limit is None else plan.offset + plan.limit])"),
    ("offset comes before distinct in a list", "evaluate.py", "        if node.how:\n            frames = self.different(frames)",
     "        if node.how:\n            frames = self.different([f for tied in rank(frames, self.keys(node.order)) for f in tied][node.offset:])\n            node = __import__(\"dataclasses\").replace(node, offset=0)"),
    ("limit comes before distinct in a list", "evaluate.py", "        if node.how:\n            frames = self.different(frames)",
     "        if node.how:\n            frames = self.different([f for tied in rank(frames, self.keys(node.order)) for f in tied][:None if node.limit is None else node.offset + node.limit])"),
    ("offset comes before having", "evaluate.py", "        if plan.having:\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n",
     "        if plan.having:\n            order = [(plan.columns[n.index] if isinstance(n, Heading) else n, down) for n, down in plan.order]\n            frames = [f for tied in rank(frames, self.keys(order)) for f in tied][plan.offset:]\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n            plan = __import__(\"dataclasses\").replace(plan, offset=0)\n"),
    ("limit comes before having", "evaluate.py", "        if plan.having:\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n",
     "        if plan.having:\n            order = [(plan.columns[n.index] if isinstance(n, Heading) else n, down) for n, down in plan.order]\n            frames = [f for tied in rank(frames, self.keys(order)) for f in tied][:None if plan.limit is None else plan.offset + plan.limit]\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n"),
    ("groups with a limit of 0 aren't looked at", "evaluate.py", "        if plan.having:\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n",
     "        if plan.limit == 0 and plan.group:\n            frames = []\n        if plan.having:\n            frames = [f for f in frames if self.value(plan.having, f) is True]\n"),
    ("a walk stops at the limit", "evaluate.py", "        if plan.where:\n            frames = [f for f in frames if self.value(plan.where, f) is True]",
     "        if plan.where and isinstance(plan.source, Routes) and plan.limit is not None and not (plan.total or plan.distinct or plan.order):\n            routes, frames = frames, []\n            for f in routes:\n                if len(frames) < plan.offset + plan.limit and self.value(plan.where, f) is True:\n                    frames.append(f)\n        elif plan.where:\n            frames = [f for f in frames if self.value(plan.where, f) is True]"),
    ("distinct keeps every missing value", "evaluate.py", "seen.setdefault(tuple(f.out), f)", "seen.setdefault(tuple(f.out) if None not in f.out else id(f), f)"),
    ("select distinct keeps repeats", "evaluate.py", "if plan.distinct:", "if False:"),
    ("list(distinct …) keeps repeats", "evaluate.py", "        if node.how:\n            frames = self.different(frames)", "        pass"),
    ("list(distinct …) keeps every missing value", "evaluate.py", "        if node.how:\n            frames = self.different(frames)",
     "        if node.how:\n            frames = self.different([f for f in frames if None not in f.out]) + [f for f in frames if None in f.out]"),
    ("a list ignores its limit", "evaluate.py", "return cut(groups, node.limit, node.offset)", "return cut(groups, None, node.offset)"),
    ("a list of one value isn't a list", "evaluate.py", "return [show(v, type.items[0]) for v in value.first()]",
     "return [show(v, type.items[0]) for v in value.first()] if len(value.first()) != 1 else show(value.first()[0], type.items[0])"),
    ("a change looks for rows through the row they point at", "database.py", "        rows = [r for r in self.evaluator.table(plan.table)\n                if self.evaluator.value(plan.where, Frame({0: r})) is True]\n",
     "        rows = [r for r in self.evaluator.table(plan.table)\n                if self.evaluator.value(plan.where, Frame({0: r})) is True]\n        ref = getattr(getattr(plan.where, \"right\", None), \"value\", None)\n        if isinstance(ref, Ref) and plan.where.sign == \"=\" and ref.id not in self.state.rows.get(ref.table, ()):\n            rows = []\n"),
    # Graph sources
    ("a link can be used again", "evaluate.py", "if link in edges:", "if link in edges[-1:]:"),
    ("a route can't come back to a place", "evaluate.py", "if link in edges:", "if link in edges or end in nodes:"),
    ("a two-way link only goes one way", "evaluate.py", "if ends.both_ways and a != b:", "if False:"),
    ("a two-way loop is two steps", "evaluate.py", "if ends.both_ways and a != b:", "if ends.both_ways:"),
    ("friends only looks one way", "evaluate.py", "if base in (a, b)]", "if base == a]"),
    ("one route wins a tie", "evaluate.py", "if size == best[pair][0]:", "if size == best[pair][0] and not best[pair][1]:"),
    ("cheapest counts steps", "evaluate.py", "if source.cost:", "if False:"),
    ("nowhere can reach itself", "evaluate.py", "                size = len(edges)\n", "                if nodes[-1] == start:\n                    continue\n                size = len(edges)\n"),
    ("a dearer route can overflow", "evaluate.py", "                if pair not in best or size", "                exact(size, INT, source.at)\n                if pair not in best or size"),
    ("the least total can pass the end of int", "evaluate.py", "            exact(size, INT, source.at)", "            pass"),
    ("edges come in reverse", "evaluate.py", '"nodes": nodes, "edges": edges,', '"nodes": nodes, "edges": edges[::-1],'),
    ("too much work gives part of the answer", "evaluate.py", "                self.spend()\n                if link in edges:",
     "                if self.left < 1:\n                    return\n                self.spend()\n                if link in edges:"),
    # Changes
    ("a failure keeps what was done", "database.py", "state = self.state.copy()\n        plans", "state = self.state\n        plans"),
    ("a failure keeps its IDs used", "database.py", "{t: set(ids) for t, ids in self.used.items()}", "self.used"),
    ("a failure keeps its table names", "database.py", "State(self.schema.copy(),", "State(self.schema,"),
    ("an ID can be used again", "database.py", "self.state.used[table.name].add(id)", "pass"),
    ("an update sees its own changes", "database.py",
     "            new = [{name: self.evaluator.value(n, Frame({0: r})) for name, n in plan.sets} for r in rows]\n            for r, values in zip(rows, new):\n                self.state.rows[r.table][r.id].update(values)",
     "            for r in rows:\n                for name, n in plan.sets:\n                    self.state.rows[r.table][r.id][name] = self.evaluator.value(n, Frame({0: r}))"),
    ("an update sees the rows before it", "database.py",
     "            new = [{name: self.evaluator.value(n, Frame({0: r})) for name, n in plan.sets} for r in rows]\n            for r, values in zip(rows, new):\n                self.state.rows[r.table][r.id].update(values)",
     "            for r in rows:\n                self.state.rows[r.table][r.id].update({name: self.evaluator.value(n, Frame({0: r})) for name, n in plan.sets})"),
    ("update one takes several", "database.py", "if plan.one and len(rows) != 1:", "if plan.one and not rows:"),
    ("update one takes none", "database.py", "if plan.one and len(rows) != 1:", "if plan.one and len(rows) > 1:"),
    ("cascade does nothing", "database.py", 'if f.on_delete == "cascade":', "if False:"),
    ("cascade stops after one step", "database.py", 'if f.on_delete == "cascade":', 'if f.on_delete == "cascade" and row in rows:'),
    ("cascade skips a reference to several tables", "database.py", 'if f.on_delete == "cascade":', 'if f.on_delete == "cascade" and len(f.type.tables) == 1:'),
    ("set null skips a reference to several tables", "database.py", 'if f.on_delete == "set null":', 'if f.on_delete == "set null" and len(f.type.tables) == 1:'),
    ("set null does nothing", "database.py", 'if f.on_delete == "set null":', "if False:"),
    ("set null can break a check", "database.py", "for r in cleared:\n            self.check_row(r)", "pass"),
    ("a delete is blocked straight away", "database.py", "            self.delete(rows)\n", "            self.delete(rows)\n            self.finish()\n"),
    ("an update has to be unique straight away", "database.py", "            for r in rows:\n                self.check_row(r)", "            for r in rows:\n                self.check_row(r)\n            self.finish()"),
    ("a check fails on a missing value", "database.py", "Frame({0: ref})) is False:", "Frame({0: ref})) is not True:"),
    ("checks do nothing", "database.py", "Frame({0: ref})) is False:", "Frame({0: ref})) == 5:"),
    ("a required field can be missing", "database.py", "if row[f.name] is None and not f.optional:", "if False:"),
    ("missing values clash", "database.py", "if None in values:", "if all(v is None for v in values):"),
    ("a two-way pair can be saved both ways round", "database.py", "            if both:\n", "            if False:\n"),
    ("changed counts rows a cascade removed", "database.py", "        return len(rows)\n", '        return len(rows) if plan.action != "delete" else len(self.gone)\n'),
    ("changed only counts the last statement", "database.py", "changed += work.change(plan)", "changed = work.change(plan)"),
    ("an earlier select's rows come back", "database.py", "            answer = None\n            if isinstance", "            if isinstance"),
    ("set id = null makes an ID", "database.py", 'if "id" in given and given["id"] is None:', "if False:"),
    ("a starting value is ignored", "database.py", "is NOW else f.default for", "is NOW else None for"),
    ("a starting value beats a written null", "database.py", "{**row, **given}", "{**row, **{n: v for n, v in given.items() if v is not None}}"),
    ("a reference can point at nothing", "database.py", "        if missing:\n", "        if False:\n"),
    ("a refusal counts one blocker", "database.py", "count += 1", "count = 1"),
    # Splitting text into words
    ("a joined form isn't made", "search.py", "if len(runs) > 1 and spaced else None", "if False else None"),
    ("letters with no spaces between them can be joined", "search.py", "if len(runs) > 1 and spaced else None", "if len(runs) > 1 else None"),
    ("two joiners hold a chain together", "search.py", "        parts.append(JOIN if c in JOINERS else END)\n",
     "        if run or c not in JOINERS or parts[-1:] != [JOIN]:\n            parts.append(JOIN if c in JOINERS else END)\n"),
    ("a joiner ends a chain", "search.py", 'parts.append(JOIN if c in JOINERS else END)', "parts.append(END)"),
    ("a joiner that Unicode calls a letter is one", "search.py", "if c not in JOINERS and is_letter(c):", 'if is_letter(c):'),
    ("a skipped character ends a word", "search.py", "        if c in SKIPPED:\n            continue\n", ""),
    ("circled letters end a word", "search.py", ' or c in CIRCLED', ""),
    ("accents are kept", "search.py", "for c in apart if not is_accent(c)]", "for c in apart]"),
    ("every mark is dropped", "search.py", "for c in apart if not is_accent(c)]", "for c in apart if not is_mark(c)]"),
    ("capitals matter", "search.py", "small = [lower(c) for c in apart", "small = [c for c in apart"),
    ("ß isn't spelt out", "search.py", '"ß ss, æ ae', '"æ ae'),
    ("ø isn't spelt out", "search.py", "ø o, ", ""),
    ("full-width letters are others", "search.py", "for c in range(0xFF01, 0xFF5F)}", "for c in ()}"),
    ("half-width kana are others", "search.py", "REWRITTEN |= dict(zip(map(chr, range(0xFF66, 0xFFA0)),", "REWRITTEN |= dict(zip(map(chr, range(0)),"),
    ("no pairs are made", "search.py", "words += stretch + [a + b for a, b in pairwise(stretch)]", "words += stretch"),
    ("single letters aren't words", "search.py", "words += stretch + [a + b for a, b in pairwise(stretch)]", "words += [a + b for a, b in pairwise(stretch)] or stretch"),
    ("a mark is a letter of its own", "search.py", "if letters and is_mark(c):", "if False:"),
    ("a long word is cut with nothing to tell it apart", "search.py", 'return start + b"\\x01" + hashlib.sha256(whole).hexdigest()[:32].encode()', "return start"),
    # Matching and scores
    ("matches needs every word", "search.py", "    return any(w in words for w in count_words(search))", "    return all(w in words for w in count_words(search))"),
    ("matches forgets the joined form", "search.py", "any(w in words for w in count_words(search))", "any(w in words for chain in split(search) for w in chain.words)"),
    ("matches_all takes any chain", "search.py", "return all(all(w in words for w in chain.words)", "return any(all(w in words for w in chain.words)"),
    ("matches_all needs the parts of a code", "search.py", " or chain.joined in words for chain in split(search))", " for chain in split(search))"),
    ("matches_all needs the joined form as well", "search.py", "for w in chain.words) or chain.joined in words", "for w in chain.words) and (not chain.joined or chain.joined in words)"),
    ("b is 0.75", "search.py", "K1, B = 1.2, 0.5", "K1, B = 1.2, 0.75"),
    ("k1 is 1.5", "search.py", "K1, B = 1.2, 0.5", "K1, B = 1.5, 0.5"),
    ("rarity has no 1 in it", "search.py", "math.log(1 + (table.rows", "math.log((table.rows"),
    ("a score isn't multiplied by k1 + 1", "search.py", "times * (K1 + 1) /", "times /"),
    ("a joined form isn't counted in a score", "search.py", "for word in sorted(count_words(search)):", "for word in sorted({w for chain in split(search) for w in chain.words}):"),
    ("a joined form isn't counted in a text's length", "search.py", "length = 1 - B + B * words.total()", "length = 1 - B + B * sum(len(chain.words) for chain in split(text))"),
    ("a word typed twice counts twice", "search.py", "for word in sorted(count_words(search)):", "for word in sorted(count_words(search).elements()):"),
    ("a word that's in a text twice counts once", "search.py", "        if times:\n", "        times = min(times, 1)\n        if times:\n"),
    ("a word is counted once for each time a row has it", "search.py", "found.having.update(words.keys())", "found.having.update(words)"),
    ("a table's length leaves out repeats", "search.py", "found.words += words.total()", "found.words += len(words)"),
    ("an empty text isn't one of the rows", "search.py", "        if text is not None:\n", "        if text:\n"),
    ("a missing text is one of the rows", "search.py", "        if text is not None:\n", '        text = text or ""\n        if text is not None:\n'),
    ("a score of 0 is missing", "search.py", "            total += rarity * times * (K1 + 1) / (times + K1 * length)\n    return total\n",
     "            total += rarity * times * (K1 + 1) / (times + K1 * length)\n    return total or None\n"),
    ("a missing text scores 0", "evaluate.py", "return None if found is None else self.search(node, found)", 'return self.search(node, "" if found is None and node.function == "score" else found) if found is not None or node.function == "score" else None'),
    ("a missing text doesn't match", "evaluate.py", "return None if found is None else self.search(node, found)", 'return (False if node.type.name == "boolean" else None) if found is None else self.search(node, found)'),
    ("counts are taken from the rows that pass the filter", "evaluate.py", "            frames = [f for f in frames if self.value(plan.where, f) is True]\n",
     "            frames = [f for f in frames if self.value(plan.where, f) is True]\n            if isinstance(plan.source, All):\n"
     "                kept = [self.stored(f.rows[0]) for f in frames]\n"
     "                self.counts = {(plan.source.table, n): search.count_table(r[n] for r in kept) for n in (kept[0] if kept else ()) "
     "if all(r[n] is None or isinstance(r[n], str) for r in kept)}\n"),
    ("counts are kept from the statement before", "evaluate.py", "        self.ones, self.counts = {}, {}\n", "        self.ones = {}\n"),
    # What can be searched
    ("a search needs no text index", "check.py", "        if all(name != field.name for _, name in table.searched):\n", "        if False:\n"),
    ("a search with no words finds nothing", "check.py", "        if not words:\n            raise Refused(\"no_words\"", "        if not words and node.value is None:\n            raise Refused(\"no_words\""),
    ("a search for something missing finds nothing", "check.py", "        if not words:\n            raise Refused(\"no_words\"",
     "        if node.value is None:\n            node = replace(node, value=\"\")\n        elif not words:\n            raise Refused(\"no_words\""),
    ("a search can have 1,001 words", "search.py", "MOST_WORDS = 1000 ", "MOST_WORDS = 1001 "),
    ("a search can have 999 words", "search.py", "MOST_WORDS = 1000 ", "MOST_WORDS = 999 "),
    ("the most words counts repeats", "check.py", "if len(words) > search.MOST_WORDS:", "if words.total() > search.MOST_WORDS:"),
    ("a heading can stand in for a field in a search", "check.py", "field = self.expression(first, replace(scope, headings=None))", "field = self.expression(first, scope)"),
    ("a search hides what it reads through a dot", "check.py", "        case Search():\n            return (node.field,)\n", ""),
    ("a field can have two text indexes", "schema.py", "            if searched.count(name) > 1:\n", "            if False:\n"),
    ("a text index and an ordinary one can share a name", "schema.py", "(*t.indexes, *t.searched)]", "t.indexes]"),
    ("a text index can go on any field", "schema.py", 'if name == "id" or table.fields[name].type.name != "text":', 'if name == "id":'),
    ("a text index outlives a request that failed", "schema.py", "searched=list(t.searched))", "searched=t.searched)"),
    # Rows in order of a score
    ("the limit is taken before the filter", "evaluate.py", "        if plan.where:\n",
     "        if plan.where and plan.oldest and plan.limit is not None:\n            for f in frames:\n"
     "                f.out = [self.value(c, f) for c in plan.columns]\n"
     "            frames = [f for g in self.arrange(frames, plan.order, True) for f in g][:plan.offset + plan.limit]\n        if plan.where:\n"),
    ("rows that tie come back newest first", "evaluate.py", "        return [[f] for g in groups for f in g] if oldest else groups", "        return [[f] for g in groups for f in reversed(g)] if oldest else groups"),
    ("rows that tie come back in the order of their IDs", "evaluate.py", "        return [[f] for g in groups for f in g] if oldest else groups",
     "        return [[f] for g in groups for f in sorted(g, key=lambda f: f.rows[0].id)] if oldest else groups"),
    # Vectors
    ("a vector is measured by cosine whatever it says", "evaluate.py", "search.distance(node.field.type.measure,", 'search.distance("cosine",'),
    ("a cosine distance isn't held between 0 and 2", "search.py", "return min(max(1 - dot(a, b) / math.sqrt(dot(a, a) * dot(b, b)), 0.0), 2.0)", "return 1 - dot(a, b) / math.sqrt(dot(a, a) * dot(b, b)) + 0.0"),
    ("cosine gives how alike, not how far apart", "search.py", "max(1 - dot(a, b) /", "max(dot(a, b) /"),
    ("euclidean forgets the root", "search.py", "return math.sqrt(dot(apart, apart))", "return dot(apart, apart)"),
    ("dot forgets the minus", "search.py", "return -dot(a, b) + 0.0", "return dot(a, b)"),
    ("dot gives a minus zero", "search.py", "return -dot(a, b) + 0.0", "return -dot(a, b)"),
    ("a vector of zeros can use cosine", "values.py", 'if type.measure == "cosine" and not any(numbers):', "if False:"),
    ("zeros are fine for every measure or none", "values.py", 'if type.measure == "cosine" and not any(numbers):', "if not any(numbers):"),
    ("zeros can come from another field", "evaluate.py", "            return check_vector(value, node.type, node.at)", "            return value"),
    ("zeros are looked for before rounding", "values.py", "    return check_vector(tuple(numbers), type, at)", "    check_vector(tuple(float(n.near if isinstance(n, Unkept) else n) for n in found), type, at)\n    return tuple(numbers)"),
    ("a number in a vector comes back with all its digits", "values.py", "return [shortest_32(n) for n in value]", "return list(value)"),
    ("a number in a vector comes back with seven digits", "values.py", "return [shortest_32(n) for n in value]", 'return [float(f"{n:.7g}") for n in value]'),
    ("a number in a vector comes back with nine digits", "values.py", "return [shortest_32(n) for n in value]", 'return [float(f"{n:.9g}") for n in value]'),
    ("only the nearest short number is tried", "values.py", "for n in (below, below + 1) if", "for n in (round(exact_value / step),) if"),
    ("a number in a vector is cut to 32 bits, not rounded", "values.py", "        rounded = to_32_bits(float(near))\n",
     '        rounded = to_32_bits(float(near))\n        if rounded and abs(rounded) > abs(near) and math.isfinite(rounded):\n'
     '            rounded = struct.unpack("<f", struct.pack("<I", struct.unpack("<I", struct.pack("<f", rounded))[0] - 1))[0]\n'),
    ("a number too big for a vector becomes the biggest", "values.py", "    except OverflowError:\n        return None\n\n\ndef shortest_32", "    except OverflowError:\n        return math.copysign(float.fromhex(\"0x1.fffffep127\"), value)\n\n\ndef shortest_32"),
    ("a vector of the wrong length is cut or filled", "values.py", "    if not isinstance(found, list) or len(found) != type.length:\n",
     "    if isinstance(found, list):\n        found = (found + [0] * type.length)[:type.length]\n    if not isinstance(found, list):\n"),
    ("a vector can be set from a longer one", "check.py", "            if node.type.length == type.length:\n", "            if node.type.length >= type.length:\n"),
    ("a number with too many digits for JSON can't be in a vector", "values.py", "near = item.near if isinstance(item, Unkept) else item", "near = item"),
    ("true is a number in a vector", "values.py", "if isinstance(near, bool) or not isinstance(near, (int, float)):", "if not isinstance(near, (int, float)):"),
    ("a vector can have 16,001 numbers", "values.py", "MOST_LENGTH = 16_000 ", "MOST_LENGTH = 16_001 "),
    ("a vector can have none", "schema.py", "not 1 <= length <= MOST_LENGTH", "not 0 <= length <= MOST_LENGTH"),
    ("vectors can be compared", "check.py", 'if node.type.name in ("list", "json", "route", "vector"):', 'if node.type.name in ("list", "json", "route"):'),
    ("vectors can be counted with distinct", "check.py", 'if arg.type.name in ("list", "json", "vector"):', 'if arg.type.name in ("list", "json"):'),
    ("a vector's type says how it's measured", "values.py", 'return f"vector({self.length})"', 'return f"vector({self.length}, {self.measure})"'),
    ("a missing vector to measure from makes every distance missing", "check.py", "            if wanted is None or wanted.value is None:\n",
     "            if wanted and wanted.value is None:\n                return Value(FLOAT, tree.at, self.said(tree), \"null\", None)\n            if wanted is None or wanted.value is None:\n"),
    # Found by reviews, or by planting more like them
    ('a minus takes the whole sum after it', 'text.py', '        value = self.signed()\n',
     '        value = self.sum()\n'),
    ("a whole number takes a decimal's places away", 'check.py', 'places = sum(p) if sign == "*" else max(p)',
     'places = sum(p) if sign == "*" else 0 if 0 in p else max(p)'),
    ('decimals compare as text', 'evaluate.py', '            return a < b\n        case "<="',
     '            return str(float(a)) < str(float(b)) if isinstance(a, Fraction) else a < b\n        case "<="'),
    ('decimals sort as text', 'evaluate.py', 'return (1 if a > b else -1) * (-1 if down else 1)',
     'return (1 if (str(float(a)) > str(float(b)) if isinstance(a, Fraction) else a > b) else -1) * (-1 if down else 1)'),
    ('short bytes come before long ones', 'evaluate.py', '            return a < b\n        case "<="',
     '            return (len(a), a) < (len(b), b) if isinstance(a, bytes) else a < b\n        case "<="'),
    ('count(friends) counts each friend once', 'evaluate.py', 'return len(set(found) if node.how else found)',
     'return len(set(found) if node.how or isinstance(node.source, Back) and not node.source.field else found)'),
    ("having isn't asked about a total of no rows", 'evaluate.py', '        if plan.having:\n',
     '        if plan.having and (plan.group or frames[0].group):\n'),
    ('offset can be negative', 'check.py', 'self.whole(tree.offset, "offset", 0)',
     'self.whole(tree.offset, "offset", -2**63)'),
    ('an ID is used up in every table', 'database.py', 'if id in self.state.used[table.name]:',
     'if any(id in used for used in self.state.used.values()):'),
    ('an insert has to be unique straight away', 'database.py', '        self.check_row(Ref(table.name, id))\n',
     '        self.check_row(Ref(table.name, id))\n        self.finish()\n'),
    ('floats that are close are equal', 'evaluate.py', '        case "=":\n            return a == b',
     '        case "=":\n            return round(a, 9) == round(b, 9) if isinstance(a, float) else a == b'),
    ("capitals don't matter when text is compared", 'evaluate.py', '        case "=":\n            return a == b',
     '        case "=":\n            return a.lower() == b.lower() if isinstance(a, str) else a == b'),
    ("spaces at the end of text don't matter", 'evaluate.py', '        case "=":\n            return a == b',
     '        case "=":\n            return a.rstrip(" ") == b.rstrip(" ") if isinstance(a, str) else a == b'),
    ('the longest text is the most', 'evaluate.py', '        return max(known)',
     '        return max(known, key=lambda v: (len(v), v) if isinstance(v, str) else (0, v))'),
    ('a way back looks at the ID and not the table', 'evaluate.py', 'if self.stored(r)[node.field] == base]',
     'if self.stored(r)[node.field] and self.stored(r)[node.field].id == base.id]'),
    ('set null misses rows that a cascade removed', 'database.py', 'if self.evaluator.stored(r)[f.name] in removed:',
     'if self.evaluator.stored(r)[f.name] in rows:'),
    ('a two-way pair is unique whatever else the rule names', 'database.py', 'key = frozenset((row[ends.a], row[ends.b])), rest',
     'key = frozenset((row[ends.a], row[ends.b]))'),
    ('a number beside a float is rounded', 'values.py', 'nearest = value.numerator / value.denominator',
     'nearest = float(round(Fraction(value), 6))'),
    ('a division can need 29 places', 'values.py', '    if needed is None or needed > MOST_PLACES:\n',
     '    if needed is None:\n'),
    ('a decimal can be written with 29 places', 'values.py', 'if len(part) > MOST_PLACES or len(whole) > 29:',
     'if len(whole) > 29:'),
    ('friends always gives the second end', 'evaluate.py', 'return [b if a == base else a for',
     'return [b for'),
    ('fewer steps break a tie in cheapest', 'evaluate.py', 'size = sum(self.stored(link)[source.cost] for link in edges)',
     'size = sum(self.stored(link)[source.cost] for link in edges) + len(edges) * 1e-9'),
    ('a refusal names one table in the way', 'database.py', 'blockers.append({"table": table.name, "field": f.name, "count": count})',
     'blockers[:] = [{"table": table.name, "field": f.name, "count": count}]'),
    ('any field can start as now()', 'check.py', 'if f.type.name != "timestamp":', 'if False:'),
    ("true comes before false", "evaluate.py", "    match sign:\n        case \"=\":", "    if isinstance(a, bool):\n        a, b = not a, not b\n    match sign:\n        case \"=\":"),
    ("true sorts before false", "evaluate.py", "return (1 if a > b else -1) * (-1 if down else 1)",
     "return (1 if (a < b if isinstance(a, bool) else a > b) else -1) * (-1 if down else 1)"),
    ("min and max of booleans are swapped", "evaluate.py", '    if function == "min":\n        return min(known)',
     '    if known and type.name == "boolean":\n        return {"min": max, "max": min}[function](known)\n    if function == "min":\n        return min(known)'),
    ("IDs compare backwards", "evaluate.py", "    match sign:\n        case \"=\":",
     "    if isinstance(a, str) and a[8:9] == \"-\" and sign in \"<>=\" and sign != \"=\":\n        a, b = b, a\n    match sign:\n        case \"=\":"),
    ("IDs sort backwards", "evaluate.py", "return (1 if a > b else -1) * (-1 if down else 1)",
     "return (1 if (a < b if isinstance(a, str) and a[8:9] == '-' else a > b) else -1) * (-1 if down else 1)"),
    ("IDs of two tables can be compared", "check.py", "return bool(set(a.tables) & set(b.tables))", "return True"),
    ("half of an or keeps a cost positive", "check.py", 'if isinstance(rule, Both) and rule.word == "and":', "if isinstance(rule, Both):"),
    ("multiplying can need 30 places", "check.py", "        if places > MOST_PLACES:\n", "        if False:\n"),
    ("a sum of no floats is missing", "evaluate.py", "return 0.0 if type == FLOAT else exact(0, type)", "return None if type == FLOAT else exact(0, type)"),
    ("an average of floats is rounded on the way", "evaluate.py", "    whole = sum(map(Fraction, known))\n",
     "    whole = Fraction(sum(known) / len(known)) * len(known) if type == FLOAT and function == \"avg\" else sum(map(Fraction, known))\n"),
    ("a list of pairs drops repeats", "evaluate.py", "        if node.how:\n            frames = self.different(frames)\n        if node.order:",
     "        if node.how or len(node.args) > 1:\n            frames = self.different(frames)\n        if node.order:"),
    ("an ID can have any variant", "values.py", "[89ab]", "[0-9a-f]"),
    ("a unique rule can name a field twice", "schema.py", "if len(set(names)) < len(names):", "if False:"),
    ("a table can name its ends twice", "schema.py", '        if table.ends:\n            raise', '        if False:\n            raise'),
    ("a list can be tested for null", "check.py", 'if value.type.name in ("list", "route"):', 'if value.type.name == "route":'),
    ("spaces around a number in text are ignored", "check.py", "        whole = read_int(node.value)\n        if whole is not None:\n            return replace(node, type=INT",
     "        node = replace(node, value=node.value.strip())\n        whole = read_int(node.value)\n        if whole is not None:\n            return replace(node, type=INT"),
    ("a decimal in text can start with +", "values.py", 'found = re.fullmatch(r"(-?)([0-9]+)(?:\\.([0-9]+))?", text, re.ASCII)',
     'found = re.fullmatch(r"(-?)([0-9]+)(?:\\.([0-9]+))?", text.removeprefix("+"), re.ASCII)'),
    ("a number inside a JSON object loses its minus", "check.py", 'kind="json", value=self.params[node.said[1:]], soft="")', 'kind="json", value={k: x + 0.0 if type(x) is float else x for k, x in v.items()} if isinstance(v := self.params[node.said[1:]], dict) else v, soft="")'),
    ("a JSON number loses its minus", "check.py", 'kind="json", value=self.params[node.said[1:]], soft="")', 'kind="json", soft="")'),
    # Found by a reviewer, who planted them and saw them get past the questions
    ("create index forgets the IDs a table has used", "database.py", "self.used.setdefault(name, set())", "self.used[name] = set()"),
    ("an index outlives a request that failed", "schema.py", "indexes=list(t.indexes),", "indexes=t.indexes,"),
    ("an index is gone after its request", "database.py", "        self.state = state\n        return answer, changed",
     "        for table in state.schema.tables.values():\n            table.indexes.clear()\n        self.state = state\n        return answer, changed"),
    ("index names ignore case", "schema.py", "if new.name and any(name == new.name for", 'if new.name and any((name or "").lower() == new.name.lower() for'),
    ("an index's fields ignore case", "schema.py", 'if index in found:', 'if any(",".join(index[0]).lower() == ",".join(other[0]).lower() for other in found):'),
    ("an index can't use a reference", "schema.py", 'not in SORTABLE | {"row"}:', 'not in SORTABLE | ({"row"} if what == "A unique rule" else set()):'),
    ("only the last check after a comma counts", "schema.py", "for c in f.checks] + list(new.checks):", "for c in f.checks] + list(new.checks)[-1:]:"),
    ("only the first check after a comma counts", "schema.py", "for c in f.checks] + list(new.checks):", "for c in f.checks] + list(new.checks)[:1]:"),
    ("a check is only compared with the one before it", "structure.py", 'for other in table.checks[:n]):', 'for other in table.checks[max(0, n - 1):n]):'),
    ("a unique rule is only compared with the one before it", "schema.py", 'for other in found):\n                raise Refused("bad_rule", f"{table.name} has unique', 'for other in found[-1:]):\n                raise Refused("bad_rule", f"{table.name} has unique'),
    ("brackets at the start of a sum count", "text.py", "    if isinstance(first, Arithmetic) and (first.rest[0][0]", "    if False and (first.rest[0][0]"),
    ("brackets are taken off across * and +", "text.py", 'if isinstance(first, Arithmetic) and (first.rest[0][0] in "+-") == (rest[0][0] in "+-"):', "if isinstance(first, Arithmetic):"),
    ("brackets inside a run of and count", "text.py", "(p.parts if isinstance(p, Logic) and p.word == word else (p,))", "(p,)"),
    ("brackets around or go, inside a run of and", "text.py", "(p.parts if isinstance(p, Logic) and p.word == word else (p,))", "(p.parts if isinstance(p, Logic) else (p,))"),
    ("a group's condition can't start a longer run", "check.py", "        if isinstance(node, Both):      # And", "        if False:      # And"),
    ("what follows a group's condition can vary", "check.py", "inside = node.parts[next(starts, 0):]", "inside = () if next(starts, 0) else node.parts"),
    ("only a group's condition with two parts can start a longer run", "check.py", "range(len(node.parts) - 1, 1, -1)", "([2] if len(node.parts) > 2 else [])"),
    ("only one more part can follow a group's condition", "check.py", "range(len(node.parts) - 1, 1, -1)", "[len(node.parts) - 1][:len(node.parts) > 2]"),
    ("what follows a group's sum can vary", "check.py", "inside = tuple(x for _, x, _ in node.rest[n:])", "inside = ()"),
    ("only one more part can follow a group's sum", "check.py", "for n in range(len(node.rest) - 1, 0, -1):", "for n in [len(node.rest) - 1][:len(node.rest) > 1]:"),
    ("a group's inner rows need the same names", "check.py", "if node in group or isinstance(node, (Total, Heading)):",
     'if any(node == g and (" as " not in g.said + node.said or node.said == g.said) for g in group) or isinstance(node, (Total, Heading)):'),
    ("a parameter is the same as its value", "check.py", "replace(self.param_value(tree), param=tree.name)", "self.param_value(tree)"),
    ("a parameter is never the same as itself", "check.py", "param=tree.name)", "param=str(tree.at))"),
    ("a heading loses its brackets", "text.py", "heading = last.text if ends_in_name else", "heading = value.name if isinstance(value, (Name, Dot)) else"),
    ("a dot after a function keeps its text", "text.py", "ends_in_name = isinstance(value, (Name, Dot)) and", "ends_in_name = isinstance(value, (Name, Dot)) and not isinstance(getattr(value, 'base', None), Call) and"),
    ("a heading can stand in inside a total", "check.py", 'inner = replace(scope, headings=None, totals="A total can\'t', 'inner = replace(scope, totals="A total can\'t'),
    ("JSON can't hold 0 with a huge power", "values.py", 'same = not re.search("[1-9]", re.split("[eE]", digits)[0])', "same = False"),
    ("JSON turns a tiny number into 0", "values.py", 'same = not re.search("[1-9]", re.split("[eE]", digits)[0])', "same = value == 0"),
    ("brackets never make another check", "structure.py", 'if any(same_check(check, other) for other in table.checks[:n]):', 'if any(check[1].translate({40: "", 41: "", 32: ""}) == other[1].translate({40: "", 41: "", 32: ""}) for other in table.checks[:n]):'),
    ("an option in capitals can be there twice", "text.py", "if token.word in seen:", "if token.text in seen:"),
    ("set null has to come after optional", "text.py", 'seen["on"], seen["on_at"] = self.delete_rule(), token.at',
     'seen["on"], seen["on_at"] = self.delete_rule(), token.at\n                if seen["on"] == "set null" and "optional" not in seen:\n                    self.fail("Mark it optional first.")'),
    ("a small average below 0 becomes 0", "evaluate.py", "        return to_float(whole, at)", "        return 0.0 if -Fraction(1, 2**1074) < whole < 0 else to_float(whole, at)"),
    ("JSON with its type in front loses its minus", "check.py", "tree.kind, read_text_as(tree.value, SIMPLE[tree.kind], tree.at))",
     "tree.kind, (lambda v: v + 0.0 if type(v) is float else v)(read_text_as(tree.value, SIMPLE[tree.kind], tree.at)))"),
    ("a typed ID keeps its capitals", "check.py", "read_text_as(tree.value, ID, tree.at)", "(read_text_as(tree.value, ID, tree.at), tree.value)[1]"),
    ("a starting value can have 29 digits", "check.py", "self.fit(self.literal(tree), f.type, where)",
     'self.fit(Value(ANY_DECIMAL, tree.at, "", "decimal", read_decimal(tree.value)[0], "number") if "." in str(tree.value) and tree.kind == "number" else self.literal(tree), f.type, where)'),
    ("a choice can have a delete character", "schema.py", '"\\x7f" <= c', '"\\x80" <= c'),
    ("a choice can have control characters past U+007F", "schema.py", 'c <= "\\x9f"', 'c <= "\\x7f"'),
    ("a choice can have the last control character", "schema.py", 'c <= "\\x9f"', 'c < "\\x9f"'),
    ("a choice can't have a space that keeps words together", "schema.py", 'c <= "\\x9f"', 'c <= "\\xa0"'),
    ("what a function reads adds no levels", "text.py", "            inside = [*tree.args, *([tree.small] if tree.small else [])]", "            inside = [tree.small] if tree.small else []"),
    ("an order by inside a function adds no levels", "text.py", ", *(value for value, _ in tree.order)]", "]"),
    ("only the left of a comparison adds levels", "text.py", "inside = [tree.left, tree.right]", "inside = [tree.left]"),
    ("only the left of a sum adds levels", "text.py", "found = max(found, depth(value)) + 1", "found += 1"),
    ("a minus and a space is a sum of its own", "text.py", '        if self.now.kind == "number":\n            number', '        if self.now.kind == "number" and self.now.at == at + 1:\n            number'),
    ("the $ counts in a parameter's name", "text.py", 'len(match[0].lstrip("$"))', "len(match[0])"),
    ("a parameter's name can be any length", "text.py", 'if match.lastgroup in ("name", "param") and', 'if match.lastgroup == "name" and'),
    ("a parameter can't be called from", "check.py", "if tree.name not in self.params:", "if tree.name not in self.params or tree.name.lower() in t.RESERVED:"),
    ("a field can't be called uuid", "text.py", "constraint\n    references", "constraint uuid\n    references"),
    ("0e-5 is too small to write", "values.py", 'lost = not value and re.search("[1-9]", re.split("[eE]", text)[0])', "lost = not value"),
    ("a heading stops at 63 letters", "text.py", "self.text[self.tokens[first].at:last.end]", "self.text[self.tokens[first].at:last.end][:63]"),
    ("a heading can stand in before a dot", "check.py", "return self.name(tree, scope) if isinstance(tree, t.Name) else self.expression(tree, scope)",
     "return self.name(tree, scope, True) if isinstance(tree, t.Name) else self.expression(tree, scope)"),
    ("a reference to a table that isn't there can be followed", "check.py", "table = self.table(row.tables[0], at)", "table = self.schema.tables[row.tables[0]]"),
    # The ID of a reference to several tables, and a parameter that says a table
    ("the ID of a reference to several tables loses its table", "values.py", 'kind == "row" and len(type.tables) == 1', 'kind == "table_and_id" or len(type.tables) == 1'),
    ("any field can be read through a reference to several tables", "check.py", "        if len(type.tables) > 1:\n            if name", "        if len(type.tables) > 1 and name == \"id\":\n            if name"),
    ("an ID with its table can be sorted", "check.py", '        if node.type.name == "table_and_id":\n            raise', '        if node.type.name == "table_and_id":\n            return node\n            raise'),
    ("an ID with its table can be less than something", "check.py", 'self.sortable(left, f"{tree.sign!r}")', 'self.plain(left, f"{tree.sign!r}")'),
    ("something can be less than an ID with its table", "check.py", 'self.sortable(right, f"{tree.sign!r}")', 'self.plain(right, f"{tree.sign!r}")'),
    ("an ID with its table can't be grouped", "check.py", 'self.different(node, "group by")', 'self.sortable(node, "group by")'),
    ("select distinct can't show an ID with its table", "check.py", 'self.different(node, "distinct")', 'self.sortable(node, "distinct")'),
    ("a distinct list can't hold an ID with its table", "check.py", 'self.different(arg, "distinct")', 'self.sortable(arg, "distinct")'),
    ("an ID with its table meets the ID of any row", "check.py", 'if a.name in ("row", "id", "table_and_id"):', 'if a.name in ("row", "id"):'),
    ("an ID with its table can't meet the ID of a row", "check.py", ' and {a.name, b.name} != {"id", "table_and_id"}', ""),
    ("the table is forgotten when two IDs meet", "check.py", 'left, right = (Turn(b.type, a.at, a.said, a) if', 'left, right = (a if'),
    ("a reference can't be set from an ID with its table", "check.py", 'node.type.name in ("row", "table_and_id") and set', 'node.type.name == "row" and set'),
    ("a reference takes an ID from a table it can't name", "check.py", '("row", "table_and_id") and set(node.type.tables) <= set(type.tables)', '("row", "table_and_id") and set(node.type.tables) & set(type.tables)'),
    ("the ID of a row that's gone can be read", "evaluate.py", "found = base.values if isinstance(base, Route) else self.stored(base, node.at)",
     'found = base.values if isinstance(base, Route) else {"id": base.id} if node.name == "id" else self.stored(base, node.at)'),
    ("the ways back of a row that's gone can be read", "evaluate.py", "        self.stored(base, node.at)\n        if node.field", "        if node.field"),
    ("a walk goes through a row that's gone", "evaluate.py", "if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):", "if True:"),
    ("a walk can end at a row that's gone", "evaluate.py", "if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):", "if a.id in self.state.rows.get(a.table, ()):"),
    ("a walk can start at a row that's gone", "evaluate.py", "if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):", "if b.id in self.state.rows.get(b.table, ()):"),
    ("friends can be gone", "evaluate.py", "for _, a, b in self.links(node.table) if base in (a, b)]",
     "for x in [self.state.schema.tables[node.table].ends] for r in self.table(node.table) for a, b in [(self.stored(r)[x.a], self.stored(r)[x.b])] if base in (a, b)]"),
    ("a parameter's table is ignored", "check.py", "Ref(table, read_text_as", "Ref(next(iter(self.schema.tables)), read_text_as"),
    ("a parameter's table can be any table", "check.py", 'Type("table_and_id", tables=(table,))', 'Type("table_and_id", tables=tuple(self.schema.tables))'),
    ("a parameter with more than a table and an ID is one", "check.py", 'set(said) == {"table", "id"}', 'set(said) >= {"table", "id"}'),
    ("a parameter's table can be missing", "check.py", "all(isinstance(v, str) for v in said.values())", 'isinstance(said["id"], str)'),
    ("a parameter's ID can be a number", "check.py", "all(isinstance(v, str) for v in said.values())", 'isinstance(said["table"], str)'),
    ("a table that isn't there is the wrong type", "check.py", 'table = self.table(said["table"], at).name', 'table = said["table"]'),
    ("a table that isn't there can be spelled another way", "check.py", 'table = self.table(said["table"], at).name', 'table = self.table(said["table"].capitalize(), at).name'),
    ("a parameter's ID can be anything", "check.py", 'Ref(table, read_text_as(said["id"], ID, at))', 'Ref(table, said["id"])'),
    ("a parameter with a table can't meet a row", "check.py", 'if soft == "named" and kind == "row":', "if False:"),
    ("a parameter with a table can't meet the ID of a row", "check.py", '        if soft == "named" and kind == "row":\n', '        if soft == "named" and kind == "id":\n            return replace(node, type=Type("json"))\n        if soft == "named" and kind == "row":\n'),
    ("a parameter with a table can't meet an ID with its table", "check.py", '        if soft == "named" and kind == "row":\n', '        if soft == "named" and kind == "table_and_id":\n            return replace(node, type=Type("json"))\n        if soft == "named" and kind == "row":\n'),
    ("JSON in the request can be a reference", "check.py", "        if tree.kind in t.TYPED:\n", """        if tree.kind == "json":
            value = read_text_as(tree.value, SIMPLE["json"], tree.at)
            if isinstance(value, dict) and set(value) == {"table", "id"}:
                return Value(Type("table_and_id", tables=(value["table"],)), tree.at, said, "table_and_id", Ref(**value), "named")
        if tree.kind in t.TYPED:
"""),
    ("a parameter with a table is an ID on its own", "check.py", 'if soft == "named" and kind == "row":\n            return replace(node, type=replace(node.type, name="row"), kind="row")', 'if soft == "named" and kind in ("row", "id"):\n            return replace(node, type=replace(node.type, name=kind), kind=kind)'),
    ("a parameter with a table names a row in a JSON field", "check.py", 'return self.json_param(tree) if wanted.name == "json" and self.names_a_row(tree) else self.expression(tree, scope)', "return self.expression(tree, scope)"),
    ("a parameter with a table is JSON in any field", "check.py", 'if wanted.name == "json" and self.names_a_row(tree)', "if self.names_a_row(tree)"),
    ("is null doesn't look at a parameter's table", "check.py", "value = self.one_value(self.expression(tree.value, scope))", "value = self.json_param(tree.value) if self.names_a_row(tree.value) else self.one_value(self.expression(tree.value, scope))"),
    ("a parameter with a table is shown as JSON", "check.py", "node = self.plain(self.expression(c.value, scope), \"a column\")", "node = self.json_param(c.value) if self.names_a_row(c.value) else self.plain(self.expression(c.value, scope), \"a column\")"),
    ("two parameters with tables can meet", "check.py", ' or all(getattr(n, "soft", "") == "named" for n in (left, right))', ""),
    ("a parameter with a table can't meet a missing one", "check.py", 'or all(getattr(n, "soft", "") == "named" for n in (left, right))', 'or any(getattr(n, "soft", "") == "named" for n in (left, right)) and NULL in (left.type, right.type)'),
    ("is null doesn't read the ID of a row that's gone", "evaluate.py", "return (self.value(node.value, frame) is None) == node.wanted",
     'return (self.value(node.value.base if isinstance(node.value, Get) and node.value.name == "id" else node.value, frame) is None) == node.wanted'),
    ("the way back from a row that's gone is empty", "evaluate.py", "        self.stored(base, node.at)\n        if node.field",
     "        if base.id not in self.state.rows.get(base.table, ()):\n            return []\n        if node.field"),
    ("a walk between two tables keeps a link that has lost an end", "evaluate.py", "if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):",
     "if a.table != b.table or all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):"),
    ("only paths leave out links that have lost an end", "evaluate.py", "for link, a, b in self.links(source.table):",
     "for link, a, b in self.links(source.table) if source.kind == 'paths' else ((r, self.stored(r)[ends.a], self.stored(r)[ends.b]) for r in self.table(source.table)):"),
    ("a way back needs its row only if something points at it", "evaluate.py", "        self.stored(base, node.at)\n        if node.field:",
     "        if not node.field or any(self.stored(r)[node.field] == base for r in self.table(node.table)):\n            self.stored(base, node.at)\n        if node.field:"),
    ("friends of a row that isn't there yet are none", "evaluate.py", "        self.stored(base, node.at)\n        if node.field:",
     "        if node.field or base.id in self.state.used.get(base.table, ()):\n            self.stored(base, node.at)\n        if node.field:"),
    ("only the first table of a reference has to be there", "check.py", "                for table in type.tables:\n                    self.table(table, tree.at)",
     "                self.table(type.tables[0], tree.at)"),
    ("two parameters with one table and ID are the same", "check.py", "return replace(self.param_value(tree), param=tree.name)",
     'return replace(self.param_value(tree), param="" if self.names_a_row(tree) else tree.name)'),
    ("a unique rule looks at the ID and not the table", "database.py", "            else:\n                key = tuple(values)",
     "            else:\n                key = tuple(getattr(v, 'id', v) for v in values)"),
    ("clearing references looks at the ID and not the table", "database.py", "if self.evaluator.stored(r)[f.name] in removed:",
     "if getattr(self.evaluator.stored(r)[f.name], 'id', None) in [x.id for x in removed]:"),
    ("the row a walk starts at can be in the other table", "evaluate.py", "if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):",
     "if b.id in self.state.rows.get(b.table, ()) and any(a.id in self.state.rows.get(x.table, ()) for x in (a, b)):"),
    ("some walks both ways keep links before their table is made", "evaluate.py", "for link, a, b in self.links(source.table):",
     "for link, a, b in self.links(source.table) if not ends.both_ways or source.kind not in ('reachable', 'cheapest') or all("
     "t in self.state.rows for r in self.table(source.table) for t in (self.stored(r)[ends.a].table,)) else ("
     "(r, self.stored(r)[ends.a], self.stored(r)[ends.b]) for r in self.table(source.table)):"),
    ("saving an ID with its table doesn't read its row", "database.py", "{name: self.evaluator.value(n, Frame({0: r})) for name, n in plan.sets}",
     "{name: self.evaluator.value(n.base if getattr(n, 'name', '') == 'id' and n.type.name == 'table_and_id' else n, Frame({0: r})) for name, n in plan.sets}"),
    ("a list of IDs with their tables doesn't read their rows", "evaluate.py", "f.out = [self.value(a, f) for a in node.args]",
     "f.out = [self.value(a.base if isinstance(a, Get) and a.type.name == 'table_and_id' else a, f) for a in node.args]"),
    ("adding up no rows doesn't look for the row they point at", "evaluate.py", "frames = [frame.inside(node.level, row) for row in self.rows(node.source, frame)]",
     "frames = [frame.inside(node.level, row) for row in (() if node.function in ('sum', 'min', 'max', 'avg') and isinstance(node.source, Back) "
     "and not self.table(node.source.table) else self.rows(node.source, frame))]"),
    ("what a request removed goes by ID and not by table", "database.py", "if target in self.gone:", "if target.id in {x.id for x in self.gone}:"),
    ("a wrong table on the left is only a wrong type", "check.py", 'table = self.table(said["table"], at).name',
     'table = said["table"] if self.text[:at].rstrip()[-1:] not in "=<>" and said["table"] not in self.schema.tables else self.table(said["table"], at).name'),
    ("two text parameters that turn into one value are the same", "check.py", "return replace(node, type=other.type, kind=str(other.type), soft=\"\",",
     "return replace(node, type=other.type, kind=str(other.type), soft=\"\", param=\"\","),
    ("clearing a reference to one table looks at the ID alone", "database.py", "if self.evaluator.stored(r)[f.name] in removed:",
     "if (v := self.evaluator.stored(r)[f.name]) in removed or v and len(f.type.tables) == 1 and v.id in [x.id for x in removed]:"),
    ("a walk keeps a link whose end comes later", "evaluate.py", "if all(end.id in self.state.rows.get(end.table, ()) for end in (a, b)):",
     "if all(end.id in self.state.rows.get(end.table, ()) or end.id not in self.state.used.get(end.table, ()) for end in (a, b)):"),
    ("a one-way way back leaves out a link that has lost its other end", "evaluate.py", "return [r for r in self.table(node.table) if self.stored(r)[node.field] == base]",
     "return [r for r in ([x for x, _, _ in self.links(node.table)] if self.state.schema.tables[node.table].ends else self.table(node.table)) if self.stored(r)[node.field] == base]"),
    ("IDs with their tables need the same tables", "check.py", 'if a.name in ("row", "id", "table_and_id"):',
     'if a.name == b.name == "table_and_id" and min(len(a.tables), len(b.tables)) > 1:\n            return set(a.tables) == set(b.tables)\n        if a.name in ("row", "id", "table_and_id"):'),
    ("IDs with their tables need no table in common", "check.py", 'if a.name in ("row", "id", "table_and_id"):',
     'if a.name == b.name == "table_and_id" and min(len(a.tables), len(b.tables)) > 1:\n            return True\n        if a.name in ("row", "id", "table_and_id"):'),
    ("an ID with its table meets a row", "check.py", ' and {a.name, b.name} != {"id", "table_and_id"}', ' and not {a.name, b.name} <= {"row", "id", "table_and_id"}'),
    ("a parameter with a table and no ID is missing", "check.py", "        if value is None:\n            return Value(NULL, at",
     '        if value is None or isinstance(value, dict) and set(value) == {"table", "id"} and value["id"] is None:\n            return Value(NULL, at'),
    ("a parameter keeps its capitals", "check.py", 'Ref(table, read_text_as(said["id"], ID, at))', 'Ref(table, said["id"] if read_text_as(said["id"], ID, at) else "")'),
    ("an ID can be read before one of its tables is made", "check.py", "                for table in type.tables:\n                    self.table(table, tree.at)\n", ""),
    *STRUCTURE,
]

# Reads and lists that do two of their steps in the wrong order. Each mistake swaps the usual code for STAGES, which does the
# steps in whatever order it's given. In the right order it passes every question (test_generate.py checks some of them).
STEPS = "where", "group", "having", "columns", "distinct", "order", "offset", "limit"
FEWER = tuple(s for s in STEPS if s not in ("group", "having"))     # what a list has, and a read with no totals
STAGES = '''
        def in_stages(groups, plan, columns, distinct, total=False, having=None, one=lambda f: f.out):
            stages = STAGES_HERE if total == GROUPED else STAGES_ELSEWHERE

            class Late(dict):       # Works a column out when something first asks for it, so a sort key needs only its own.
                def __init__(late, f):
                    late.f = f

                def __missing__(late, i):
                    late[i] = self.value(columns[i], late.f)
                    return late[i]

            def late(f):
                f.out = f.out if isinstance(f.out, Late) else Late(f)
                return f.out

            def out(f):
                return tuple(late(f)[i] for i in range(len(columns)))

            def only(test):
                return [kept for g in groups if (kept := [f for f in g if test(f)])]

            def key(node):
                return lambda f: (late(f), self.value(node, f))[1]

            for i, stage in enumerate(stages):
                flat, seen = [f for g in groups for f in g], set()
                if stage == "where" and plan.where and total and "group" in stages[:i]:     # Take rows out of the groups.
                    left = [(f, [r for r in f.group if self.value(plan.where, r) is True]) for f in flat]
                    groups = [[Frame(kept[0].rows if kept else {}, kept, f.out) for f, kept in left if kept or not plan.group]]
                elif stage == "where" and plan.where:
                    groups = only(lambda f: self.value(plan.where, f) is True)
                elif stage == "group" and total:
                    groups = [self.gather(plan, flat)]
                elif stage == "having" and having:
                    groups = only(lambda f: self.value(having, f) is True)
                elif stage == "columns":
                    groups = only(lambda f: out(f) is not None)
                elif stage == "distinct" and distinct:
                    groups = only(lambda f: not (out(f) in seen or seen.add(out(f))))
                elif stage == "order" and plan.order:
                    groups = rank(flat, [(key(n), down) for n, down in plan.order])
                    if getattr(plan, "oldest", False):
                        groups = [[f] for g in groups for f in g]
                elif stage == "offset" and stages[-2:] == ("offset", "limit"):
                    break       # Nothing comes after these two, so cut() can do them and keep the ties.
                elif stage == "offset" and plan.offset:
                    groups = [[f] for f in flat[plan.offset:]]
                elif stage == "limit" and plan.limit is not None:
                    groups = [[f] for f in flat[:plan.limit]]
            cuts = (plan.limit, plan.offset) if stages[-2:] == ("offset", "limit") else (None, 0)
            for f in (f for g in groups for f in g):
                f.out = list(out(f))
            return cut([[one(f) for f in g] for g in groups], *cuts)
'''


def in_stages(kind, stages):
    """The mistake that does the steps of a "plain read", a "grouped read" or a "list" in this order, without its name."""
    grouped = kind == "grouped read"
    body = STAGES.replace("STAGES_HERE", repr(tuple(stages))).replace("STAGES_ELSEWHERE", repr(STEPS)).replace("GROUPED", repr(grouped))
    if kind == "list":
        old = "        if node.where:\n            frames = [f for f in frames if self.value(node.where, f) is True]\n"
        return "evaluate.py", old, body + (
            "        if node.function == \"list\":\n"
            "            groups = [[f] for f in frames] if isinstance(node.source, Get) else [frames] if frames else []\n"
            "            return in_stages(groups, node, node.args, node.how, one=lambda f: f.out[0] if len(node.args) == 1 else tuple(f.out))\n") + old
    old = "        frames = [Frame({0: row}) for row in source]\n"
    return "evaluate.py", old, old + body + (
        "        return Answer(plan.headings, tuple(c.type for c in plan.columns),\n"
        "                      in_stages([frames] if frames else [], plan, plan.columns, plan.distinct, bool(plan.total), plan.having))\n")


# Swaps that change nothing, so no question could notice them.
SAME = {
    "distinct before columns": "it has to work the columns out to compare them",
    "order before columns": "both look at every row, and any-one-error allows either error",
    "columns after order": "both look at every row, and any-one-error allows either error",
    "order before distinct": "with distinct, a sort key has to be one of the columns, so rows that repeat are together",
}


def possible(stages):
    """Everything that can read a total needs the groups to be there."""
    return "group" not in stages or set(stages[:stages.index("group")]) <= {"where", "offset", "limit"}


def swaps(kind):
    """Every pair of steps the wrong way round: the later one moved up, then the earlier one moved down if that's different."""
    steps = STEPS if kind == "grouped read" else FEWER
    for i, first in enumerate(steps):
        for j in range(i + 1, len(steps)):
            up = *steps[:i], steps[j], *steps[i:j], *steps[j + 1:]
            down = *steps[:i], *steps[i + 1:j + 1], first, *steps[j + 1:]
            yield f"{steps[j]} before {first}", up
            if down != up:
                yield f"{first} after {steps[j]}", down


MISTAKES += [(f"in a {kind}, {name}", *in_stages(kind, stages)) for kind in ("plain read", "grouped read", "list")
             for name, stages in swaps(kind) if name not in SAME and possible(stages)]


def plant(folder, file, old, new):
    """Copies the reference into a folder and makes one mistake in it. Gives the command that runs it."""
    package = Path(folder) / "conformance"
    shutil.copytree(HERE / "reference", package / "reference", ignore=shutil.ignore_patterns("__pycache__"))
    (package / "__init__.py").touch()
    path = package / "reference" / file
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"its text is in {file} {text.count(old)} times, and it should be there once")
    path.write_text(text.replace(old, new))
    return f"{sys.executable} -B {package / 'reference' / 'serve.py'}"


def noticing(questions, command, timeout):
    """The questions a program fails, or None for trouble after the last one. Running out of time only counts if it
    happens again with six times as long, because a busy machine is late too."""
    results = ask_all(questions, Program(command, timeout), patience=3)
    failed = [(q, any(late in text for late in LATE)) for q, outcome, text in results if outcome != "passed"]
    sure = [q for q, late in failed if not late]
    for q, _ in () if sure else failed:
        again = ask_all([q] if q else questions[:1], Program(command, 6 * timeout))
        if any(outcome != "passed" for _, outcome, _ in again):
            return [q]
    asked = sum(q is not None for q, _, _ in results)       # It gives up early if replies keep going missing.
    return sure or (noticing(questions[asked:], command, timeout) if asked < len(questions) else [])


def try_mistake(mistake, questions, options):
    """Gives what's wrong with the mistake itself, then the titles of the questions that notice it."""
    name, file, old, new = mistake
    with tempfile.TemporaryDirectory() as folder:
        try:
            command = plant(folder, file, old, new)
        except ValueError as error:
            return str(error), []
        probe = Program(command, 20)
        try:
            broken = probe.open("create table T (n int)", {}) or probe.ask("select count(*) from T", {}).get("error")
        except Exception as error:      # Any trouble at all means the mistake is a bad one.
            broken = error
        probe.stop()
        if broken:
            return f"the reference can't do anything with it in: {broken}", []
        caught = [q.title if q else "after the last question" for q in noticing(questions, command, options.timeout)]
        if not caught and options.with_generator:
            # SQLite can't change a table's structure, so there the broken copy is compared with the real one.
            tool, against = ("changes.py" if mistake in STRUCTURE else "generate.py"), ["--reference", folder, "--against", options.against, "--keep"]
            if mistake in STRUCTURE and options.against == "sqlite":
                against = ["--against", command]
            found = subprocess.run([sys.executable, HERE / tool, *against, "--count", str(options.count), "--quiet"], capture_output=True, text=True)
            # Python also ends with 1 when it crashes, so only a difference that's spelled out counts.
            if found.returncode == 1 and found.stdout.startswith("Found: "):
                caught = [f"{tool}: {found.stdout[7:].splitlines()[0][:150]}"]
            elif found.returncode:
                return f"{tool} broke with exit code {found.returncode}: {found.stderr[-500:]}", []
    return None, caught


def main(args=None):
    parser = argparse.ArgumentParser(description="Plant mistakes in the reference and see which questions notice.")
    parser.add_argument("--only", metavar="TEXT", help="only mistakes with this in their name")
    parser.add_argument("--folder", default=HERE, help="where questions/ and data/ are")
    parser.add_argument("--with-generator", action="store_true", help="also try generate.py on what the questions miss, or changes.py if it's about changing a structure")
    parser.add_argument("--against", default="sqlite", choices=["sqlite", "postgres"], help="what generate.py compares with")
    parser.add_argument("--count", type=int, default=500, help="how many cases generate.py makes for each mistake")
    parser.add_argument("--timeout", type=float, default=10, help="seconds to wait for each reply")
    parser.add_argument("--jobs", type=int, default=min(12, os.cpu_count() or 1), help="how many to try at once")
    options = parser.parse_args(args)
    questions, problems = Reader(options.folder).read_all()
    if problems or not questions:
        print("\n".join(problems) or "No questions to try the mistakes on.")
        return 1
    honest = [text for _, outcome, text in ask_all(questions, Program(f"{sys.executable} {HERE / 'reference' / 'serve.py'}"))
              if outcome != "passed"]
    if honest:
        print("\n".join(honest) + "\nThe reference fails without any mistakes, so fix that first.")
        return 1
    mistakes = [m for m in MISTAKES if not options.only or options.only.lower() in m[0].lower()]
    missed, bad = [], 0
    with ProcessPoolExecutor(options.jobs) as pool:
        attempt = partial(try_mistake, questions=questions, options=options)
        for mistake, (wrong, caught) in zip(mistakes, pool.map(attempt, mistakes)):
            if wrong:
                bad += 1
                print(f"✗ {mistake[0]}\n    Can't be used, because {wrong}", flush=True)
            elif not caught:
                missed.append(mistake[0])
            else:
                more = f", and {len(caught) - 3} more" if len(caught) > 3 else ""
                print(f"✓ {mistake[0]}\n    noticed by {'; '.join(caught[:3])}{more}", flush=True)
    if missed:
        print("\nNothing noticed these:")
        for name in missed:
            print(f"✗ {name}")
    print(f"\n{len(mistakes)} mistakes, {len(mistakes) - len(missed) - bad} noticed, {len(missed)} missed, "
          f"{bad} that can't be used")
    return 1 if missed or bad or not mistakes else 0


if __name__ == "__main__":
    sys.exit(main())
