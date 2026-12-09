from typing import TYPE_CHECKING

import pytest

from rowx.check.config import Config
from rowx.check.discover import discover_file
from rowx.check.resolve import ModuleGraph, Resolution, resolve_row_type, roots_for

if TYPE_CHECKING:
    from collections.abc import Callable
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
def test_attrs_allows_default_calls_on_unrelated_local_objects(tmp_path: Path, body: str) -> None:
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
    ("declaration", "message"),
    [
        ("@attrs.define(field_transformer=transform)\nclass Row:\n    value: int", "`field_transformer` option"),
        ("@attrs.define(init=dynamic)\nclass Row:\n    value: int", "`init` option"),
        ("@attrs.define(kw_only=dynamic)\nclass Row:\n    value: int", "`kw_only` option"),
        ("@attrs.define(**options)\nclass Row:\n    value: int", "takes `**` arguments"),
        ("@attrs.define(collect_by_mro=False)\nclass Row:\n    value: int", "`collect_by_mro` option"),
        ("@attrs.define\nclass Row:\n    value: int = attrs.field(init=dynamic)", "init isn't a literal boolean"),
        ("@attrs.define\nclass Row:\n    value: int = attrs.field(alias=dynamic)", "dynamic alias"),
        (
            "@attrs.define\nclass Row:\n    a: int = attrs.field(alias='same')\n    b: int = attrs.field(alias='same')",
            "invalid or duplicate constructor names",
        ),
        ("@attrs.define\nclass Row:\n    value: int = attrs.field(default=dynamic)", "dynamic default"),
        (
            "maybe_factory = int if dynamic else None\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=maybe_factory)",
            "indeterminate factory",
        ),
        (
            "def erase(fn): return None\n@erase\ndef make(): return 1\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=make)",
            "indeterminate factory",
        ),
        (
            "@attrs.define\nclass Row:\n    value: int\n    hidden = attrs.field(init=False, default=1)",
            "collection fallback",
        ),
        (
            "@attrs.define\nclass Base:\n    hidden = attrs.field()\n@attrs.define\nclass Row(Base):\n    value: int",
            "unannotated attrs field",
        ),
        (
            "def convert(value): return value\n@attrs.define\nclass Row:\n    value: int = attrs.field(converter=convert)",
            "unsupported converter signature",
        ),
        (
            "def erase(cls): return None\n@erase\nclass Factory: pass\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=Factory)",
            "indeterminate factory",
        ),
        (
            "class Meta(type):\n    def __new__(meta, name, bases, namespace): return None\nclass Factory(metaclass=Meta): pass\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=Factory)",
            "indeterminate factory",
        ),
        (
            "class Meta(type): pass\nclass Base(metaclass=Meta): pass\nclass Factory(Base): pass\n@attrs.define\nclass Row:\n    value: int = attrs.field(factory=Factory)",
            "indeterminate factory",
        ),
        (
            "import attr\n@attrs.define\nclass Row:\n    value: int = attr.ib()\n    hidden = attr.attrib()",
            "unannotated attrs field",
        ),
        (
            "@attrs.define\nclass Row:\n    value: int = attrs.field()\n    hidden = make_field()",
            "untraceable attrs collection declaration",
        ),
        (
            "spec = attrs.field()\n@attrs.define\nclass Row:\n    value: int = attrs.field()\n    hidden = spec",
            "uses a shared attrs field",
        ),
        (
            "import attr\nfield_alias = attr.ib\n@attrs.define\nclass Base:\n    hidden = field_alias()\n@attrs.define\nclass Row(Base):\n    value: int",
            "unannotated attrs field",
        ),
        (
            "import attr\n@attrs.define\nclass Row:\n    value: int\n    hidden = attr.ib(init=False)",
            "collection fallback",
        ),
        (
            "@attrs.define\nclass Row:\n    value: int\n    def __init__(self, value): self.value = value",
            "custom constructor",
        ),
    ],
)
def test_attrs_rejects_dynamic_or_unsupported_declarations(tmp_path: Path, declaration: str, message: str) -> None:
    path = tmp_path / "case.py"
    path.write_text(f'import attrs\n{declaration}\nfrom rowx import query\nquery[Row](t"select 1")\n')
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.diagnostic is not None
    assert result.diagnostic.rule == "invalid-row-type"
    assert message in result.diagnostic.message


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
    assert "inherits ambiguous attrs field `value`" in result.diagnostic.message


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
        "from contextlib import nullcontext\nfrom typing import ClassVar\nimport builtins\nimport sys\nimport inspect\n"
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
        "builtins.exec('1')",
        "builtins.eval('1')",
        "builtins.vars()",
        "builtins.locals()",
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
        "unused: ClassVar[object] = compile('1', '', 'eval')",
        "unused: ClassVar[object] = __import__('os')",
    ],
)
def test_attrs_allows_reflection_outside_the_namespace_or_in_method_bodies(tmp_path: Path, body: str) -> None:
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


