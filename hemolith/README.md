# Where things are

This is a map of the code. To run a server, start with [program/README.md](program/README.md). To use one, start with [the guide](../docs/README.md).

## One request, from the network to the disk

| Step | Package | Start reading at |
| --- | --- | --- |
| The program that people run | `program` | `program.blood`, and `settings.blood` for the settings |
| HTTP, logins, limits and stopping | `server` | `server.blood`, and `manage.blood` for users, roles and databases |
| The JSON of requests and answers | `wire` | [README.md](wire/README.md) |
| A folder with many databases, and one request to one of them | `engine` | `engine.blood` for the folder, `answer.blood` for a request, `words.blood` for its errors |
| Reading the query's text | `query` | `reads.blood`, `writes.blood` and `structure.blood` |
| Checking a query, choosing how to run it, running it | `run` | [README.md](run/README.md) |
| Following links | `graph` | [README.md](graph/README.md) |
| Rows on the disk: references, unique rules, deletes, write IDs | `tables` | `layer.blood` |
| Saving, and opening again after a crash | `store` | [README.md](store/README.md) |
| Sorted trees in 8 KB pages, the log, and pages kept in memory | `pages`, `log`, `cache` | each package's main file |

`run` never touches the disk. It asks for rows and changes through the services in `run/services.blood`. `tables/layer.blood` has them for real tables, and `run/memory.blood` for tests.

These are used all over:

- **`value`** has the types, how values compare, exact numbers, and the bytes a value is saved as.
- **`schema`** has what a database declares: tables, fields, references, indexes and checks.
- **`access`** has users, roles, permissions and passwords.

A structure change that has to go through every row is in `tables/rebuild.blood`. It uses `sort`, which sorts more than fits in memory. [Its README](sort/README.md) says how.

On the other end, `cli` is the command-line tool. It uses `client`, the library, which uses `wire`.

`search` isn't joined up yet. `package.blood` says exactly what each package needs.

## Checks

`blood test` runs the tests written in Blood. These aren't part of it, so run the ones for what you changed:

| What it checks | Run |
| --- | --- |
| Answers, compared with a second implementation in Python and with SQL databases | [conformance/README.md](../conformance/README.md) |
| The same questions, over HTTP to a real server | `python3 hemolith/program/checks/questions.py` |
| Random requests, over HTTP to a real server | `python3 hemolith/program/checks/random_cases.py` |
| Killing the server while it saves | `python3 hemolith/program/checks/kill.py` |
| Structure changes on a big table, over HTTP, with power cuts and time limits | `python3 hemolith/program/checks/structure.py` |
| Whether transactions act as if they ran one at a time, with many clients while the server is killed | `python3 hemolith/program/checks/histories.py` |
| The rest of the real server: users, several databases, disks that fail | the other files in `program/checks/` |
| Rows on the disk, compared with a model | `tables-check/` |
| Trees, the log and the store | `pagescheck/`, `log_check/`, `store_check/` |
| HTTP and logins, with made-up answers | `server/checks/` |
| The library and the tool | `client/checks/`, `client/driver/` and `cli/checks/` |
| Every example in the guide | `docs/checks/` |
| Speed | [bench/README.md](../bench/README.md), and `engine-bench/` without HTTP. `structure-bench/` times slow structure changes beside SQLite |

Most folders with checks have a script that plants mistakes in a copy of the code, such as `plant_mistakes.py`. It shows that the checks would notice. Add a mistake there when you add a check.
