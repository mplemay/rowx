from argparse import ArgumentTypeError, Namespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from rowx_core.backend import Backend

from rowx.check.cli import _parser, main
from rowx.check.config import MigrateConfig
from rowx.check.migrate import (
    DEFAULT_CONNECT_TIMEOUT,
    Target,
    _load,
    connect_timeout_type,
    load_migrator,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_connect_timeout_defaults_to_ten_seconds_on_migrate_and_database() -> None:
    assert pytest.approx(10.0) == DEFAULT_CONNECT_TIMEOUT
    parser = _parser()
    for argv in (
        ["migrate", "run"],
        ["migrate", "revert"],
        ["migrate", "skip"],
        ["migrate", "info"],
        ["database", "create"],
        ["database", "drop"],
        ["database", "reset"],
        ["database", "setup"],
    ):
        assert parser.parse_args(argv).connect_timeout == pytest.approx(DEFAULT_CONNECT_TIMEOUT)
    assert parser.parse_args(["migrate", "info", "--connect-timeout", "2.5"]).connect_timeout == pytest.approx(2.5)


@pytest.mark.parametrize("value", ["-1", "abc", "nan", "inf"])
def test_connect_timeout_rejects_bad_values(value: str) -> None:
    with pytest.raises(ArgumentTypeError):
        connect_timeout_type(value)


def test_revert_all_excludes_a_target() -> None:
    parser = _parser()
    assert parser.parse_args(["migrate", "revert", "--all"]).all is True
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["migrate", "revert", "--all", "--target-version", "1"])
    assert exit_info.value.code == 2


def test_skip_takes_the_run_flags() -> None:
    args = _parser().parse_args(
        ["migrate", "skip", "--target-version", "3", "--dry-run", "--allow-out-of-order", "--ignore-missing"],
    )
    assert (args.target_version, args.dry_run, args.allow_out_of_order, args.ignore_missing) == (3, True, True, True)


def test_info_output_format() -> None:
    parser = _parser()
    assert parser.parse_args(["migrate", "info"]).output_format == "text"
    assert parser.parse_args(["migrate", "info", "--output-format", "json"]).output_format == "json"


@pytest.mark.parametrize(
    ("config", "flag", "expected"),
    [(False, None, False), (True, None, True), (False, True, True), (True, False, False)],
)
def test_a_flag_beats_the_config_policy(
    tmp_path: Path,
    *,
    config: bool,
    flag: bool | None,
    expected: bool,
) -> None:
    seen: list[dict[str, object]] = []

    def fake(_dsn: str, _directory: Path, **kwargs: object) -> None:
        seen.append(kwargs)

    backend = Mock(spec=Backend)
    backend.migrations.side_effect = fake
    target = Target(directory=tmp_path, migrate=MigrateConfig(ignore_missing=config, allow_out_of_order=config))
    _load(target, Namespace(ignore_missing=flag, allow_out_of_order=flag), "fake://app", backend)
    assert [(call["ignore_missing"], call["allow_out_of_order"]) for call in seen] == [(expected, expected)]
    # `--scratch`, the plugin and `database setup` load the migrator with the config's policy
    seen.clear()
    load_migrator(target, "fake://app", backend)
    assert [(call["ignore_missing"], call["allow_out_of_order"]) for call in seen] == [(config, config)]


def test_an_in_memory_url_is_refused_by_migrate_before_any_backend_service_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "migrations").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("rowx.check.embedded.backend_for", lambda _dsn: Backend(memory_factory=lambda _url: True))
    assert main(["migrate", "run", "--database-url", "fake://:memory:"]) == 2
    assert capsys.readouterr().err == (
        "error: an in-memory database is gone when the command exits; use a file database URL\n"
    )


# an image that migrates a database has no virtual environment to resolve rows from
def test_migrate_run_does_not_need_the_resolution_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.rowx]\nresolution_roots = [".venv/lib/python3.14/site-packages"]\n', encoding="utf-8"
    )
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "1_init.sql").write_text("CREATE TABLE t (x int)", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["database", "create", "--database-url", "sqlite:///app.db"]) == 0
    assert main(["migrate", "run", "--database-url", "sqlite:///app.db"]) == 0
    assert "Applied 1" in capsys.readouterr().out
