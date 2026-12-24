import asyncio
import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from typing import TYPE_CHECKING, Any, Final, cast

import pytest
from rowx_core.errors import InterfaceError
from rowx_postgres import ConnectOptions, Pool, connect
from rowx_postgres._core import parse_dsn

if TYPE_CHECKING:
    from pathlib import Path

PASSWORD: Final[str] = "hunter2-password"  # ruff: ignore[hardcoded-password-string]
EXTRA_SECRET: Final[str] = "hunter2-sslpassword"  # ruff: ignore[hardcoded-password-string]


def test_repr_never_shows_the_password_or_an_extra_value() -> None:
    opts = ConnectOptions(
        host="h",
        user="u",
        password=PASSWORD,
        extra={"sslpassword": EXTRA_SECRET, "keepalives": "0"},
    )
    shown = repr(opts)
    assert PASSWORD not in shown
    assert EXTRA_SECRET not in shown
    assert "'0'" not in shown


def test_repr_shows_extra_keys_redacted_and_server_settings() -> None:
    opts = ConnectOptions(
        host="h",
        port=5432,
        server_settings={"search_path": "app"},
        extra={"sslpassword": EXTRA_SECRET},
    )
    shown = repr(opts)
    assert "extra={'sslpassword': '<redacted>'}" in shown
    assert "server_settings={'search_path': 'app'}" in shown
    assert shown.startswith("ConnectOptions(host='h', port=5432, user=None, database=None")
    assert "password=" not in shown.replace("sslpassword", "")


def test_repr_of_a_parsed_dsn_hides_secrets() -> None:
    opts = ConnectOptions.from_dsn(f"postgresql://u:{PASSWORD}@h/db?sslpassword={EXTRA_SECRET}&keepalives=0")
    shown = repr(opts)
    assert PASSWORD not in shown
    assert EXTRA_SECRET not in shown
    assert "keepalives" in shown


def test_repr_never_raises_for_a_non_mapping_extra() -> None:
    opts = ConnectOptions(host="h", extra=cast("Any", None))
    assert "extra='<redacted>'" in repr(opts)


def test_unrelated_parse_errors_keep_their_text_after_another_dsn_was_parsed() -> None:
    parse_dsn("postgres://u:invalid@h/db")
    with pytest.raises(InterfaceError) as port:
        parse_dsn("host=h port=zz")
    assert "***" not in str(port.value)
    assert "port" in str(port.value)
    with pytest.raises(InterfaceError) as mode:
        parse_dsn("host=h sslmode=bogus")
    assert "***" not in str(mode.value)
    assert "sslmode" in str(mode.value)
    assert "bogus" not in str(mode.value)


def test_long_options_map_dashes_to_underscores() -> None:
    opts = ConnectOptions.from_dsn("host=h options='--search-path=x'")
    assert opts.server_settings == {"search_path": "x"}


@pytest.mark.parametrize(
    "options",
    [
        ConnectOptions(host="h", password="Zq9pw", sslmode="bogus-Zq9pw"),  # ruff: ignore[hardcoded-password-func-arg]
        ConnectOptions(
            host="h",
            password="Zq9pw",  # ruff: ignore[hardcoded-password-func-arg]
            sslmode="verify-full",
            sslrootcert="/nonexistent/Zq9pw/ca.pem",
        ),
        ConnectOptions(
            host="h",
            sslmode="verify-full",
            sslrootcert="/nonexistent/Zq9pw/ca.pem",
            extra={"sslpassword": "Zq9pw"},
        ),
    ],
)
def test_connect_path_errors_never_carry_the_password(options: ConnectOptions) -> None:
    with pytest.raises(InterfaceError) as caught:
        asyncio.run(connect(options))
    assert "Zq9pw" not in str(caught.value)
    assert "Zq9pw" not in repr(caught.value)


