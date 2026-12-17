"""Package-controlled public APIs take one request or configuration object.

The check parses the source with `ast`, so it never imports optional extras.
The public API is every name in the ``__all__`` of a module whose path has no
``_``-prefixed part, together with the public methods and ``__init__`` of the
classes among those names. A callable violates the convention when it takes
more than one parameter (``self``, ``cls`` and the deprecated ``legacy``
catch-alls aside), or when its single parameter is a bare scalar such as
``str`` or ``int`` where a request object belongs.

Structural exemptions follow contracts that the package does not control:

- ``on_*`` methods of classes deriving from a LangChain ``*CallbackHandler``,
  whose signatures LangChain fixes.
- Constructors of exception classes, which follow ``Exception``.

Every other exemption is listed in `EXEMPTIONS` with its reason, and a test
fails when an exemption no longer matches a violation.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "feedback_manager"

SCALARS = frozenset({"str", "int", "float", "bool", "bytes", "UUID", "datetime", "timedelta"})
"""Annotations that make a sole parameter a scalar rather than an object."""

LEGACY_PARAMETERS = frozenset({"legacy", "legacy_options"})
"""Catch-alls that only collect a deprecated 0.3 call form, removed in 0.5.0."""

EXEMPTIONS: dict[str, str] = {
    # Deprecated 0.3 forms with a keyword beside the new request.
    "policies.retention.RetentionPolicy.is_expired": (
        "keeps the deprecated `now=` keyword of 0.3 until 0.5.0"
    ),
    "observability.operations.operation": "a deprecated 0.3 helper, removed in 0.5.0",
    # Domain helpers whose arguments are the domain values themselves.
    "core.lifecycle.is_legal_transition": "a pure predicate over two statuses",
    "core.lifecycle.validate_transition": "a pure check over two statuses",
    "core.events.FeedbackEvent.with_status": (
        "an immutable copy helper on the domain object; keyword updates mirror `model_copy`"
    ),
    "policies.retention.RetentionPolicy.cutoff": "takes the clock reading it compares against",
    "routing.rules.by_source": "a predicate factory over one source value",
    "routing.rules.by_category": "a predicate factory over one category value",
    "routing.rules.by_target_type": "a predicate factory over one target type",
    # Wrappers built by the package itself from already validated parts.
    "api.scoped.TenantFeedbackManager.__init__": (
        "built by `FeedbackManager.for_tenant` from a validated `TenantScopeRequest`"
    ),
    "api.stream.FeedbackStream.__init__": "built by `FeedbackManager.stream` from its request",
    # Small leaf components configured by one optional option.
    "handlers.audit.AuditFeedbackHandler.__init__": "one optional logger name",
    "observability.hooks.LoggingObservabilitySink.__init__": "one optional logger name",
}


@dataclass(frozen=True, slots=True)
class Violation:
    name: str
    reason: str


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef, *, method: bool) -> list[ast.arg]:
    arguments = function.args
    positional = [*arguments.posonlyargs, *arguments.args]
    if method and not _is_static(function) and positional:
        positional = positional[1:]
    every = [*positional, *arguments.kwonlyargs]
    every += [extra for extra in (arguments.vararg, arguments.kwarg) if extra is not None]
    return [arg for arg in every if arg.arg not in LEGACY_PARAMETERS]


def _decorators(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names = set()
    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _is_static(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return "staticmethod" in _decorators(function)


def _base_names(cls: ast.ClassDef) -> list[str]:
    names = []
    for base in cls.bases:
        node = base.value if isinstance(base, ast.Subscript) else base
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
    return names


def _is_scalar(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return True
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        annotation = ast.parse(annotation.value, mode="eval").body
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        parts = [annotation.left, annotation.right]
        named = [part for part in parts if not _is_none(part)]
        return all(_is_scalar(part) for part in named)
    return isinstance(annotation, ast.Name) and annotation.id in SCALARS


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _check_function(
    function: ast.FunctionDef | ast.AsyncFunctionDef, name: str, *, method: bool
) -> Violation | None:
    if "property" in _decorators(function) or "overload" in _decorators(function):
        return None
    parameters = _parameters(function, method=method)
    if len(parameters) > 1:
        names = ", ".join(arg.arg for arg in parameters)
        return Violation(name, f"takes {len(parameters)} parameters ({names})")
    if len(parameters) == 1 and _is_scalar(parameters[0].annotation):
        return Violation(name, f"takes the bare scalar parameter {parameters[0].arg!r}")
    return None


def _check_class(cls: ast.ClassDef, name: str) -> list[Violation]:
    bases = _base_names(cls)
    if any(base.endswith(("Error", "Exception")) for base in bases):
        return []
    callback_handler = any(base.endswith("CallbackHandler") for base in bases)
    violations = []
    for node in cls.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name.startswith("_") and node.name != "__init__":
            continue
        if callback_handler and node.name.startswith("on_"):
            continue
        violation = _check_function(node, f"{name}.{node.name}", method=True)
        if violation is not None:
            violations.append(violation)
    return violations


def _exported(module: ast.Module) -> list[str]:
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            return list(ast.literal_eval(node.value))
    return []


def check_module(source: str, module: str) -> list[Violation]:
    """Return the convention violations among the public names of one module."""
    tree = ast.parse(source)
    exported = set(_exported(tree))
    violations = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name in exported:
            violations += _check_class(node, f"{module}.{node.name}")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in exported:
            violation = _check_function(node, f"{module}.{node.name}", method=False)
            if violation is not None:
                violations.append(violation)
    return violations


def _public_modules() -> list[tuple[str, Path]]:
    modules = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        parts = path.relative_to(SOURCE_ROOT).with_suffix("").parts
        if any(part.startswith("_") and part != "__init__" for part in parts):
            continue
        name = ".".join(part for part in parts if part != "__init__")
        modules.append((name, path))
    return modules


def package_violations() -> list[Violation]:
    violations = []
    for module, path in _public_modules():
        violations += check_module(path.read_text(encoding="utf-8"), module)
    return violations


def test_public_apis_take_one_request_or_configuration_object() -> None:
    unexpected = [v for v in package_violations() if v.name not in EXEMPTIONS]
    assert unexpected == [], "\n".join(f"{v.name}: {v.reason}" for v in unexpected)


def test_every_exemption_still_matches_a_violation() -> None:
    violating = {violation.name for violation in package_violations()}
    assert sorted(set(EXEMPTIONS) - violating) == []


def test_every_exemption_is_documented() -> None:
    assert all(reason.strip() for reason in EXEMPTIONS.values())


NONCOMPLIANT = """
__all__ = ["Client", "fetch", "lookup"]

