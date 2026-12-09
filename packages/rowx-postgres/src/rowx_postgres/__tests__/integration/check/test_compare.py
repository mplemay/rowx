import ast
import asyncio
import datetime as dt
import ipaddress
from dataclasses import dataclass, replace
from decimal import Decimal
from string.templatelib import Interpolation, Template
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

import psycopg
import pytest
from rowx_core.errors import EncodeError, Error, RowShapeError
from rowx_postgres import Box, Circle, Cube, Interval, Line, LineSegment, Money, Path, Point, Polygon, Range, connect
from rowx_postgres.__tests__.support.type_goldens import DECODE_GOLDENS
from rowx_postgres._backend import load
from rowx_postgres._core import Describe, type_table

from rowx import query
from rowx.check.compare import ColumnDesc, DescribeDesc, compare, compare_param, compare_param_result
from rowx.check.discover import discover_file
from rowx.check.params import ParamInference, ParamType
from rowx.check.resolve import Elem, ModuleGraph, RowType, resolve_row_type
from rowx.check.runner import describe_all

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path as FilePath

    from rowx_core.backend import CheckerBackend
    from rowx_postgres._core import ColumnInfo
    from rowx_postgres._vocab import LeafName

PG_RULES: Final[CheckerBackend] = load().checker()

pytestmark = [pytest.mark.db]

TIMEOUT_MS: Final[int] = 10_000
JSON_KEYS: Final[frozenset[str]] = frozenset({"json", "jsonb"})
TYPE_RULES: Final[frozenset[str]] = frozenset({"type-mismatch", "unsupported-type"})
# the table keys that are built from a golden by hand, because their SQL does not follow the `'lit'::type` shape
COMPOSITE_KEYS: Final[frozenset[str]] = frozenset({"array", "domain", "void"})


@dataclass(slots=True, kw_only=True, frozen=True)
class SqlType:
    name: str
    # the declared type, as it is written in DDL or a cast
    decl: str
    # an expression that yields one non-NULL value of the type
    expr: str
    # the table keys this entry exercises
    keys: frozenset[str]
    # 0 for a scalar, otherwise the number of dimensions of the value (the declared type does not record it)
    dims: int = 0
    element_key: str | None = None

    @property
    def statement(self) -> str:
        return f"SELECT {self.expr}"

    @property
    def json(self) -> bool:
        return (self.element_key or next(iter(self.keys))) in JSON_KEYS

    @property
    def void(self) -> bool:
        return self.keys == {"void"}


def scalar_types() -> list[SqlType]:
    found: list[SqlType] = []
    for row in type_table():
        if row.key in COMPOSITE_KEYS or row.key not in DECODE_GOLDENS:
            continue
        decl, literal, _ = DECODE_GOLDENS[row.key]
        found.append(SqlType(name=row.key, decl=decl, expr=f"'{literal}'::{decl}", keys=frozenset({row.key})))
    return found


def array_types(element: SqlType, key: str) -> list[SqlType]:
    value = element.expr
    return [
        SqlType(
            name=f"{element.name}[]",
            decl=f"{element.decl}[]",
            expr=f"ARRAY[{value}, NULL]::{element.decl}[]",
            keys=frozenset({"array", key}),
            dims=1,
            element_key=key,
        ),
        SqlType(
            name=f"{element.name}[][]",
            decl=f"{element.decl}[]",
            expr=f"ARRAY[ARRAY[{value}, NULL]]::{element.decl}[]",
            keys=frozenset({"array", key}),
            dims=2,
            element_key=key,
        ),
    ]


def sql_types() -> list[SqlType]:
    scalars = scalar_types()
    domain = SqlType(name="domain", decl="positive_int", expr="'5'::positive_int", keys=frozenset({"domain"}))
    void = SqlType(name="void", decl="void", expr="pg_sleep(0)", keys=frozenset({"void"}))
    found = [*scalars, domain, void]
    for element in [*scalars, domain]:
        if element.name == "void":
            continue
        found.extend(array_types(element, next(iter(element.keys))))
    # a domain over an array, which is its own table row's variant
    found.append(
        SqlType(
            name="domain_array",
            decl="positive_ints",
            expr="'{1,2}'::positive_ints",
            keys=frozenset({"domain", "array"}),
            dims=1,
            element_key="domain",
        ),
    )
    return found


