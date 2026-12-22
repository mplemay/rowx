import os
import warnings
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Final, Literal, Self, override

from rowx_core.errors import InterfaceError

from rowx_postgres._core import (
    apply_libpq_env as apply_libpq_env_impl,
    parse_dsn as parse_dsn_impl,
    parse_dsn_as_written as parse_dsn_as_written_impl,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

DEFAULT_STATEMENT_CACHE_SIZE: Final[int] = 256


@dataclass(slots=True, kw_only=True, frozen=True, repr=False)
class ConnectOptions:
    host: str | None = None
    port: int | None = None
    user: str | None = None
    password: str | None = field(default=None, repr=False)
    database: str | None = None
    sslmode: str | None = None
    sslrootcert: str | None = None
    sslcert: str | None = None
    sslkey: str | None = None
    channel_binding: Literal["disable", "prefer", "require"] | None = None
    connect_timeout: float | None = None
    statement_cache_size: int = DEFAULT_STATEMENT_CACHE_SIZE
    application_name: str | None = None
    server_settings: Mapping[str, str] = field(default_factory=dict)
    extra: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_dsn(cls, dsn: str, /, **overrides: object) -> Self:
        return replace(cls(**parse_dsn_impl(dsn)), **overrides)

    # opt-in: `from_dsn` never reads the environment. The overrides are applied first, so the password file is
    # matched against the server that is connected to
    @classmethod
    def from_libpq_env(cls, dsn: str = "", /, *, environ: Mapping[str, str] | None = None, **overrides: object) -> Self:
        options = replace(cls(**parse_dsn_as_written_impl(dsn)), **overrides)
        source = os.environ if environ is None else environ
        wanted = {name: value for name, value in source.items() if name.startswith("PG") or name in {"HOME", "APPDATA"}}
        for name, value in wanted.items():
            # checked here, because the conversion to Rust would raise an error that carries the whole value
            if any("\ud800" <= char <= "\udfff" for char in value):
                msg = f"environment variable {name} is not valid UTF-8"
                raise InterfaceError(msg)
        found, warning = apply_libpq_env_impl(options, wanted)
        if warning is not None:
            warnings.warn(warning, UserWarning, stacklevel=2)
        return replace(options, **found)

    def with_connect_timeout(self, seconds: float) -> Self:
        return replace(self, connect_timeout=seconds)

    # the dataclass repr, except that `extra` values (which can hold secrets such as `sslpassword`) are hidden
    @override
    def __repr__(self) -> str:
        # a non-mapping `extra` must not make the repr raise
        try:
            shown = {"extra": dict.fromkeys(self.extra, "<redacted>")}
        except TypeError:
            shown = {"extra": "<redacted>"}
        parts = [
            f"{item.name}={shown.get(item.name, getattr(self, item.name))!r}" for item in fields(self) if item.repr
        ]
        return f"{type(self).__qualname__}({', '.join(parts)})"
