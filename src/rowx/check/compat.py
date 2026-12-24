import asyncio
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from rowx_core.errors import DatabaseError, InterfaceError

from rowx._backend import BackendMissing, UnsupportedSchemeError, backend_for
from rowx.check.config import Config, ConfigError, load_config
from rowx.check.embedded import embedded_for, redact_owned, scratch_session
from rowx.check.migrate import load_migrator, resolve_target
from rowx.check.render import render_text, strip_controls
from rowx.check.runner import CheckError, Hooks, RunResult, SiteCoverage, count_statements, run_check
from rowx.check.scratch import scratch_for
from rowx.check.walk import discover_files

EXIT_INCOMPLETE: Final[int] = 2

if TYPE_CHECKING:
    from argparse import Namespace
    from collections.abc import AsyncGenerator, Callable
    from contextlib import AbstractAsyncContextManager
    from typing import BinaryIO

    from rowx_core.backend import Backend, EmbeddedService, MigrationService, ScratchBuild, ScratchService


@dataclass(slots=True, kw_only=True)
class Snapshot:
    sha: str
    root: Path
    config: Config
    files: list[Path]


def _git(*args: str) -> bytes:
    try:
        return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
            ["git", "--no-replace-objects", *args],  # ruff: ignore[start-process-with-partial-path]
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        msg = f"could not read Git revision: {error}"
        raise CheckError(msg) from None


def _materialize(sha: str, root: Path) -> None:
    entries = _git("ls-tree", "-rz", "--full-tree", sha).split(b"\0")
    blobs: list[tuple[Path, bytes]] = []
    for entry in entries:
        if not entry:
            continue
        metadata, raw_name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split(b" ")
        name = os.fsdecode(raw_name)
        path = root / name
        if (
            not path.resolve().is_relative_to(root)
            or ".git" in path.relative_to(root).parts
            or mode not in {b"100644", b"100755"}
            or kind != b"blob"
        ):
            msg = f"unsupported path in revision {sha}: {name}"
            raise CheckError(msg)
        blobs.append((path, oid))
    with TemporaryFile() as requests, TemporaryFile() as output:
        for _, oid in blobs:
            requests.write(oid + b"\n")
        requests.seek(0)
        subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "--batch"],  # ruff: ignore[start-process-with-partial-path]
            stdin=requests,
            stdout=output,
            check=True,
        )
        output.seek(0)
        # Windows Path equality folds case, but Git tree entries keep their original spelling.
        directories = {os.fspath(root)}
        for path, oid in blobs:
            _write_blob(output, path, oid, root, directories)


def _write_blob(output: BinaryIO, path: Path, oid: bytes, root: Path, directories: set[str]) -> None:
    object_id, kind, size = output.readline().split(b" ")
    if object_id != oid or kind != b"blob":
        msg = "unexpected Git object"
        raise ValueError(msg)
    missing = []
    parent = path.parent
    while os.fspath(parent) not in directories:
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            msg = f"filesystem collision: {directory.relative_to(root)}"
            raise CheckError(msg) from None
        directories.add(os.fspath(directory))
    try:
        target = path.open("xb")
    except FileExistsError:
        msg = f"filesystem collision: {path.relative_to(root)}"
        raise CheckError(msg) from None
    with target:
        remaining = int(size)
        while remaining:
            chunk = output.read(min(remaining, 65536))
            if not chunk:
                msg = "truncated Git object"
                raise ValueError(msg)
            target.write(chunk)
            remaining -= len(chunk)
    if output.read(1) != b"\n":
        msg = "truncated Git object"
        raise ValueError(msg)