type Check = Callable[[object], bool]


def is_list_of(inner: Check) -> Check:
    # an element at any nesting level may be NULL
    return lambda value: type(value) is list and all(item is None or inner(item) for item in value)


@dataclass(slots=True, kw_only=True, frozen=True)
class Leaf:
    name: str
    annotation: object
    elem: Elem
    is_value: Check
    depth: int = 0

    @property
    def neutral(self) -> bool:
        return self.name in {"Any", "object"}


def scalar_leaf(name: str, annotation: type, leaf: Any) -> Leaf:  # ruff: ignore[any-type]
    return Leaf(
        name=name,
        annotation=annotation,
        elem=Elem(leaf=leaf, nullable=False),
        is_value=lambda value: type(value) is annotation,
    )


def list_leaf(name: str, annotation: object, inner: Leaf, *, item_nullable: bool = False) -> Leaf:
    return Leaf(
        name=name,
        annotation=annotation,
        elem=Elem(leaf="list", nullable=False, item=replace(inner.elem, nullable=item_nullable)),
        is_value=is_list_of(inner.is_value),
        depth=inner.depth + 1,
    )


def pair_leaf(name: str, annotation: object, leaf: LeafName, members: tuple[type, ...]) -> Leaf:
    return Leaf(
        name=name,
        annotation=annotation,
        elem=Elem(leaf=leaf, nullable=False),
        is_value=lambda value: type(value) in members,
    )


INET_LEAF: Final[Leaf] = pair_leaf(
    "IPv4Interface | IPv6Interface",
    ipaddress.IPv4Interface | ipaddress.IPv6Interface,
    "ipaddress.IPv4Interface | ipaddress.IPv6Interface",
    (ipaddress.IPv4Interface, ipaddress.IPv6Interface),
)
CIDR_LEAF: Final[Leaf] = pair_leaf(
    "IPv4Network | IPv6Network",
    ipaddress.IPv4Network | ipaddress.IPv6Network,
    "ipaddress.IPv4Network | ipaddress.IPv6Network",
    (ipaddress.IPv4Network, ipaddress.IPv6Network),
)


def range_leaf(subtype: type, annotation: object, leaf: LeafName) -> Leaf:
    return Leaf(
        name=f"Range[{subtype.__name__}]",
        annotation=annotation,
        elem=Elem(leaf=leaf, nullable=False),
        # an empty range holds no bounds, so a leaf can only be told apart by a range that has one
        is_value=lambda value: (
            type(value) is Range and any(type(bound) is subtype for bound in (value.lower, value.upper))
        ),
    )


