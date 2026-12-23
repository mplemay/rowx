import asyncio
import struct
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import pytest
from rowx_core.errors import ConnectionBusyError, DatabaseError, InterfaceError
from rowx_postgres import Connection, connect
from rowx_postgres._core import _cancel_requests_sent

from rowx import query, query_unchecked

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

CANCEL_REQUEST: Final[int] = 80877102
LIMIT: Final[float] = 10.0


def message(kind: bytes, body: bytes = b"") -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


READY: Final[bytes] = message(b"Z", b"I")


# a server that the test drives message by message, so it decides when anything is answered; a test that waits for a
# message the client is holding back times out
@dataclass(slots=True, kw_only=True)
class Scripted:
    session: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
    cancels: asyncio.Queue[None] = field(default_factory=asyncio.Queue)

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        (length,) = struct.unpack("!I", await reader.readexactly(4))
        (code,) = struct.unpack_from("!I", await reader.readexactly(length - 4))
        if code == CANCEL_REQUEST:
            self.cancels.put_nowait(None)
            await reader.read()
            writer.close()
            return
        writer.write(message(b"R", struct.pack("!I", 0)))
        for name, value in (("client_encoding", "UTF8"), ("standard_conforming_strings", "on")):
            writer.write(message(b"S", f"{name}\0{value}\0".encode()))
        writer.write(message(b"K", struct.pack("!II", 7, 9)) + READY)
        self.session.set_result((reader, writer))

    async def request(self) -> str:
        reader, _ = await self.session
        kinds = ""
        async with asyncio.timeout(LIMIT):
            while True:
                kind, length = struct.unpack("!cI", await reader.readexactly(5))
                await reader.readexactly(length - 4)
                if kind == b"S":
                    return kinds
                kinds += kind.decode()

    async def answer(self, body: bytes) -> None:
        _, writer = await self.session
        writer.write(body + READY)
        await writer.drain()

    async def prepared(self) -> None:
        await self.answer(message(b"1") + message(b"t", struct.pack("!H", 0)) + message(b"n"))

    async def completed(self, rows: int) -> None:
        await self.answer(message(b"2") + message(b"C", f"UPDATE {rows}\0".encode()))

    async def failed(self, sqlstate: str) -> None:
        await self.answer(message(b"2") + message(b"E", f"SERROR\0C{sqlstate}\0Mscripted\0\0".encode()))

    # answers the prepare of the next statement and takes its execution, without answering that
    async def sent(self) -> None:
        assert await self.request() == "PD"
        await self.prepared()
        assert await self.request() == "BE"


@asynccontextmanager
async def scripted() -> AsyncGenerator[tuple[Scripted, Connection]]:
    server = Scripted(session=asyncio.get_running_loop().create_future())
    listener = await asyncio.start_server(server.accept, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        conn = await connect(f"postgres://rowx@127.0.0.1:{port}/rowx?sslmode=disable")
        try:
            yield server, conn
        finally:
            _, writer = await server.session
            writer.close()
            await conn.close()
    finally:
        listener.close()


def test_statements_are_in_flight_together() -> None:
    async def body() -> None:
        async with scripted() as (server, conn), conn.pipeline() as pipe:
            first = asyncio.create_task(query(t"first").execute(pipe))
            second = asyncio.create_task(query(t"second").execute(pipe))
            await server.sent()
            # the first is still unanswered when the second arrives
            assert await server.request() == "PD"
            await server.completed(1)
            await server.prepared()
            assert await server.request() == "BE"
            await server.completed(2)
            results = await asyncio.gather(first, second)
            assert [result.rows_affected for result in results] == [1, 2]

    asyncio.run(body())


def test_cancelling_one_call_never_cancels_its_neighbour() -> None:
    async def body() -> int:
        before = _cancel_requests_sent()
        async with scripted() as (server, conn), conn.pipeline() as pipe:
            cancelled = asyncio.create_task(query(t"cancelled").execute(pipe))
            neighbour = asyncio.create_task(query(t"neighbour").execute(pipe))
            await server.sent()
            assert await server.request() == "PD"
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            await server.completed(1)
            await server.prepared()
            assert await server.request() == "BE"
            await server.completed(2)
            assert (await neighbour).rows_affected == 2
        return _cancel_requests_sent() - before

    assert asyncio.run(body()) == 0


def test_a_timeout_around_the_scope_cancels_what_runs() -> None:
    async def body() -> None:
        async with scripted() as (server, conn):

            async def work() -> None:
                async with conn.pipeline() as pipe:
                    await query(t"slow").execute(pipe)

            task = asyncio.create_task(work())
            await server.sent()
            task.cancel()
            await server.cancels.get()
            # the scope does not let go of the connection before the server has answered
            assert not task.done()
            with pytest.raises(ConnectionBusyError):
                await query(t"busy").execute(conn)
            await server.failed("57014")
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(asyncio.wait_for(body(), LIMIT))


def test_cancelling_the_scope_cancels_a_call_that_is_still_awaited() -> None:
    async def body() -> None:
        async with scripted() as (server, conn):
            calls: list[asyncio.Task[object]] = []

            async def work() -> None:
                async with conn.pipeline() as pipe:
                    calls.append(asyncio.create_task(query(t"slow").execute(pipe)))
                    await asyncio.Event().wait()

            task = asyncio.create_task(work())
            await server.sent()
            task.cancel()
            await server.cancels.get()
            await server.failed("57014")
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(DatabaseError):
                await calls[0]

    asyncio.run(asyncio.wait_for(body(), LIMIT))


def test_cancelling_the_wait_at_the_end_of_the_scope_cancels_what_runs() -> None:
    async def body() -> None:
        async with scripted() as (server, conn):
            calls: list[asyncio.Task[object]] = []
            leaving = asyncio.Event()

            async def work() -> None:
                async with conn.pipeline() as pipe:
                    calls.append(asyncio.create_task(query(t"slow").execute(pipe)))
                    await server.sent()
                    leaving.set()

            task = asyncio.create_task(work())
            await leaving.wait()
            # the call is still waited for, so leaving the scope waits for it
            assert server.cancels.empty()
            task.cancel()
            await server.cancels.get()
            await server.failed("57014")
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(DatabaseError):
                await calls[0]

    asyncio.run(asyncio.wait_for(body(), LIMIT))


def test_a_pipeline_refuses_use_outside_its_scope_streaming_and_scripts() -> None:
    async def body() -> None:
        async with scripted() as (_, conn):
            pipe = conn.pipeline()
            assert pipe.closed
            with pytest.raises(InterfaceError, match="has not started"):
                await query(t"early").execute(pipe)
            async with pipe:
                assert not pipe.closed
                with pytest.raises(InterfaceError, match="cannot stream"):
                    await anext(query[int](t"rows").fetch(pipe))
                with pytest.raises(InterfaceError, match="cannot run a script"):
                    await query_unchecked(t"one; two").execute_script(pipe)
                with pytest.raises(ConnectionBusyError):
                    await query_unchecked(t"one; two").execute_script(conn)
                with pytest.raises(ConnectionBusyError):
                    async with conn.pipeline():
                        pass
            with suppress(InterfaceError):
                async with pipe:
                    pytest.fail("a pipeline was entered twice")
            with pytest.raises(InterfaceError, match="has ended"):
                await query(t"late").execute(pipe)

    asyncio.run(body())
