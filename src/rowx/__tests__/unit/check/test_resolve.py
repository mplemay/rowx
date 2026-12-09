from typing import TYPE_CHECKING

import pytest

from rowx.check.config import Config
from rowx.check.discover import discover_file
from rowx.check.resolve import ModuleGraph, Resolution, resolve_row_type, roots_for

if TYPE_CHECKING:
    from pathlib import Path


def test_glob_include_uses_literal_prefix_for_roots(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    path = src / "queries.py"
    path.write_text("", encoding="utf-8")
    assert roots_for(Config(root=tmp_path, include=("src/**/*.py",)), path) == (src,)
    assert roots_for(Config(root=tmp_path, include=("**/*.py",)), path) == (tmp_path,)
    assert roots_for(Config(root=tmp_path, include=("src/queries.py",)), path) == (src,)


@pytest.mark.parametrize(
    "body",
    [
        "for alias in (attrs.field(validator=lambda s, a, v: value),):\n        alias.default(lambda self: 1)",
        "match attrs.field():\n        case alias:\n            alias.default(lambda self: 1)",
        "match attr.field():\n        case alias:\n            alias.default(lambda self: 1)",
        "def later():\n        (alias := (other := value))\n        alias.default(lambda self: 1)",
    ],
)
def test_attrs_binding_paths_allow_fresh_and_deferred(tmp_path: Path, body: str) -> None:
    path = tmp_path / "case.py"
    cleanup = "" if body.startswith("def later") else "    del alias\n"
    path.write_text(
        "import attr\nimport attrs\nfrom contextlib import nullcontext\nfrom rowx import query\n"
        f"@attrs.define\nclass Row:\n    value: int = attrs.field()\n    {body}\n{cleanup}"
        'query[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is None
    assert result.row_type is not None


@pytest.mark.parametrize(
    "declaration",
    [
        "@attrs.define(field_transformer=transform)\nclass Row:\n    value: int",
        "@attrs.define(init=dynamic)\nclass Row:\n    value: int",
        "@attrs.define(kw_only=dynamic)\nclass Row:\n    value: int",
        "@attrs.define(**options)\nclass Row:\n    value: int",
        "@attrs.define(collect_by_mro=False)\nclass Row:\n    value: int",
        "@attrs.define\nclass Row:\n    value: int = attrs.field(init=dynamic)",
        "@attrs.define\nclass Row:\n    value: int = attrs.field(alias=dynamic)",
        "@attrs.define\nclass Row:\n    a: int = attrs.field(alias='same')\n    b: int = attrs.field(alias='same')",
        "@attrs.define\nclass Row:\n    value: int = attrs.field(default=dynamic)",
        "maybe_factory = int if dynamic else None\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=maybe_factory)",
        "def erase(fn): return None\n@erase\ndef make(): return 1\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=make)",
        "@attrs.define\nclass Row:\n    value: int\n    hidden = attrs.field(init=False, default=1)",
        "@attrs.define\nclass Base:\n    hidden = attrs.field()\n@attrs.define\nclass Row(Base):\n    value: int",
        "def convert(value): return value\n@attrs.define\nclass Row:\n    value: int = attrs.field(converter=convert)",
        "def erase(cls): return None\n@erase\nclass Factory: pass\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=Factory)",
        "class Meta(type):\n    def __new__(meta, name, bases, namespace): return None\nclass Factory(metaclass=Meta): pass\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=Factory)",
        "class Meta(type): pass\nclass Base(metaclass=Meta): pass\nclass Factory(Base): pass\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=Factory)",
        "import attr\n@attrs.define\nclass Row:\n    value: int = attr.ib()\n    hidden = attr.attrib()",
        "@attrs.define\nclass Row:\n    value: int = attrs.field()\n    hidden = make_field()",
        "spec = attrs.field()\n@attrs.define\nclass Row:\n    value: int = attrs.field()\n    hidden = spec",
        "import attr\nfield_alias = attr.ib\n@attrs.define\nclass Base:\n    hidden = field_alias()\n@attrs.define\nclass Row(Base):\n    value: int",
        "import attr\n@attrs.define\nclass Row:\n    value: int\n    hidden = attr.ib(init=False)",
        "@attrs.define\nclass Row:\n    value: int\n    def __init__(self, value): self.value = value",
    ],
)
def test_attrs_rejects_dynamic_or_unsupported_declarations(tmp_path: Path, declaration: str) -> None:
    path = tmp_path / "case.py"
    path.write_text(f'import attrs\n{declaration}\nfrom rowx import query\nquery[Row](t"select 1")\n')
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"


@pytest.mark.parametrize("reference", ["converters.convert", "convert", "alias"])
def test_attrs_resolves_imported_converter_without_executing_source(tmp_path: Path, reference: str) -> None:
    (tmp_path / "converters.py").write_text(
        'raise RuntimeError("must not execute")\ndef convert(value: int | None) -> str: return str(value)\n'
    )
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nimport converters\nfrom converters import convert\nfrom rowx import query\n"
        "alias = converters.convert\n"
        f"@attrs.define\nclass Row:\n    value: str = attrs.field(converter={reference})\n"
        'query[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is None
    assert result.row_type is not None
    assert result.row_type.fields[0].elem.nullable
    assert result.row_type.fields[0].elem.leaf == "int"


@pytest.mark.parametrize("reference", ["factories.make", "make", "alias", "frozenset", "factories.Factory"])
def test_attrs_resolves_factory_without_executing_source(tmp_path: Path, reference: str) -> None:
    (tmp_path / "factories.py").write_text(
        'raise RuntimeError("must not execute")\ndef make(): return 1\nclass Factory: pass\n'
    )
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nimport factories\nfrom factories import make\nfrom rowx import query\n"
        "alias = factories.make\n"
        f"@attrs.define\nclass Row:\n    value: int = attrs.field(factory={reference})\n"
        'query[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is None
    assert result.row_type is not None
    assert not result.row_type.fields[0].required


@pytest.mark.parametrize("reference", ["factories.Factory", "Factory", "alias"])
def test_attrs_rejects_imported_decorated_factory(tmp_path: Path, reference: str) -> None:
    (tmp_path / "factories.py").write_text("def erase(cls): return None\n@erase\nclass Factory: pass\n")
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nimport factories\nfrom factories import Factory\nfrom rowx import query\n"
        "alias = Factory\n"
        f"@attrs.define\nclass Row:\n    value: int = attrs.field(factory={reference})\n"
        'query[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"


def test_attrs_rejects_ambiguous_inherited_fields(tmp_path: Path) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nfrom rowx import query\n"
        "@attrs.define(slots=False)\nclass Left:\n    value: int\n"
        "@attrs.define(slots=False)\nclass Right:\n    value: int\n"
        "@attrs.define(slots=False)\nclass Row(Left, Right):\n    other: int\n"
        'query[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"


def test_attrs_local_walrus_fresh_shadow_and_deferred(tmp_path: Path) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "import attrs\nfrom rowx import query\n@attrs.define\nclass Row:\n"
        "    value: int = attrs.field()\n    (alias := attrs.field())\n    alias.default(lambda self: 1)\n"
        "    (lambda: (other := value))\n    (value.default(lambda self: 1) for _ in ())\n"
        '    del alias\nquery[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is None
    assert result.row_type is not None
    assert result.row_type.fields[0].required


def _resolve_attrs(tmp_path: Path, source: str) -> Resolution:
    path = tmp_path / "case.py"
    path.write_text(f'import attrs\nfrom rowx import query\n{source}\nquery[Row](t"select 1")\n')
    [call] = discover_file(path).calls
    return resolve_row_type(ModuleGraph(), call, (tmp_path,))


def test_attrs_direct_field_default_hook_is_optional(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "@attrs.define\nclass Row:\n    x: int = attrs.field()\n    @x.default\n    def make(self): return 1",
    )
    assert result.diagnostic is None
    assert result.row_type is not None
    assert not result.row_type.fields[0].required


def test_attrs_direct_field_validator_hook_stays_required(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "@attrs.define\nclass Row:\n    x: int = attrs.field()\n    @x.validator\n    def check(self, attribute, value): pass",
    )
    assert result.diagnostic is None
    assert result.row_type is not None
    assert result.row_type.fields[0].required


def test_attrs_rejects_shared_module_field(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, "spec = attrs.field()\n@attrs.define\nclass Row:\n    x: int = spec")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "shared attrs field" in result.diagnostic.message


def test_attrs_rejects_shared_field_from_another_module(tmp_path: Path) -> None:
    (tmp_path / "fields.py").write_text("import attrs\nspec = attrs.field()\n")
    result = _resolve_attrs(tmp_path, "from fields import spec\n@attrs.define\nclass Row:\n    x: int = spec")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "shared attrs field" in result.diagnostic.message


def test_attrs_rejects_shared_unannotated_field(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "spec = attrs.field(init=False)\n@attrs.define\nclass Row:\n    x: int = attrs.field()\n    hidden = spec",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "shared attrs field" in result.diagnostic.message


@pytest.mark.parametrize(
    "body",
    [
        "def method(self): return x",
        "def method(self, hook=lambda: x): pass",
        "class Inner:\n        value = x",
        "def method(self):\n        x = 1\n        del x\n        return x",
        "class Inner:\n        x = 1",
    ],
)
def test_attrs_allows_field_name_in_other_scopes(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, f"@attrs.define\nclass Row:\n    x: int = attrs.field()\n    {body}")
    assert result.diagnostic is None
    assert result.row_type is not None
    assert result.row_type.fields[0].required


def _field_class(body: str) -> str:
    return (
        "from contextlib import nullcontext\nfrom typing import ClassVar\nimport sys\nimport inspect\n"
        "def make(self): return 1\ndef other(arg): return lambda f: f\n"
        f"@attrs.define\nclass Row:\n    x: int = attrs.field()\n    {body}"
    )


@pytest.mark.parametrize(
    "body",
    [
        "x.default(make)",
        "y: ClassVar[object] = x",
        "items: ClassVar[list] = [x]",
        "(y := x)",
        "z: int = attrs.field(default=x)",
        "if True:\n        @x.default\n        def make(self): return 1",
        "@x.default\n    async def make(self): return 1",
        "@x.validator\n    async def check(self, attribute, value): pass",
        "unused: ClassVar[list] = [i for i in (x,)]",
        "@other(x)\n    def hook(self): pass",
        "@other(x.default(make))\n    def hook(self): pass",
        "def hook(self, arg=x): pass",
        "class Inner(x): pass",
        "@x.default\n    class Maker: pass",
        "for alias in (x,):\n        pass",
        "with nullcontext(x) as alias:\n        pass",
        "match x:\n        case alias:\n            pass",
    ],
)
def test_attrs_rejects_field_references_outside_hooks(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, _field_class(body))
    assert result.row_type is None
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"
    assert "may only be referenced by its declaration" in result.diagnostic.message


@pytest.mark.parametrize(
    "body",
    [
        "x: int = attrs.field()",
        "x += 1",
        "del x",
        "for x in (): pass",
        "@x.default\n    def x(self): return 1",
        "class x: pass",
        "import x",
        "from os import path as x",
        "global x",
        "try:\n        pass\n    except Exception as x:\n        pass",
        "with nullcontext() as x: pass",
        "match 1:\n        case x: pass",
    ],
)
def test_attrs_rejects_field_rebinding(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, _field_class(body))
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "rebound or shadowed in the class body" in result.diagnostic.message


@pytest.mark.parametrize(
    "body",
    [
        "exec('x.default(make)')",
        "eval('1')",
        "locals()['x'].default(make)",
        "vars()['x'].default(make)",
        "compile('1', '', 'eval')",
        "__import__('os')",
        "sys._getframe().f_locals['x'].default(make)",
        "inspect.currentframe()",
        "frame = None\n    frame.f_locals",
    ],
)
def test_attrs_rejects_reflective_class_namespace_access(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, _field_class(body))
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "reflects on its class namespace" in result.diagnostic.message


@pytest.mark.parametrize(
    "body",
    [
        "def method(self): return locals()",
        "def method(self): return exec('1')",
    ],
)
def test_attrs_allows_reflection_inside_method_bodies(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, _field_class(body))
    assert result.diagnostic is None


@pytest.mark.parametrize(
    "body",
    [
        "date: int = attrs.field()\n    other: date",
        "other: date\n    date: int = attrs.field(default=1)",
        "date: date = attrs.field()",
        "date: date = None",
        "date: 'date'",
        "date: int\n    other: 'date'",
        "date: list['date']",
    ],
)
def test_attrs_rejects_annotations_that_resolve_to_a_field(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, f"from datetime import date\n@attrs.define\nclass Row:\n    {body}")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "is named in an annotation" in result.diagnostic.message


def test_attrs_rejects_field_annotation_under_future_annotations(tmp_path: Path) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "from __future__ import annotations\nimport attrs\nfrom datetime import date\nfrom rowx import query\n"
        '@attrs.define\nclass Row:\n    date: date\nquery[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is not None
    assert "is named in an annotation" in result.diagnostic.message


@pytest.mark.parametrize(
    "body", ["date: date", "date: int\n    other: date", "date: date\n    other: date", "uuid: uuid.UUID"]
)
def test_attrs_allows_field_named_after_its_type_without_a_value(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, f"import uuid\nfrom datetime import date\n@attrs.define\nclass Row:\n    {body}")
    assert result.diagnostic is None
    assert result.row_type is not None


@pytest.mark.parametrize(
    "declaration",
    [
        "x: int = attrs.field(init=False)\n    @x.default\n    def make(self): return 1",
        "x: int = attrs.field(init=False)\n    @x.validator\n    def check(self, attribute, value): pass",
    ],
)
def test_attrs_hook_on_init_false_field_is_ignored(tmp_path: Path, declaration: str) -> None:
    result = _resolve_attrs(tmp_path, f"@attrs.define\nclass Row:\n    id: int\n    {declaration}")
    assert result.diagnostic is None
    assert result.row_type is not None
    assert [field.key for field in result.row_type.fields] == ["id"]


def test_attrs_hook_on_unannotated_init_false_field_is_ignored(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "@attrs.define\nclass Row:\n    z = attrs.field(init=False)\n    @z.default\n    def make(self): return 1",
    )
    assert result.diagnostic is None or "untraceable" not in result.diagnostic.message


def test_attrs_hook_on_undeclared_name_is_untraceable(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "@attrs.define\nclass Row:\n    id: int\n    @missing.default\n    def make(self): return 1",
    )
    assert result.diagnostic is not None


def test_attrs_rejects_unannotated_redeclaration_of_a_field(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, _field_class("x = attrs.field()"))
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "unannotated attrs field" in result.diagnostic.message