# `dict[str, str | None]` is not a class, so the value is told apart by its type
HSTORE_LEAF: Final[Leaf] = Leaf(
    name="dict[str, str | None]",
    annotation=dict[str, str | None],
    elem=Elem(leaf="dict[str, str | None]", nullable=False),
    is_value=lambda value: type(value) is dict,
)
INT_LEAF: Final[Leaf] = scalar_leaf("int", int, "int")
STR_LEAF: Final[Leaf] = scalar_leaf("str", str, "str")
LIST_INT: Final[Leaf] = list_leaf("list[int]", list[int], INT_LEAF)
LEAVES: Final[list[Leaf]] = [
    INT_LEAF,
    scalar_leaf("bool", bool, "bool"),
    scalar_leaf("float", float, "float"),
    STR_LEAF,
    scalar_leaf("bytes", bytes, "bytes"),
    scalar_leaf("Decimal", Decimal, "decimal.Decimal"),
    scalar_leaf("date", dt.date, "datetime.date"),
    scalar_leaf("time", dt.time, "datetime.time"),
    scalar_leaf("datetime", dt.datetime, "datetime.datetime"),
    scalar_leaf("timedelta", dt.timedelta, "datetime.timedelta"),
    scalar_leaf("UUID", UUID, "uuid.UUID"),
    INET_LEAF,
    CIDR_LEAF,
    range_leaf(int, Range[int], "rowx_postgres.Range[int]"),
    range_leaf(Decimal, Range[Decimal], "rowx_postgres.Range[decimal.Decimal]"),
    range_leaf(dt.date, Range[dt.date], "rowx_postgres.Range[datetime.date]"),
    range_leaf(dt.datetime, Range[dt.datetime], "rowx_postgres.Range[datetime.datetime]"),
    scalar_leaf("Money", Money, "rowx_postgres.Money"),
    scalar_leaf("Interval", Interval, "rowx_postgres.Interval"),
    scalar_leaf("Point", Point, "rowx_postgres.Point"),
    scalar_leaf("Line", Line, "rowx_postgres.Line"),
    scalar_leaf("LineSegment", LineSegment, "rowx_postgres.LineSegment"),
    scalar_leaf("Box", Box, "rowx_postgres.Box"),
    scalar_leaf("Path", Path, "rowx_postgres.Path"),
    scalar_leaf("Polygon", Polygon, "rowx_postgres.Polygon"),
    scalar_leaf("Circle", Circle, "rowx_postgres.Circle"),
    scalar_leaf("Cube", Cube, "rowx_postgres.Cube"),
    HSTORE_LEAF,
    LIST_INT,
    list_leaf("list[int | None]", list[int | None], INT_LEAF, item_nullable=True),
    list_leaf("list[str]", list[str], STR_LEAF),
    list_leaf("list[list[int]]", list[list[int]], LIST_INT),
    Leaf(name="Any", annotation=Any, elem=Elem(leaf="any", nullable=False), is_value=lambda _: True),
    Leaf(name="object", annotation=object, elem=Elem(leaf="any", nullable=False), is_value=lambda _: True),
    Leaf(name="None", annotation=object, elem=Elem(leaf="none", nullable=False), is_value=lambda value: value is None),
]
LEAF_BY_NAME: Final[dict[str, Leaf]] = {leaf.name: leaf for leaf in LEAVES}


def column_desc(info: ColumnInfo) -> ColumnDesc:
    return ColumnDesc(
        name=info.name,
        type_name=info.type_name,
        type_key=info.type_key,
        nullable=info.nullable,
        reason=info.reason,
        reason_detail=info.reason_detail,
        element_key=info.element_key,
    )


def findings_for(column: ColumnDesc, leaf: Leaf, *, nullable: bool) -> list[str]:
    row_type = RowType(kind="scalar", elements=(replace(leaf.elem, nullable=nullable),))
    return [finding.rule for finding in compare(DescribeDesc(columns=(column,)), row_type, backend=PG_RULES)]


def describe_columns(outcomes: dict[str, Any], sql: str) -> list[ColumnDesc]:
    described = outcomes[sql]
    assert isinstance(described, Describe), f"{sql}: {described}"
    return [column_desc(info) for info in described.columns]


def test_attrs_converter_compares_input_type_and_nullability(schema: str, tmp_path: FilePath) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nfrom rowx import query\n"
        "def convert(value: int | None) -> str: return str(value)\n"
        "@attrs.define\nclass Row:\n    value: str = attrs.field(converter=convert)\n"
        'query[Row](t"SELECT 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,), backend=PG_RULES)
    assert result.diagnostic is None
    assert result.row_type is not None
    statements = ['SELECT NULL::int4 AS "value?"', 'SELECT 1::int4 AS "value!"', 'SELECT NULL::text AS "value?"']
    outcomes = asyncio.run(describe_all([schema], statements, TIMEOUT_MS, backend=PG_RULES))
    findings = [
        {
            finding.rule
            for finding in compare(
                DescribeDesc(columns=tuple(describe_columns(outcomes, sql))), result.row_type, backend=PG_RULES
            )
        }
        for sql in statements
    ]
    assert not findings[0]
    assert "nullability-mismatch" in findings[1]
    assert "type-mismatch" in findings[2]


def test_attrs_mutated_shared_default_rejected_for_empty_result(schema: str, tmp_path: FilePath) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nfrom rowx import query\nspec = attrs.field()\n"
        "@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n"
        "    spec.default(lambda self: 42)\n"
        'query[Row](t"SELECT 7::int4 AS id WHERE false")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,), backend=PG_RULES)
    assert result.row_type is None
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"
    sql = "SELECT 7::int4 AS id WHERE false"
    outcomes = asyncio.run(describe_all([schema], [sql], TIMEOUT_MS, backend=PG_RULES))
    assert len(describe_columns(outcomes, sql)) == 1


