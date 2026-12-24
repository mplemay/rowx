import sys
from typing import TYPE_CHECKING

import pytest

from rowx.check.cli import main
from rowx.check.config import Config, load_config
from rowx.check.discover import discover_source
from rowx.check.resolve import MAX_HOPS, ModuleGraph, Resolution, resolve_row_type, roots_for
from rowx.check.walk import discover_files

if TYPE_CHECKING:
    from pathlib import Path

    from rowx.check.resolve import RowType

SITE_PACKAGES = ".venv/lib/python3.14/site-packages"


def test_glob_include_uses_literal_prefix_for_roots(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    path = src / "queries.py"
    path.write_text("", encoding="utf-8")
    assert roots_for(Config(root=tmp_path, include=("src/**/*.py",)), path) == (src,)
    assert roots_for(Config(root=tmp_path, include=("**/*.py",)), path) == (tmp_path,)
    assert roots_for(Config(root=tmp_path, include=("src/queries.py",)), path) == (src,)


def tree(root: Path, files: dict[str, str]) -> Path:
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


def resolve(
    project: Path,
    imports: str,
    row: str = "User",
    *,
    roots: tuple[str, ...] = ("vendor",),
    boundary: Path | None = None,
) -> Resolution:
    path = project / "queries.py"
    tree(project, {"queries.py": f'from rowx import query\n{imports}\nquery[{row}](t"SELECT 1")\n'})
    graph = ModuleGraph(boundary, tuple((project / root).resolve() for root in roots))
    (call,) = discover_source(path, path.read_bytes()).calls
    return resolve_row_type(graph, call, (project,))


def fields(resolution: Resolution) -> dict[str, str]:
    assert resolution.diagnostic is None, resolution.diagnostic
    row_type: RowType | None = resolution.row_type
    assert row_type is not None
    return {field.key: field.elem.leaf for field in row_type.fields}


def failure(resolution: Resolution) -> str:
    assert resolution.diagnostic is not None
    assert resolution.diagnostic.rule == "unresolved-row-type"
    return resolution.diagnostic.message


def row(name: str = "User", field: str = "id: int") -> str:
    return f"from dataclasses import dataclass\n@dataclass\nclass {name}:\n    {field}\n"


def symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("creating a symlink needs a permission this user doesn't have")


def test_installed_package_is_read_and_never_executed(tmp_path: Path) -> None:
    sentinel = tmp_path / "executed"
    boom = f"open({str(sentinel)!r}, 'w').close()\nraise RuntimeError('imported')\n"
    tree(
        tmp_path / SITE_PACKAGES,
        {
            "acme/__init__.py": f"from .models import User as User\n{boom}",
            "acme/models/__init__.py": "from .rows import *\n",
            "acme/models/rows.py": (
                "from dataclasses import dataclass\n"
                "from ..base import Base, Id\n"
                "from . import mixins\n"
                "__all__ = ['User']\n"
                "@dataclass\n"
                "class User(Base[Id], mixins.Named):\n"
                "    active: bool\n"
                f"{boom}"
            ),
            "acme/models/mixins.py": row("Named", "name: str"),
            "acme/base.py": (
                "from dataclasses import dataclass\ntype Id = int\n@dataclass\nclass Base[T]:\n    id: T\n"
            ),
            "acme/queries.py": "from rowx import query\nquery[Missing](t'SELECT broken')\n",
            "acme-1.0.dist-info/METADATA": "Name: acme\n",
            "evil.pth": f"import pathlib; pathlib.Path({str(sentinel)!r}).touch()\n",
        },
    )
    modules = set(sys.modules)
    resolution = resolve(tmp_path, "from acme import User", roots=(SITE_PACKAGES,))
    assert fields(resolution) == {"id": "int", "name": "str", "active": "bool"}
    assert resolution.warnings == ()
    assert not sentinel.exists()
    assert not {name for name in set(sys.modules) - modules if name.startswith("acme")}


@pytest.mark.parametrize(
    "imports",
    ["import acme\n", "import acme.rows\n", "from acme import rows as acme_rows\n", "from acme.rows import *\n"],
)
def test_import_forms(tmp_path: Path, imports: str) -> None:
    tree(tmp_path / "vendor", {"acme/__init__.py": "", "acme/rows.py": row()})
    name = {"import acme\n": "acme.rows.User", "import acme.rows\n": "acme.rows.User"}.get(
        imports, "acme_rows.User" if "acme_rows" in imports else "User"
    )
    assert fields(resolve(tmp_path, imports, name)) == {"id": "int"}


@pytest.mark.parametrize("statement", ["from . import rows\n", "from acme import rows\n"])
def test_a_package_that_imports_its_own_submodule(tmp_path: Path, statement: str) -> None:
    tree(tmp_path / "vendor", {"acme/__init__.py": statement, "acme/rows.py": row()})
    assert fields(resolve(tmp_path, "import acme\n", "acme.rows.User")) == {"id": "int"}


def test_a_top_level_module_is_read(tmp_path: Path) -> None:
    tree(tmp_path / "vendor", {"acme.py": row()})
    assert fields(resolve(tmp_path, "from acme import User")) == {"id": "int"}


def test_without_resolution_roots_the_diagnostic_is_unchanged(tmp_path: Path) -> None:
    tree(tmp_path / "vendor", {"acme.py": row()})
    resolution = resolve(tmp_path, "from acme import User", roots=())
    assert failure(resolution) == "`acme.User` is defined outside the project"
    assert resolution.diagnostic is not None
    assert resolution.diagnostic.notes == ()
    assert resolution.help == "define the row type inside the project"


def test_a_name_no_root_has_is_still_outside_the_project(tmp_path: Path) -> None:
    (tmp_path / "vendor").mkdir()
    assert failure(resolve(tmp_path, "from acme import User")) == "`acme.User` is defined outside the project"


def test_stdlib_names_never_come_from_a_resolution_root(tmp_path: Path) -> None:
    tree(tmp_path / "vendor", {"decimal.py": row()})
    resolution = resolve(tmp_path, "from decimal import User")
    assert resolution.diagnostic is not None
    assert resolution.diagnostic.rule == "invalid-row-type"
    assert resolution.warnings == ()


@pytest.mark.parametrize(("roots", "expected"), [(("one", "two"), "int"), (("two", "one"), "str")])
def test_the_first_declared_root_wins_and_warns(tmp_path: Path, roots: tuple[str, str], expected: str) -> None:
    tree(tmp_path / "one", {"acme/__init__.py": row()})
    tree(tmp_path / "two", {"acme.py": row(field="id: str")})
    resolution = resolve(tmp_path, "from acme import User", roots=roots)
    assert fields(resolution) == {"id": expected}
    (warning,) = resolution.warnings
    assert warning.rule == "source-shadow"
    assert warning.message == "`acme` is in more than one source root, and the first one wins"
    first, second = (
        (tmp_path / root / ("acme/__init__.py" if root == "one" else "acme.py")).resolve().as_posix() for root in roots
    )
    assert warning.notes == (f"selected source defined at {first}", f"shadowed source defined at {second}")


@pytest.mark.parametrize(
    "files",
    [{"acme.py": row()}, {"acme/__init__.py": row()}, {"acme/User.py": "", "acme/__init__.py": row()}],
)
def test_the_project_wins_over_a_resolution_root(tmp_path: Path, files: dict[str, str]) -> None:
    tree(tmp_path, files)
    tree(tmp_path / "vendor", {"acme.py": row(field="id: str")})
    resolution = resolve(tmp_path, "from acme import User")
    assert fields(resolution) == {"id": "int"}
    assert [warning.rule for warning in resolution.warnings] == ["source-shadow"]


def test_a_project_namespace_directory_wins_over_a_resolution_root(tmp_path: Path) -> None:
    (tmp_path / "acme").mkdir()
    tree(tmp_path / "vendor", {"acme/__init__.py": row()})
    resolution = resolve(tmp_path, "from acme import User")
    assert failure(resolution) == "`User` isn't defined in a project module"
    assert [warning.rule for warning in resolution.warnings] == ["source-shadow"]


def test_one_file_reached_twice_is_not_shadowing(tmp_path: Path) -> None:
    tree(tmp_path, {"acme.py": row()})
    assert resolve(tmp_path, "from acme import User", roots=(".",)).warnings == ()


def test_a_package_never_falls_back_to_another_root(tmp_path: Path) -> None:
    tree(tmp_path / "one", {"acme/__init__.py": ""})
    tree(tmp_path / "two", {"acme/__init__.py": "", "acme/rows.py": row()})
    resolution = resolve(tmp_path, "from acme.rows import User", roots=("one", "two"))
    root = (tmp_path / "one").resolve().as_posix()
    assert failure(resolution) == f"`acme.rows` has no source file under the resolution root {root}"
    assert [warning.rule for warning in resolution.warnings] == ["source-shadow"]


def test_a_project_package_never_falls_back_to_a_resolution_root(tmp_path: Path) -> None:
    tree(tmp_path, {"acme/__init__.py": ""})
    tree(tmp_path / "vendor", {"acme/__init__.py": "", "acme/rows.py": row()})
    resolution = resolve(tmp_path, "from acme.rows import User")
    assert failure(resolution) == "`acme.rows.User` is defined outside the project"


@pytest.mark.parametrize("name", ["acme", "acme.rows"])
def test_a_module_and_a_package_in_one_root_are_ambiguous(tmp_path: Path, name: str) -> None:
    parent = name.replace(".", "/")
    files = {f"{parent}.py": row(), f"{parent}/__init__.py": row()}
    if "." in name:
        files["acme/__init__.py"] = ""
    tree(tmp_path / "vendor", files)
    message = failure(resolve(tmp_path, f"from {name} import User"))
    root = (tmp_path / "vendor").resolve().as_posix()
    assert message == f"`{name}` is ambiguous: {root}/{parent}.py and {root}/{parent}/__init__.py both exist"


@pytest.mark.parametrize(
    "unread",
    [
        "acme/rows.py",
        "acme.pyi",
        "acme.pyc",
        "acme.so",
        "acme.cpython-314-darwin.so",
        "acme.pyd",
        "acme/__init__.pyi",
    ],
)
def test_unsupported_sources_are_reported(tmp_path: Path, unread: str) -> None:
    tree(tmp_path / "vendor", {unread: ""})
    resolution = resolve(tmp_path, "from acme import User")
    assert failure(resolution).startswith("`acme` has no `.py` source that can be read at ")
    assert (
        resolution.help
        == "namespace packages, stubs, bytecode and extension modules aren't read from a resolution root"
    )


@pytest.mark.parametrize("imports", ["from acme import _native as User", "from acme._native import User"])
def test_an_extension_submodule_is_reported(tmp_path: Path, imports: str) -> None:
    tree(tmp_path / "vendor", {"acme/__init__.py": "", "acme/_native.so": ""})
    assert failure(resolve(tmp_path, imports)).startswith("`acme._native` has no `.py` source")


def test_an_unread_form_does_not_hide_a_source_in_a_later_root(tmp_path: Path) -> None:
    tree(tmp_path / "one", {"acme/data.txt": ""})
    tree(tmp_path / "two", {"acme.py": row()})
    assert fields(resolve(tmp_path, "from acme import User", roots=("one", "two"))) == {"id": "int"}


@pytest.mark.parametrize(
    "body",
    [
        "def __getattr__(name): ...\n",
        "for name in ('User',):\n    globals()[name] = int\n",
        "import sys\nif sys.version_info:\n    from .a import User\nelse:\n    from .b import User\n",
    ],
)
def test_dynamic_and_conditional_exports_are_unresolved(tmp_path: Path, body: str) -> None:
    tree(tmp_path / "vendor", {"acme/__init__.py": body})
    failure(resolve(tmp_path, "from acme import User"))


@pytest.mark.parametrize("body", ["class User(:\n", "\0"])
def test_a_source_that_does_not_parse_is_reported_with_its_import(tmp_path: Path, body: str) -> None:
    tree(tmp_path / "vendor", {"acme/__init__.py": "from .rows import User\n", "acme/rows.py": body})
    resolution = resolve(tmp_path, "from acme import User")
    package = (tmp_path / "vendor" / "acme").resolve().as_posix()
    assert failure(resolution) == f"`acme.rows` can't be read or parsed: {package}/rows.py"
    assert resolution.diagnostic is not None
    assert resolution.diagnostic.notes == (f"imported by the statement defined at {package}/__init__.py:1:1",)


def test_an_unreadable_source_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree(tmp_path / "vendor", {"acme.py": row()})
    original = type(tmp_path).read_bytes

    def read_bytes(path: Path) -> bytes:
        if path.name == "acme.py":
            raise PermissionError(13, "Permission denied")
        return original(path)

    monkeypatch.setattr(type(tmp_path), "read_bytes", read_bytes)
    assert failure(resolve(tmp_path, "from acme import User")).startswith("`acme` can't be read or parsed: ")


def broken_package(tmp_path: Path, package: str, imports: str = "from acme.sub.rows import User") -> tuple[str, str]:
    files = {"acme/__init__.py": "", "acme/sub/__init__.py": "", "acme/sub/rows.py": row()}
    tree(tmp_path / "vendor", files)
    init = tmp_path / "vendor" / package.replace(".", "/") / "__init__.py"
    expected = f"`{package}` can't be read or parsed: {(init.parent.resolve() / init.name).as_posix()}"
    return imports, expected


@pytest.mark.parametrize("package", ["acme", "acme.sub"])
@pytest.mark.parametrize("imports", ["from acme.sub.rows import User", "from acme.sub import rows"])
def test_a_parent_package_that_does_not_parse_is_reported(tmp_path: Path, package: str, imports: str) -> None:
    imports, expected = broken_package(tmp_path, package, imports)
    (tmp_path / "vendor" / package.replace(".", "/") / "__init__.py").write_text("def (:\n", encoding="utf-8")
    name = "rows.User" if imports.endswith("rows") else "User"
    assert failure(resolve(tmp_path, imports, name)) == expected


@pytest.mark.parametrize("package", ["acme", "acme.sub"])
def test_a_parent_package_that_is_a_broken_symlink_is_reported(tmp_path: Path, package: str) -> None:
    imports, expected = broken_package(tmp_path, package)
    init = tmp_path / "vendor" / package.replace(".", "/") / "__init__.py"
    init.unlink()
    symlink(init, init.with_name("gone.py"))
    assert failure(resolve(tmp_path, imports)) == expected


@pytest.mark.parametrize("package", ["acme", "acme.sub"])
def test_a_parent_package_that_is_unreadable_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    imports, expected = broken_package(tmp_path, package)
    broken = (tmp_path / "vendor" / package.replace(".", "/") / "__init__.py").resolve()
    original = type(tmp_path).read_bytes

    def read_bytes(path: Path) -> bytes:
        if path == broken:
            raise PermissionError(13, "Permission denied")
        return original(path)

    monkeypatch.setattr(type(tmp_path), "read_bytes", read_bytes)
    assert failure(resolve(tmp_path, imports)) == expected


def test_a_missing_submodule_is_reported(tmp_path: Path) -> None:
    tree(tmp_path / "vendor", {"acme/__init__.py": "from .gone import User\n"})
    resolution = resolve(tmp_path, "from acme import User")
    root = (tmp_path / "vendor").resolve().as_posix()
    assert failure(resolution) == f"`acme.gone` has no source file under the resolution root {root}"


@pytest.mark.parametrize(
    "files",
    [
        {"acme/__init__.py": "from ..other import User\n", "other.py": row()},
        {"acme.py": "from . import User\n"},
    ],
)
def test_a_relative_import_stays_inside_its_package(tmp_path: Path, files: dict[str, str]) -> None:
    tree(tmp_path / "vendor", files)
    message = failure(resolve(tmp_path, "from acme import User"))
    assert message == "a relative import goes beyond the top-level package `acme`"


def test_a_symlink_inside_the_root_is_followed(tmp_path: Path) -> None:
    tree(tmp_path / "vendor", {"real/__init__.py": row()})
    symlink(tmp_path / "vendor" / "acme", tmp_path / "vendor" / "real")
    assert fields(resolve(tmp_path, "from acme import User")) == {"id": "int"}


@pytest.mark.parametrize(
    ("link", "target"),
    [("acme.py", "outside/__init__.py"), ("acme", "outside"), ("acme/__init__.py", "outside/__init__.py")],
)
def test_a_symlink_that_leaves_the_root_is_rejected(tmp_path: Path, link: str, target: str) -> None:
    tree(tmp_path, {"outside/__init__.py": row()})
    (tmp_path / "vendor").mkdir()
    symlink(tmp_path / "vendor" / link, tmp_path / target)
    assert "is a symlink that leaves the resolution root" in failure(resolve(tmp_path, "from acme import User"))


def test_a_broken_symlink_is_reported(tmp_path: Path) -> None:
    (tmp_path / "vendor").mkdir()
    symlink(tmp_path / "vendor" / "acme.py", tmp_path / "vendor" / "gone.py")
    assert failure(resolve(tmp_path, "from acme import User")).startswith("`acme` can't be read or parsed")


def test_cycles_are_rejected(tmp_path: Path) -> None:
    tree(tmp_path / "vendor", {"a.py": "from b import User\n", "b.py": "from a import User\n"})
    assert failure(resolve(tmp_path, "from a import User")) == "`User` is defined in terms of itself"


def test_inheritance_cycles_are_rejected(tmp_path: Path) -> None:
    body = "from dataclasses import dataclass\nfrom {0} import {1}\n@dataclass\nclass {2}({1}):\n    x: int\n"
    tree(tmp_path / "vendor", {"a.py": body.format("b", "Other", "User"), "b.py": body.format("a", "User", "Other")})
    assert failure(resolve(tmp_path, "from a import User")) == "`User` inherits from itself"


@pytest.mark.parametrize(("hops", "resolved"), [(MAX_HOPS - 2, True), (MAX_HOPS - 1, False)])
def test_the_hop_limit_applies_across_re_exports(tmp_path: Path, hops: int, *, resolved: bool) -> None:
    files = {f"m{index}.py": f"from m{index + 1} import User\n" for index in range(hops)}
    tree(tmp_path / "vendor", {**files, f"m{hops}.py": row()})
    resolution = resolve(tmp_path, "from m0 import User")
    if resolved:
        assert fields(resolution) == {"id": "int"}
    else:
        assert failure(resolution) == f"`User` is more than {MAX_HOPS} hops from its definition"


def test_a_boundary_keeps_resolution_roots_inside_it(tmp_path: Path) -> None:
    tree(tmp_path / "outside", {"acme.py": row()})
    project = tmp_path / "project"
    project.mkdir()
    resolution = resolve(project, "from acme import User", roots=("../outside",), boundary=project.resolve())
    assert failure(resolution) == "`acme.User` is defined outside the project"


@pytest.mark.parametrize(
    ("include", "reported"),
    [
        ('["."]', ["vendor/queries.py"]),
        ('["app.py"]', []),
        ('["app.py", "vendor"]', ["vendor/queries.py"]),
    ],
)
def test_a_resolution_root_never_adds_files_to_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    include: str,
    reported: list[str],
) -> None:
    broken = 'from rowx import query_unchecked\nquery_unchecked[Missing](t"x")\n'
    tree(
        tmp_path,
        {
            "app.py": 'from rowx import query_unchecked\nfrom acme import User\nquery_unchecked[User](t"x")\n',
            f"{SITE_PACKAGES}/acme/__init__.py": row(),
            f"{SITE_PACKAGES}/acme/queries.py": broken,
            "vendor/queries.py": broken,
        },
    )
    monkeypatch.chdir(tmp_path)
    without = f"[tool.rowx]\ninclude = {include}\n"
    (tmp_path / "pyproject.toml").write_text(without, encoding="utf-8")
    selected = discover_files(load_config(tmp_path), tmp_path, use_git=False)
    (tmp_path / "pyproject.toml").write_text(
        f'{without}resolution_roots = ["{SITE_PACKAGES}", "vendor"]\n', encoding="utf-8"
    )
    assert discover_files(load_config(tmp_path), tmp_path, use_git=False) == selected
    assert main(["check"]) == (1 if reported else 0)
    out = capsys.readouterr().out
    assert "acme/queries.py" not in out
    # `vendor` is a root inside what `include` selects, and is checked just the same
    assert [path for path in ("vendor/queries.py",) if f"--> {path}" in out] == reported
    # the row type that `app.py` takes from the root resolved
    assert "--> app.py" not in out


