from typing import TYPE_CHECKING, Final

import pytest

from rowx.check.cli import main

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.db]

# no table is needed: every column is an expression
BEFORE: Final[str] = """\
from rowx import query

query[tuple[str, str, str | None]](t"SELECT 1::int8, NULL::text, 'a'::text")
query[int](t"SELECT 1.5::float8")
query[tuple[int]](t"SELECT 1.5::numeric")
"""
AFTER: Final[str] = """\
from rowx import query

query[tuple[int, str | None, str]](t"SELECT 1::int8, NULL::text, 'a'::text")
query[float](t"SELECT 1.5::float8")
query[tuple[int]](t"SELECT 1.5::numeric")
"""


def test_fixes_follow_the_described_columns(
    schema: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "queries.py"
    path.write_text(BEFORE, encoding="utf-8")
    assert main(["check", "--database-url", schema, "--fix"]) == 1
    captured = capsys.readouterr()
    assert path.read_text(encoding="utf-8") == AFTER
    # `numeric` is `Decimal`, which would need an import
    assert captured.out.count("error[") == 1
    assert "Decimal" in captured.out
    assert "fixed diagnostics: 4, files changed: 1" in captured.err
    fixed = path.read_bytes()
    assert main(["check", "--database-url", schema, "--fix"]) == 1
    assert "files changed: 0" in capsys.readouterr().err
    assert path.read_bytes() == fixed