def test_attrs_none_factory_missing_column_is_reported(schema: str, tmp_path: FilePath) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nfrom rowx import query\n"
        "@attrs.define\nclass Row:\n    value: int = attrs.field(factory=None)\n"
        'query[Row](t"SELECT 1 AS other WHERE false")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,), backend=PG_RULES)
    assert result.diagnostic is None
    assert result.row_type is not None
    sql = "SELECT 1 AS other WHERE false"
    outcomes = asyncio.run(describe_all([schema], [sql], TIMEOUT_MS, backend=PG_RULES))
    findings = compare(DescribeDesc(columns=tuple(describe_columns(outcomes, sql))), result.row_type, backend=PG_RULES)
    assert "missing-column" in {finding.rule for finding in findings}


# what the checker is documented to say regardless of the runtime value; `None` defers to the runtime oracle
def documented(sql: SqlType, leaf: Leaf) -> bool | None:
    # a `void` column matches only the tuple element `None`, even against `Any`
    if sql.void:
        return leaf.name == "None"
    if leaf.neutral:
        return True
    # json and jsonb match every leaf (but the bare `None`); an array of them matches any list leaf
    if sql.json:
        return leaf.depth > 0 if sql.dims else leaf.name != "None"
    return None


# the checker cannot see how many dimensions an array has, because the declared type does not record it, so it
# accepts any list nesting depth (#112); see `test_array_depth_is_not_checked`
def dimension_limit(sql: SqlType, leaf: Leaf) -> bool:
    return sql.dims > 0 and leaf.depth > 0 and leaf.depth != sql.dims


def query_for(annotation: object, template: Template) -> Any:  # ruff: ignore[any-type]
    return query[annotation](template)  # ty: ignore[invalid-type-form]


async def run_values(dsn: str, types: list[SqlType]) -> dict[tuple[str, str], object]:
    results: dict[tuple[str, str], object] = {}
    async with await connect(dsn) as conn:
        for sql in types:
            for leaf in LEAVES:
                try:
                    results[sql.name, leaf.name] = await query_for(leaf.annotation, Template(sql.statement)).one(conn)
                except Error as error:
                    results[sql.name, leaf.name] = error
    return results


def test_matrix_covers_type_table() -> None:
    covered = {key for sql in sql_types() for key in sql.keys}
    missing = {row.key for row in type_table()} - covered
    assert not missing, f"the matrix has no SQL type for the table keys {sorted(missing)}"
    assert len({sql.name for sql in sql_types()}) == len(sql_types())


@pytest.mark.server(divergence="inet-cidr")
def test_result_matrix(schema: str) -> None:
    types = sql_types()
    outcomes = asyncio.run(describe_all([schema], [sql.statement for sql in types], TIMEOUT_MS))
    values = asyncio.run(run_values(schema, types))
    disagreements: list[str] = []
    cells = 0
    for sql in types:
        (column,) = describe_columns(outcomes, sql.statement)
        for leaf in LEAVES:
            if dimension_limit(sql, leaf):
                continue
            cells += 1
            found = findings_for(column, leaf, nullable=column.nullable)
            checker_ok = not TYPE_RULES.intersection(found)
            value = values[sql.name, leaf.name]
            expected = documented(sql, leaf)
            if expected is None:
                expected = not isinstance(value, Error) and leaf.is_value(value)
            if checker_ok != expected:
                shown = value if isinstance(value, Error) else type(value).__name__
                disagreements.append(
                    f"{sql.name} x {leaf.name}: checker ok={checker_ok}, runtime ok={expected} ({shown})"
                )
    assert cells > len(types)
    assert not disagreements, "\n".join(disagreements)


def test_array_depth_is_not_checked(schema: str) -> None:
    # the declared type does not record dimensions, so the checker accepts both depths for either column
    flat_sql = next(sql for sql in sql_types() if sql.name == "int4[]")
    nested_sql = next(sql for sql in sql_types() if sql.name == "int4[][]")
    statements = [flat_sql.statement, nested_sql.statement]
    outcomes = asyncio.run(describe_all([schema], statements, TIMEOUT_MS))
    values = asyncio.run(run_values(schema, [flat_sql, nested_sql]))
    flat, nested = LEAF_BY_NAME["list[int]"], LEAF_BY_NAME["list[list[int]]"]
    for sql, real in ((flat_sql, flat), (nested_sql, nested)):
        (column,) = describe_columns(outcomes, sql.statement)
        assert not TYPE_RULES.intersection(findings_for(column, flat, nullable=column.nullable))
        assert not TYPE_RULES.intersection(findings_for(column, nested, nullable=column.nullable))
        assert real.is_value(values[sql.name, real.name])