SECRET: Final[str] = "p@ss"  # ruff: ignore[hardcoded-password-string]
ENCODED: Final[str] = "p%40ss"
SECRET_FORMS: Final[list[str]] = [
    f"postgresql://u:{ENCODED}@h:notaport/db",
    f"postgresql://u@h:notaport/db?password={ENCODED}",
    f"postgresql://u@h/db?sslmode=disable&password={ENCODED}&port=zz",
    f"host=h port=zz password={SECRET}",
    f"host=h port=zz password='{SECRET}'",
    f"host=h password='{SECRET}",
    f"{SECRET} password={SECRET} oops",
    f"postgresql://u:{ENCODED}@[unparseable/db",
]


def assert_no_secret(exc: BaseException) -> None:
    for text in (str(exc), repr(exc), repr(exc.__cause__)):
        assert SECRET not in text
        assert ENCODED not in text


@pytest.mark.parametrize("dsn", SECRET_FORMS)
def test_dsn_errors_never_echo_the_password(dsn: str) -> None:
    with pytest.raises(InterfaceError) as caught:
        parse_dsn(dsn)
    assert_no_secret(caught.value)
    with pytest.raises(InterfaceError) as again:
        ConnectOptions.from_dsn(dsn)
    assert_no_secret(again.value)


@pytest.mark.parametrize(
    ("options", "key"),
    [
        (ConnectOptions(password="a\x00b"), "password"),  # ruff: ignore[hardcoded-password-func-arg]
        (ConnectOptions(extra={"sslpassword": "a\nb"}), "sslpassword"),
        (ConnectOptions(server_settings={"work_mem": "a\tb"}), "work_mem"),
        (ConnectOptions(server_settings={"a\tb": "1"}), "a\\tb"),
        (ConnectOptions(extra={"Bad": "1"}), "Bad"),
    ],
)
def test_invalid_options_name_the_key_and_never_the_value(options: ConnectOptions, key: str) -> None:
    with pytest.raises(InterfaceError) as caught:
        asyncio.run(connect(options))
    assert key in str(caught.value)
    assert "a\x00b" not in str(caught.value)


def test_dashed_extra_keys_are_still_rejected() -> None:
    with pytest.raises(InterfaceError):
        parse_dsn("postgres://u@h/db?bad-key=1")


def test_dash_in_a_c_option_name_maps_to_an_underscore() -> None:
    opts = ConnectOptions.from_dsn("host=h options='-c search-path=x'")
    assert opts.server_settings == {"search_path": "x"}


@pytest.mark.parametrize("value", ["disable", "prefer", "require"])
@pytest.mark.parametrize("form", ["postgresql://u@h/db?channel_binding={}", "host=h channel_binding={}"])
def test_channel_binding_is_parsed_into_the_typed_field(form: str, value: str) -> None:
    opts = ConnectOptions.from_dsn(form.format(value))
    assert opts.channel_binding == value
    assert "channel_binding" not in opts.extra


def test_channel_binding_defaults_to_none_and_shows_in_the_repr() -> None:
    assert ConnectOptions.from_dsn("host=h").channel_binding is None
    assert "channel_binding='require'" in repr(ConnectOptions(host="h", channel_binding="require"))
    assert "channel_binding=None" in repr(ConnectOptions(host="h"))


@pytest.mark.parametrize("dsn", ["host=h channel_binding=Zq9bogus", "postgresql://u@h/db?channel_binding=Zq9bogus"])
def test_an_invalid_channel_binding_in_a_dsn_names_the_key_not_the_value(dsn: str) -> None:
    with pytest.raises(InterfaceError, match="channel_binding") as caught:
        ConnectOptions.from_dsn(dsn)
    assert "Zq9" not in str(caught.value)


@pytest.mark.parametrize(
    "dsn",
    [
        "host=h sslmode=disable channel_binding=require",
        "postgresql://u@h/db?channel_binding=require&sslmode=disable",
    ],
)
def test_require_with_sslmode_disable_fails_at_parse_time_from_a_dsn(dsn: str) -> None:
    with pytest.raises(InterfaceError, match="channel_binding"):
        ConnectOptions.from_dsn(dsn)


