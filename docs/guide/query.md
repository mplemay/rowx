# Writing queries

Write one statement. Bind every value.

```python test
import asyncio

from rowx.postgres import connect
from rowx import query, query_unchecked


async def main() -> None:
    async with await connect(DSN) as conn:
        # IN-lists: bind a list as an array with = ANY(...)
        wanted = ["alice", "bob"]
        found = await query[str](t"SELECT name FROM users WHERE name = ANY({wanted}) ORDER BY name").all(conn)
        assert found == wanted

        # literal braces are doubled
        arr = await query[list[int]](t"SELECT '{{1,2,3}}'::int[]").one(conn)
        assert arr == [1, 2, 3]

        # bind the whole pattern, never an interpolation inside a literal
        pattern = "al%"
        like = await query[str](t"SELECT name FROM users WHERE name LIKE {pattern}").all(conn)
        assert like == ["alice"]

        # cast a parameter whose type the server cannot infer
        missing = None
        none_ok = await query[bool](t"SELECT {missing}::int IS NULL").one(conn)
        assert none_ok

        # dynamic identifiers and nested templates are for query_unchecked only
        table, column = "users", "name"
        cond = t"WHERE id > {0}"
        names = await query_unchecked[str](t"SELECT {column:ident} FROM {table:ident} {cond} ORDER BY 1").all(conn)
        assert names == ["alice", "bob", "carol"]


asyncio.run(main())
```

`query[T]` takes one inline t-string. Conversions (`{x!r}`, `{x=}`), format specs, and nested templates are rejected,
so every interpolation is a bound parameter. `query_unchecked` is the path for dynamic SQL. The checker does not
describe its SQL, and it still resolves `T`.

In `query_unchecked`, a nested `Template` is flattened and its values stay bound, and `{name:ident}` emits a quoted
identifier (a `str`, or a `tuple[str, ...]` joined with dots). There is no raw-SQL escape. Allowlist the name first
([Identifiers](security.md#identifiers)).

## Scripts

`query_unchecked(t"...; ...").execute_script(conn)` runs several statements and returns a `list[QueryResult]`, one for
each statement, in order. A script with no statement in it returns an empty list. `query` has no such method, because
the checker prepares one statement at a time and can't check a script.

- **No parameters.** A value interpolated into a script is `InterfaceError` before anything is sent. It is never
  written into the SQL. `{name:ident}` still works.
- **No rows.** On PostgreSQL the rows are discarded and `rows_affected` is the count the server reported. On SQLite a
  statement that returns rows is `InterfaceError`, as it is for `execute`.
- **Atomic.** On PostgreSQL the server runs the script as one implicit transaction. Transaction control in the script
  (`BEGIN`, `COMMIT`) changes that, and a statement such as `VACUUM` can only be a script's sole statement. On SQLite
  the script runs in a transaction of its own, or a savepoint inside yours, and transaction control, savepoints and
  `VACUUM` are refused. `PRAGMA foreign_keys` has no effect inside a transaction, so set it with `execute`.
- **Errors.** The first failing statement stops the script and raises. No results are returned for the earlier
  statements. A connection outside a transaction stays usable, unless the script began one itself (PostgreSQL), which
  then needs a `ROLLBACK`. Inside `transaction()`, the transaction is rolled back, as after any failed statement.
- **No `COPY` with the client.** On PostgreSQL, `COPY ... TO STDOUT` raises `InterfaceError` after the script has run,
  and `COPY ... FROM STDIN` raises it and breaks the connection, which a pool discards.
- **Cancellation and timeouts.** Cancelling the call stops the running statement and the rest of the script. A cancel
  that arrives after the script committed can't undo it. `statement_timeout` applies to each statement.