# --- nullability ---


# the declared types a column can have; the declared type is the same for every dimension count
def column_types() -> list[SqlType]:
    unique: dict[str, SqlType] = {}
    for sql in sql_types():
        if not sql.void and sql.decl not in unique and sql.dims != 2:
            unique[sql.decl] = sql
    return list(unique.values())


def natural_leaf(column: ColumnDesc) -> Leaf:
    candidates = [leaf for leaf in LEAVES if not leaf.neutral and leaf.name != "None"]
    # the fixed leaves hold only a few array shapes, so every other one-dimensional array gets its own
    candidates += [
        list_leaf(f"list[{inner.name}]", list[inner.annotation], inner)  # ty: ignore[invalid-type-form]
        for inner in LEAVES[: LEAVES.index(LIST_INT)]
    ]
    for leaf in candidates:
        if not TYPE_RULES.intersection(findings_for(column, leaf, nullable=column.nullable)):
            return leaf
    msg = f"no leaf matches {column.type_name}"
    raise AssertionError(msg)


def create_tables(dsn: str, types: list[SqlType]) -> None:
    nullable = ", ".join(f"n{index} {sql.decl}" for index, sql in enumerate(types))
    not_null = ", ".join(f"c{index} {sql.decl} NOT NULL" for index, sql in enumerate(types))
    values = ", ".join(sql.expr for sql in types)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"CREATE TABLE agree_nullable ({nullable})")  # ty: ignore[no-matching-overload]
        conn.execute("INSERT INTO agree_nullable DEFAULT VALUES")
        conn.execute(f"CREATE TABLE agree_not_null ({not_null})")  # ty: ignore[no-matching-overload]
        conn.execute(f"INSERT INTO agree_not_null SELECT {values}")  # ty: ignore[no-matching-overload]


async def run_nullability(dsn: str, cells: list[tuple[str, Leaf, bool]]) -> list[object]:
    outcomes: list[object] = []
    async with await connect(dsn) as conn:
        for sql, leaf, nullable_annotation in cells:
            annotation = leaf.annotation | None if nullable_annotation else leaf.annotation  # ty: ignore[unsupported-operator]
            try:
                outcomes.append(await query_for(annotation, Template(sql)).one(conn))
            except Error as error:
                outcomes.append(error)
    return outcomes


@pytest.mark.server(divergence="inet-cidr")
def test_nullability_matrix(schema: str) -> None:
    types = column_types()
    create_tables(schema, types)
    statements = [f"SELECT n{index} FROM agree_nullable" for index in range(len(types))]  # ruff: ignore[hardcoded-sql-expression]
    statements += [f"SELECT c{index} FROM agree_not_null" for index in range(len(types))]  # ruff: ignore[hardcoded-sql-expression]
    outcomes = asyncio.run(describe_all([schema], statements, TIMEOUT_MS))
    columns = {sql: describe_columns(outcomes, sql)[0] for sql in statements}

    cells: list[tuple[str, Leaf, bool]] = []
    expected: list[tuple[bool, bool]] = []
    labels: list[str] = []
    for sql in statements:
        column = columns[sql]
        leaf = natural_leaf(column)
        for nullable_annotation in (False, True):
            cells.append((sql, leaf, nullable_annotation))
            # (the checker reports a mismatch, the runtime raises RowShapeError); a NOT NULL column annotated
            # `X | None` is flagged by the checker, which is stricter than the runtime, because it can never hold NULL
            expected.append((column.nullable != nullable_annotation, column.nullable and not nullable_annotation))
            labels.append(f"{sql} ({column.type_name}) as {leaf.name}{' | None' if nullable_annotation else ''}")
    runtime = asyncio.run(run_nullability(schema, cells))

    problems: list[str] = []
    for label, (sql, leaf, nullable_annotation), (want_finding, want_shape_error), outcome in zip(
        labels, cells, expected, runtime, strict=True
    ):
        column = columns[sql]
        found = "nullability-mismatch" in findings_for(column, leaf, nullable=nullable_annotation)
        shape_error = isinstance(outcome, RowShapeError)
        if found != want_finding:
            problems.append(f"{label}: checker finding={found}, expected {want_finding}")
        if shape_error != want_shape_error or (isinstance(outcome, Error) and not shape_error):
            problems.append(f"{label}: runtime raised {outcome!r}, expected RowShapeError={want_shape_error}")
        # the NOT NULL annotation direction: a finding there is a prediction of RowShapeError
        if column.nullable and not nullable_annotation and found != shape_error:
            problems.append(f"{label}: checker predicted {found} but the runtime {shape_error}")
    assert len(cells) == 4 * len(types)
    assert not problems, "\n".join(problems)