def test_attrs_hook_on_undeclared_name_is_untraceable(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "@attrs.define\nclass Row:\n    id: int\n    @missing.default\n    def make(self): return 1",
    )
    assert result.diagnostic is not None
    assert "untraceable attrs default" in result.diagnostic.message


def test_attrs_rejects_unannotated_redeclaration_of_a_field(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, _field_class("x = attrs.field()"))
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "rebound or shadowed in the class body" in result.diagnostic.message


@pytest.mark.parametrize(
    "declaration",
    [
        "x: int = attrs.field(default=1)\n    @x.default\n    def make(self): return 2",
        "x: int = attrs.field(factory=int)\n    @x.default\n    def make(self): return 2",
        "x: int = attrs.field()\n    @x.default\n    def one(self): return 1\n    @x.default\n    def two(self): return 2",
    ],
)
def test_attrs_rejects_two_defaults_on_one_field(tmp_path: Path, declaration: str) -> None:
    result = _resolve_attrs(tmp_path, f"@attrs.define\nclass Row:\n    {declaration}")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "has more than one default" in result.diagnostic.message


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ("@Row.x.default", "untraceable attrs default"),
        ("@x.a.default", "may only be referenced by its declaration"),
        ("@missing.default", "untraceable attrs default"),
        ("@missing.validator", "untraceable attrs default"),
    ],
)
def test_attrs_rejects_hook_receivers_that_are_not_declared_fields(
    tmp_path: Path, declaration: str, message: str
) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"@attrs.define\nclass Row:\n    x: int = attrs.field()\n    {declaration}\n    def make(self): return 1",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert message in result.diagnostic.message


def test_attrs_rejects_slots_assignment(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, "@attrs.define(slots=False)\nclass Row:\n    __slots__ = ()\n    x: int")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "`__slots__`" in result.diagnostic.message


@pytest.mark.parametrize(
    "make", [lambda n: "(" * n + "int" + ")" * n, lambda n: "list[" * n + "int" + "]" * n, lambda n: "-" * n + "1"]
)
def test_attrs_deep_quoted_annotation_is_a_diagnostic(tmp_path: Path, make: Callable[[int], str]) -> None:
    result = _resolve_attrs(tmp_path, f"@attrs.define\nclass Row:\n    x: {make(20000)!r}")
    assert result.row_type is None
    assert result.diagnostic is not None


@pytest.mark.parametrize(
    "body",
    ["y = x", "f = lambda a=x: a"],
)
def test_attrs_unannotated_reference_reports_the_field_message(tmp_path: Path, body: str) -> None:
    result = _resolve_attrs(tmp_path, f"@attrs.define\nclass Row:\n    x: int = attrs.field()\n    {body}")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "may only be referenced by its declaration" in result.diagnostic.message


