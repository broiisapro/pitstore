"""A hash of the code behind a feature, so that a stored value isn't used after a change.

The code is read, not run. Starting from the feature's function, every name that leads to a
function, class or constant in `pitstore/features/`, `corpactions/` or `calendars.py` is
followed, and so on from there. A change to a helper then changes the hash of the features
that use it and of no other. Comments, docstrings and layout don't count.

Names are followed, not values, so code whose names can't be followed is refused. If in doubt
something is counted that isn't used: that costs a calculation, while missing something
would give a wrong answer.

The code that reads the store isn't followed name by name. Every feature gets its rows through
it, so `reading_code` gives whole modules, and a change to one of them concerns every feature.
"""

import ast
import hashlib
import importlib.util
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from importlib.abc import InspectLoader

from pitstore.errors import PitstoreError
from pitstore.features.panel import FORMULAS
from pitstore.registry import REGISTRY

_PACKAGES = ("pitstore.features", "pitstore.corpactions")
_MODULES = ("pitstore.calendars",)
_EVALUATE = ("pitstore.features.evaluation", "evaluate")
_READS_THE_STORE = ("pitstore.query", "pitstore.registry", "pitstore.storage")
_KEEPS_VALUES = "pitstore.features.materialize"
_HIDES_NAMES = frozenset(
    {"__import__", "delattr", "eval", "exec", "getattr", "globals", "locals", "setattr", "vars"}
)


class CodeError(PitstoreError, ValueError):
    """Code that can't be followed by reading it."""


def code_hash(name: str, sources: "Sources | None" = None) -> str:
    """SHA-256 of all code that can change the value of a feature, as 64 hex digits."""
    sources = sources or _LOADED
    parts = {
        "feature": name,
        "inputs": sorted(REGISTRY.get(name).inputs),
        "code": _own_code(name, sources),
        "uses": {used: code_hash(used, sources) for used in _uses(name)},
    }
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def covered_code(name: str) -> set[str]:
    """What the hash of a feature covers, as `module:function` and `module:Class.method`."""
    found = set(_own_code(name, _LOADED))
    return found.union(*(covered_code(used) for used in _uses(name)))


def reading_hash(sources: "Sources | None" = None) -> str:
    """SHA-256 of `reading_code`, as 64 hex digits."""
    return (sources or _LOADED).reading_hash()


def reading_code(sources: "Sources | None" = None) -> dict[str, str]:
    """The code that brings rows from the store to a feature and keeps its values, by module.

    That's the query, the registry and the storage, with every module of pitstore they import,
    and so on from there.
    """
    sources = sources or _LOADED
    # What `materialize` imports is either here already or in the hash of each feature.
    found = {_KEEPS_VALUES: sources.whole(_KEEPS_VALUES)}
    todo = list(_READS_THE_STORE)
    while todo:
        module = todo.pop()
        if module not in found:
            found[module] = sources.whole(module)
            todo += imported_modules(module, sources)
    return found


def imported_modules(module: str, sources: "Sources") -> set[str]:
    """The modules of pitstore that a module imports, also inside its functions."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(sources.whole(module))):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        for source, original in (where for _, where in _imported(module, node)):
            if source.partition(".")[0] != "pitstore":
                continue
            found.add(source)
            # `from package import name` may mean a module of that name.
            if original is not None and sources.read(f"{source}.{original}") is not None:
                found.add(f"{source}.{original}")
    return found


def _uses(name: str) -> tuple[str, ...]:
    return FORMULAS[name].uses if name in FORMULAS else ()


def _own_code(name: str, sources: "Sources") -> dict[str, str]:
    registered = REGISTRY.get(name).function
    function = FORMULAS[name].function if name in FORMULAS else registered
    module, function_name = function.__module__, function.__qualname__
    if not function_name.isidentifier():
        raise CodeError(f"{name} must be a function at the top level of a module")
    found = sources.reach(module, function_name)
    # `evaluate` calls every feature. What it calls for one of them is reached from there, so
    # only its own text is added, or each feature would depend on what the others need.
    evaluate = sources.unit(*_EVALUATE)
    return found | {evaluate.id: evaluate.text}


@dataclass(frozen=True)
class _Unit:
    """A function, constant, method, or class without its methods."""

    id: str
    text: str
    names: frozenset[str]
    attributes: frozenset[str]
    of_names: frozenset[tuple[str, str]]
    """Attributes taken directly from a name, as in `module.function`."""


@dataclass
class _Module:
    units: dict[str, _Unit] = field(default_factory=dict)
    methods: dict[str, dict[str, _Unit]] = field(default_factory=dict)
    imports: dict[str, tuple[str, str | None]] = field(default_factory=dict)


def _read(module: str) -> str | None:
    """The source of an installed module, or None if there's no such module."""
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return None
    if spec is None or not isinstance(spec.loader, InspectLoader):
        return None
    return spec.loader.get_source(module)