# --- parameters ---

PRELUDE: Final[str] = (
    "import datetime\nimport decimal\nimport ipaddress\nimport uuid\nfrom rowx_postgres import Box, Circle, Cube, Interval, Line, LineSegment, Money, Path, Point, Polygon, Range\n"
)
UUID_TEXT: Final[str] = "12345678-1234-5678-1234-567812345678"
# python source -> value; the source is what the checker's inference reads, and the value is what the runtime binds
PARAM_VALUES: Final[list[str]] = [
    "True",
    "1",
    "1.5",
    '"ok"',
    f'"{UUID_TEXT}"',
    'b"\\x00"',
    'bytearray(b"\\x00")',
    'memoryview(b"\\x00")',
    'decimal.Decimal("1")',
    f'uuid.UUID("{UUID_TEXT}")',
    "datetime.date(2024, 1, 2)",
    "datetime.datetime(2024, 1, 2, 3, 4, 5)",
    "datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)",
    "datetime.timedelta(days=1)",
    "datetime.time(1, 2, 3)",
    'ipaddress.IPv4Interface("10.0.0.1/24")',
    'ipaddress.IPv6Interface("2001:db8::1/64")',
    'ipaddress.IPv4Address("10.0.0.1")',
    'ipaddress.IPv6Address("::ffff:1.2.3.4")',
    'ipaddress.IPv4Network("10.0.0.0/8")',
    'ipaddress.IPv6Network("2001:db8::/32")',
    "Range(1, 5)",
    "Money(100)",
    "Interval(months=1)",
    "Point(1.0, 2.0)",
    "Line(1.0, 2.0, 3.0)",
    "LineSegment(Point(0.0, 0.0), Point(1.0, 1.0))",
    "Box(Point(1.0, 1.0), Point(0.0, 0.0))",
    "Path((Point(0.0, 0.0),), closed=False)",
    "Polygon((Point(0.0, 0.0),))",
    "Circle(0.0, 0.0, 1.0)",
    "Cube((1.0,), (2.0,))",
    '{"a": "b"}',
    '{"a": None}',
    "None",
    "[1, 2]",
    "(1, 2)",
    '["ok"]',
    "[1.5]",
    "[True]",
    "[None]",
    "[[1, 2], [3, 4]]",
]
NOT_JSON: Final[list[str]] = [
    'b"\\x00"',
    'bytearray(b"\\x00")',
    'memoryview(b"\\x00")',
    "datetime.time(1, 2, 3)",
    'decimal.Decimal("1")',
    f'uuid.UUID("{UUID_TEXT}")',
    "datetime.date(2024, 1, 2)",
    "datetime.datetime(2024, 1, 2, 3, 4, 5)",
    "datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)",
    "datetime.timedelta(days=1)",
    'ipaddress.IPv4Interface("10.0.0.1/24")',
    'ipaddress.IPv6Interface("2001:db8::1/64")',
    'ipaddress.IPv4Address("10.0.0.1")',
    'ipaddress.IPv6Address("::ffff:1.2.3.4")',
    'ipaddress.IPv4Network("10.0.0.0/8")',
    'ipaddress.IPv6Network("2001:db8::/32")',
    "Range(1, 5)",
    "Money(100)",
    "Interval(months=1)",
    "Point(1.0, 2.0)",
    "Line(1.0, 2.0, 3.0)",
    "LineSegment(Point(0.0, 0.0), Point(1.0, 1.0))",
    "Box(Point(1.0, 1.0), Point(0.0, 0.0))",
    "Path((Point(0.0, 0.0),), closed=False)",
    "Polygon((Point(0.0, 0.0),))",
    "Circle(0.0, 0.0, 1.0)",
    "Cube((1.0,), (2.0,))",
]
# the checker does not look at time zones, so the runtime rejects these where the checker stays quiet
# and `json.dumps` and the one-character rule of "char" are value checks the checker never makes
RUNTIME_ONLY: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("timestamptz", "datetime.datetime(2024, 1, 2, 3, 4, 5)"),
        ("timestamp", "datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)"),
        ("timetz", "datetime.time(1, 2, 3)"),
        *(("json", source) for source in NOT_JSON),
        *(("jsonb", source) for source in NOT_JSON),
        ('"char"', '"ok"'),
        ('"char"', f'"{UUID_TEXT}"'),
        ('"char"[]', '["ok"]'),
        # a `str` is accepted by type, but only a parseable address or MAC encodes
        *((decl, source) for decl in ("inet", "cidr", "macaddr", "macaddr8") for source in ('"ok"', f'"{UUID_TEXT}"')),
        *((f"{decl}[]", '["ok"]') for decl in ("inet", "cidr", "macaddr", "macaddr8")),
        # a uuid array element is parsed on the client, where a scalar `str` is left to the server
        ("uuid[]", '["ok"]'),
        # a `str` is accepted by type, but only the digits `0` and `1` encode
        *((decl, source) for decl in ("bit(9)", "varbit") for source in ('"ok"', f'"{UUID_TEXT}"')),
        *((f"{decl}[]", '["ok"]') for decl in ("bit(9)", "varbit")),
        # the checker accepts any `Range`, but the bounds must suit the subtype, and a leaf is never inferred for them
        *((decl, "Range(1, 5)") for decl in ("daterange", "tsrange", "tstzrange")),
    },
)