@pytest.mark.parametrize(
    "annotation",
    [
        "Literal['date']",
        "Annotated[int, 'date']",
        "Annotated[int, 'date', date]",
        "'_Row__date'",
        "Annotated['int', 'date']",
    ],
)
def test_attrs_annotation_strings_that_are_not_types_are_ignored(tmp_path: Path, annotation: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        "from typing import Annotated, Literal\nfrom datetime import date\n"
        f"@attrs.define\nclass Row:\n    date: int = attrs.field()\n    other: {annotation}",
    )
    assert "named in an annotation" not in (result.diagnostic.message if result.diagnostic else "")


def test_attrs_quoted_private_name_is_not_mangled(tmp_path: Path) -> None:
    accepted = _resolve_attrs(tmp_path, "@attrs.define\nclass Row:\n    __x: int = attrs.field()\n    other: '__x'")
    assert "named in an annotation" not in (accepted.diagnostic.message if accepted.diagnostic else "")
    rejected = _resolve_attrs(tmp_path, "@attrs.define\nclass Row:\n    __x: int = attrs.field()\n    other: '_Row__x'")
    assert rejected.diagnostic is not None
    assert "named in an annotation" in rejected.diagnostic.message


@pytest.mark.parametrize(
    "declaration",
    [
        "x: int\n    @x.default\n    def make(self): return 42",
        "x: int = 1\n    @x.default\n    def make(self): return 42",
        "x: int\n    @x.validator\n    def check(self, attribute, value): pass",
    ],
)
def test_attrs_rejects_hook_on_a_field_without_a_direct_field_call(tmp_path: Path, declaration: str) -> None:
    result = _resolve_attrs(tmp_path, f"x = attrs.field()\n@attrs.define\nclass Row:\n    {declaration}")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "needs a direct `attrs.field(...)`" in result.diagnostic.message


