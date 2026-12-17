"""Package-controlled public APIs take one request or configuration object.

The check parses the source with `ast`, so it never imports optional extras.
The public API is:

- every function and class defined at the top level of a public module (one
  whose dotted path has no ``_``-prefixed part) whose name has no leading
  ``_``, whether or not it is in ``__all__``;
- every name a public module's ``__all__`` re-exports from a private module;
- the ``__init__`` and public instance, class and static methods of those
  classes.

A callable violates the convention when it takes more than one parameter
(``self`` and ``cls`` aside), or when its single parameter is a scalar such as
``str``, ``Optional[str]``, ``Annotated[str, ...]`` or ``datetime.datetime``
where a request object belongs. A union with any scalar member also violates
the convention unless that specific call form is deprecated.

Structural exemptions follow contracts the package does not control:

- ``on_*`` methods of classes deriving from a LangChain ``*CallbackHandler``,
  whose signatures LangChain fixes.
- Constructors of exception classes, which follow ``Exception``.

The ``legacy`` and ``legacy_options`` catch-alls are ignored only in the
callables listed in `COMPATIBILITY_SHIMS`; anywhere else they count like any
other parameter. Every other exemption is listed in `EXEMPTIONS` with its kind
and reason. The tests below verify each entry still matches a violation and,
where its kind allows, that its justification holds.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from feedback_manager._compat import REMOVAL_VERSION

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "feedback_manager"
PACKAGE = "feedback_manager"

SCALARS = frozenset({"str", "int", "float", "bool", "bytes", "UUID", "datetime", "timedelta"})
"""Type names that make a sole parameter a scalar rather than an object."""

SCALAR_MODULES = frozenset({"builtins", "uuid", "datetime"})
"""Modules whose qualified scalar names, such as ``uuid.UUID``, are recognized."""

CATCH_ALLS = frozenset({"legacy", "legacy_options"})
"""Catch-all parameters that only a listed compatibility shim may take."""

DEPRECATION_CALLS = frozenset({"deprecated", "resolve_config"})
"""The `feedback_manager._compat` helpers that warn about a deprecated call form."""

COMPATIBILITY_SHIMS: dict[str, str] = {
    "api.manager.FeedbackManager.__init__": (
        f"collects the 0.3 keyword constructor; removed in {REMOVAL_VERSION}"
    ),
    "routing.default_router.DefaultFeedbackRouter.__init__": (
        f"collects the 0.3 `rules, default_handlers=` form; removed in {REMOVAL_VERSION}"
    ),
    "observability.otel.OpenTelemetryObservabilitySink.__init__": (
        f"collects the 0.3 keyword constructor; removed in {REMOVAL_VERSION}"
    ),
    "integrations.provenance.agxai.create_agxai_runtime": (
        f"collects the 0.3 keyword factory form; removed in {REMOVAL_VERSION}"
    ),
    "integrations.provenance.agxai.AgxaiProvenanceProvider.__init__": (
        f"collects the 0.3 `runtime` and `store=` forms; removed in {REMOVAL_VERSION}"
    ),
    "policies.failure.FailurePolicy.run_stage": (
        f"collects the 0.3 `stage, operation, ...` form; removed in {REMOVAL_VERSION}"
    ),
    "integrations.tools.capture_tool_feedback": (
        f"collects the 0.3 `manager, **options` form; removed in {REMOVAL_VERSION}"
    ),
    "integrations.frameworks.langchain.tools.capture_tool_feedback": (
        f"collects the 0.3 `manager, **options` form; removed in {REMOVAL_VERSION}"
    ),
    "integrations.frameworks.langchain.context.execution_context_from_config": (
        f"collects the 0.3 keyword overrides; removed in {REMOVAL_VERSION}"
    ),
}


class Kind(StrEnum):
    """Why a callable may break the convention."""

    DEPRECATED = "deprecated"
    """A 0.3 call form kept until the removal version; it must warn."""
    DOMAIN = "domain"
    """A pure helper whose arguments are the domain values themselves."""
    WRAPPER = "wrapper"
    """Built by the package from a validated request; users never construct it."""
    LEAF = "leaf"
    """A small component configured by one scalar option that has a default."""


@dataclass(frozen=True, slots=True)
class Exemption:
    kind: Kind
    reason: str


EXEMPTIONS: dict[str, Exemption] = {
    "api.manager.FeedbackManager.for_tenant": Exemption(
        Kind.DEPRECATED, f"accepts a legacy tenant string; removed in {REMOVAL_VERSION}"
    ),
    "policies.retention.RetentionPolicy.is_expired": Exemption(
        Kind.DEPRECATED, f"keeps the 0.3 `now=` keyword until {REMOVAL_VERSION}"
    ),
    "observability.operations.operation": Exemption(
        Kind.DEPRECATED, f"a 0.3 helper, removed in {REMOVAL_VERSION}"
    ),
    "core.lifecycle.is_legal_transition": Exemption(
        Kind.DOMAIN, "a pure predicate over two statuses"
    ),
    "core.lifecycle.validate_transition": Exemption(Kind.DOMAIN, "a pure check over two statuses"),
    "core.events.FeedbackEvent.with_status": Exemption(
        Kind.DOMAIN,
        "an immutable copy helper on the domain object; keyword updates mirror `model_copy`",
    ),
    "policies.retention.RetentionPolicy.cutoff": Exemption(
        Kind.DOMAIN, "takes the clock reading it compares against"
    ),
    "routing.rules.by_source": Exemption(Kind.DOMAIN, "a predicate factory over one source"),
    "routing.rules.by_category": Exemption(Kind.DOMAIN, "a predicate factory over one category"),
    "routing.rules.by_target_type": Exemption(
        Kind.DOMAIN, "a predicate factory over one target type"
    ),
    "integrations.frameworks.langchain.failures.caused_by": Exemption(
        Kind.DOMAIN, "a pure predicate over two exceptions; public since 0.3"
    ),
    "api.scoped.TenantFeedbackManager.__init__": Exemption(
        Kind.WRAPPER, "built by `FeedbackManager.for_tenant` from a `TenantScopeRequest`"
    ),
    "api.stream.FeedbackStream.__init__": Exemption(
        Kind.WRAPPER, "built by `FeedbackManager.stream` from its request"
    ),
    "handlers.audit.AuditFeedbackHandler.__init__": Exemption(
        Kind.LEAF, "one optional logger name"
    ),
    "observability.hooks.LoggingObservabilitySink.__init__": Exemption(
        Kind.LEAF, "one optional logger name"
    ),
    "integrations.frameworks.langchain.adapter.LangChainAdapter.__init__": Exemption(
        Kind.LEAF, "one optional message role for learned context; public since 0.3"
    ),
}

type Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class Violation:
    name: str
    reason: str


@dataclass(frozen=True, slots=True)
class PublicCallable:
    """A public callable: its qualified name, definition and whether it is a method."""

    name: str
    node: Function
    method: bool
    callback: bool


def _parameters(function: Function, *, method: bool, shim: bool) -> list[ast.arg]:
    arguments = function.args
    positional = [*arguments.posonlyargs, *arguments.args]
    if method and not _is_static(function) and positional:
        positional = positional[1:]
    every = [*positional, *arguments.kwonlyargs]
    catch_alls = [extra for extra in (arguments.vararg, arguments.kwarg) if extra is not None]
    if shim:
        catch_alls = [extra for extra in catch_alls if extra.arg not in CATCH_ALLS]
    return every + catch_alls


def _decorators(function: Function) -> set[str]:
    names = set()
    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _is_static(function: Function) -> bool:
    return "staticmethod" in _decorators(function)


def _name(node: ast.expr) -> str | None:
    """Return the final name of ``X`` or ``module.X``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _base_names(cls: ast.ClassDef) -> list[str]:
    names = []
    for base in cls.bases:
        name = _name(base.value if isinstance(base, ast.Subscript) else base)
        if name is not None:
            names.append(name)
    return names


