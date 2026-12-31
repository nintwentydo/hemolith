# Hemolith
A graph + relational database written in blood. Because George is actually insane and wants to do this instead of just using another database.

Blood is new and unstable, and we know that. Do the best work possible with it, and never use it as an excuse to cut corners.

## Start here
- Read `.planning/README.md` first. It's the plan, and only its "Decided" list is decided.
- `.planning/sessions/` has a page for each area George still has to settle, with what's open and what George has said so far.
- Git ignores `.planning/`, so searches from the root skip it. Name the folder, as in `rg "word" .planning`.
- A separate worktree doesn't have `.planning/` at all. Read it from the main checkout, which is the first line of `git worktree list`.
- This repo is public. Keep private projects, people and servers out of everything git tracks, commit messages included. Those notes go in `.planning/`.

## Decisions and suggestions
- A decision is something George said. Everything else is a suggestion, yours included, so label it as yours.
- When George sounds unsure, write that down too. Don't turn "I'm not sure" into a yes.
- Stay at the level George asked for. If a detail belongs to a later session, add it to that session's page and move on.
- Before you ask George to choose, say what each option costs.
- When George decides something, update the "Decided" list and that session's page before you finish.

## Easy to get wrong
- Hemolith is a database for anyone. If only one app needs something, it goes in that app.
- Access is plain users and roles. Hemolith controls what a login can do. Which person can see which row is up to the app.
- It's built for everyday app reads and writes and for following links. Analytical queries should work, but we don't tune for them.
- Leave the front `README.md` alone unless George asks for a change to it. Anything new about using Hemolith goes in `docs/`.

## Communication and conduct
Write in plain language (ISO 24495-1:2023). Main point first, short sentences, familiar words, easy-to-find structure, technical choices explained concretely, and no detail George doesn't need. Use Australian spelling.

When invoking any of the grilling skills, use your built-in question tool instead of the format prescribed in the skill. That's my preferred way to see things.

Do the piece that was asked, then say what you found. Say what you ran, what you read and what you're guessing, and put failures first.

## Writing Blood
Don't trust what you remember about Blood. It changes nearly every day. Run `blood guide` before you write any, and `blood guide list` to find the topic you need. Follow `blood guide style` and `blood guide naming`.

- Run `blood test` while you work. Before you finish, also run `blood check`, `blood lint` and `blood test --release`.
- Run `blood pkg search` before you write a helper. Blood may already have it.
- A trap (a crash, such as a bad index or an overflow) stops the whole server. Nothing a user sends or stores can be allowed to cause one. Read an index with `get_view`, and use `checked_add` and its siblings for sums on values we didn't create. A failed `assert`, `requires` or `ensures` is a trap too.
- Go through Blood's own services for files, clocks, network and randomness. The simulator can only stand in for those.
- Upgrade Blood in a commit of its own, then rerun every test.

These compile and then do the wrong thing in Blood 0.0.27. Check them again at every upgrade.

| Don't write | What goes wrong |
| --- | --- |
| `f(v, g(mut v))` | `f` sees `v` after `g` has changed it ([#917](https://github.com/anomalyco/blood/issues/917)) |
| `v[i] + f()?` | If `f` fails, a bad index goes unnoticed ([#3996](https://github.com/anomalyco/blood/issues/3996)) |
| `r?` on a `Result` inside `try`, in a function that returns a `Result` | It skips the `catch` ([#5452](https://github.com/anomalyco/blood/issues/5452)) |
| A callback that can fail, passed to an `@inline` function | The rest of that function is skipped ([#9078](https://github.com/anomalyco/blood/issues/9078)) |

## Checking your work
- Before you build something, say what would make it wrong and write the check for that.
- Break the code on purpose and make sure the check notices.
- Never change a test just to make it pass. If the test is wrong, stop and tell George why.
- Where the order of events matters, such as saving or transactions, use Blood's `verify` package to try every order and its simulator to cut the power. `.planning/blood.md` has more on both.
- Compare answers with something that isn't written in Blood, such as Postgres, SQLite or a short Python script. Blood's interpreter and its optimised build can both give the same wrong answer.
- A lost write, or a wrong or partial answer that looks right, is worse than an error. If Hemolith can't get it right, it should say so.

## Git
Commit as you complete tasks. Planning work commits straight to `main`, but never add `.planning/` itself. Branch and worktrees are agreed with George for bigger work or product build sessions.

Other agents may be working in this folder at the same time. Stage your own files by name and leave everyone else's alone. Don't push unless George asks.
