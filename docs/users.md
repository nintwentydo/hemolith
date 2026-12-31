# Users and roles

**A user logs in, and a role holds permissions.** A user can have several roles, and can do everything that any of them allows. Give each app a user of its own, with only the permissions it needs.

Users and roles belong to the whole server. One role can have permissions in several databases.

<!-- data: shipments -->

## Give an app its own login

You manage users with requests to `/manage`. Each one has an `action`. The login has to be an admin's, or a [manager's](#managers). [The command-line tool](tool.md#users-roles-and-databases) can do all of this too.

Make a role, and say what it allows:

<!-- to: /manage -->
```json
{"action": "create_role", "role": "clerk"}
```

```json
{"complete":true}
```

<!-- to: /manage -->
```json
{"action": "grant", "role": "clerk", "permissions": [
  {"allow": "read", "database": "shipping", "all_tables": true},
  {"allow": "change", "database": "shipping", "table": "Shipment"}
]}
```

```json
{"complete":true}
```

Then make a user with that role:

<!-- to: /manage -->
```json
{"action": "create_user", "user": "front-desk", "roles": ["clerk"]}
```

```json
{"password":"PASSWORD","complete":true}
```

**Keep that password. It's never shown again.** Hemolith makes it long and random, and only keeps a fingerprint of it (a hash). You can send a `password` of your own, of at least 20 characters. Use a random one: Hemolith can't tell whether somebody could guess it.

A login that isn't allowed to do something is refused, and nothing in the request happens. It gets `missing_permission`, or `not_allowed` from `/manage`. If it has no permission at all for a table or a database, it's told that there's no such thing.

Three things do show through:

- A login with `structure` sees the names of all the tables.
- A login that can read a reference sees the ID in it, even if it can't read the table that it points at.
- A login whose only permission was for a table that's gone can find out that the database is there. It can't read anything in it.

## Permissions

| Permission | What it allows |
| --- | --- |
| `read` | Reading rows |
| `add` | Adding rows. It doesn't include reading, so an app can write to a log that it can't read. |
| `change` | Changing rows, and reading them |
| `delete` | Deleting rows, and reading them |
| `structure` | Changing the structure of a database, such as making and dropping tables |
| `export` | Nothing yet. [Exports](server.md#an-export) are only made by a command on the server's own computer, and that needs no login. |

- The first four are for one table (`"table": "Shipment"`) or for all of them (`"all_tables": true`). All of them includes tables made later.
- There are no permissions on single fields or rows. If an app's customers should only see their own orders, that's for the app to look after.
- **A delete needs permission for every table it could reach,** even if no row there is touched this time. Where a reference says `on delete cascade`, the role needs `delete` for that table too. Where it says `on delete set null`, it needs `change`.
- A change counts from the next request. If the login sends an earlier change again with the same `write_id`, it can still get its first answer.

## Admins and managers

There are three kinds of user. You choose with `kind` when you make one, and it can't be changed later.

| Kind | What it can do |
| --- | --- |
| `ordinary` | What its roles allow. You get this one if you don't say. |
| `manager` | The same, and it can make ordinary users, look after the ones it made, and give them roles from a list |
| `admin` | Everything, in every database |

The first admin comes from [the setup command](start.md#set-it-up). If you lose every admin's password, stop the server and run `hemolith setup` again with a new name. That makes another admin.

### Managers

A manager suits a tool that makes logins for you, such as a secrets manager. If somebody breaks into the tool, they can only hand out the roles on its list. **Give the manager no roles of its own,** or they can use those as well.

<!-- to: /manage -->
```json
{"action": "create_user", "user": "keeper", "kind": "manager"}
```

```json
{"password":"PASSWORD","complete":true}
```

<!-- to: /manage -->
```json
{"action": "allow_handing_out", "user": "keeper", "role": "clerk"}
```

```json
{"complete":true}
```

- A manager can't see or touch users that somebody else made.
- It can't replace its own password. An admin has to.
- **If you remove a manager, the users it made go too,** because whoever had its login may know their passwords.
- If you take a role off its list, the users it made lose that role.

## See who can do what

<!-- to: /manage -->
```json
{"action": "list_users"}
```

```json
{"users":[{"name":"ann","kind":"admin","roles":[]},{"name":"front-desk","kind":"ordinary","roles":["clerk"]},{"name":"keeper","kind":"manager","roles":[],"hands_out":["clerk"]}],"complete":true}
```

For an admin, `list_roles` shows every role with its permissions, and `list_databases` shows the databases. A manager only gets the names of the roles it can hand out, and the users it made.

## Every action

| Action | Fields it needs | Fields it can have |
| --- | --- | --- |
| `create_user` | `user` | `kind`, `roles`, `password` |
| `replace_password` | `user` | `password` |
| `remove_user` | `user` | |
| `give_role`, `take_role` | `user`, `role` | |
| `allow_handing_out`, `stop_handing_out` | `user`, `role` | |
| `create_role`, `remove_role` | `role` | |
| `grant`, `revoke` | `role`, `permissions` | |
| `list_users`, `list_roles`, `list_databases` | | |
| `create_database`, `remove_database` | `database` | |

- Each request makes one change.
- **Once you have the answer to `replace_password` or `remove_user`, the old password doesn't let anything new in.** A request that had already begun to run goes on to its end, and can still save what it changes.
- **Removing a database can't be undone.** It deletes the files that the server made. If you put something else in the database's folder, that stays, and the log says so.

### If you don't hear back

**There's no `write_id` for these.** If no answer comes, if it doesn't have [your request's name](http.md#naming-a-request), or if an error has `"maybe_done":true`, the change may have happened, or may still be about to. Look at the lists, and only send what's still missing.

**A change goes by the name, whoever has that name by then.** So sending one again can undo what somebody did in between. A second `remove_database` could remove a new database that has the old one's name. A second `grant` could give back a permission that was just taken away. It's safest if one person or program looks after each name.

**Don't use the name of a removed database again until every try to remove it has had a whole answer.** One that's still on its way would remove the new database, with everything in it.

The lists don't show passwords. **When an admin replaces their own, they should choose the new one themselves,** and keep both until they know which one works:

1. Send [`list_users`](#every-action) with the new one. If you get the list, that's all. Don't try it with `/health`, which never looks at the password.
2. If it gets `bad_login`, send the change again with the old one.
3. If that isn't confirmed either, wait a second and go back to 1.

If neither works and there's no other admin, [run setup again](#admins-and-managers).

If Hemolith makes the password and the answer gets lost, nobody has it, and only another admin can help.