def _is_scalar_name(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id in SCALARS
    return (
        isinstance(node, ast.Attribute)
        and node.attr in SCALARS
        and isinstance(node.value, ast.Name)
        and node.value.id in SCALAR_MODULES
    )


def _is_scalar(annotation: ast.expr | None) -> bool:
    """Whether ``annotation`` describes a scalar, possibly optional or annotated."""
    if annotation is None:
        return True
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return _is_scalar(ast.parse(annotation.value, mode="eval").body)
    if isinstance(annotation, ast.Subscript):
        wrapper = _name(annotation.value)
        arguments = (
            list(annotation.slice.elts)
            if isinstance(annotation.slice, ast.Tuple)
            else [annotation.slice]
        )
        if wrapper == "Annotated":
            return _is_scalar(arguments[0])
        if wrapper == "Literal":
            return True
        if wrapper in {"Optional", "Union"}:
            return any(_is_scalar(member) for member in arguments)
        return False
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_scalar(annotation.left) or _is_scalar(annotation.right)
    return _is_scalar_name(annotation)


def _check(callable_: PublicCallable, shims: Mapping[str, str]) -> Violation | None:
    function = callable_.node
    if {"property", "overload"} & _decorators(function):
        return None
    parameters = _parameters(function, method=callable_.method, shim=callable_.name in shims)
    if len(parameters) > 1:
        names = ", ".join(arg.arg for arg in parameters)
        return Violation(callable_.name, f"takes {len(parameters)} parameters ({names})")
    if len(parameters) == 1 and _is_scalar(parameters[0].annotation):
        return Violation(callable_.name, f"takes the bare scalar parameter {parameters[0].arg!r}")
    return None


def _class_callables(cls: ast.ClassDef, name: str) -> Iterator[PublicCallable]:
    bases = _base_names(cls)
    if any(base.endswith(("Error", "Exception")) for base in bases):
        return
    callback_handler = any(base.endswith("CallbackHandler") for base in bases)
    for node in cls.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name.startswith("_") and node.name != "__init__":
            continue
        yield PublicCallable(
            f"{name}.{node.name}",
            node,
            method=True,
            callback=callback_handler and node.name.startswith("on_"),
        )


def _definitions(tree: ast.Module, name: str, qualified: str) -> Iterator[PublicCallable]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            yield from _class_callables(node, qualified)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            yield PublicCallable(qualified, node, method=False, callback=False)


def _exported(tree: ast.Module) -> list[str]:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            return list(ast.literal_eval(node.value))
    return []


def _is_private(module: str) -> bool:
    return any(part.startswith("_") for part in module.split("."))


def _reexports(tree: ast.Module, exported: set[str]) -> Iterator[tuple[str, str, str]]:
    """Yield ``(source module, source name, exported name)`` for each package re-export."""
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or node.level or node.module is None:
            continue
        if node.module != PACKAGE and not node.module.startswith(f"{PACKAGE}."):
            continue
        source = node.module.removeprefix(PACKAGE).removeprefix(".")
        for alias in node.names:
            public = alias.asname or alias.name
            if public in exported:
                yield source, alias.name, public


def public_callables(sources: Mapping[str, str]) -> list[PublicCallable]:
    """Return the public callables of the modules in ``sources``.

    ``sources`` maps dotted module names, relative to the package, to source.
    """
    trees = {module: ast.parse(source) for module, source in sources.items()}
    found: dict[str, PublicCallable] = {}
    for module, tree in trees.items():
        if _is_private(module):
            continue
        prefix = f"{module}." if module else ""
        for node in tree.body:
            if isinstance(
                node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
            ) and not node.name.startswith("_"):
                for callable_ in _definitions(tree, node.name, f"{prefix}{node.name}"):
                    found.setdefault(callable_.name, callable_)
        for source, name, public in _reexports(tree, set(_exported(tree))):
            if _is_private(source) and source in trees:
                for callable_ in _definitions(trees[source], name, f"{prefix}{public}"):
                    found.setdefault(callable_.name, callable_)
    return list(found.values())


def check_sources(
    sources: Mapping[str, str], *, shims: Mapping[str, str] = COMPATIBILITY_SHIMS
) -> list[Violation]:
    """Return the convention violations among the public callables of ``sources``."""
    violations = []
    for callable_ in public_callables(sources):
        if callable_.callback:
            continue
        violation = _check(callable_, shims)
        if violation is not None:
            violations.append(violation)
    return violations


def check_module(source: str, module: str = "") -> list[Violation]:
    """Return the convention violations of one module, without shims."""
    return check_sources({module: source}, shims={})


def _package_sources() -> dict[str, str]:
    sources = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        parts = path.relative_to(SOURCE_ROOT).with_suffix("").parts
        module = ".".join(part for part in parts if part != "__init__")
        sources[module] = path.read_text(encoding="utf-8")
    return sources


SOURCES = _package_sources()


def package_violations() -> list[Violation]:
    return check_sources(SOURCES)


def _callable(name: str) -> PublicCallable:
    matches = [c for c in public_callables(SOURCES) if c.name == name]
    assert len(matches) == 1, f"{name} is not a public callable"
    return matches[0]


def _called_names(function: Function) -> set[str]:
    return {
        called
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and (called := _name(node.func)) is not None
    }


def _package_functions() -> dict[str, list[Function]]:
    functions: dict[str, list[Function]] = {}
    for source in SOURCES.values():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                functions.setdefault(node.name, []).append(node)
    return functions


def _warns(function: Function) -> bool:
    """Whether ``function``, or a package function it calls, uses a deprecation helper."""
    called = _called_names(function)
    if called & DEPRECATION_CALLS:
        return True
    functions = _package_functions()
    return any(
        _called_names(helper) & DEPRECATION_CALLS
        for name in called
        for helper in functions.get(name, [])
    )


# The package itself.


def test_public_apis_take_one_request_or_configuration_object() -> None:
    unexpected = [v for v in package_violations() if v.name not in EXEMPTIONS]
    assert unexpected == [], "\n".join(f"{v.name}: {v.reason}" for v in unexpected)


def test_every_exemption_still_matches_a_violation() -> None:
    violating = {violation.name for violation in package_violations()}
    assert sorted(set(EXEMPTIONS) - violating) == []


def test_every_shim_needs_its_catch_all() -> None:
    without_shims = {v.name for v in check_sources(SOURCES, shims={})}
    assert sorted(set(COMPATIBILITY_SHIMS) - without_shims) == []


@pytest.mark.parametrize("name", sorted(COMPATIBILITY_SHIMS))
def test_shims_take_a_catch_all_and_warn(name: str) -> None:
    function = _callable(name).node
    extras = [e.arg for e in (function.args.vararg, function.args.kwarg) if e is not None]
    assert set(extras) & CATCH_ALLS, f"{name} takes no legacy catch-all"
    assert _warns(function), f"{name} never calls deprecated() or resolve_config()"
    assert REMOVAL_VERSION in COMPATIBILITY_SHIMS[name]


@pytest.mark.parametrize(
    "name", sorted(n for n, e in EXEMPTIONS.items() if e.kind is Kind.DEPRECATED)
)
def test_deprecated_exemptions_warn_and_name_their_removal(name: str) -> None:
    assert _warns(_callable(name).node), f"{name} never calls deprecated()"
    assert REMOVAL_VERSION in EXEMPTIONS[name].reason


@pytest.mark.parametrize("name", sorted(n for n, e in EXEMPTIONS.items() if e.kind is Kind.WRAPPER))
def test_wrappers_are_built_by_the_package(name: str) -> None:
    module, cls, _ = name.rsplit(".", 2)
    builders = [
        other
        for other, source in SOURCES.items()
        if other != module
        and any(
            isinstance(node, ast.Call) and _name(node.func) == cls
            for node in ast.walk(ast.parse(source))
        )
    ]
    assert builders, f"{cls} is never constructed by another package module"


@pytest.mark.parametrize("name", sorted(n for n, e in EXEMPTIONS.items() if e.kind is Kind.LEAF))
def test_leaf_exemptions_take_one_scalar_option_with_a_default(name: str) -> None:
    function = _callable(name).node
    (parameter,) = _parameters(function, method=True, shim=False)
    defaults = [*function.args.defaults, *function.args.kw_defaults]
    assert _is_scalar(parameter.annotation)
    assert [d for d in defaults if d is not None], f"{name} has no default"


def test_every_exemption_is_documented() -> None:
    assert all(e.reason.strip() for e in EXEMPTIONS.values())
    assert all(reason.strip() for reason in COMPATIBILITY_SHIMS.values())
    assert not set(EXEMPTIONS) & set(COMPATIBILITY_SHIMS)


# The checker, on fixtures.


NONCOMPLIANT = """
__all__ = ["Client", "fetch", "lookup"]

def fetch(url: str, timeout: float) -> bytes: ...

def lookup(key: str) -> str: ...

def unexported(name: str, retries: int) -> None: ...

def with_legacy(request: "Request", legacy: bool) -> None: ...

def legacy_parameter(legacy_options: "Request | str") -> None: ...

def with_catch_all(request: "Request", **legacy: object) -> None: ...

class Client:
    def __init__(self, host: str, port: int) -> None: ...

    def send(self, request: "SendRequest") -> None: ...

    def _private(self, a: int, b: int) -> None: ...

class Hidden:
    def get(self, key: str) -> None: ...

    @classmethod
    def build(cls, host: str, port: int) -> "Hidden": ...

    @staticmethod
    def parse(text: str) -> None: ...
"""


def test_noncompliant_apis_are_detected() -> None:
    found = {v.name: v.reason for v in check_module(NONCOMPLIANT)}
    assert found == {
        "fetch": "takes 2 parameters (url, timeout)",
        "lookup": "takes the bare scalar parameter 'key'",
        "unexported": "takes 2 parameters (name, retries)",
        "with_legacy": "takes 2 parameters (request, legacy)",
        "legacy_parameter": "takes the bare scalar parameter 'legacy_options'",
        "with_catch_all": "takes 2 parameters (request, legacy)",
        "Client.__init__": "takes 2 parameters (host, port)",
        "Hidden.get": "takes the bare scalar parameter 'key'",
        "Hidden.build": "takes 2 parameters (host, port)",
        "Hidden.parse": "takes the bare scalar parameter 'text'",
    }


def test_catch_alls_are_ignored_only_in_listed_shims() -> None:
    source = 'def shim(config: "Config | None" = None, /, **legacy: object) -> None: ...\n'
    assert check_sources({"fixture": source}, shims={}) != []
    assert check_sources({"fixture": source}, shims={"fixture.shim": "a shim"}) == []


def test_a_listed_shim_still_counts_ordinary_legacy_parameters() -> None:
    source = 'def shim(config: "Config", legacy: bool) -> None: ...\n'
    assert check_sources({"fixture": source}, shims={"fixture.shim": "a shim"}) != []


def test_reexports_from_private_modules_are_checked() -> None:
    sources = {
        "api": (
            "from feedback_manager.api._impl import connect as open_connection\n"
            "from feedback_manager.api._impl import helper\n"
            '__all__ = ["open_connection"]\n'
        ),
        "api._impl": (
            "def connect(host: str, port: int) -> None: ...\n"
            "def helper(a: int, b: int) -> None: ...\n"
        ),
    }
    found = [v.name for v in check_sources(sources, shims={})]
    assert found == ["api.open_connection"]


COMPLIANT = """
__all__ = ["Handler", "Service", "ServiceError", "build"]

def build(config: "BuildConfig") -> None: ...

def _helper(a: int, b: int) -> None: ...

class Service:
    def __init__(self, config: "ServiceConfig | None" = None) -> None: ...

    @property
    def name(self) -> str: ...

    @staticmethod
    def parse(request: "ParseRequest") -> None: ...

    @classmethod
    def create(cls, config: "ServiceConfig") -> "Service": ...

    async def get(self, request: "GetRequest") -> None: ...

class Handler(AsyncCallbackHandler):
    async def on_tool_error(self, error: BaseException, *, run_id: "UUID", **kwargs: object): ...

    def describe(self, request: "DescribeRequest") -> None: ...

class ServiceError(Exception):
    def __init__(self, message: str, *, code: int) -> None: ...

class _Private:
    def get(self, a: int, b: int) -> None: ...
"""


def test_compliant_apis_and_framework_callbacks_pass() -> None:
    assert check_module(COMPLIANT) == []


def test_only_on_methods_of_callback_handlers_are_exempt() -> None:
    source = """
class Handler(BaseCallbackHandler):
    def on_llm_end(self, response: object, *, run_id: object, **kwargs: object): ...

    def record(self, name: str, value: int) -> None: ...
"""
    assert [v.name for v in check_module(source)] == ["Handler.record"]


@pytest.mark.parametrize(
    ("annotation", "scalar"),
    [
        ("str", True),
        ("int", True),
        ("float", True),
        ("bool", True),
        ("bytes", True),
        ("UUID", True),
        ("uuid.UUID", True),
        ("datetime", True),
        ("datetime.datetime", True),
        ("timedelta", True),
        ("datetime.timedelta", True),
        ("str | None", True),
        ("None | str", True),
        ("str | int | None", True),
        ("Optional[str]", True),
        ("typing.Optional[UUID]", True),
        ("Union[str, None]", True),
        ("Union[str, int]", True),
        ("Annotated[str, Field(min_length=1)]", True),
        ("Annotated[Optional[str], 'doc']", True),
        ("Optional[Annotated[str, 'doc']]", True),
        ("Literal['a', 'b']", True),
        ("'UUID'", True),
        ("'str | None'", True),
        ("FeedbackQuery", False),
        ("FeedbackQuery | None", False),
        ("Optional[FeedbackQuery]", False),
        ("Union[FeedbackQuery, str]", True),
        ("TenantScopeRequest | str", True),
        ("typing.Union[FeedbackQuery, builtins.str]", True),
        ("typing.Annotated[typing.Optional[FeedbackQuery | uuid.UUID], 'doc']", True),
        ("typing.Union[FeedbackQuery, OtherRequest, None]", False),
        ("Mapping[str, Any] | list[bytes]", False),
        ("Annotated[FeedbackQuery, 'doc']", False),
        ("'TenantScopeRequest | str'", True),
        ("RunStageRequest[T]", False),
        ("Mapping[str, Any]", False),
        ("list[str]", False),
        ("pkg.UUID", False),
        ("None", False),
    ],
)
def test_scalar_annotations_are_recognized(annotation: str, scalar: bool) -> None:
    source = f"def f(value: {annotation}) -> None: ...\n"
    assert bool(check_module(source)) is scalar