@pytest.mark.parametrize("entry", ["missing", SITE_PACKAGES])
def test_check_refuses_a_resolution_root_that_is_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    tree(tmp_path, {"pyproject.toml": f'[tool.rowx]\nresolution_roots = ["{entry}"]\n'})
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 2
    error = capsys.readouterr().err
    assert f"{entry}' is not a readable directory" in error
    assert "internal error" not in error


def test_an_unusable_resolution_root_is_skipped_by_resolution(tmp_path: Path) -> None:
    resolution = resolve(tmp_path, "from acme import User", roots=("missing",))
    assert failure(resolution) == "`acme.User` is defined outside the project"


@pytest.mark.parametrize(
    ("rules", "flags", "status", "shown"),
    [
        ("", [], 1, "warning[source-shadow]"),
        ("", ["--exit-zero-on-warning"], 0, "warning[source-shadow]"),
        ('[tool.rowx.rules]\nsource-shadow = "error"\n', ["--exit-zero-on-warning"], 1, "error[source-shadow]"),
        ('[tool.rowx.rules]\nsource-shadow = "ignore"\n', [], 0, ""),
    ],
)
def test_source_shadow_severity(  # ruff: ignore[too-many-parameters, too-many-positional-parameters]
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rules: str,
    flags: list[str],
    status: int,
    shown: str,
) -> None:
    tree(
        tmp_path,
        {
            "pyproject.toml": f'[tool.rowx]\nresolution_roots = ["one", "two"]\n{rules}',
            "queries.py": 'from rowx import query_unchecked\nfrom acme import User\nquery_unchecked[User](t"x")\n',
            "one/acme.py": row(),
            "two/acme.py": row(),
        },
    )
    monkeypatch.chdir(tmp_path)
    assert main(["check", "queries.py", *flags]) == status
    out = capsys.readouterr().out
    assert (shown in out) if shown else ("source-shadow" not in out)
    if shown:
        assert "selected source defined at one/acme.py" in out
        assert "shadowed source defined at two/acme.py" in out
