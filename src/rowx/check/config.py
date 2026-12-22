import os
import tomllib
from dataclasses import dataclass, field
from difflib import get_close_matches
from re import fullmatch
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

PYPROJECT: Final[str] = "pyproject.toml"
DEFAULT_INCLUDE: Final[tuple[str, ...]] = (".",)
DEFAULT_DATABASE_URL_ENV: Final[str] = "DATABASE_URL"
DEFAULT_STATEMENT_TIMEOUT_MS: Final[int] = 10_000
DEFAULT_EXCLUDE: Final[tuple[str, ...]] = (
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "site-packages",
    "build",
    "dist",
)
KEYS: Final[tuple[str, ...]] = (
    "include",
    "exclude",
    "database_url_env",
    "statement_timeout",
    "migrate",
    "rules",
    "terminal",
    "respect-ignore-files",
    "force-exclude",
    "resolution_roots",
)
MIGRATE_KEYS: Final[tuple[str, ...]] = (
    "dir",
    "table",
    "create_schemas",
    "ignore_missing",
    "allow_out_of_order",
    "versioning",
    "kind",
)
DEFAULT_MIGRATE_DIR: Final[str] = "migrations"
DEFAULT_MIGRATE_TABLE: Final[str] = "_rowx_migrations"
VERSIONINGS: Final[tuple[str, ...]] = ("inferred", "timestamp", "sequential")
KINDS: Final[tuple[str, ...]] = ("inferred", "simple", "reversible")
DURATION_UNITS_MS: Final[dict[str, int]] = {"ms": 1, "s": 1000, "min": 60_000}


class ConfigError(Exception):
    pass


@dataclass(slots=True, kw_only=True, frozen=True)
class MigrateConfig:
    # relative to pyproject.toml
    dir: str = DEFAULT_MIGRATE_DIR
    table: str = DEFAULT_MIGRATE_TABLE
    create_schemas: tuple[str, ...] = ()
    ignore_missing: bool = False
    allow_out_of_order: bool = False
    versioning: str = "inferred"
    kind: str = "inferred"


@dataclass(slots=True, kw_only=True, frozen=True)
class Config:
    root: Path
    include: tuple[str, ...] = DEFAULT_INCLUDE
    # user excludes only; the default excludes are always applied on top
    exclude: tuple[str, ...] = ()
    database_url_env: str = DEFAULT_DATABASE_URL_ENV
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS
    source: Path | None = field(default=None)
    # None when `[tool.rowx.migrate]` is absent; an empty table is configured
    migrate: MigrateConfig | None = None
    rules: dict[str, str] = field(default_factory=dict)
    error_on_warning: bool = True
    respect_ignore_files: bool = True
    force_exclude: bool = False
    # searched for imported row types after the project's own roots. Only the shape is checked on load, because commands
    # that never resolve a row, or that read a snapshot, must not fail for a directory that isn't there
    resolution_roots: tuple[Path, ...] = ()

    @property
    def all_excludes(self) -> tuple[str, ...]:
        return (*DEFAULT_EXCLUDE, *self.exclude)


def parse_duration(value: str) -> int:
    if (match := fullmatch(r"(\d+)(ms|s|min)", value.strip())) is None:
        msg = f'invalid duration {value!r}; expected an integer and a unit (ms, s or min), such as "10s"'
        raise ConfigError(msg)
    milliseconds = int(match[1]) * DURATION_UNITS_MS[match[2]]
    if milliseconds <= 0:
        msg = f"invalid duration {value!r}; it must be greater than zero"
        raise ConfigError(msg)
    return milliseconds


def find_pyproject(start: Path) -> Path | None:
    start = start.resolve()
    for directory in (start, *start.parents):
        if (candidate := directory / PYPROJECT).is_file():
            return candidate
    return None


def load_config(cwd: Path, config_file: Path | None = None) -> Config:
    if config_file is not None:
        path = config_file if config_file.is_absolute() else cwd / config_file
        if not path.is_file():
            msg = f"config file does not exist: {config_file}"
            raise ConfigError(msg)
    elif (path := find_pyproject(cwd)) is None:
        return Config(root=cwd.resolve())
    return _load(path.resolve())


