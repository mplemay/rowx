from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override

import pytest
from rowx_core import Compiler, Executor, InterfaceError, QueryResult, query, query_unchecked
from rowx_core._template import Compiled, Parameter, TemplatePlan, iter_parts

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rowx_core import ShapeSpec
    from rowx_core._rowplan import ColumnFlag


@dataclass(slots=True, kw_only=True, frozen=True)
class FakeCompiler:
    marker: str

    def compile(self, plan: TemplatePlan, /) -> tuple[Compiled, list[object]]:
        text = ""
        params: list[object] = []
        for part in iter_parts(plan):
            if isinstance(part, str):
                text += part
            elif isinstance(part, Parameter):
                params.append(part.value)
                text += f"{self.marker}{len(params)}"
            else:
                text += ".".join(part.parts)
        return Compiled(text, (), (), ()), params

    def compile_parts(self, strings: Sequence[str], /) -> Compiled:
        return Compiled(self.marker.join(strings), (), (), ())


@dataclass(slots=True, kw_only=True)
class FakeStream:
    rows: list[object]
    rows_affected: int | None = 1

    async def _next(self) -> list[object]:
        rows, self.rows = self.rows, []
        return rows

    def close(self) -> None:
        self.rows = []


@dataclass(slots=True, kw_only=True)
class FakeExecutor(Executor):
    dialect: FakeCompiler
    rows: list[object] = field(default_factory=list)
    calls: list[tuple[str, list[object]]] = field(default_factory=list)
    closed: bool = False
    script_counts: list[int] = field(default_factory=list)

    @property
    @override
    def compiler(self) -> Compiler:
        return self.dialect

    @override
    async def _fetch(
        self,
        sql: str,
        params: list[object],
        mask: Sequence[ColumnFlag] | None,
        scalar: bool,
        limit_one: bool,
        arity: int | None,
        shape: ShapeSpec | None,
    ) -> list[object]:
        self.calls.append((sql, params))
        return self.rows[:1] if limit_one else self.rows

    @override
    def _stream(
        self,
        sql: str,
        params: list[object],
        mask: Sequence[ColumnFlag] | None,
        scalar: bool,
        arity: int | None,
        batch_size: int,
        shape: ShapeSpec | None,
    ) -> FakeStream:
        self.calls.append((sql, params))
        return FakeStream(rows=list(self.rows))

    @override
    async def _execute(self, sql: str, params: list[object]) -> int:
        self.calls.append((sql, params))
        return len(params)

    @override
    async def _execute_script(self, sql: str) -> list[int]:
        self.calls.append((sql, []))
        return self.script_counts


@pytest.mark.asyncio
async def test_query_compiles_for_each_executor() -> None:
    value = 7
    statement = query[int](t"SELECT {value}")
    first = FakeExecutor(dialect=FakeCompiler(marker="?"), rows=[value])
    second = FakeExecutor(dialect=FakeCompiler(marker="@"), rows=[value])

    assert await statement.one(first) == value
    assert await statement.all(second) == [value]
    assert await statement.optional(first) == value
    assert first.calls == [("SELECT ?1", [value]), ("SELECT ?1", [value])]
    assert second.calls == [("SELECT @1", [value])]


@pytest.mark.asyncio
async def test_execute_and_stream_use_the_executor_compiler() -> None:
    value = 8
    executor = FakeExecutor(dialect=FakeCompiler(marker="?"), rows=[value])
    result = await query(t"INSERT {value}").execute(executor)
    assert result.rows_affected == 1
    stream = query[int](t"SELECT {value}").fetch(executor)
    assert executor.calls == [("INSERT ?1", [value])]
    assert [row async for row in stream] == [value]
    assert executor.calls[-1] == ("SELECT ?1", [value])
    assert stream.result is not None
    assert stream.result.rows_affected == 1


@pytest.mark.asyncio
async def test_stream_discards_buffered_rows_when_executor_closes() -> None:
    executor = FakeExecutor(dialect=FakeCompiler(marker="?"), rows=[1, 2])
    stream = query[int](t"SELECT 1").fetch(executor)
    assert await anext(stream) == 1
    executor.closed = True
    with pytest.raises(InterfaceError, match="connection is closed"):
        await anext(stream)


def test_query_validates_without_selecting_a_compiler() -> None:
    value = 1
    with pytest.raises(TypeError, match="conversion !r is not supported"):
        query(t"SELECT {value!r}")
    with pytest.raises(TypeError, match="nested templates are only supported"):
        query(t"SELECT {t'{value}'}")
    with pytest.raises(TypeError, match="NUL character"):
        query(t"SELECT \x00")


def test_identifier_shape_is_rejected_at_construction() -> None:
    with pytest.raises(TypeError, match="identifier must be a str"):
        query_unchecked(t"SELECT {1:ident}")


def test_identifier_length_and_placement_are_not_construction_errors() -> None:
    name = "a" * 64
    assert query_unchecked(t"SELECT {name:ident}") is not None
    assert query_unchecked(t"SELECT '{name:ident}'") is not None


def test_unchecked_capture_retains_shared_nested_templates() -> None:
    value = 1
    template = t"{value}"
    for _ in range(30):
        template = t"{template}{template}"
    statement = query_unchecked(template)
    assert statement is not None


@pytest.mark.asyncio
async def test_execute_script_returns_one_result_per_statement() -> None:
    conn = FakeExecutor(dialect=FakeCompiler(marker="?"), script_counts=[0, 2])
    table = "my table"
    nested = t"DELETE FROM {table:ident}"
    results = await query_unchecked[int](t"CREATE TABLE x (a); {nested}").execute_script(conn)
    assert results == [QueryResult(rows_affected=0), QueryResult(rows_affected=2)]
    assert len(conn.calls) == 1
    assert conn.calls[0][1] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_execute_script_rejects_interpolated_values_before_sending(nested: bool) -> None:  # ruff: ignore[boolean-annotated-positional-parameter]
    conn = FakeExecutor(dialect=FakeCompiler(marker="?"))
    value = "1); DROP TABLE x; --"
    inner = t"INSERT INTO x VALUES ({value})"
    template = t"DELETE FROM x; {inner}" if nested else t"INSERT INTO x VALUES ({value})"
    with pytest.raises(InterfaceError, match="no interpolated values"):
        await query_unchecked(template).execute_script(conn)
    assert conn.calls == []


def test_only_unchecked_queries_run_scripts() -> None:
    assert not hasattr(query(t"SELECT 1"), "execute_script")
