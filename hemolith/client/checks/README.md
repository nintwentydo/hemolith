# Checks for the Blood client

These try to make `hemolith.client` lie about what happened to a write, or give a wrong answer. They're written in Python and share no code with Hemolith, so a mistake in both the server and the client can't hide.

They need Python 3.13, `blood` and Linux, and nothing else. Run them from this folder.

## What to run

```sh
python3 histories.py
python3 same_answers.py
```

Each builds the stand-in and the Blood driver, which takes about a minute, and ends with the number of failures. To build only once, use `--stand-in PROGRAM` and `--driver PROGRAM`.

| Script | What it checks | Time |
| --- | --- | --- |
| `histories.py` | A write never happens twice, and the client never says that a write failed when it may have worked. | 7 minutes |
| `same_answers.py` | Every value comes back exactly as it was sent, and the Blood and Python clients agree. | 40 seconds |
| `conformance_check.py` | The questions in `conformance/` give the same results over HTTP as without it. | 2 minutes |
| `readme.py` | The examples on this page work. | 2 minutes |
| `speed.py` | How much time each client adds. It checks nothing. | 1 minute |

## Do the checks notice mistakes?

`stub_driver.py` does the Blood driver's job in Python. It has to pass every check, so they don't ask for too much. It can also make mistakes on purpose, and each has to break the rule it's about:

```sh
python3 histories.py --mistakes
python3 same_answers.py --mistakes
```

The first takes about 12 minutes, because it plants 17 mistakes one at a time. Try one yourself instead. This one takes a `busy` on the second try as the answer for the first. The check should notice, and list the rules that it broke:

```sh
python3 histories.py --mistakes --only-mistake trusts_busy --only later_refusals
```

## How `histories.py` works

A proxy sits between the client and the server. It cuts connections, waits too long, repeats and swaps replies, and sends made-up error pages. It reads each request whole first, so it knows which ones reached the server.

Each write adds a different power of four to a total. Written in base 4, the total says how many times each write happened. That's compared with what the client told the app:

| The client said | What has to be true |
| --- | --- |
| worked | It happened once |
| refused, or no answer | It didn't happen |
| unknown | It happened once or not at all. Asking again with the same ID says which. |

It also cuts a small exchange after every byte. The client has to get over each of those cuts by itself.

A failure in a random history names its seed, as in `[history 18/45 …]`. To run that one's group again:

```sh
python3 histories.py --only histories --seed 18 --histories 50
```

## Asking `conformance/` questions of a server

`conformance_target.py` is a program that `conformance/run.py --target` can start. It needs a way to make an empty database, which the server doesn't have yet. `make_empty_database` in that file is the one place to change.

Until then, `conformance_server.py` stands in for the server, with the reference evaluator behind it:

```sh
python3 conformance_check.py
python3 conformance_check.py --mistakes
```

Nobody can ask which end of a two-way link was saved first. `conformance_check.py` takes them in either order, and `run.py --target` doesn't, so two questions fail there.

## What these don't check

- **The server stopping and starting.** The stand-in forgets its total and its write IDs when it stops, so nothing could be counted.
- **Real queries.** The stand-in only knows a few made-up ones.
- **Encryption.** Neither client has any.

## If the machine freezes

On a busy machine, a program that sleeps for 0.05 seconds can wake up seconds late. That would look like a slow client. So `histories.py` watches every processor, and asks the stand-in a small question straight, over and over. If something froze during a request, it leaves out what depends on time, and says how many endings that was. A scene that lost one that way runs again. If it's more than 2 in 100, the run fails.