class Sources:
    """Source code by module name. `read` gives the text of a module, or None."""

    def __init__(self, read: Callable[[str], str | None] = _read) -> None:
        self.read = read
        self._modules: dict[str, _Module] = {}
        self._reached: dict[tuple[str, str], dict[str, str]] = {}
        self._reading_hash: str | None = None

    def whole(self, module: str) -> str:
        """A module without comments, docstrings and notes below constants."""
        text = self.read(module)
        if text is None:
            raise CodeError(f"there's no source code for {module}")
        tree = ast.parse(text)
        tree.body = [one for one in tree.body if not _is_note(one)]
        _drop_docstrings(tree)
        return ast.unparse(tree)

    def reading_hash(self) -> str:
        """Kept, because every key needs it and it takes much longer than finding a value."""
        if self._reading_hash is None:
            text = json.dumps(reading_code(self), sort_keys=True)
            self._reading_hash = hashlib.sha256(text.encode()).hexdigest()
        return self._reading_hash

    def unit(self, module: str, name: str) -> _Unit:
        try:
            return self._module(module).units[name]
        except KeyError:
            raise CodeError(f"{module} has no {name} at its top level") from None

    def reach(self, module: str, name: str) -> dict[str, str]:
        """The text of a function and of everything it can get to, by id."""
        if (module, name) not in self._reached:
            self._reached[module, name] = self._follow(module, name)
        return dict(self._reached[module, name])

    def _follow(self, module: str, name: str) -> dict[str, str]:
        # A file outside the covered folders is taken whole.
        todo = [(module, self.unit(module, name if _covered(module) else "*"))]
        found: dict[str, str] = {}
        attributes: set[str] = set()
        classes: set[tuple[str, str]] = set()
        while todo:
            home, unit = todo.pop()
            if unit.id in found:
                continue
            hidden = sorted(unit.names & _HIDES_NAMES)
            if hidden and _covered(home):
                raise CodeError(f"{unit.id} uses {hidden[0]}, which hides what it depends on")
            found[unit.id] = unit.text
            attributes |= unit.attributes
            for used in unit.names:
                parts = {part for owner, part in unit.of_names if owner == used}
                todo += self._resolve(home, used, parts)
            if unit.id.partition(":")[2] in self._module(home).methods:
                classes.add((home, unit.id.partition(":")[2]))
            # The type of `x` in `x.name` isn't known, so `name` stands for the method of any
            # class reached so far. An object of another class can't turn up here, because
            # the code that made it is reached too, and names its class.
            for owner, class_name in classes:
                for method, code in self._module(owner).methods[class_name].items():
                    special = method.startswith("__") and method.endswith("__")
                    if special or method in attributes:
                        todo.append((owner, code))
        return found

    def _resolve(self, module: str, name: str, parts: Iterable[str]) -> list[tuple[str, _Unit]]:
        """What a name in a module stands for, if that's in the covered code.

        `parts` are the attributes taken from it, in case it's a module.
        """
        here = self._module(module)
        if name in here.units:
            return [(module, here.units[name])]
        source, original = here.imports.get(name, ("", None))
        if not _covered(source):
            return []
        if original is not None:
            there = self._module(source)
            if original in there.units or original in there.imports:
                return self._resolve(source, original, parts)
            source = f"{source}.{original}"
            if self.read(source) is None:
                raise CodeError(f"{module} imports {source}, which isn't there")
        whole = self._module(source)
        # A module that's passed around, and not only asked for a name, counts whole.
        wanted = sorted(parts) or sorted(whole.units)
        return [one for part in wanted for one in self._resolve(source, part, ())]

    def _module(self, name: str) -> _Module:
        if name not in self._modules:
            text = self.read(name)
            if text is None and not _covered(name):
                raise CodeError(f"there's no source code for {name}")
            tree = ast.parse(text or "")
            _drop_docstrings(tree)
            self._modules[name] = _parse(name, tree)
        return self._modules[name]


