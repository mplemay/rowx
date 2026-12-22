import ast
import os
import shutil
from contextlib import suppress
from dataclasses import dataclass, field
from io import BytesIO
from itertools import accumulate, pairwise
from pathlib import Path
from tempfile import mkstemp
from tokenize import detect_encoding
from typing import TYPE_CHECKING, Final

from rowx.check.sourcemap import LINE_PATTERN, SourceMapper

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rowx_core.backend import CheckerBackend

    from rowx.check.compare import ColumnDesc, Finding
    from rowx.check.model import Rewrite
    from rowx.check.render import Report
    from rowx.check.resolve import RowType

# the only types a fix writes: they are builtins, so no import is ever added
WRITABLE_TYPES: Final[frozenset[str]] = frozenset({"bool", "bytes", "float", "int", "str"})
FIXABLE_RULES: Final[frozenset[str]] = frozenset({"nullability-mismatch", "type-mismatch"})
OVERRIDE_REASONS: Final[frozenset[str]] = frozenset({"OverrideBang", "OverrideQuestion"})


# the builtin a `type-mismatch` column is, or None when it isn't a single answer
def _described_type(
    finding: Finding,
    findings: Sequence[Finding],
    column: ColumnDesc,
    row_type: RowType,
    backend: CheckerBackend,
) -> str | None:
    entry = backend.types.get(column.type_key or "")
    if entry is None or entry.alternatives or entry.py_result not in WRITABLE_TYPES:
        return None
    # another mismatched element already names this type, so the SELECT order may be what is wrong
    if any(
        other is not finding
        and other.rule == "type-mismatch"
        and row_type.elements[other.element or 0].leaf == entry.py_result
        for other in findings
    ):
        return None
    return entry.py_result


# what describe proves about the annotation at one finding, as the type to write (None keeps the written one) and its
# nullability
def propose(
    finding: Finding,
    findings: Sequence[Finding],
    columns: Sequence[ColumnDesc],
    row_type: RowType,
    backend: CheckerBackend,
) -> tuple[str | None, bool] | None:
    if finding.rule not in FIXABLE_RULES or finding.column is None or row_type.kind not in {"scalar", "tuple"}:
        return None
    column = columns[finding.column]
    elem = row_type.elements[finding.element or 0]
    # a failed analysis proves nothing, and a `!`/`?` alias that disagrees with the annotation is a second declaration
    if column.reason == "ExplainFailed" or (column.reason in OVERRIDE_REASONS and elem.nullable != column.nullable):
        return None
    if finding.rule == "nullability-mismatch":
        return None, column.nullable
    type_name = _described_type(finding, findings, column, row_type, backend)
    return None if type_name is None else (type_name, column.nullable)


@dataclass(slots=True, kw_only=True, frozen=True)
class Applied:
    report: Report
    old: str
    new: str


@dataclass(slots=True, kw_only=True)
class FixResult:
    applied: list[Applied] = field(default_factory=list)
    files: int = 0
    # a file that had a fix and was left alone, with the reason
    skipped: list[tuple[Path, str]] = field(default_factory=list)


@dataclass(slots=True, kw_only=True, frozen=True)
class _Names:
    bound: frozenset[str]
    # names bound by a plain assignment, which may hold anything, such as a string that has no `|`
    assigned: frozenset[str]
    star: bool


def _names(tree: ast.Module) -> _Names:
    bound: set[str] = set()
    assigned: set[str] = set()
    star = False
    aliases = {node.name for node in ast.walk(tree) if isinstance(node, ast.TypeAlias)}
    for node in ast.walk(tree):
        match node:
            case ast.Name(id=name, ctx=ast.Store()):
                bound.add(name)
                if node not in aliases:
                    assigned.add(name)
            case ast.alias(name="*"):
                star = True
            case ast.alias(name=name, asname=asname):
                bound.add(asname or name.partition(".")[0])
            case ast.arg(arg=name):
                bound.add(name)
            case (
                ast.FunctionDef(name=name)
                | ast.AsyncFunctionDef(name=name)
                | ast.ClassDef(name=name)
                | ast.TypeVar(name=name)
                | ast.ParamSpec(name=name)
                | ast.TypeVarTuple(name=name)
            ):
                bound.add(name)
            case (
                ast.ExceptHandler(name=str(name))
                | ast.MatchAs(name=str(name))
                | ast.MatchStar(name=str(name))
                | ast.MatchMapping(rest=str(name))
            ):
                bound.add(name)
    return _Names(bound=frozenset(bound), assigned=frozenset(assigned), star=star)


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


# `X | None` or `None | X`, as `X`
def _optional_of(node: ast.expr) -> ast.expr | None:
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.BitOr):
        return None
    if _is_none(node.right) and not _is_none(node.left):
        return node.left
    if _is_none(node.left) and not _is_none(node.right):
        return node.right
    return None


def _retyped(node: ast.expr, type_name: str, *, nullable: bool, names: _Names) -> str | None:
    current = _optional_of(node) or node
    if names.star or not isinstance(current, ast.Name) or current.id not in WRITABLE_TYPES:
        return None
    if {current.id, type_name} & names.bound:
        return None
    return f"{type_name} | None" if nullable else type_name