def _load(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        msg = f"{path}: {error}"
        raise ConfigError(msg) from None
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        msg = f"{path}: [tool] must be a table"
        raise ConfigError(msg)
    table = tool.get("rowx", {})
    if not isinstance(table, dict):
        msg = f"{path}: [tool.rowx] must be a table"
        raise ConfigError(msg)
    for key in table:
        if key not in KEYS:
            hint = f" (did you mean {close[0]!r}?)" if (close := get_close_matches(key, KEYS, n=1)) else ""
            msg = f"{path}: unknown key {key!r} in [tool.rowx]{hint}; expected one of: {', '.join(KEYS)}"
            raise ConfigError(msg)
    include = _strings(path, table, "include", DEFAULT_INCLUDE)
    exclude = _strings(path, table, "exclude", ())
    from rowx.check.walk import validate_pattern  # ruff: ignore[import-outside-top-level]

    try:
        for pattern in include:
            validate_pattern(pattern)
        for pattern in exclude:
            validate_pattern(pattern, allow_negation=True)
    except ValueError as error:
        msg = f"{path}: {error}"
        raise ConfigError(msg) from None
    return Config(
        root=path.parent,
        include=include,
        exclude=exclude,
        database_url_env=_string(path, table, "database_url_env", DEFAULT_DATABASE_URL_ENV),
        statement_timeout_ms=(
            _duration(path, table["statement_timeout"])
            if "statement_timeout" in table
            else DEFAULT_STATEMENT_TIMEOUT_MS
        ),
        source=path,
        migrate=_migrate(path, table["migrate"]) if "migrate" in table else None,
        rules=_rules(path, table.get("rules", {})),
        error_on_warning=_terminal(path, table.get("terminal", {})),
        respect_ignore_files=_bool_default(path, table, "respect-ignore-files", default=True),
        force_exclude=_bool_default(path, table, "force-exclude", default=False),
        resolution_roots=_resolution_roots(path, table),
    )


def _resolution_roots(path: Path, table: dict[str, object]) -> tuple[Path, ...]:
    entries = _strings(path, table, "resolution_roots", ())
    if not all(entries):
        msg = f"{path}: resolution_roots entries must be non-empty strings"
        raise ConfigError(msg)
    return tuple(path.parent / entry for entry in entries)


# raises OSError or ValueError for anything but a directory that can be read
def canonical_root(root: Path) -> Path:
    resolved = root.resolve(strict=True)
    # listing it is what proves it is a directory that can be read
    with os.scandir(resolved):
        pass
    return resolved


def require_resolution_roots(config: Config) -> None:
    found: list[Path] = []
    for root in config.resolution_roots:
        try:
            resolved = canonical_root(root)
        except (OSError, ValueError) as error:
            reason = error.strerror if isinstance(error, OSError) else str(error)
            msg = f"{config.source}: resolution_roots entry {root.as_posix()!r} is not a readable directory: {reason}"
            raise ConfigError(msg) from None
        # `samefile` also catches two spellings of one directory on a case-insensitive filesystem
        if any(prior.samefile(resolved) for prior in found):
            msg = f"{config.source}: resolution_roots lists the directory {resolved.as_posix()!r} more than once"
            raise ConfigError(msg)
        found.append(resolved)


def database_url(config: Config, url: str | None) -> str:
    return url or os.environ.get(config.database_url_env) or ""


def _migrate(path: Path, raw: object) -> MigrateConfig:
    if not isinstance(raw, dict):
        msg = f"{path}: [tool.rowx.migrate] must be a table"
        raise ConfigError(msg)
    table: dict[str, object] = {str(key): value for key, value in raw.items()}
    for key in table:
        if key not in MIGRATE_KEYS:
            hint = f" (did you mean {close[0]!r}?)" if (close := get_close_matches(key, MIGRATE_KEYS, n=1)) else ""
            msg = (
                f"{path}: unknown key {key!r} in [tool.rowx.migrate]{hint}; expected one of: {', '.join(MIGRATE_KEYS)}"
            )
            raise ConfigError(msg)
    return MigrateConfig(
        dir=_string(path, table, "dir", DEFAULT_MIGRATE_DIR),
        table=_string(path, table, "table", DEFAULT_MIGRATE_TABLE),
        create_schemas=_strings(path, table, "create_schemas", ()),
        ignore_missing=_bool(path, table, "ignore_missing"),
        allow_out_of_order=_bool(path, table, "allow_out_of_order"),
        versioning=_choice(path, table, "versioning", VERSIONINGS),
        kind=_choice(path, table, "kind", KINDS),
    )


def _bool(path: Path, table: dict[str, object], key: str) -> bool:
    value = table.get(key, False)
    if not isinstance(value, bool):
        msg = f"{path}: {key} must be a boolean"
        raise ConfigError(msg)
    return value


def _choice(path: Path, table: dict[str, object], key: str, choices: tuple[str, ...]) -> str:
    value = table.get(key, choices[0])
    if not isinstance(value, str) or value not in choices:
        hint = (
            f" (did you mean {close[0]!r}?)"
            if isinstance(value, str) and (close := get_close_matches(value, choices, n=1))
            else ""
        )
        msg = f"{path}: invalid {key} {value!r} in [tool.rowx.migrate]{hint}; expected one of: {', '.join(choices)}"
        raise ConfigError(msg)
    return value


def _duration(path: Path, value: object) -> int:
    if not isinstance(value, str):
        msg = f'{path}: statement_timeout must be a string such as "10s"'
        raise ConfigError(msg)
    try:
        return parse_duration(value)
    except ConfigError as error:
        msg = f"{path}: statement_timeout: {error}"
        raise ConfigError(msg) from None


def _string(path: Path, table: dict[str, object], key: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value:
        msg = f"{path}: {key} must be a non-empty string"
        raise ConfigError(msg)
    return value


def _strings(path: Path, table: dict[str, object], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        msg = f"{path}: {key} must be a list of strings"
        raise ConfigError(msg)
    return tuple(str(item) for item in value)


def _bool_default(path: Path, table: dict[str, object], key: str, *, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        msg = f"{path}: {key} must be a boolean"
        raise ConfigError(msg)
    return value


def _rules(path: Path, raw: object) -> dict[str, str]:
    from rowx.check.rules import resolve_levels  # ruff: ignore[import-outside-top-level]

    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        msg = f"{path}: [tool.rowx.rules] must be a table of rule levels"
        raise ConfigError(msg)
    rules = {str(key): str(value) for key, value in raw.items()}
    resolve_levels(rules, [])
    return rules


def _terminal(path: Path, raw: object) -> bool:
    if not isinstance(raw, dict) or any(key != "error-on-warning" for key in raw):
        msg = f"{path}: [tool.rowx.terminal] only accepts error-on-warning"
        raise ConfigError(msg)
    return _bool_default(path, {str(key): value for key, value in raw.items()}, "error-on-warning", default=True)
