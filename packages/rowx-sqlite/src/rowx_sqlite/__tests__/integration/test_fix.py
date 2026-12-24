import json
from typing import TYPE_CHECKING, Final

import pytest

if TYPE_CHECKING:
    from rowx_sqlite.__tests__.conftest import CheckProject

HEADER: Final[str] = "from rowx import query\n\n"


def _source(*queries: str) -> str:
    return HEADER + "".join(f"{query}\n" for query in queries)


@pytest.mark.parametrize(
    ("before", "after", "rule"),
    [
        (
            'query[tuple[str]](t"SELECT email FROM users")',
            'query[tuple[str | None]](t"SELECT email FROM users")',
            "nullability-mismatch",
        ),
        (
            'query[str](t"SELECT email FROM users")',
            'query[str | None](t"SELECT email FROM users")',
            "nullability-mismatch",
        ),
        (
            'query[tuple[str | None]](t"SELECT name FROM users")',
            'query[tuple[str]](t"SELECT name FROM users")',
            "nullability-mismatch",
        ),
        (
            'query[None | str](t"SELECT name FROM users")',
            'query[str](t"SELECT name FROM users")',
            "nullability-mismatch",
        ),
        ('query[tuple[str]](t"SELECT age FROM users")', 'query[tuple[int]](t"SELECT age FROM users")', "type-mismatch"),
        ('query[int](t"SELECT name FROM users")', 'query[str](t"SELECT name FROM users")', "type-mismatch"),
        # the type and the nullability are written in one edit, so the next run has nothing left to do
        (
            'query[tuple[int]](t"SELECT email FROM users")',
            'query[tuple[str | None]](t"SELECT email FROM users")',
            "type-mismatch",
        ),
        (
            'query[tuple[str | None]](t"SELECT age FROM users")',
            'query[tuple[int]](t"SELECT age FROM users")',
            "type-mismatch",
        ),
    ],
)
def test_each_fixable_diagnostic_is_rewritten_once(project: CheckProject, before: str, after: str, rule: str) -> None:
    path = project.write(_source(before))
    original = path.read_bytes()
    code, out, _ = project.check()
    assert (code, path.read_bytes()) == (1, original)
    assert f"error[{rule}]" in out
    code, out, err = project.check("--fix")
    assert (code, out) == (0, "")
    assert path.read_text(encoding="utf-8") == _source(after)
    assert f"fixed[{rule}]: queries.py:3:" in err
    assert "fixed diagnostics: 1, files changed: 1" in err
    fixed = path.read_bytes()
    code, out, err = project.check("--fix")
    assert (code, out) == (0, "")
    assert "fixed diagnostics: 0, files changed: 0" in err
    assert path.read_bytes() == fixed


def test_several_fixes_keep_every_other_byte(project: CheckProject) -> None:
    source = (
        "\ufeff# héllo — 日本語\r\n"
        "from rowx import query\r\n"
        "\r\n"
        'q = ("ü😀", query[tuple[int, str, int]](t"SELECT id, email, age FROM users WHERE name = \'é\'"))  # é\r\n'
        "query[\r\n"
        "    tuple[\r\n"
        "        int,  # the id\r\n"
        "        int,\r\n"
        "    ]\r\n"
        ']( t"SELECT id, name FROM users" )\r\n'
    )
    path = project.root / "queries.py"
    path.write_bytes(source.encode())
    code, out, err = project.check("--fix")
    assert (code, out) == (0, "")
    assert "fixed diagnostics: 2, files changed: 1" in err
    expected = source.replace("tuple[int, str, int]", "tuple[int, str | None, int]").replace(
        "        int,\r\n", "        str,\r\n"
    )
    assert path.read_bytes() == expected.encode()


def test_a_declared_encoding_is_kept(project: CheckProject) -> None:
    source = '# coding: latin-1\nfrom rowx import query\nx = "é"; query[tuple[str]](t"SELECT email FROM users")\n'
    path = project.root / "queries.py"
    path.write_bytes(source.encode("latin-1"))
    assert project.check("--fix")[0] == 0
    assert path.read_bytes() == source.replace("tuple[str]", "tuple[str | None]").encode("latin-1")


@pytest.mark.parametrize(
    "source",
    [
        # an alias that two queries need different types from
        _source(
            "type Row = tuple[str]",
            'query[Row](t"SELECT email FROM users")',
            'query[Row](t"SELECT age FROM users")',
        ),
        _source("Id = str", 'query[tuple[Id]](t"SELECT age FROM users")'),
        _source("Text = str", 'query[tuple[Text]](t"SELECT email FROM users")'),
        _source(
            "from typing import NamedTuple",
            "class User(NamedTuple):",
            "    name: int",
            'query[User](t"SELECT name FROM users")',
        ),
        # the SELECT order may be what is wrong
        _source('query[tuple[str, int]](t"SELECT id, name FROM users")'),
        # a builtin that the module rebinds
        _source("def str() -> None: ...", 'query[tuple[int]](t"SELECT name FROM users")'),
        # not a single annotation rewrite
        _source('query[tuple[int, str]](t"SELECT id FROM users")'),
        _source('query(t"SELECT id FROM users")'),
        _source('query[int](t"DELETE FROM users")'),
        _source('query[tuple[int]](t"SELECT nope FROM users")'),
    ],
)
def test_an_ambiguous_or_shared_annotation_is_left_alone(project: CheckProject, source: str) -> None:
    path = project.write(source)
    code, out, err = project.check("--fix")
    assert code == 1
    assert "error[" in out
    assert "fixed diagnostics: 0, files changed: 0" in err
    assert path.read_text(encoding="utf-8") == source


