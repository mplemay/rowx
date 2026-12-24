from typing import TYPE_CHECKING, Final

from rowx_core import Compiled, ShapeSpec, TemplatePlan

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence

    from rowx_core._rowplan import ColumnFlag


class FakeStream:
    rows_affected = None

    def __init__(self, failure: BaseException | None = None) -> None:
        self.failure = failure
        self.closed = False

    async def _next(self) -> list[object]:
        if self.failure is not None:
            raise self.failure
        return []

    def close(self) -> None:
        self.closed = True


class FakeNative:
    EXECUTE_RESULT: Final[int] = 3

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.failure: BaseException | None = None
        self.stream = FakeStream()
        self.closed = False
        self.log: list[str] = []
        self.next_savepoint = 0
        self.end_failure: BaseException | None = None
        # the open transaction and savepoints; a test's `begin` raises it for the outermost one
        self._txn_depth = 0

    def _record(self, name: str, *args: object) -> None:
        self.calls.append((name, args))
        if self.failure is not None:
            raise self.failure

    async def _fetch(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
        self,
        sql: str,
        params: list[object],
        mask: Sequence[ColumnFlag] | None,  # ruff: ignore[unused-method-parameter]
        scalar: bool,  # ruff: ignore[unused-method-parameter, boolean-annotated-positional-parameter]
        limit_one: bool,  # ruff: ignore[unused-method-parameter, boolean-annotated-positional-parameter]
        arity: int | None,  # ruff: ignore[unused-method-parameter]
        shape: object,
    ) -> list[object]:
        self._record("fetch", sql, params, shape)
        return [1]

    def _stream(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
        self,
        sql: str,
        params: list[object],  # ruff: ignore[unused-method-parameter]
        mask: Sequence[ColumnFlag] | None,  # ruff: ignore[unused-method-parameter]
        scalar: bool,  # ruff: ignore[unused-method-parameter, boolean-annotated-positional-parameter]
        arity: int | None,  # ruff: ignore[unused-method-parameter]
        batch_size: int,  # ruff: ignore[unused-method-parameter]
        shape: object,
    ) -> FakeStream:
        self._record("stream", sql, shape)
        return self.stream

    async def _execute(self, sql: str, params: list[object]) -> int:
        self._record("execute", sql, params)
        return self.EXECUTE_RESULT

    async def _execute_script(self, sql: str) -> list[int]:
        self._record("execute_script", sql)
        return [self.EXECUTE_RESULT]

    async def ping(self) -> None:
        self._record("ping")

    async def close(self) -> None:
        self.closed = True

    def detach(self) -> None:
        self._record("detach")

    async def _savepoint(self) -> int:
        self.next_savepoint += 1
        self._txn_depth += 1
        self.log.append(f"savepoint {self.next_savepoint}")
        return self.next_savepoint

    async def _release_savepoint(self, n: int) -> None:
        self._txn_depth -= 1
        self.log.append(f"release {n}")

    async def _rollback_to_savepoint(self, n: int) -> None:
        self.log.append(f"rollback to {n}")

    def _end_transaction(
        self,
        commit: bool,  # ruff: ignore[boolean-annotated-positional-parameter]
    ) -> Awaitable[None]:
        # a busy connection raises when called, before anything is awaited
        if self.end_failure is not None:
            raise self.end_failure

        # the protocol wants an awaitable, and the fake has nothing to wait for
        async def end() -> None:  # ruff: ignore[unused-async]
            self._txn_depth = 0
            self.log.append("commit" if commit else "rollback")

        return end()


class FakeCompiler:
    def compile(self, plan: TemplatePlan, /) -> tuple[Compiled, list[object]]:
        raise NotImplementedError

    def compile_parts(self, strings: Sequence[str], /) -> Compiled:
        raise NotImplementedError


COMPILER = FakeCompiler()


def native_shape(spec: object) -> object:
    return ("native", spec) if isinstance(spec, ShapeSpec) else spec
