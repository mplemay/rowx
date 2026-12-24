import asyncio
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import pytest
from rowx_core.errors import ConnectionBusyError, DatabaseError, InterfaceError, RowConstructError
from rowx_postgres import Connection, ConnectOptions, Pool, connect

from rowx import query

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from string.templatelib import Template

pytestmark = [pytest.mark.db]

POLL_LIMIT: Final[int] = 5000
LOCK: Final[int] = 298


@dataclass
class User:
    id: int
    name: str


class Mood(StrEnum):
    HAPPY = "happy"
    SAD = "sad"


@dataclass
class Feeling:
    mood: Mood | None


def run_with_one[T](dsn: str, body: Callable[[Connection], Awaitable[T]]) -> T:
    async def run() -> T:
        async with await connect(dsn) as conn:
            return await body(conn)

    return asyncio.run(run())


def run_with_two[T](dsn: str, body: Callable[[Connection, Connection], Awaitable[T]]) -> T:
    async def run() -> T:
        async with await connect(dsn) as conn, await connect(dsn) as observer:
            return await body(conn, observer)

    return asyncio.run(run())


async def names(conn: Connection) -> list[str]:
    return await query[str](t"SELECT name FROM users WHERE id > 3 ORDER BY id").all(conn)


def test_results_reach_their_own_callers_and_statements_run_in_call_order(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            # the SELECT is cached and the INSERTs are not, which must not let it overtake them
            count = query[int](t"SELECT count(*) FROM users")
            assert await count.one(pipe) == 3
            results = await asyncio.gather(
                query(t"INSERT INTO users (name) VALUES ('a')").execute(pipe),
                count.one(pipe),
                query(t"INSERT INTO users (name) VALUES ('b')").execute(pipe),
                query[User](t"SELECT id, name FROM users WHERE name = 'a'").one(pipe),
                count.one(pipe),
                *(query[int](t"SELECT {i}::int4").one(pipe) for i in range(50)),
            )
        assert results[1] == 4
        assert isinstance(results[3], User)
        assert results[3].name == "a"
        assert results[4] == 5
        assert results[5:] == list(range(50))
        assert await names(conn) == ["a", "b"]

    run_with_one(schema, body)


def test_a_str_enum_is_read_in_every_row_form(schema: str) -> None:
    async def body(conn: Connection) -> None:
        await query(t"CREATE TYPE pipe_mood AS ENUM ('happy', 'sad')").execute(conn)
        async with conn.pipeline() as pipe:
            found = await asyncio.gather(
                query[Mood](t"SELECT 'sad'::pipe_mood").one(pipe),
                query[tuple[int, Mood | None]](t"SELECT 1, NULL::pipe_mood").one(pipe),
                query[list[Mood]](t"SELECT ARRAY['sad', 'happy']::pipe_mood[]").one(pipe),
                query[Feeling](t"SELECT 'happy'::pipe_mood AS mood").one(pipe),
            )
        assert found == [Mood.SAD, (1, None), [Mood.SAD, Mood.HAPPY], Feeling(Mood.HAPPY)]
        assert found[0] is Mood.SAD
        assert found[3].mood is Mood.HAPPY

    run_with_one(schema, body)


@pytest.mark.parametrize("size", [0, 1])
def test_a_small_statement_cache_is_shared_safely(schema: str, size: int) -> None:
    async def run() -> None:
        options = replace(ConnectOptions.from_dsn(schema), statement_cache_size=size)
        async with await connect(options) as conn, conn.pipeline() as pipe:
            values = [i % 3 for i in range(30)]
            found = await asyncio.gather(
                *(query[int](t"SELECT {v}::int4 + 0").one(pipe) for v in values),
                *(query[int](t"SELECT {v}::int4 + 1").one(pipe) for v in values),
            )
            assert found == values + [v + 1 for v in values]

    asyncio.run(run())


def test_a_failed_statement_leaves_its_neighbours_alone(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            first, failed, syntax, last = await asyncio.gather(
                query(t"INSERT INTO users (name) VALUES ('a')").execute(pipe),
                query[int](t"SELECT 1 / 0").one(pipe),
                query(t"SELEC 1").execute(pipe),
                query(t"INSERT INTO users (name) VALUES ('b')").execute(pipe),
                return_exceptions=True,
            )
        assert isinstance(failed, DatabaseError)
        assert failed.sqlstate == "22012"
        assert isinstance(syntax, DatabaseError)
        assert syntax.sqlstate == "42601"
        assert not isinstance(first, BaseException)
        assert not isinstance(last, BaseException)
        assert await names(conn) == ["a", "b"]

    run_with_one(schema, body)


def test_a_failure_in_a_transaction_fails_what_follows_and_rolls_back(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async def work() -> None:
            async with conn.transaction() as tx:
                async with tx.pipeline() as pipe:
                    results = await asyncio.gather(
                        query(t"INSERT INTO users (name) VALUES ('a')").execute(pipe),
                        query[int](t"SELECT 1 / 0").one(pipe),
                        query(t"INSERT INTO users (name) VALUES ('b')").execute(pipe),
                        return_exceptions=True,
                    )
                states = [result.sqlstate for result in results if isinstance(result, DatabaseError)]
                assert states == ["22012", "25P02"]

        with pytest.raises(InterfaceError, match="was rolled back"):
            await work()
        assert await names(conn) == []

    run_with_one(schema, body)


def test_a_failure_nobody_awaited_still_rolls_the_transaction_back(schema: str) -> None:
    async def body(conn: Connection) -> None:
        calls: list[asyncio.Task[object]] = []

        async def work() -> None:
            async with conn.transaction() as tx, tx.pipeline() as pipe:
                calls.append(asyncio.create_task(query(t"SELECT 1 / 0").execute(pipe)))
                await asyncio.sleep(0)

        with pytest.raises(InterfaceError, match="was rolled back"):
            await work()
        with pytest.raises(DatabaseError):
            await calls[0]
        assert await query[int](t"SELECT 1").one(conn) == 1

    run_with_one(schema, body)


@dataclass
class Picky:
    id: int

    def __post_init__(self) -> None:
        # slow enough for the scope to be left while the row is being built
        time.sleep(0.2)
        msg = "no"
        raise ValueError(msg)


def test_a_row_nobody_awaited_that_cannot_be_built_rolls_the_transaction_back(schema: str) -> None:
    async def body(conn: Connection) -> None:
        calls: list[asyncio.Task[object]] = []

        async def work() -> None:
            async with conn.transaction() as tx, tx.pipeline() as pipe:
                await query(t"INSERT INTO users (name) VALUES ('lost')").execute(pipe)
                calls.append(asyncio.create_task(query[Picky](t"SELECT 1 AS id").one(pipe)))
                await asyncio.sleep(0)

        with pytest.raises(InterfaceError, match="was rolled back"):
            await work()
        with pytest.raises(RowConstructError):
            await calls[0]
        assert await names(conn) == []

    run_with_one(schema, body)


def test_a_transaction_commits_what_its_pipeline_ran(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.transaction() as tx, tx.pipeline() as pipe:
            await asyncio.gather(*(query(t"INSERT INTO users (name) VALUES ({n})").execute(pipe) for n in "abc"))
        assert await names(conn) == ["a", "b", "c"]
        with pytest.raises(InterfaceError, match="has ended"):
            tx.pipeline()

    run_with_one(schema, body)


def test_a_pipeline_made_in_a_transaction_cannot_start_after_it(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.transaction() as tx:
            pipe = tx.pipeline()
        with pytest.raises(InterfaceError, match="has ended"):
            async with pipe:
                pytest.fail("the pipeline started outside its transaction")

    run_with_one(schema, body)


def test_the_connection_itself_is_busy_inside_the_scope(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.transaction() as tx:
            async with tx.pipeline():
                with pytest.raises(ConnectionBusyError):
                    await query[int](t"SELECT 1").one(conn)
                with pytest.raises(ConnectionBusyError):
                    await conn.ping()
                with pytest.raises(ConnectionBusyError):
                    await tx.commit()
                with pytest.raises(ConnectionBusyError):
                    async with tx.transaction():
                        pass
            # the refusals left the transaction as it was
            await query(t"INSERT INTO users (name) VALUES ('a')").execute(tx)
        assert await names(conn) == ["a"]

    run_with_one(schema, body)


@pytest.mark.parametrize(
    "statement", [t"COPY users TO STDOUT", t"COPY users (name) FROM STDIN", t"-- load\n copy users FROM STDIN"]
)
def test_copy_is_refused(schema: str, statement: Template) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            refused, after = await asyncio.gather(
                query(statement).execute(pipe),
                query[int](t"SELECT 2").one(pipe),
                return_exceptions=True,
            )
        assert isinstance(refused, InterfaceError)
        assert after == 2

    run_with_one(schema, body)


def test_a_session_change_applies_to_the_statements_after_it(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            _, value = await asyncio.gather(
                query(t"SET application_name = 'piped'").execute(pipe),
                query[str](t"SELECT current_setting('application_name')").one(pipe),
            )
        assert value == "piped"

    run_with_one(schema, body)


@pytest.mark.server(divergence="encoding")
def test_an_encoding_change_is_refused_before_the_next_statement_is_sent(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            changed, after = await asyncio.gather(
                query(t"SET client_encoding = 'LATIN1'").execute(pipe),
                query(t"INSERT INTO users (name) VALUES ('ü')").execute(pipe),
                return_exceptions=True,
            )
        assert isinstance(changed, InterfaceError)
        assert isinstance(after, InterfaceError)
        async with await connect(schema) as fresh:
            assert await names(fresh) == []

    run_with_one(schema, body)


def test_a_stale_plan_is_retried(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            everything = query[tuple[int, int]](t"SELECT 1, count(*)::int4 FROM users")
            rows = query(t"SELECT * FROM users")
            await rows.execute(pipe)
            await everything.one(pipe)
            _, after = await asyncio.gather(
                query(t"ALTER TABLE users ADD COLUMN extra int4").execute(pipe),
                rows.execute(pipe),
            )
        assert after.rows_affected == 3

    run_with_one(schema, body)


def test_leaving_the_scope_waits_for_the_statements_in_it(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            call = asyncio.create_task(query(t"INSERT INTO users (name) VALUES ('a')").execute(pipe))
            await asyncio.sleep(0)
        assert await names(conn) == ["a"]
        assert (await call).rows_affected == 1

    run_with_one(schema, body)


def test_a_pooled_connection_comes_back_clean(schema: str) -> None:
    async def run() -> None:
        async with Pool(schema, max_size=1) as pool:
            async with pool.acquire() as conn, conn.pipeline() as pipe:
                await asyncio.gather(*(query[int](t"SELECT {i}::int4").one(pipe) for i in range(5)))
            async with pool.transaction() as tx, tx.pipeline() as pipe:
                await query(t"INSERT INTO users (name) VALUES ('a')").execute(pipe)
            assert await query[int](t"SELECT count(*) FROM users").one(pool) == 4

    asyncio.run(run())


@pytest.mark.parametrize("hooked", [False, True])
def test_releasing_a_connection_ends_its_open_pipeline(schema: str, *, hooked: bool) -> None:
    async def reset(_: Connection) -> None:
        pass

    async def run() -> None:
        async with Pool(schema, max_size=1, reset=reset if hooked else None) as pool, AsyncExitStack() as stack:
            conn = await pool.acquire()
            pipe = await stack.enter_async_context(conn.pipeline())
            await query(t"SELECT 1").execute(pipe)
            async with asyncio.timeout(10):
                await pool.release(conn)
                assert await query[int](t"SELECT 1").one(pool) == 1
            with pytest.raises(InterfaceError):
                await query(t"SELECT 1").execute(pipe)

    asyncio.run(run())


async def wait_until_waiting(observer: Connection, pid: int) -> None:
    for _ in range(POLL_LIMIT):
        waiting = await query[str](
            t"SELECT coalesce(wait_event, '') FROM pg_stat_activity WHERE pid = {pid}",
        ).one(observer)
        if waiting == "advisory":
            return
        await asyncio.sleep(0.001)
    pytest.fail("the statement never waited for the lock")


@pytest.mark.server(needs="sessions")
def test_cancelling_one_call_lets_it_and_its_neighbours_run(schema: str) -> None:
    async def body(conn: Connection, holder: Connection) -> None:
        pid = await query[int](t"SELECT pg_backend_pid()").one(conn)
        await query(t"SELECT pg_advisory_lock({LOCK}::int8)").execute(holder)
        async with conn.pipeline() as pipe:
            blocked = asyncio.create_task(query(t"SELECT pg_advisory_xact_lock({LOCK}::int8)").execute(pipe))
            neighbour = asyncio.create_task(query(t"INSERT INTO users (name) VALUES ('a')").execute(pipe))
            await wait_until_waiting(holder, pid)
            blocked.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocked
            await query(t"SELECT pg_advisory_unlock({LOCK}::int8)").execute(holder)
            assert (await neighbour).rows_affected == 1
        assert await names(conn) == ["a"]

    run_with_two(schema, body)


@pytest.mark.server(needs="cancel")
def test_a_timeout_around_the_scope_stops_the_server(schema: str) -> None:
    async def body(conn: Connection, holder: Connection) -> None:
        await query(t"SELECT pg_advisory_lock({LOCK}::int8)").execute(holder)

        async def work() -> None:
            async with conn.pipeline() as pipe:
                await asyncio.gather(
                    query(t"SELECT pg_advisory_xact_lock({LOCK}::int8)").execute(pipe),
                    query(t"SELECT pg_advisory_xact_lock({LOCK}::int8)").execute(pipe),
                )

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(work(), 0.2)
        assert await query[int](t"SELECT 1").one(conn) == 1

    run_with_two(schema, body)


@pytest.mark.server(needs="sessions")
def test_closing_the_connection_ends_every_statement(schema: str) -> None:
    async def body(conn: Connection, holder: Connection) -> None:
        pid = await query[int](t"SELECT pg_backend_pid()").one(conn)
        await query(t"SELECT pg_advisory_lock({LOCK}::int8)").execute(holder)
        async with conn.pipeline() as pipe:
            calls = [
                asyncio.create_task(query(t"SELECT pg_advisory_xact_lock({LOCK}::int8)").execute(pipe))
                for _ in range(3)
            ]
            await wait_until_waiting(holder, pid)
            async with asyncio.timeout(10):
                await conn.close()
        results = await asyncio.gather(*calls, return_exceptions=True)
        assert all(isinstance(result, InterfaceError) for result in results)

    run_with_two(schema, body)


@pytest.mark.server(needs="cancel")
def test_a_statement_timeout_stops_only_its_own_statement(schema: str) -> None:
    async def body(conn: Connection) -> None:
        async with conn.pipeline() as pipe:
            _, slow, after = await asyncio.gather(
                query(t"SET statement_timeout = '50ms'").execute(pipe),
                query(t"SELECT pg_sleep(30)").execute(pipe),
                query[int](t"SELECT 2").one(pipe),
                return_exceptions=True,
            )
        assert isinstance(slow, DatabaseError)
        assert slow.sqlstate == "57014"
        assert after == 2

    run_with_one(schema, body)