def _widened(node: ast.expr, text: str, names: _Names) -> str | None:
    if not isinstance(node, ast.Name | ast.Attribute | ast.Subscript):
        return None
    if isinstance(node, ast.Name) and node.id in names.assigned:
        return None
    return f"{text} | None"


def _replacement(source: str, node: ast.expr, rewrite: Rewrite, names: _Names) -> str | None:
    text = ast.get_source_segment(source, node)
    inner = _optional_of(node)
    # a comment inside `X | None` would be lost
    if text is None or (inner is not None and "#" in text):
        return None
    if rewrite.type_name is not None:
        return _retyped(node, rewrite.type_name, nullable=rewrite.nullable, names=names)
    if rewrite.nullable:
        return _widened(node, text, names)
    return None if inner is None else ast.get_source_segment(source, inner)


@dataclass(slots=True, frozen=True)
class _Change:
    start: int
    end: int
    old: str
    new: str


def _changes(source: str, reports: Sequence[Report]) -> list[tuple[Report, _Change]]:
    tree = ast.parse(source)
    mapper = SourceMapper(source)
    names = _names(tree)
    nodes = {
        mapper.span(node): node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name | ast.Attribute | ast.Subscript | ast.BinOp)
    }
    starts = list(accumulate((len(line) for line in LINE_PATTERN.findall(source)), initial=0))
    changes: list[tuple[Report, _Change]] = []
    for report in reports:
        rewrite = report.fix
        if rewrite is None or (node := nodes.get(rewrite.span)) is None:
            continue
        new = _replacement(source, node, rewrite, names)
        if new is None:
            continue
        span = rewrite.span
        start = starts[span.line - 1] + span.col - 1
        end = starts[span.end_line - 1] + span.end_col - 1
        changes.append((report, _Change(start, end, source[start:end], new)))
    return changes


# identical changes are one change; different changes that touch the same text are all refused
def _without_overlaps(changes: list[tuple[Report, _Change]]) -> list[tuple[Report, _Change]]:
    ordered = sorted({change for _, change in changes}, key=lambda change: (change.start, change.end, change.new))
    refused: set[_Change] = set()
    widest: _Change | None = None
    for previous, change in pairwise(ordered):
        widest = previous if widest is None or previous.end > widest.end else widest
        if change.start < widest.end:
            refused.update((widest, change))
    return [(report, change) for report, change in changes if change not in refused]


def _spliced(data: bytes, reports: Sequence[Report]) -> tuple[bytes, list[Applied]] | str:
    encoding, _ = detect_encoding(BytesIO(data).readline)
    source = data.decode(encoding)
    if source.encode(encoding) != data:
        return f"its {encoding} encoding can't be rewritten byte for byte"
    changes = _without_overlaps(_changes(source, reports))
    if not changes:
        return data, []
    text = source
    for change in sorted({change for _, change in changes}, key=lambda change: change.start, reverse=True):
        text = f"{text[: change.start]}{change.new}{text[change.end :]}"
    updated = text.encode(encoding)
    ast.parse(updated.decode(encoding))
    return updated, [Applied(report=report, old=change.old, new=change.new) for report, change in changes]


# the new bytes and what changed, or why the file is left alone
def _rewritten(data: bytes, reports: Sequence[Report]) -> tuple[bytes, list[Applied]] | str:
    try:
        return _spliced(data, reports)
    except SyntaxError, ValueError, LookupError, RecursionError:
        return "the rewritten file would not parse"


def _refusal(path: Path, root: Path, checked: bytes) -> str | None:
    # replacing a link would turn it into a regular file, and its target may be anywhere
    if path.is_symlink():
        return "it is a symbolic link"
    if not path.resolve().is_relative_to(root.resolve()):
        return "it is outside the project"
    if not os.access(path, os.W_OK):
        return "it is read-only"
    if path.read_bytes() != checked:
        return "it changed since it was checked"
    return None


def _replace(path: Path, checked: bytes, updated: bytes) -> str | None:
    descriptor, name = mkstemp(dir=path.parent, prefix=".", suffix=".rowx-fix")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(path, temporary)
        # as close to the replace as it can be
        if path.read_bytes() != checked:
            return "it changed since it was checked"
        temporary.replace(path)
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()
    return None


def apply_fixes(reports: Sequence[Report], contents: dict[Path, bytes], root: Path) -> FixResult:
    result = FixResult()
    by_path: dict[Path, list[Report]] = {}
    for report in reports:
        if report.fix is not None:
            by_path.setdefault(report.diagnostic.path, []).append(report)
    for path, found in sorted(by_path.items()):
        checked = contents[path]
        rewritten = _rewritten(checked, found)
        if isinstance(rewritten, str):
            result.skipped.append((path, rewritten))
            continue
        updated, applied = rewritten
        if not applied:
            continue
        try:
            reason = _refusal(path, root, checked) or _replace(path, checked, updated)
        except OSError as error:
            reason = f"it could not be written: {error.strerror}"
        if reason is not None:
            result.skipped.append((path, reason))
            continue
        result.files += 1
        result.applied.extend(applied)
    return result
