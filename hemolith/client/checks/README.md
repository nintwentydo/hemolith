# Checks for the Blood client

These try to make `hemolith.client` lie about what happened to a write or a change, or give a wrong answer. They're written in Python and share no code with Hemolith, so a mistake in both the server and the client can't hide.

They need Python 3.13, `blood` and Linux, and nothing else. Run them from this folder.

## What to run

```sh
python3 histories.py
python3 same_answers.py
python3 managing.py
python3 restarts.py
```

Each builds a server and the Blood driver first. `restarts.py` uses the real server, `hemolith/program`, and the others use the stand-in, which takes about a minute. To build only once, use `--driver PROGRAM`, and `--server PROGRAM` for the real server or `--stand-in PROGRAM` for the other one.

| Script | What it checks | Time |
| --- | --- | --- |
| `histories.py` | A write never happens twice, and the client never says that a write failed when it may have worked. | 7 minutes |
| `same_answers.py` | Every value comes back exactly as it was sent, and the Blood and Python clients agree. It also sends replies that are wrong, that never end, or that come too early. | 2 minutes |
| `managing.py` | The same as `histories.py`, for users, roles and databases. No change goes out twice, what the client says matches the server's own lists, and no password shows up in an error. | 2 minutes |
| `restarts.py` | The same two rules, while the real server is killed and started again. | 1 minute, and building the server |
| `conformance_check.py` | The questions in `conformance/` give the same results over HTTP as without it. | 2 minutes |
| `readme.py` | The examples on this page work. | 2 minutes |
| `speed.py` | How much time each client adds. It checks nothing. | 1 minute |

## Do the checks notice mistakes?

`stub_driver.py` does the Blood driver's job in Python. It has to pass every check, so they don't ask for too much. It can also make mistakes on purpose, and each has to break the rule it's about:

```sh
python3 histories.py --mistakes
python3 same_answers.py --mistakes
python3 managing.py --mistakes
python3 restarts.py --mistakes
```

The first takes about 20 minutes, because it plants every mistake one at a time. Try one yourself instead. This one takes a `busy` on the second try as the answer for the first. The check should notice, and list the rules that it broke:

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

A reply that doesn't say which request it's for could be an old one. So for a write it never counts, whatever it says, and the client has to ask again.

## How `managing.py` works

A change to users, roles or databases has no ID, so nobody can ask about it afterwards. That's why its rules are stricter:

| The client said | What has to be true |
| --- | --- |
| worked | It happened once, and what came back is what the server said |
| refused, or no answer | It didn't happen |
| unknown | It went out once, and the error says that it may have happened |

After each change it asks the server for its lists, past the proxy, and compares. It cuts every kind of change and list after every byte. It also makes the stand-in's disk fail, and sends passwords back in every part of an error.

In a random history, up to four users make changes at the same moment. `hemolith/access/checks/expected.py` has the rules in Python. After each round, some order of the changes has to explain what every user was told, what the lists say and which passwords work. A whole run fails if a kind of change, or a refusal that matters, came up fewer than five times. To run one history again:

```sh
python3 managing.py --only "history 7" --seed 7 --histories 1
```

Run it on a private network if the machine is shared, because it opens many connections:

```sh
unshare --map-root-user --net sh -c 'ip link set lo up && exec python3 managing.py'
```

## How `restarts.py` works

It kills the real server while a request is on its way, and starts it again. Mostly that's at a random moment. For about half of the new databases, it's right after the server has answered. A proxy loses many of the replies. So the client often has to ask the new server about a write that the old one finished, and that only works if the write's ID was saved with it.

After each write, it counts the rows. After each `create_database`, it looks at the server's list. A write has to be there once if it worked, and not at all if it was refused. If nobody knows, sending the write again with the same ID has to settle it. A new database has no ID, so if nothing came back, the client may only say that nobody knows. It must never send the change again.

## Asking `conformance/` questions of a server

`conformance_target.py` is a program that `conformance/run.py --target` can start. The user it logs in as has to be an admin. It makes a new database for each question, and removes the one before it. If `run.py` has to kill it, because a reply was late or can't be read, the last one stays behind. Its name starts with `conformance_`.

**Give it a server that nobody else uses.** If nobody hears whether a database was made, it removes the one with that name. The names are random, so it's very unlikely that somebody else has the same one, but it can't be ruled out.

This asks a real server all of them, from the top folder of this repository. [The server's own page](../../program/README.md) says more about each command.

```sh
mkdir -p -m 700 ~/hemolith-trial
blood build hemolith.program.main --release -o ~/hemolith-trial/hemolith
(umask 077 && set -C && ~/hemolith-trial/hemolith setup ~/hemolith-trial/data ann > ~/hemolith-trial/password.txt)
~/hemolith-trial/hemolith serve ~/hemolith-trial/data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
python3 conformance/run.py --codes hemolith/conform/codes.json --target \
  "python3 hemolith/client/checks/conformance_target.py 127.0.0.1:7654 ann $HOME/hemolith-trial/password.txt"
```

Then stop the server and remove its folder:

```sh
kill $!
wait $!
rm -r ~/hemolith-trial
```

`conformance_server.py` is a small server with the reference evaluator behind it. It shows whether `conformance_target.py` itself is right, without building Hemolith:

```sh
python3 conformance_check.py
python3 conformance_check.py --mistakes
```

The first asks the questions in `conformance/`, and a few more from `questions/` that are about how a request is sent. The second plants mistakes in the server. It only counts one as noticed if the server says that it really made it.

Nobody can ask which end of a two-way link was saved first. `conformance_check.py` takes each new link either way round. `run.py --target` doesn't, so a question fails there if a new link has the bigger ID first. `conformance_check.py` lists the ones that do.

An object with only a `table` and an `id` can be a row or JSON, and a request has to say which. `conformance_target.py` looks at where the parameter stands, as someone writing the query would. If it's only set into `json` fields, it's sent as JSON. Otherwise it's a row.

## What these don't check

- **A power cut.** `restarts.py` kills the server, but Linux still saves what the server had written by then. `hemolith/program/checks/cuts.py` tries the rest.
- **Real queries.** The stand-in only knows a few made-up ones. Only `conformance_target.py` and `restarts.py` send real ones.
- **Encryption.** Neither client has any.
- **A JSON `null`.** In a `json` column it looks the same as a missing value, so neither client can tell them apart. `same_answers.py` has a case that shows it.
- **A table that nobody asked for.** The server has no way to list its tables. `conformance_target.py` asks about each one that a request tried to make, even a request that was refused. If a server made one with any other name, nothing would notice.
- **One `-0.0` for a `json` field and a `float` field.** A request has to choose, and only `{"json": -0.0}` keeps the minus. One question in `conformance/` uses the same parameter for both, so a real server can't pass it.

## If the machine freezes

On a busy machine, a program that sleeps for 0.05 seconds can wake up seconds late. That would look like a slow client. So `histories.py` watches every processor, and asks the stand-in a small question straight, over and over. If something froze during a request, it leaves out what depends on time, and says how many endings that was. A scene that lost one that way runs again. If that's more than 5 endings and more than 2 in 100, the run fails. The 5 are there because one freeze can hide a few endings, and that shouldn't fail a short run.

A virtual machine can also be slow to hand over new memory. On one, joining 33 MB of text usually took milliseconds, and once took 42 seconds. It counts as the program's own work, so nothing above can see it. `same_answers.py` sends replies that never end, which need a lot of memory. There, the server says for how long a client went on reading. One that stopped in time and still ended late gets up to ten tries. **Elsewhere it can still fail a right client,** mostly as "gave up" or "time", so run a failure like that again before you believe it.