def test_connect_rejects_the_field_forms_of_the_channel_binding_errors() -> None:
    cases = [
        ConnectOptions(host="h", sslmode="disable", channel_binding="require"),
        ConnectOptions(host="h", extra={"channel_binding": "require"}),
        ConnectOptions(host="h", channel_binding=cast("Any", "Zq9bogus")),
    ]
    for options in cases:
        with pytest.raises(InterfaceError, match="channel_binding") as caught:
            asyncio.run(connect(options))
        assert "Zq9" not in str(caught.value)


def test_with_connect_timeout_replaces_only_the_timeout() -> None:
    opts = ConnectOptions(host="h", database="db", connect_timeout=2)
    updated = opts.with_connect_timeout(0.25)
    assert updated is not opts
    assert updated.connect_timeout == pytest.approx(0.25)
    assert (updated.host, updated.database) == ("h", "db")
    assert opts.connect_timeout == pytest.approx(2)


def test_require_with_sslmode_disable_is_accepted_for_the_other_values() -> None:
    for value in ("disable", "prefer"):
        opts = ConnectOptions.from_dsn(f"host=h sslmode=disable channel_binding={value}")
        assert (opts.sslmode, opts.channel_binding) == ("disable", value)


@pytest.mark.parametrize("dsn", ["embedded://", "embedded:///var/lib/db"])
def test_an_embedded_url_is_not_a_connection_string(dsn: str) -> None:
    with pytest.raises(InterfaceError, match="invalid connection string"):
        ConnectOptions.from_dsn(dsn)


# connecting to port 1 loads the files first, so a certificate problem is reported without a server
def connect_error(sslcert: Path, sslkey: Path, *, sslmode: str = "require") -> str:
    options = ConnectOptions(host="127.0.0.1", port=1, sslmode=sslmode, sslcert=str(sslcert), sslkey=str(sslkey))
    with pytest.raises(InterfaceError) as caught:
        asyncio.run(connect(options))
    return str(caught.value)


def openssl(*args: str) -> None:
    if (program := shutil.which("openssl")) is None:
        pytest.skip("openssl is not installed")
    subprocess.run([program, *args], check=True, capture_output=True)  # ruff: ignore[subprocess-without-shell-equals-true]


@pytest.fixture(scope="module")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("client-certificates")
    for name in ("one", "two"):
        key = directory / f"{name}.key"
        openssl(
            *("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={name}"),
            # an extension makes it version 3; LibreSSL writes version 1 without one
            *("-addext", "subjectAltName=DNS:client"),
            *("-keyout", str(key), "-out", str(directory / f"{name}.crt")),
        )
        key.chmod(0o600)
    encrypted = directory / "encrypted.key"
    openssl("pkey", "-in", str(directory / "one.key"), "-aes256", "-passout", "pass:zq9pw", "-out", str(encrypted))
    encrypted.chmod(0o600)
    return directory


@pytest.mark.parametrize(
    "form", ["postgresql://u@h/db?sslcert=c.crt&sslkey=c.key", "host=h sslcert=c.crt sslkey=c.key"]
)
def test_client_certificate_keys_are_parsed_into_typed_fields(form: str) -> None:
    opts = ConnectOptions.from_dsn(form)
    assert (opts.sslcert, opts.sslkey) == ("c.crt", "c.key")
    assert not opts.extra
    assert "sslcert='c.crt', sslkey='c.key'" in repr(opts)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (ConnectOptions(host="h", sslcert="c.crt"), "sslcert needs sslkey"),
        (ConnectOptions(host="h", sslkey="c.key"), "sslkey needs sslcert"),
        (ConnectOptions(host="h", extra={"sslcert": "c.crt"}), "typed option"),
        (ConnectOptions(host="h", password="Zq9pw", extra={"sslpassword": "Zq9pw"}), "sslpassword is not supported"),  # ruff: ignore[hardcoded-password-func-arg]
    ],
)
def test_unusable_client_certificate_options(options: ConnectOptions, message: str) -> None:
    with pytest.raises(InterfaceError, match=message) as caught:
        asyncio.run(connect(options))
    assert "Zq9pw" not in str(caught.value)


