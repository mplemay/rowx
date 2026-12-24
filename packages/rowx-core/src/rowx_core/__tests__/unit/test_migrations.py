import zipfile
from pathlib import Path

import pytest
from rowx_core.errors import MigrationSourceError
from rowx_core.migrations import migration_source, read_resources


def archive(tmp_path: Path, members: dict[str, bytes]) -> zipfile.Path:
    target = tmp_path / "app.zip"
    with zipfile.ZipFile(target, "w") as out:
        for name, data in members.items():
            out.writestr(name, data)
    return zipfile.Path(target)


def test_reads_the_sql_files_directly_in_a_zipped_directory(tmp_path: Path) -> None:
    root = archive(
        tmp_path,
        {
            "migrations/2_b.sql": b"select 2;\r\n",
            "migrations/1_a.sql": b"select 1;",
            "migrations/notes.txt": b"ignored",
            "migrations/3_nested.sql/4_inner.sql": b"ignored",
        },
    )

    prefix = f"{tmp_path / 'app.zip'}/migrations"
    assert read_resources(root / "migrations") == [
        ("1_a.sql", f"{prefix}/1_a.sql", b"select 1;"),
        ("2_b.sql", f"{prefix}/2_b.sql", b"select 2;\r\n"),
    ]


@pytest.mark.parametrize("name", ["absent", "migrations/1_a.sql"])
def test_a_missing_resource_directory_is_a_source_error(tmp_path: Path, name: str) -> None:
    root = archive(tmp_path, {"migrations/1_a.sql": b"select 1;"})

    with pytest.raises(MigrationSourceError, match="cannot read migration directory") as error:
        read_resources(root / name)

    assert error.value.path == tmp_path / "app.zip" / name
    assert error.value.version is None


def test_a_corrupt_resource_is_a_source_error(tmp_path: Path) -> None:
    root = archive(tmp_path, {"migrations/1_a.sql": b"select 1;"})
    target = tmp_path / "app.zip"
    target.write_bytes(target.read_bytes().replace(b"select 1;", b"select 2;"))

    with pytest.raises(MigrationSourceError, match="cannot read migration file") as error:
        read_resources(root / "migrations")

    assert error.value.path == tmp_path / "app.zip" / "migrations" / "1_a.sql"


def test_a_path_is_read_as_a_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    assert migration_source(tmp_path) == (tmp_path, tmp_path)
    reported, source = migration_source("migrations")
    assert reported == tmp_path / "migrations"
    assert str(source) == "migrations"


def test_a_resource_that_is_not_a_path_is_read_when_called(tmp_path: Path) -> None:
    directory = archive(tmp_path, {"migrations/1_a.sql": b"select 1;"}) / "migrations"

    reported, source = migration_source(directory)

    assert reported == tmp_path / "app.zip" / "migrations"
    assert not isinstance(source, Path)
    assert [name for name, _, _ in source()] == ["1_a.sql"]