_LOADED = Sources()
"""The code of this process. It's read once, since a running program doesn't change either."""


def _covered(module: str) -> bool:
    inside = any(module == one or module.startswith(f"{one}.") for one in _PACKAGES)
    return inside or module in _MODULES


def _parse(module: str, tree: ast.Module) -> _Module:
    made = _Module()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            made.imports.update(_imported(module, node))
    if not _covered(module):
        made.units["*"] = _unit(module, "*", tree)
        return made
    for statement in tree.body:
        for name in _defined(module, statement):
            if name in made.units:
                raise CodeError(f"{module} defines {name} twice")
            if isinstance(statement, ast.ClassDef):
                made.methods[name] = _methods(module, statement)
                kept = [one for one in statement.body if not _is_function(one)]
                statement.body = kept or [ast.Pass()]
            made.units[name] = _unit(module, name, statement)
    return made


def _defined(module: str, statement: ast.stmt) -> list[str]:
    """The names a statement at the top level defines. Statements that do more are refused,
    since nothing would say which features they matter to."""
    match statement:
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return [name]
        case ast.AnnAssign(target=ast.Name(id=name)) | ast.TypeAlias(name=ast.Name(id=name)):
            return [name]
        case ast.Assign(targets=targets) if all(isinstance(one, ast.Name) for one in targets):
            return [one.id for one in targets if isinstance(one, ast.Name)]
        case ast.Import() | ast.ImportFrom() | ast.Pass():
            return []
        case ast.Expr(value=ast.Constant()):  # a note below a constant
            return []
        case ast.If(test=ast.Name(id="TYPE_CHECKING")):
            return []
    raise CodeError(
        f"{module} line {statement.lineno}: only imports, functions, classes and constants can "
        "be at the top level, or nobody knows which features depend on it"
    )


def _imported(
    module: str, node: ast.Import | ast.ImportFrom
) -> Iterable[tuple[str, tuple[str, str | None]]]:
    where = f"{module} line {node.lineno}"
    if isinstance(node, ast.Import):
        for one in node.names:
            if _covered(one.name) and one.asname is None:
                raise CodeError(f"{where}: write `from ... import ...` for pitstore's modules")
            yield one.asname or one.name.partition(".")[0], (one.name, None)
        return
    if node.level or node.module is None:
        raise CodeError(f"{where}: relative imports aren't followed")
    for one in node.names:
        if one.name == "*":
            raise CodeError(f"{where}: `import *` hides where names come from")
        yield one.asname or one.name, (node.module, one.name)


def _methods(module: str, made: ast.ClassDef) -> dict[str, _Unit]:
    """The methods of a class. A property and its setter share a name and count as one."""
    together: dict[str, list[ast.stmt]] = {}
    for one in made.body:
        if isinstance(one, ast.FunctionDef | ast.AsyncFunctionDef):
            together.setdefault(one.name, []).append(one)
    return {
        name: _unit(module, f"{made.name}.{name}", ast.Module(body, []))
        for name, body in together.items()
    }


def _is_note(node: ast.stmt) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)


def _is_function(node: ast.stmt) -> bool:
    return isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)


def _unit(module: str, name: str, node: ast.AST) -> _Unit:
    inside = list(ast.walk(node))
    attributes = [one for one in inside if isinstance(one, ast.Attribute)]
    return _Unit(
        id=f"{module}:{name}",
        text=ast.unparse(node),
        names=frozenset(one.id for one in inside if isinstance(one, ast.Name)),
        attributes=frozenset(one.attr for one in attributes),
        of_names=frozenset(
            (one.value.id, one.attr) for one in attributes if isinstance(one.value, ast.Name)
        ),
    )


def _drop_docstrings(tree: ast.Module) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            match node.body:
                case [ast.Expr(value=ast.Constant(value=str())), *rest]:
                    node.body = rest or [ast.Pass()]