def test_a_pool_reports_half_a_client_certificate_when_it_is_built() -> None:
    with pytest.raises(InterfaceError, match="sslcert needs sslkey"):
        Pool("host=h sslcert=c.crt")


def test_missing_and_malformed_certificate_files_are_named_by_setting(tmp_path: Path) -> None:
    junk = tmp_path / "zq9-junk"
    junk.write_text("zq9-content\n")
    missing = tmp_path / "zq9-missing"
    assert connect_error(missing, junk) == "could not read sslcert: entity not found"
    assert connect_error(junk, junk) == "could not read sslcert: no certificates found"


def test_a_matching_pair_gets_as_far_as_the_socket(certificates: Path) -> None:
    assert "ssl" not in connect_error(certificates / "one.crt", certificates / "one.key")


def test_a_key_that_does_not_match_is_refused(certificates: Path) -> None:
    assert connect_error(certificates / "one.crt", certificates / "two.key") == "sslkey does not match sslcert"


def test_an_encrypted_key_is_refused(certificates: Path) -> None:
    message = connect_error(certificates / "one.crt", certificates / "encrypted.key")
    assert "sslkey is encrypted" in message
    assert "zq9pw" not in message


@pytest.mark.skipif(sys.platform == "win32", reason="libpq checks no permissions on Windows")
def test_a_key_that_others_can_read_is_refused(certificates: Path, tmp_path: Path) -> None:
    key = tmp_path / "open.key"
    key.write_bytes((certificates / "one.key").read_bytes())
    key.chmod(0o644)
    assert "group or world access" in connect_error(certificates / "one.crt", key)