def test_what_remains_is_reported_at_its_new_position(project: CheckProject) -> None:
    path = project.write(
        _source('query[tuple[str]](t"SELECT email FROM users"); query[tuple[int]](t"SELECT nope FROM users")')
    )
    code, out, err = project.check("--fix", "--output-format", "json", "--statistics")
    assert code == 1
    (remaining,) = json.loads(out)
    assert remaining["rule"] == "sql-error"
    line = path.read_text(encoding="utf-8").splitlines()[2]
    assert line[remaining["col"] - 1 :].startswith("nope")
    assert "fixed[nullability-mismatch]: queries.py:3:13: `str` -> `str | None`" in err
    assert "diagnostics: 1\n" in err


@pytest.mark.parametrize(
    ("args", "line"),
    [
        (("--ignore", "nullability-mismatch"), 'query[str](t"SELECT email FROM users")'),
        ((), 'query[str](t"SELECT email FROM users")  # rowx: ignore[nullability-mismatch]'),
    ],
)
def test_a_hidden_diagnostic_is_not_fixed(project: CheckProject, args: tuple[str, ...], line: str) -> None:
    source = _source(line)
    path = project.write(source)
    code, _, err = project.check("--fix", *args)
    assert code == 0
    assert "files changed: 0" in err
    assert path.read_text(encoding="utf-8") == source


def test_a_warning_is_fixed(project: CheckProject) -> None:
    path = project.write(_source('query[str](t"SELECT email FROM users")'))
    assert project.check("--fix", "--warn", "nullability-mismatch", "--exit-zero-on-warning")[0] == 0
    assert "str | None" in path.read_text(encoding="utf-8")


def test_a_file_outside_the_project_is_not_written(
    project: CheckProject, tmp_path_factory: pytest.TempPathFactory
) -> None:
    source = _source('query[str](t"SELECT email FROM users")')
    path = tmp_path_factory.mktemp("elsewhere") / "outside.py"
    path.write_text(source, encoding="utf-8")
    code, out, err = project.check("--fix", str(path))
    assert code == 1
    assert "nullability-mismatch" in out
    assert "it is outside the project" in err
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    "header",
    [
        "type Tuple[A, B] = tuple[B, A]",
        "import builtins\ntype tuple[A, B] = builtins.tuple[B, A]\nTuple = tuple",
    ],
)
def test_an_alias_that_reorders_its_arguments_is_not_rewritten(project: CheckProject, header: str) -> None:
    # `Tuple[int, str]` is `tuple[str, int]`, so the first argument is not the first column
    source = _source(header, 'query[Tuple[int, str]](t"SELECT email, age FROM users")')
    path = project.write(source)
    code, out, err = project.check("--fix")
    assert code == 1
    assert "error[nullability-mismatch]" in out
    assert "^ element" not in out
    assert "files changed: 0" in err
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    ("header", "query"),
    [
        (
            "import builtins\ntype tuple[A, B] = builtins.tuple[B, A]",
            'query[tuple[int, str]](t"SELECT email, age FROM users")',
        ),
        (
            "from typing import NamedTuple\nclass tuple(NamedTuple):\n    email: str\n    age: int",
            'query[tuple](t"SELECT email, age FROM users")',
        ),
    ],
)
def test_a_local_tuple_is_not_the_builtin(project: CheckProject, header: str, query: str) -> None:
    source = _source(header, query)
    path = project.write(source)
    code, _, err = project.check("--fix")
    assert code == 1
    assert "files changed: 0" in err
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    ("header", "before", "after"),
    [
        (
            "import builtins",
            'query[builtins.tuple[str, int]](t"SELECT email, age FROM users")',
            'query[builtins.tuple[str | None, int]](t"SELECT email, age FROM users")',
        ),
        (
            "Pair = tuple",
            'query[Pair[str, int]](t"SELECT email, age FROM users")',
            'query[Pair[str | None, int]](t"SELECT email, age FROM users")',
        ),
    ],
)
def test_another_name_for_the_builtin_tuple_is_rewritten(
    project: CheckProject, header: str, before: str, after: str
) -> None:
    path = project.write(_source(header, before))
    assert project.check("--fix")[0] == 0
    assert path.read_text(encoding="utf-8") == _source(header, after)


@pytest.mark.parametrize(
    ("header", "query"),
    [
        ("import typing", 'query[typing.Tuple[str, int]](t"SELECT email, age FROM users")'),
        ("from typing import Tuple", 'query[Tuple[str, int]](t"SELECT email, age FROM users")'),
        ("from typing import Tuple as T", 'query[T[str, int]](t"SELECT email, age FROM users")'),
    ],
)
def test_typing_tuple_is_not_a_row_type_and_is_left_alone(project: CheckProject, header: str, query: str) -> None:
    source = _source(header, query)
    path = project.write(source)
    code, out, err = project.check("--fix")
    assert code == 1
    assert "error[invalid-row-type]" in out
    assert "files changed: 0" in err
    assert path.read_text(encoding="utf-8") == source