async def run_params(dsn: str, cells: list[tuple[str, object]]) -> list[object]:
    outcomes: list[object] = []
    async with await connect(dsn) as conn:
        for decl, value in cells:
            template = Template("SELECT ", Interpolation(value, "value", None, ""), f"::{decl}")
            try:
                outcomes.append(await query_for(object, template).one(conn))
            except Error as error:
                outcomes.append(error)
    return outcomes


def test_param_matrix(schema: str) -> None:
    types = [sql for sql in column_types() if not sql.void]
    statements = {sql.decl: f"SELECT $1::{sql.decl}" for sql in types}
    outcomes = asyncio.run(describe_all([schema], list(statements.values()), TIMEOUT_MS))
    namespace: dict[str, Any] = {}
    exec(PRELUDE, namespace)  # ruff: ignore[exec-builtin]
    evidence: dict[str, Any] = {}
    for source in PARAM_VALUES:
        tree = ast.parse(PRELUDE + source)
        evidence[source] = ParamInference(tree, backend=PG_RULES).infer(tree.body[-1].value)  # ty: ignore[missing-attribute]

    cells = [(sql, source) for sql in types for source in PARAM_VALUES]
    runtime = asyncio.run(run_params(schema, [(sql.decl, eval(source, namespace)) for sql, source in cells]))  # ruff: ignore[suspicious-eval-usage]
    problems: list[str] = []
    evident = 0
    for (sql, source), outcome in zip(cells, runtime, strict=True):
        described = outcomes[statements[sql.decl]]
        assert isinstance(described, Describe), f"{sql.decl}: {described}"
        (param,) = described.params
        found = compare_param(0, param.type_name, param.type_key, evidence[source], param.element_key, backend=PG_RULES)
        encode_error = isinstance(outcome, EncodeError)
        label = f"{sql.decl} <- {source}"
        if found is not None:
            evident += 1
            if not encode_error:
                problems.append(f"{label}: the checker rejects it but the runtime accepts it ({outcome!r})")
        elif encode_error and evidence[source] is not None and (sql.decl, source) not in RUNTIME_ONLY:
            problems.append(f"{label}: the runtime raises EncodeError but the checker accepts it")
        if (sql.decl, source) in RUNTIME_ONLY:
            assert found is None, label
            assert encode_error, label
    assert evident > len(types)
    for source in ('bytearray(b"\\x00")', 'memoryview(b"\\x00")', "datetime.time(1, 2, 3)"):
        assert evidence[source] is not None, source
    assert not problems, "\n".join(problems)


