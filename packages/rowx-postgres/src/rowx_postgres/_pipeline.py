from asyncio import CancelledError, ensure_future, shield, wait
from typing import TYPE_CHECKING, Self

from rowx_core.errors import InterfaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from types import TracebackType

    from rowx_core import Compiler, ShapeSpec
    from rowx_core._executor import StreamHandle
    from rowx_core._rowplan import ColumnFlag

    from rowx_postgres._connection import Connection
    from rowx_postgres._core import Pipeline as PipelineImpl, RowShape


# An executor whose statements may be in flight together. It holds the connection while it is open, so the connection
# itself raises `ConnectionBusyError` meanwhile
class Pipeline:
    def __init__(self, conn: Connection, /, *, check: Callable[[], None] | None = None) -> None:
        self._conn = conn
        # raises when whatever made the pipeline can no longer run statements
        self._check = check
        self._inner: PipelineImpl | None = None
        self._entered = False
        self._ended = False

    @property
    def compiler(self) -> Compiler:
        return self._conn.compiler

    @property
    def closed(self) -> bool:
        return self._inner is None or self._ended or self._conn.closed

    def _native(self) -> PipelineImpl:
        if self._ended:
            msg = "the pipeline has ended"
            raise InterfaceError(msg)
        if self._inner is None:
            msg = "the pipeline has not started; use it with `async with`"
            raise InterfaceError(msg)
        return self._inner

    async def _fetch(  # ruff: ignore[too-many-arguments, too-many-positional-arguments]
        self,
        sql: str,
        params: list[object],
        mask: Sequence[ColumnFlag] | None,
        scalar: bool,  # ruff: ignore[boolean-type-hint-positional-argument]
        limit_one: bool,  # ruff: ignore[boolean-type-hint-positional-argument]
        arity: int | None,
        shape: ShapeSpec | RowShape | None,
    ) -> list[object]:
        native = self._native()
        try:
            return await native._fetch(  # ruff: ignore[private-member-access]
                sql,
                params,
                mask,
                scalar,
                limit_one,
                arity,
                self._conn._native_shape(shape),  # ruff: ignore[private-member-access]
            )
        except BaseException:
            self._conn._note_failure()  # ruff: ignore[private-member-access]
            raise

    # an unread stream holds back every response behind it, so awaiting a later statement would never return
    @staticmethod
    def _stream(*_args: object, **_kwargs: object) -> StreamHandle:
        msg = "a pipeline cannot stream rows; use all()"
        raise InterfaceError(msg)

    async def _execute(self, sql: str, params: list[object]) -> int:
        native = self._native()
        try:
            return await native._execute(sql, params)  # ruff: ignore[private-member-access]
        except BaseException:
            self._conn._note_failure()  # ruff: ignore[private-member-access]
            raise

    # a script is answered as one message with a sync of its own, so it cannot share the statements' responses
    @staticmethod
    async def _execute_script(*_args: object, **_kwargs: object) -> list[int]:
        msg = "a pipeline cannot run a script; run its statements one by one with execute()"
        raise InterfaceError(msg)

    async def __aenter__(self) -> Self:
        if self._entered:
            msg = "a pipeline can only be entered once"
            raise InterfaceError(msg)
        # set before any await, so a concurrent entry cannot open a second one
        self._entered = True
        if self._check is not None:
            self._check()
        impl = self._conn._impl  # ruff: ignore[private-member-access]
        # opened without awaiting, so a cancellation cannot leave a pipeline nobody will end
        while (native := impl._pipeline()) is None:  # ruff: ignore[private-member-access]
            await impl._wait_settled()  # ruff: ignore[private-member-access]
        self._inner = native
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        native = self._inner
        if native is None or self._ended:
            return
        self._ended = True
        # a scope left by cancellation cancels what still runs, and so does a coroutine being closed, which cannot await
        if isinstance(exc, (CancelledError, GeneratorExit)):
            native.abort()
            if isinstance(exc, GeneratorExit):
                return
        finishing = ensure_future(native.finish())
        try:
            failed = await shield(finishing)
        except CancelledError:
            # cancelled while waiting: what still runs is cancelled too, so the connection is free on the way out
            native.abort()
            await wait((finishing,))
            self._conn._note_failure()  # ruff: ignore[private-member-access]
            raise
        # a failure nobody has seen yet must still keep a transaction from committing
        if failed:
            self._conn._note_failure()  # ruff: ignore[private-member-access]
