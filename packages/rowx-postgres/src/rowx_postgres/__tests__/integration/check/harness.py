import asyncio
from dataclasses import dataclass
from pathlib import Path
from re import Pattern, compile as re_compile
from typing import TYPE_CHECKING, Final

import psycopg

from rowx.check.config import load_config
from rowx.check.runner import run_check
from rowx.check.walk import discover_files

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rowx.check.render import Report

CASES_DIR: Final[Path] = Path(__file__).resolve().parent / "cases"
MARKER: Final[Pattern[str]] = re_compile(r"#\s*error:\s*\[([^\]]*)\]")


@dataclass(slots=True, frozen=True, order=True)
class Expectation:
    line: int
    rule: str


def parse_markers(source: str) -> list[Expectation]:
    found: list[Expectation] = []
    for number, line in enumerate(source.splitlines(), start=1):
        if (match := MARKER.search(line)) is not None:
            found.extend(Expectation(number, rule.strip()) for rule in match[1].split(",") if rule.strip())
    return sorted(found)


def actual_diagnostics(reports: Iterable[Report]) -> list[Expectation]:
    return sorted(Expectation(report.diagnostic.span.line, report.diagnostic.rule) for report in reports)


def diff(expected: list[Expectation], actual: list[Expectation]) -> list[str]:
    remaining = list(actual)
    problems: list[str] = []
    for item in expected:
        if item in remaining:
            remaining.remove(item)
        else:
            problems.append(f"line {item.line}: expected [{item.rule}] but it was not reported")
    problems.extend(f"line {item.line}: unexpected [{item.rule}]" for item in remaining)
    return problems


def check_case(path: Path, database_url: str) -> list[str]:
    config = load_config(path.parent)
    files = discover_files(config, path.parent, [path])
    result = asyncio.run(run_check(config, files, database_url, 1))
    return diff(parse_markers(path.read_text(encoding="utf-8")), actual_diagnostics(result.reports))


# a scratch database is tagged `rowx:<pid>@<host>:<time>` by the process that made it, so a test names its own scratch
# databases by that pid. A snapshot of every `rowx_check_%` database would also hold the live ones of other workers
def scratch_databases_of(dsn: str, pid: int) -> set[str]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE 'rowx\\_check\\_%%'"
            " AND shobj_description(oid, 'pg_database') LIKE %s",
            (f"rowx:{pid}@%",),
        ).fetchall()
    return {row[0] for row in rows}