def test_parameter_comparison_coverage_for_array_leaves() -> None:
    assert compare_param_result(0, "int4[]", "array", ParamType("list", ParamType("int")), "int4", PG_RULES) == (
        None,
        True,
    )
    assert compare_param_result(0, "int4[]", "array", ParamType("list"), "int4", PG_RULES) == (None, False)
    assert compare_param_result(0, "int4[]", "array", ParamType("list", ParamType("int")), None, PG_RULES) == (
        None,
        False,
    )


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        (
            "spec = attrs.field()\n(alias := spec)\nalias, copy = attrs.field(), alias\ncopy.default(lambda self: 42)\n@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n",
            "uses a shared attrs field",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    (alias := (other := value))\n    alias.default(lambda self: 42)\n    del alias, other\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    for alias in tuple([value]):\n        copy = alias\n        copy.default(lambda self: 42)\n    del alias, copy\n",
            "may only be referenced by its declaration",
        ),
        (
            "from contextlib import nullcontext\n@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    with nullcontext(value) as alias:\n        alias.default(lambda self: 42)\n    del alias\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    match value:\n        case alias:\n            alias.default(lambda self: 42)\n    del alias\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    (alias := value)\n    for unused in ():\n        alias = attrs.field()\n    else:\n        alias.default(lambda self: 42)\n    del alias\n",
            "may only be referenced by its declaration",
        ),
        (
            "spec = attrs.field()\nclass Helper:\n    spec = attrs.field()\n    unused = [spec.default(lambda self: 42) for _ in (1,)]\n@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n",
            "uses a shared attrs field",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    for alias in (value,):\n        if True:\n            copy = alias\n            copy.default(lambda self: 42)\n    del alias, copy\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    (alias := value)\n    alias.default(lambda self: 42)\n    del alias\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    for alias in (value,):\n        alias.default(lambda self: 42)\n",
            "may only be referenced by its declaration",
        ),
        (
            "spec = attrs.field()\nunused = [(alias := spec) for _ in (1,)]\nalias.default(lambda self: 42)\n@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n",
            "uses a shared attrs field",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    @value.default\n    class Maker:\n        def __init__(self, row): pass\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    @value.default(lambda self: 42)\n    def method(): pass\n",
            "may only be referenced by its declaration",
        ),
        (
            "spec = attrs.field()\nfor alias, in ((spec,),):\n    alias.default(lambda self: 42)\n@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n",
            "uses a shared attrs field",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    if True:\n        @value.default\n        def make(self): return 42\n",
            "may only be referenced by its declaration",
        ),
        (
            "@attrs.define\nclass Row:\n    id: int\n    value: int = attrs.field()\n    value.default(lambda self: 42)\n",
            "may only be referenced by its declaration",
        ),
        (
            "spec = attrs.field()\ngate = spec\nalias, other = (gate, (gate := attrs.field()))\nalias.default(lambda self: 42)\n@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n",
            "uses a shared attrs field",
        ),
        (
            "spec = attrs.field()\nalias = attrs.field()\ntry:\n    for field_alias in (spec,):\n        alias = field_alias\n        int('bad')\n        alias = attrs.field()\nexcept ValueError:\n    alias.default(lambda self: 42)\n@attrs.define\nclass Row:\n    id: int\n    value: int = spec\n",
            "uses a shared attrs field",
        ),
    ],
)
def test_attrs_shared_or_aliased_default_rejected_before_empty_result_comparison(
    schema: str, tmp_path: FilePath, declaration: str, message: str
) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nfrom rowx import query\n" + declaration + 'query[Row](t"SELECT 7::int4 AS id WHERE false")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,), backend=PG_RULES)
    assert result.row_type is None
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"
    assert message in result.diagnostic.message
    sql = "SELECT 7::int4 AS id WHERE false"
    outcomes = asyncio.run(describe_all([schema], [sql], TIMEOUT_MS, backend=PG_RULES))
    assert len(describe_columns(outcomes, sql)) == 1