def fetch(url: str, timeout: float) -> bytes: ...

def lookup(key: str) -> str: ...

class Client:
    def __init__(self, host: str, port: int) -> None: ...

    def send(self, request: "SendRequest") -> None: ...

    def _private(self, a: int, b: int) -> None: ...
"""


def test_noncompliant_apis_are_detected() -> None:
    found = {v.name: v.reason for v in check_module(NONCOMPLIANT, "fixture")}
    assert found == {
        "fixture.fetch": "takes 2 parameters (url, timeout)",
        "fixture.lookup": "takes the bare scalar parameter 'key'",
        "fixture.Client.__init__": "takes 2 parameters (host, port)",
    }


COMPLIANT = """
__all__ = ["Handler", "Service", "ServiceError", "build", "Shim"]

def build(config: "BuildConfig") -> None: ...

def _helper(a: int, b: int) -> None: ...

def unexported(a: int, b: int) -> None: ...

class Service:
    def __init__(self, config: "ServiceConfig | None" = None) -> None: ...

    @property
    def name(self) -> str: ...

    @staticmethod
    def parse(request: "ParseRequest") -> None: ...

    async def get(self, request: "GetRequest") -> None: ...

class Shim:
    def __init__(self, config: "ShimConfig | None" = None, /, **legacy: object) -> None: ...

class Handler(AsyncCallbackHandler):
    async def on_tool_error(self, error: BaseException, *, run_id: "UUID", **kwargs: object): ...

class ServiceError(Exception):
    def __init__(self, message: str, *, code: int) -> None: ...
"""


def test_compliant_apis_and_framework_callbacks_pass() -> None:
    assert check_module(COMPLIANT, "fixture") == []


@pytest.mark.parametrize(
    ("annotation", "scalar"),
    [("str", True), ("str | None", True), ("'UUID'", True), ("FeedbackQuery | None", False)],
)
def test_scalar_annotations_are_recognized(annotation: str, scalar: bool) -> None:
    source = f'__all__ = ["f"]\ndef f(value: {annotation}) -> None: ...\n'
    assert bool(check_module(source, "fixture")) is scalar