def _snapshot(revision: str, root: Path) -> Snapshot:
    sha = _git("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode().strip()
    try:
        return _load_snapshot(sha, root)
    except (CheckError, ConfigError, OSError, ValueError, subprocess.CalledProcessError) as error:
        msg = f"incomplete: loading revision {sha}: {error}"
        raise CheckError(msg) from None


def _load_snapshot(sha: str, root: Path) -> Snapshot:
    _materialize(sha, root)
    project = root / "pyproject.toml"
    config = load_config(root, project) if project.is_file() else Config(root=root)
    if config.migrate is None:
        msg = f"revision {sha} has no [tool.rowx.migrate] configuration"
        raise CheckError(msg)
    target = resolve_target(config, None).directory.resolve()
    if not target.is_relative_to(root):
        msg = f"migration path escapes revision {sha}"
        raise CheckError(msg)
    for include in config.include:
        if not (root / include).resolve().is_relative_to(root):
            msg = f"source path escapes revision {sha}"
            raise CheckError(msg)
    files = discover_files(config, root, use_git=False)
    return Snapshot(sha=sha, root=root, config=config, files=files)


# compat applies no rule levels, and the other rules that warn by default (the ignore-comment ones) never reach it,
# because it applies no suppressions; a warning about source roots says nothing about compatibility either
def _compared(result: RunResult) -> RunResult:
    result.reports = [report for report in result.reports if report.diagnostic.rule != "source-shadow"]
    return result


def _complete(result: RunResult, *, own: bool) -> bool:
    if own and any(not report.wider_nullability for report in result.reports):
        return False
    checked = [site for site in result.coverage if site.kind != "query_unchecked"]
    if own and not any(site.described for site in checked):
        return False
    return all(_site_complete(site, own=own) for site in checked)


def _site_complete(site: SiteCoverage, *, own: bool) -> bool:
    if site.operational_failure:
        return False
    if not site.described:
        return not own and site.sql_failed
    if site.row_unresolved or (site.row_comparison != "compared" and (own or not site.row_failed)):
        return False
    if site.parameters_aligned:
        return all(p.mismatch is not None or p.sql_type_key is None for p in site.parameters)
    return not own and site.parameters_failed


def _show(result: RunResult, snapshot: Snapshot) -> None:
    from rowx.check.cli import _coverage  # ruff: ignore[import-outside-top-level]

    reports = [report for report in result.reports if not report.wider_nullability]
    sys.stdout.write(render_text(reports, result.sources, snapshot.root))
    sys.stdout.write(_coverage(result, snapshot.root))


# a scratch that is already built, so that `run_check` describes on its URLs and the caller keeps it open
def _prebuilt(built: ScratchBuild) -> Callable[[str, int], AbstractAsyncContextManager[ScratchBuild]]:
    @asynccontextmanager
    async def _open(_url: str, _workers: int) -> AsyncGenerator[ScratchBuild]:
        yield built

    return _open


# a scratch that reports whether its cleanup failed
@runtime_checkable
class Leaky(Protocol):
    @property
    def leaked(self) -> bool: ...


@dataclass(slots=True, kw_only=True)
class Target:
    dsn: str
    jobs: int
    embedded: EmbeddedService | None
    scratches: list[ScratchService] = field(default_factory=list)
    # the socket URLs of the in-memory instances, which a message must not quote
    owned: list[str] = field(default_factory=list)


# one scratch per revision: a server database, or (for `embedded://`) in-memory instances, one per describe worker
def _open_scratch(
    target: Target, backend: Backend, migrator: MigrationService, snapshot: Snapshot
) -> AbstractAsyncContextManager[ScratchBuild]:
    if target.embedded is not None:
        service = target.embedded.scratch()
        target.scratches.append(service)
        # never more instances than statements, as in a plain check; at least one, so that the migrations still run
        statements = count_statements(snapshot.config, snapshot.files, target.dsn, snapshot.root)
        return scratch_session(service, migrator, max(1, min(target.jobs, statements)))
    scratch = scratch_for(target.dsn, backend, sweep_previous=False)
    target.scratches.append(scratch)
    return scratch.session(migrator, target.jobs)


async def _run(base: Snapshot, head: Snapshot, target: Target) -> int:
    backend = backend_for(target.dsn)
    jobs = target.jobs
    async with AsyncExitStack() as stack:
        builds: list[ScratchBuild] = []
        for snapshot in (base, head):
            try:
                migrator = load_migrator(resolve_target(snapshot.config, None), target.dsn, backend)
                built = await stack.enter_async_context(_open_scratch(target, backend, migrator, snapshot))
            except (CheckError, DatabaseError, InterfaceError, OSError) as error:
                msg = f"incomplete: building schema for revision {snapshot.sha}: {error}"
                raise CheckError(msg) from None
            target.owned.extend(built.urls)
            builds.append(built)
        own: list[RunResult] = []
        for snapshot, built in zip((base, head), builds, strict=True):
            sys.stdout.write(f"own schema: source {snapshot.sha}, schema {snapshot.sha}\n")
            result = await run_check(
                snapshot.config,
                snapshot.files,
                built.urls[0],
                jobs,
                Hooks(scratch=_prebuilt(built)),
                boundary=snapshot.root,
            )
            own.append(_compared(result))
            _show(result, snapshot)
        if not all(_complete(result, own=True) for result in own):
            sys.stdout.write("incomplete: own-schema checks did not establish complete coverage\n")
            return 2
        incompatible = False
        incomplete = False
        for direction, snapshot, schema, built in (
            ("migrate first", base, head, builds[1]),
            ("deploy first", head, base, builds[0]),
        ):
            sys.stdout.write(f"{direction}: source {snapshot.sha}, schema {schema.sha}\n")
            result = await run_check(
                snapshot.config,
                snapshot.files,
                built.urls[0],
                jobs,
                Hooks(scratch=_prebuilt(built)),
                boundary=snapshot.root,
            )
            _show(_compared(result), snapshot)
            incompatible |= any(not report.wider_nullability for report in result.reports)
            incomplete |= not _complete(result, own=False)
        if incomplete:
            sys.stdout.write("incomplete: some comparisons could not be established\n")
            return 2
        return 1 if incompatible else 0


def _handle_snapshots(args: Namespace, target: Target) -> int:
    with ExitStack() as stack:
        base_root = Path(stack.enter_context(TemporaryDirectory(prefix="rowx-base-"))).resolve()
        head_root = Path(stack.enter_context(TemporaryDirectory(prefix="rowx-head-"))).resolve()
        base = _snapshot(args.against, base_root)
        head = _snapshot(args.head, head_root)
        status = asyncio.run(_run(base, head, target))
        for scratch in target.scratches:
            scratch.sweep()
        if any(isinstance(scratch, Leaky) and scratch.leaked for scratch in target.scratches):
            sys.stdout.write("incomplete: scratch cleanup failed\n")
            return 2
    if status != EXIT_INCOMPLETE:
        sys.stdout.write("incompatible\n" if status == 1 else "compatible checked subset\n")
    return status


def _compat_warning(dsn: str) -> str | None:
    try:
        return backend_for(dsn).compat_warning
    except UnsupportedSchemeError, BackendMissing:
        return None


def handle(args: Namespace) -> int:
    dsn = args.database_url or os.environ.get("ROWX_DATABASE_URL", "")
    if not dsn.strip():
        msg = "pass --database-url or set ROWX_DATABASE_URL"
        raise CheckError(msg)
    embedded = embedded_for(dsn)
    if embedded is not None and embedded.persistent:
        # both schemas are built from the migrations, so a directory has nothing to contribute
        msg = "check-compat builds each schema from the migrations; use `embedded://` and not an embedded directory URL"
        raise CheckError(msg)
    target = Target(dsn=dsn, jobs=args.jobs, embedded=embedded)
    if (warning := _compat_warning(dsn)) is not None:
        sys.stderr.write(f"warning: {warning}\n")
    try:
        return _handle_snapshots(args, target)
    except (CheckError, OSError, ValueError, subprocess.CalledProcessError) as error:
        raise CheckError(strip_controls(redact_owned(str(error), dsn, target.owned))) from None
    finally:
        for scratch in target.scratches:
            scratch.sweep()
