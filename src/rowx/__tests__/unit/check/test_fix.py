import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from rowx._backend import backend_for
from rowx.check.compare import ColumnDesc, Finding
from rowx.check.fix import apply_fixes, propose
from rowx.check.model import Diagnostic, Rewrite, Span
from rowx.check.render import Report
from rowx.check.resolve import Elem, RowType

if TYPE_CHECKING:
    from typing import Literal

    from rowx_core.backend import NullReason

    from rowx.check.fix import FixResult
    from rowx.check.model import Rule

SOURCE: Final[str] = "x: query[str]\n"


# a fix for the text from column `col` to `end_col` of one line
def _report(path: Path, col: int, end_col: int, type_name: str | None = None, *, line: int = 1) -> Report:
    span = Span(line=line, col=col, end_line=line, end_col=end_col)
    diagnostic = Diagnostic(rule="nullability-mismatch", message="", path=path, span=span)
    return Report(diagnostic=diagnostic, fix=Rewrite(span=span, type_name=type_name, nullable=True))


def _apply(root: Path, source: str, col: int, end_col: int, *, line: int = 1) -> tuple[FixResult, str]:
    path = root / "site.py"
    path.write_bytes(source.encode())
    report = _report(path, col, end_col, line=line)
    result = apply_fixes([report], {path: source.encode()}, root)
    return result, path.read_bytes().decode()


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_the_span_is_replaced_whatever_the_newline(tmp_path: Path, newline: str) -> None:
    source = newline.join(["# é", "x: query[str]", ""])
    result, written = _apply(tmp_path, source, 10, 13, line=2)
    assert result.files == 1
    assert written == newline.join(["# é", "x: query[str | None]", ""])
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["site.py"]


@pytest.mark.parametrize(
    ("source", "col", "end_col"),
    [
        # a name that a plain assignment binds may be a string, which has no `|`
        ("T = 'x'\nx: query[T]\n", 10, 11),
        # the annotation is no longer where it was reported
        ("x = 1\n", 1, 2),
    ],
)
def test_an_unsafe_rewrite_is_not_made(tmp_path: Path, source: str, col: int, end_col: int) -> None:
    line = source.count("\n")
    result, written = _apply(tmp_path, source, col, end_col, line=line)
    assert (result.files, result.applied, written) == (0, [], source)


def test_a_comment_inside_a_union_keeps_it(tmp_path: Path) -> None:
    path = tmp_path / "site.py"
    source = "x: query[int |  # why\n None]\n"
    path.write_bytes(source.encode())
    span = Span(line=1, col=10, end_line=2, end_col=6)
    diagnostic = Diagnostic(rule="nullability-mismatch", message="", path=path, span=span)
    report = Report(diagnostic=diagnostic, fix=Rewrite(span=span, type_name=None, nullable=False))
    assert apply_fixes([report], {path: source.encode()}, tmp_path).applied == []
    assert path.read_bytes() == source.encode()


def test_a_star_import_may_rebind_a_builtin(tmp_path: Path) -> None:
    path = tmp_path / "site.py"
    source = "from models import *\nx: query[str]\n"
    path.write_bytes(source.encode())
    report = _report(path, 10, 13, "int", line=2)
    assert apply_fixes([report], {path: source.encode()}, tmp_path).applied == []


def test_identical_changes_are_made_once_and_overlapping_ones_not_at_all(tmp_path: Path) -> None:
    path = tmp_path / "site.py"
    source = "x: query[list[str]]\ny: query[str]\n"
    path.write_bytes(source.encode())
    reports = [
        _report(path, 10, 19),
        _report(path, 15, 18, "int"),
        _report(path, 10, 13, line=2),
        _report(path, 10, 13, line=2),
    ]
    result = apply_fixes(reports, {path: source.encode()}, tmp_path)
    assert len(result.applied) == 2
    assert path.read_bytes() == b"x: query[list[str]]\ny: query[str | None]\n"


def test_a_file_that_changed_since_it_was_checked_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "site.py"
    path.write_bytes(b"x: query[str]  # edited\n")
    result = apply_fixes([_report(path, 10, 13)], {path: SOURCE.encode()}, tmp_path)
    assert result.skipped == [(path, "it changed since it was checked")]
    assert path.read_bytes() == b"x: query[str]  # edited\n"


def test_a_read_only_file_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "site.py"
    path.write_bytes(SOURCE.encode())
    path.chmod(0o444)
    if os.access(path, os.W_OK):
        pytest.skip("this user can write a read-only file")
    result = apply_fixes([_report(path, 10, 13)], {path: SOURCE.encode()}, tmp_path)
    path.chmod(0o644)
    assert result.skipped == [(path, "it is read-only")]


def test_a_symbolic_link_is_not_written(tmp_path: Path) -> None:
    target = tmp_path / "target.py"
    target.write_bytes(SOURCE.encode())
    path = tmp_path / "link.py"
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("this platform can't create the link")
    result = apply_fixes([_report(path, 10, 13)], {path: SOURCE.encode()}, tmp_path)
    assert result.skipped == [(path, "it is a symbolic link")]
    assert path.is_symlink()
    assert target.read_bytes() == SOURCE.encode()


def test_a_failed_write_leaves_no_temporary_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_self: Path, _target: Path) -> Path:
        raise OSError(1, "no")

    monkeypatch.setattr(Path, "replace", fail)
    result, written = _apply(tmp_path, SOURCE, 10, 13)
    assert result.skipped == [(tmp_path / "site.py", "it could not be written: no")]
    assert written == SOURCE
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["site.py"]


def _column(key: str, *, nullable: bool = False, reason: NullReason | Literal[""] = "") -> ColumnDesc:
    return ColumnDesc(name="c", type_name=key, type_key=key, nullable=nullable, reason=reason)


@pytest.mark.parametrize(
    ("rule", "column", "expected"),
    [
        ("type-mismatch", _column("int8", nullable=True), ("int", True)),
        ("nullability-mismatch", _column("numeric", nullable=True), (None, True)),
        # `Decimal` would need an import
        ("type-mismatch", _column("numeric"), None),
        ("nullability-mismatch", _column("int8", nullable=True, reason="ExplainFailed"), None),
        ("nullability-mismatch", _column("int8", reason="OverrideBang"), None),
        ("arity-mismatch", _column("int8"), None),
    ],
)
def test_only_a_single_answer_is_proposed(
    rule: Rule, column: ColumnDesc, expected: tuple[str | None, bool] | None
) -> None:
    finding = Finding(rule=rule, message="", column=0, element=0)
    row_type = RowType(kind="tuple", elements=(Elem(leaf="str", nullable=True),))
    backend = backend_for("postgres://").checker()
    assert propose(finding, [finding], [column], row_type, backend) == expected