@pytest.mark.parametrize(
    "field",
    [
        "x: str = attrs.field(converter=convert)",
        "x: str = attrs.field(validator=convert)",
        "x: str = attrs.field(factory=convert)",
        "x: str = attrs.field(default=attrs.Factory(convert))",
        "x: str = convert",
    ],
)
def test_attrs_rejects_class_local_names_shadowing_module_names(tmp_path: Path, field: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        "def convert(v: int | None) -> str: return str(v)\n"
        f"@attrs.define\nclass Row:\n    @staticmethod\n    def convert(v: str) -> str: return v\n    {field}",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "class-local name `convert`" in result.diagnostic.message


@pytest.mark.parametrize(
    "setup",
    [
        "type T = str",
        "T = str",
        "from builtins import str as T",
        "class T: pass",
        "def T(): pass",
    ],
)
@pytest.mark.parametrize("annotation", ["T", "'T'", "list[T]"])
def test_attrs_rejects_annotations_naming_class_local_bindings(tmp_path: Path, setup: str, annotation: str) -> None:
    result = _resolve_attrs(
        tmp_path, f"type T = int | None\n@attrs.define\nclass Row:\n    {setup}\n    x: {annotation}"
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "which the class body binds" in result.diagnostic.message


def test_attrs_rejects_annotation_naming_a_binding_made_after_it(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, "type T = int | None\n@attrs.define\nclass Row:\n    x: T\n    type T = str")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "which the class body binds" in result.diagnostic.message


def test_attrs_resolves_module_alias_when_the_class_does_not_rebind_it(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, "type T = int | None\n@attrs.define\nclass Row:\n    x: T")
    assert result.diagnostic is None
    assert result.row_type is not None
    assert result.row_type.fields[0].elem.nullable


@pytest.mark.parametrize(
    ("imports", "annotation"),
    [
        ("from typing import Annotated as A", "A[int, 'date']"),
        ("from typing_extensions import Annotated", "Annotated[int, 'date']"),
        ("import typing", "typing.Annotated[int, 'date']"),
        ("import typing as t", "t.Annotated[int, 'date']"),
        ("from typing import Literal as L", "L['date']"),
        ("from typing_extensions import Literal", "Literal['date']"),
        ("import typing", "typing.Literal['date']"),
    ],
)
def test_attrs_annotation_metadata_strings_are_ignored_behind_aliases(
    tmp_path: Path, imports: str, annotation: str
) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"{imports}\n@attrs.define\nclass Row:\n    date: int = attrs.field()\n    other: {annotation}",
    )
    assert "named in an annotation" not in (result.diagnostic.message if result.diagnostic else "")


def test_attrs_rejects_field_reference_in_annotated_metadata(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "from typing import Annotated\n@attrs.define\nclass Row:\n    a: int = attrs.field()\n"
        "    b: Annotated[int, a.default(lambda s: 1)] = 0",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "may only be referenced by its declaration" in result.diagnostic.message


def test_attrs_rejects_reflection_in_annotated_metadata(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "from typing import Annotated\n@attrs.define\nclass Row:\n    a: Annotated[int, locals()]",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "reflects on its class namespace" in result.diagnostic.message


def test_attrs_allows_plain_annotated_metadata(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path, "from typing import Annotated\n@attrs.define\nclass Row:\n    a: Annotated[int, 'sql column', 3]"
    )
    assert result.diagnostic is None


@pytest.mark.parametrize(
    "value",
    ["F", "attrs.field(default=F)", "K.V", "math.pi"],
)
def test_attrs_still_rejects_defaults_that_may_be_a_factory_or_unknown(tmp_path: Path, value: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"import math\nF = attrs.Factory(list)\nclass K:\n    V = 1\n@attrs.define\nclass Row:\n    x: int = {value}",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "dynamic default" in result.diagnostic.message


@pytest.mark.parametrize("base", ["enum.Enum", "enum.IntEnum", "enum.StrEnum", "Base"])
def test_attrs_accepts_enum_member_defaults(tmp_path: Path, base: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"import enum\nclass Base(enum.Enum): pass\nclass Color({base}):\n    RED = 1\n"
        "@attrs.define\nclass Row:\n    x: int = Color.RED",
    )
    assert result.diagnostic is None
    assert result.row_type is not None
    assert not result.row_type.fields[0].required


def test_attrs_default_from_another_module_constant(tmp_path: Path) -> None:
    (tmp_path / "limits.py").write_text("LIMIT = 5\n")
    result = _resolve_attrs(tmp_path, "from limits import LIMIT\n@attrs.define\nclass Row:\n    x: int = LIMIT")
    assert result.diagnostic is None
    assert result.row_type is not None
    assert not result.row_type.fields[0].required


@pytest.mark.parametrize("name", ["__T", "_Row__T"])
def test_attrs_mangled_class_local_annotation_name_is_rejected(tmp_path: Path, name: str) -> None:
    # `__T` in the class body is stored as `_Row__T`, which a quoted `'_Row__T'` also reaches
    annotation = "__T" if name == "__T" else "'_Row__T'"
    result = _resolve_attrs(
        tmp_path, f"__T = int | None\n@attrs.define\nclass Row:\n    type __T = str\n    x: {annotation}"
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "which the class body binds" in result.diagnostic.message or "private name" in result.diagnostic.message


def test_attrs_mangled_class_local_name_in_field_option_is_rejected(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "def _Row__convert(v: int | None) -> str: return str(v)\n"
        "@attrs.define\nclass Row:\n    @staticmethod\n    def __convert(v: str) -> str: return v\n"
        "    x: str = attrs.field(converter=_Row__convert)",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "class-local name" in result.diagnostic.message


@pytest.mark.parametrize(
    "annotation", ["'Annotated[int, a.default(lambda s: 42)]'", "list['Annotated[int, locals()]']"]
)
def test_attrs_rejects_references_in_quoted_annotated_metadata(tmp_path: Path, annotation: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"from typing import Annotated\n@attrs.define\nclass Row:\n    a: int = attrs.field()\n    b: {annotation} = 0",
    )
    assert result.row_type is None
    assert result.diagnostic is not None


def test_attrs_rejects_references_in_annotated_metadata_under_future_annotations(tmp_path: Path) -> None:
    path = tmp_path / "case.py"
    path.write_text(
        "from __future__ import annotations\nimport attrs\nfrom typing import Annotated\nfrom rowx import query\n"
        "@attrs.define\nclass Row:\n    a: int = attrs.field()\n    b: Annotated[int, a.default(lambda s: 42)] = 0\n"
        'query[Row](t"select 1")\n'
    )
    [call] = discover_file(path).calls
    result = resolve_row_type(ModuleGraph(), call, (tmp_path,))
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "may only be referenced by its declaration" in result.diagnostic.message


@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("UNSET = enum.nonmember(attrs.NOTHING)", "UNSET"),
        ("UNSET = enum.member(1)", "UNSET"),
        ("def UNSET(self): pass", "UNSET"),
        ("class UNSET: pass", "UNSET"),
        ("UNSET = 1\n    UNSET = 2", "UNSET"),
        ("UNSET = compute()", "UNSET"),
        ("_ignore_ = ['UNSET']\n    UNSET = 1", "UNSET"),
        ("_UNSET = 1", "_UNSET"),
        ("__UNSET = 1", "__UNSET"),
        ("_UNSET_ = 1", "_UNSET_"),
    ],
)
def test_attrs_rejects_enum_names_that_are_not_plain_members(tmp_path: Path, body: str, name: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"import enum\ndef compute(): return 1\nclass D(enum.Enum):\n    {body}\n"
        f"@attrs.define\nclass Row:\n    x: int = D.{name}",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "dynamic default" in result.diagnostic.message


def test_attrs_rejects_private_global_in_a_field_option(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "def __convert(v: int | None) -> str: return str(v)\n"
        "def _Row__convert(v: str) -> str: return v\n"
        "@attrs.define\nclass Row:\n    x: str = attrs.field(converter=__convert)",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "private name `__convert`" in result.diagnostic.message


def test_attrs_rejects_classvar_redeclaring_an_inherited_field(tmp_path: Path) -> None:
    result = _resolve_attrs(
        tmp_path,
        "from typing import ClassVar\n@attrs.define\nclass Base:\n    x: int\n"
        "@attrs.define\nclass Row(Base):\n    x: ClassVar[int] = 1\n    y: int = 2",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "as a `ClassVar`" in result.diagnostic.message


def test_attrs_rejects_private_global_in_an_unquoted_annotation(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, "__T = int | None\n_Row__T = str\n@attrs.define\nclass Row:\n    x: __T")
    assert result.row_type is None
    assert result.diagnostic is not None
    assert "private name `__T`" in result.diagnostic.message


def test_attrs_quoted_private_annotation_name_is_not_mangled(tmp_path: Path) -> None:
    result = _resolve_attrs(tmp_path, "__T = int | None\n@attrs.define\nclass Row:\n    x: '__T'")
    assert "private name" not in (result.diagnostic.message if result.diagnostic else "")


@pytest.mark.parametrize(
    "annotation",
    [
        "'Annotated[int, tuple([a.default(lambda s: 1) for _ in (1,)])]'",
        "Annotated[int, tuple([a.default(lambda s: 1) for _ in (1,)])]",
        "'Annotated[int, [locals() for _ in (1,)]]'",
        "Annotated[int, (lambda: a)]",
    ],
)
def test_attrs_scans_comprehensions_and_lambdas_in_annotated_metadata(tmp_path: Path, annotation: str) -> None:
    result = _resolve_attrs(
        tmp_path,
        f"from typing import Annotated\n@attrs.define\nclass Row:\n    a: int = attrs.field()\n    b: {annotation} = 0",
    )
    assert result.row_type is None
    assert result.diagnostic is not None