# every test of the environment starts from none of the developer's variables and an empty home
@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for name in [name for name in os.environ if name.startswith("PG")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


def default_passfile(home: Path) -> Path:
    return home / "postgresql" / "pgpass.conf" if sys.platform == "win32" else home / ".pgpass"


def write_passfile(path: Path, text: str, *, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def test_only_from_libpq_env_reads_the_environment(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_passfile(default_passfile(home), "*:*:*:*:Zq9pw\n")
    for name, value in (("PGHOST", "envhost"), ("PGPASSWORD", "envpw"), ("PGSSLMODE", "disable")):
        monkeypatch.setenv(name, value)
    for options in (ConnectOptions.from_dsn("host=h"), ConnectOptions(host="h")):
        assert (options.host, options.password, options.sslmode) == ("h", None, None)
    found = ConnectOptions.from_libpq_env("host=h")
    assert (found.host, found.password, found.sslmode) == ("h", "envpw", "disable")


@pytest.mark.usefixtures("home")
def test_the_dsn_and_overrides_beat_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("PGHOST", "envhost"), ("PGPORT", "6000"), ("PGUSER", "envuser"), ("PGAPPNAME", "envapp")):
        monkeypatch.setenv(name, value)
    found = ConnectOptions.from_libpq_env("postgresql://dsnuser@h/db", application_name="mine")
    assert (found.host, found.port, found.user, found.application_name) == ("h", 6000, "dsnuser", "mine")
    assert ConnectOptions.from_libpq_env("postgresql://h:5433/db").port == 5433
    assert ConnectOptions.from_libpq_env().host == "envhost"
    assert ConnectOptions.from_libpq_env("host=h connect_timeout=0").connect_timeout == 0


def test_a_given_environ_replaces_the_process_environment(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGHOST", "process")
    write_passfile(default_passfile(home), "*:*:*:*:Zq9pw\n")
    found = ConnectOptions.from_libpq_env(environ={"PGUSER": "u"})
    assert (found.host, found.user, found.password) == (None, "u", None)


@pytest.mark.parametrize("source", ["PGPASSWORD", "PGPASSFILE", "default file"])
def test_a_password_from_the_environment_is_never_shown(
    home: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    if source == "PGPASSWORD":
        monkeypatch.setenv(source, "Zq9pw")
    elif source == "PGPASSFILE":
        monkeypatch.setenv(source, str(write_passfile(home / "elsewhere", "*:*:*:*:Zq9pw\n")))
    else:
        write_passfile(default_passfile(home), "*:*:*:*:Zq9pw\n")
    options = ConnectOptions.from_libpq_env("host=127.0.0.1 port=1 user=u")
    assert options.password == "Zq9pw"  # ruff: ignore[hardcoded-password-string]
    assert "Zq9pw" not in repr(options)
    broken = ConnectOptions.from_libpq_env("host=127.0.0.1 port=1 user=u", sslmode="require", sslrootcert="/x/Zq9pw")
    for target in (options, broken):
        with pytest.raises(InterfaceError) as caught:
            asyncio.run(connect(target))
        assert "Zq9pw" not in str(caught.value)
        assert "Zq9pw" not in repr(caught.value)


def test_the_password_file_is_matched_against_the_overridden_host(home: Path) -> None:
    write_passfile(default_passfile(home), "dsnhost:*:*:*:wrong\nreal:*:*:*:right\n")
    found = ConnectOptions.from_libpq_env("host=dsnhost user=u", host="real")
    assert found.password == "right"  # ruff: ignore[hardcoded-password-string]


@pytest.mark.skipif(sys.platform == "win32", reason="libpq checks no permissions on Windows")
def test_a_shared_password_file_is_ignored_with_a_warning(home: Path) -> None:
    write_passfile(default_passfile(home), "*:*:*:*:Zq9pw\n", mode=0o644)
    with pytest.warns(UserWarning, match="group or world access") as caught:
        found = ConnectOptions.from_libpq_env("host=h user=u")
    assert found.password is None
    assert "Zq9pw" not in str(caught[0].message)


@pytest.mark.parametrize(
    ("name", "value"),
    [("PGSSLSNI", "0"), ("PGSERVICE", "Zq9pw"), ("PGSSLMODE", "Zq9pw"), ("PGCHANNELBINDING", "Zq9pw")],
)
@pytest.mark.usefixtures("home")
def test_unusable_variables_are_named_and_not_echoed(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(InterfaceError, match=name) as caught:
        ConnectOptions.from_libpq_env("host=h")
    assert "Zq9pw" not in str(caught.value)


def test_a_value_that_is_not_utf8_is_refused_without_being_carried() -> None:
    with pytest.raises(InterfaceError, match="PGPASSWORD") as caught:
        ConnectOptions.from_libpq_env("host=h", environ={"PGPASSWORD": "Zq9pw\udcff"})
    assert "Zq9pw" not in repr(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("dsn", "environ"),
    [
        ("host=h password=pw", {"PGPASSWORD": "\udcff"}),
        ("host=h password=pw", {"PGPASSFILE": "\udcff", "HOME": "\udcff", "APPDATA": "\udcff"}),
        ("host=h", {"PGPASSWORD": "pw", "HOME": "\udcff", "APPDATA": "\udcff"}),
        ("host=h password=pw", {"PGSSLMODE": "require", "PGREQUIRESSL": "\udcff"}),
        ("host=h password=pw sslnegotiation=postgres", {"PGSSLNEGOTIATION": "\udcff"}),
        ("host=h password=pw", {"PGTZ": "\udcff", "PG\udcff": "x"}),
    ],
)
def test_an_unused_value_that_is_not_utf8_is_ignored(dsn: str, environ: dict[str, str]) -> None:
    expected = "pw"
    assert ConnectOptions.from_libpq_env(dsn, environ=environ).password == expected


def test_a_home_that_is_not_utf8_is_refused_when_the_password_file_is_needed() -> None:
    with pytest.raises(InterfaceError, match=r"HOME|APPDATA"):
        ConnectOptions.from_libpq_env("host=h", environ={"HOME": "\udcff", "APPDATA": "\udcff"})
