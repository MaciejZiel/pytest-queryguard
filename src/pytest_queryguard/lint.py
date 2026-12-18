"""Static N+1 check (experimental): lazy relationships read in a loop over a query.

    python -m pytest_queryguard.lint --models app.models
        [--format text|json|sarif|github] [--output FILE] PATHS...
    python -m pytest_queryguard.lint --django-settings mysite.settings PATHS...

The pytest plugin finds N+1 queries by watching what a test runs. This module
reads source code instead, without a database and without running anything
but the model modules: it imports the modules named by ``--models`` to learn
each mapped class's relationships and their loader strategy, then parses
PATHS with :mod:`ast` and reports a loop over an ORM query that reads a
``lazy="select"`` relationship of the loaded objects when the query has no
loader option for it. With ``--django-settings`` it sets Django up and reads
the relations of every installed model instead (see ``lint_django``), and
reports a loop over a queryset without the ``select_related()`` or
``prefetch_related()`` lookup for a relation it reads.

It is deliberately conservative: anything it cannot follow (a query built in
another function, a variable assigned twice, an option it does not know) is
not reported. It looks at one function at a time.

The exit status is 1 when something is reported, 0 when nothing is, and 2
when a model module cannot be imported, the ``--output`` file cannot be written
or the arguments are wrong.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import io
import json
import os
import re
import sys
import tokenize
import warnings
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from . import sarif
from .ignores import label_matches
from .messages import django_loader_query, loader_query

RULE_ID = "queryguard/static-relationship-load"
_PLUGIN_KIND = "relationship-load"  # the plugin's kind, as ignore() names it
FORMAT_VERSION = 1
DOCS = "https://maciejziel.github.io/pytest-queryguard/static-check.html"

# Loader options that load (or refuse to load) a relationship with the parents.
_COVERING = frozenset(
    ("joinedload", "selectinload", "subqueryload", "immediateload", "raiseload",
     "noload", "contains_eager")
)  # fmt: skip
# Loader options that leave the relationship lazy; they only extend a path.
_LAZY = frozenset(("lazyload", "defaultload"))
# Column options: no effect on relationships.
_COLUMN = frozenset(
    ("load_only", "defer", "undefer", "undefer_group", "with_expression")
)
# Methods of select() and Query that return the same kind of statement.
_SELECT_METHODS = frozenset(
    ("where", "filter", "filter_by", "order_by", "options", "limit", "offset",
     "join", "outerjoin", "join_from", "outerjoin_from", "distinct",
     "execution_options", "group_by", "having", "select_from", "with_for_update",
     "slice", "fetch", "params", "populate_existing", "yield_per",
     "enable_eagerloads", "prefix_with", "suffix_with")
)  # fmt: skip
# Methods that may leave out rows of the class.
_FILTERS = frozenset(
    ("where", "filter", "filter_by", "limit", "offset", "join", "join_from",
     "having", "slice", "fetch", "params")
)  # fmt: skip
# Methods of a Result that return the same rows or objects.
_RESULT_METHODS = frozenset(("all", "unique", "fetchall", "yield_per"))
# Session methods that expire or drop what was loaded.
_EXPIRING = frozenset(
    ("commit", "rollback", "close", "expire", "expire_all", "expunge",
     "expunge_all", "invalidate", "reset")
)  # fmt: skip
# QuerySet (and Manager) methods that return a queryset of the same objects.
_QUERYSET_METHODS = frozenset(
    ("all", "filter", "exclude", "order_by", "select_related", "prefetch_related",
     "annotate", "alias", "distinct", "reverse", "defer", "only", "using",
     "select_for_update", "none", "complex_filter", "extra", "fetch_mode",
     "iterator", "aiterator", "get_queryset")
)  # fmt: skip
# Methods of a related manager that a prefetch_related() lookup answers, and
# that run a query per object without one.
_PREFETCHED = frozenset(("all", "count", "exists"))
# Functions that leave the objects of a list given to them as they are.
_HARMLESS = frozenset(
    ("len", "list", "tuple", "sorted", "reversed", "enumerate", "iter", "print",
     "bool", "zip", "any", "all", "sum", "min", "max", "set", "frozenset",
     "isinstance", "id", "repr", "str")
)  # fmt: skip
_MAX_DEPTH = 50
_MAX_GENERATORS = 20  # "for" clauses of one comprehension that are followed
_LIBRARIES = frozenset(("sqlalchemy", "sqlmodel"))
_IGNORE = re.compile(r"#\s*queryguard:\s*ignore\b")
_SKIP_DIRS = frozenset(
    ("__pycache__", "node_modules", "site-packages", "venv", "build", "dist")
)


class LintError(Exception):
    pass


# --- the models ---


@dataclass(frozen=True, slots=True)
class Relationship:
    key: str
    lazy: bool  # lazy="select" or "immediate": one query per parent object
    scalar: bool  # many-to-one or one-to-one
    target: str  # full name of the target class ("" when it is not one class)
    # a Django related manager (reverse foreign key, many-to-many): reading
    # it runs nothing, its all(), count() or exists() runs the query
    manager: bool = False
    # Django: the name select_related() takes, when it is not ``key`` (the
    # related_query_name of a reverse one-to-one)
    query_name: str = ""
    # Django: the relation of the target that leads back to this object,
    # which Django sets when it loads the target (a foreign key of the
    # objects of a reverse foreign key's manager, the other side of a
    # one-to-one); "" for none
    back: str = ""

    @property
    def lookup(self) -> str:
        """The name of the relation in a select_related() lookup."""
        return self.query_name or self.key


@dataclass(frozen=True, slots=True)
class Loads:
    """What a Django queryset loads with its rows, as lookups split at ``__``.

    ``select`` from ``select_related()``, ``prefetch`` from
    ``prefetch_related()``; ``deep`` a ``Prefetch()`` with its own queryset
    or ``to_attr``, which is taken as loading everything below it.
    ``select_all``: ``select_related()`` without arguments (every non-null
    foreign key), taken as loading everything until a ``select_related()``
    with lookups or ``None`` replaces it, as Django does. ``everything``:
    something it does not follow (``fetch_mode()``, a lookup in a variable),
    for good.
    """

    everything: bool = False
    select: frozenset[tuple[str, ...]] = frozenset()
    prefetch: frozenset[tuple[str, ...]] = frozenset()
    deep: frozenset[tuple[str, ...]] = frozenset()
    select_all: bool = False

    def covers(self, keys: Sequence[str], lookups: Sequence[str] | None = None) -> bool:
        """Whether the lookups load the last step of ``keys`` with the rows.

        ``lookups``: the same path as select_related() names it, when a step
        has a query name of its own (``Relationship.lookup``).
        """
        if self.everything or self.select_all:
            return True
        path = tuple(keys)
        query = path if lookups is None else tuple(lookups)
        n = len(path)
        return (
            any(p[:n] == query for p in self.select)
            or any(p[:n] == path for p in self.prefetch)
            or any(path[: len(d)] == d for d in self.deep)
        )

    def joins(self, lookups: Sequence[str]) -> bool:
        """Whether the path comes only from a select_related() join it names."""
        path = tuple(lookups)
        n = len(path)
        return (
            not (self.everything or self.select_all)
            and any(p[:n] == path for p in self.select)
            and not any(p[:n] == path for p in self.prefetch)
            and not any(path[: len(d)] == d for d in self.deep)
        )

    def then(
        self, method: str, args: Sequence[ast.expr], keywords: Sequence[ast.keyword]
    ) -> Loads:
        """The lookups after ``.method(*args, **keywords)`` of a queryset."""
        unknown = replace(self, everything=True)
        if method == "fetch_mode":  # Django 6.1: FETCH_PEERS, or RAISE
            return unknown
        if method in ("iterator", "aiterator"):
            # without chunk_size, Django refuses to prefetch: the code raises
            sized = args or any(k.arg in ("chunk_size", None) for k in keywords)
            return self if sized or not (self.prefetch or self.deep) else unknown
        if method not in ("select_related", "prefetch_related"):
            return self
        if keywords:
            return unknown
        if not args:
            if method == "prefetch_related":
                return self  # no lookups
            return replace(self, select=frozenset(), select_all=True)
        if (
            len(args) == 1
            and isinstance(args[0], ast.Constant)
            and args[0].value is None
        ):
            # select_related(None) and prefetch_related(None) clear the lookups
            if method == "select_related":
                return replace(self, select=frozenset(), select_all=False)
            return replace(self, prefetch=frozenset(), deep=frozenset())
        select, prefetch, deep = set(self.select), set(self.prefetch), set(self.deep)
        for arg in args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                path = tuple(arg.value.split("__"))
                (select if method == "select_related" else prefetch).add(path)
                continue
            lookup = _prefetch_object(arg) if method == "prefetch_related" else None
            if lookup is None:
                return unknown
            path, own = lookup
            (deep if own else prefetch).add(path)
        return replace(
            self,
            select=frozenset(select),
            prefetch=frozenset(prefetch),
            deep=frozenset(deep),
            # select_related("a") after select_related() loads only "a"
            select_all=self.select_all and method == "prefetch_related",
        )


def _prefetch_object(node: ast.expr) -> tuple[tuple[str, ...], bool] | None:
    """(lookup, whether it has a queryset or to_attr) of ``Prefetch("a__b", ...)``."""
    if not (isinstance(node, ast.Call) and _name(node.func) == "Prefetch"):
        return None
    starred = any(isinstance(arg, ast.Starred) for arg in node.args)
    if starred or any(k.arg is None for k in node.keywords):  # *args, **kwargs
        return None
    values: dict[str, ast.expr] = dict(
        zip(("lookup", "queryset", "to_attr"), node.args, strict=False)
    )
    values.update((k.arg, k.value) for k in node.keywords if k.arg is not None)
    lookup = values.get("lookup")
    if not (isinstance(lookup, ast.Constant) and isinstance(lookup.value, str)):
        return None
    own = any(
        not (isinstance(value, ast.Constant) and value.value is None)
        for key, value in values.items()
        if key in ("queryset", "to_attr")
    )
    return tuple(lookup.value.split("__")), own


@dataclass(frozen=True, slots=True)
class MappedClass:
    name: str  # __name__, used in labels
    full: str  # module.qualname
    relationships: dict[str, Relationship]
    attributes: frozenset[str]  # every mapped attribute key
    # association_proxy("rel", ...) by its key: reading it reads ``rel``
    proxies: dict[str, str] = field(default_factory=dict)
    django: bool = False  # a Django model, read from its _meta
    # Django: what the queryset of each manager (``objects``) loads
    managers: dict[str, Loads] = field(default_factory=dict)
    # ... and what the objects of a related manager (the default manager's
    # queryset) and of a foreign key or one-to-one (the base manager's) load
    default_loads: Loads | None = None
    base_loads: Loads | None = None


@dataclass(slots=True)
class Models:
    classes: dict[str, MappedClass] = field(default_factory=dict)  # by full name
    by_name: dict[str, list[MappedClass]] = field(default_factory=dict)

    def add(self, cls: MappedClass) -> None:
        if cls.full in self.classes:
            return
        self.classes[cls.full] = cls
        self.by_name.setdefault(cls.name, []).append(cls)

    def unique(self, name: str) -> MappedClass | None:
        found = self.by_name.get(name, [])
        return found[0] if len(found) == 1 else None


def _full_name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def load_models(modules: Sequence[str]) -> Models:
    """Import the modules and read every class mapped in their registries."""
    from sqlalchemy import inspect
    from sqlalchemy.ext.associationproxy import AssociationProxy
    from sqlalchemy.orm import Mapper, configure_mappers

    registries: dict[int, Any] = {}
    for name in modules:
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001  # the user's code can raise anything
            raise LintError(f"cannot import {name}: {exc!r}") from None
        for value in vars(module).values():
            if not isinstance(value, type):
                continue
            mapper: Any = inspect(value, raiseerr=False)
            if isinstance(mapper, Mapper):
                registries[id(mapper.registry)] = mapper.registry
            registry = getattr(value, "registry", None)
            if registry is not None and hasattr(registry, "mappers"):
                registries[id(registry)] = registry
    try:
        configure_mappers()
    except Exception as exc:  # noqa: BLE001  # the user's mappings can raise anything
        raise LintError(f"the mappers cannot be configured: {exc!r}") from None
    models = Models()
    for registry in registries.values():
        for mapper in registry.mappers:
            relationships = {
                prop.key: Relationship(
                    key=prop.key,
                    # "immediate" runs the same SELECT per object, at load time
                    lazy=prop.lazy in ("select", True, "immediate"),
                    scalar=not prop.uselist,
                    target=_full_name(prop.mapper.class_),
                )
                for prop in mapper.relationships
            }
            proxies = {
                key: proxy.target_collection
                for key, proxy in mapper.all_orm_descriptors.items()
                if isinstance(proxy, AssociationProxy)
                and proxy.target_collection in relationships
            }
            models.add(
                MappedClass(
                    name=mapper.class_.__name__,
                    full=_full_name(mapper.class_),
                    relationships=relationships,
                    attributes=frozenset(mapper.attrs.keys()),
                    proxies=proxies,
                )
            )
    if not models.classes:
        raise LintError(f"no mapped classes found in {', '.join(modules)}")
    return models


# --- findings ---


@dataclass(frozen=True, slots=True)
class Finding:
    file: str
    line: int
    column: int
    loop_line: int
    query_line: int
    function: str
    root: str  # the class the query loads
    path: tuple[tuple[str, bool], ...]  # (Class.relationship, scalar) per step
    django: bool = False  # the fix is select_related() / prefetch_related()
    manager: str = "objects"  # Django: the manager the query starts from
    lookups: tuple[str, ...] = ()  # Django: the path as select_related() names it

    @property
    def relationship(self) -> str:
        return self.path[-1][0]

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.path]

    @property
    def fix(self) -> str:
        if self.django:
            return django_loader_query(self.root, self.path, self.manager, self.lookups)
        return loader_query(self.root, self.path)

    def to_json(self) -> dict[str, Any]:
        return {
            "rule": RULE_ID,
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "loop_line": self.loop_line,
            "query_line": self.query_line,
            "function": self.function,
            "relationship": self.relationship,
            "path": self.labels,
            "query_class": self.root,
            "fix": self.fix,
        }


# --- reading one file ---


@dataclass(frozen=True, slots=True)
class _Query:
    cls: MappedClass
    options: tuple[ast.expr, ...]
    line: int
    filtered: bool = False  # it may return only some rows of the class
    # the where/filter/filter_by criteria (as ast.dump), and whether anything
    # else may leave out rows (a limit, a join, ...)
    wheres: frozenset[str] = frozenset()
    limited: bool = False
    session: str | None = None  # what runs it (ast.dump of ``session``)
    session_name: str | None = None  # the variable it is reached through
    criteria_names: frozenset[str] = frozenset()  # the names in ``wheres``
    refreshes: bool = False  # populate_existing: loaded attributes are reset
    loads: Loads | None = None  # a Django queryset: what it loads with the rows
    manager: str = "objects"  # ... and the manager it starts from

    def at(self, node: ast.expr) -> _Query:
        """The query, with the line of the call that runs it."""
        return replace(self, line=node.lineno)

    def run_by(self, call: ast.Call, receiver: ast.expr) -> _Query:
        """The query as run by ``receiver.method(...)`` at ``call``."""
        refreshes = self.refreshes or any(
            k.arg == "execution_options" for k in call.keywords
        )
        root = receiver
        while isinstance(root, ast.Attribute):
            root = root.value
        return replace(
            self,
            line=call.lineno,
            session=_dump(receiver),
            session_name=root.id if isinstance(root, ast.Name) else None,
            refreshes=refreshes,
        )

    def then(
        self,
        method: str,
        args: Sequence[ast.expr],
        keywords: Sequence[ast.keyword] = (),
    ) -> _Query:
        """The query after ``.method(*args, **keywords)`` of select() or Query."""
        if method == "options":
            return replace(self, options=(*self.options, *args))
        if method == "populate_existing" or (
            method == "execution_options"
            and any(k.arg in ("populate_existing", None) for k in keywords)
        ):
            return replace(self, refreshes=True)
        if method in ("where", "filter", "filter_by"):
            criteria = [_dump(a) for a in [*args, *keywords]]
            names = {
                n.id
                for a in [*args, *keywords]
                for n in ast.walk(a)
                if isinstance(n, ast.Name)
            }
            return replace(
                self,
                filtered=True,
                wheres=self.wheres | set(criteria),
                criteria_names=self.criteria_names | names,
            )
        if method in _FILTERS:
            return replace(self, filtered=True, limited=True)
        return self

    def django(
        self, method: str, args: Sequence[ast.expr], keywords: Sequence[ast.keyword]
    ) -> _Query:
        """The Django queryset after ``.method(*args, **keywords)``."""
        loads = self.loads or Loads()
        return replace(self, loads=loads.then(method, args, keywords))

    def includes(self, later: _Query) -> bool:
        """Whether this query returned (at least) the rows of ``later``, in its Session."""
        return (
            self.cls.full == later.cls.full
            and self.session is not None
            and self.session == later.session
            and not self.limited
            and self.wheres <= later.wheres
            and not later.refreshes
        )


@dataclass(frozen=True, slots=True)
class _Binding:
    cls: MappedClass
    path: tuple[tuple[str, bool], ...]
    keys: tuple[str, ...]
    query: _Query
    loop_line: int
    # relationships of the loop's own objects that the function sets or
    # refreshes per object (session.refresh(obj, ["rel"]), set_committed_value)
    by_hand: frozenset[str] = frozenset()
    # ... and in this loop itself: (line of the call, relationship)
    set_in_loop: tuple[tuple[int, str], ...] = ()
    # Django: ``keys`` as select_related() names them
    lookups: tuple[str, ...] = ()
    # Django: (number of keys, loads) where the objects reached after that
    # many steps come from a manager whose queryset loads more
    step_loads: tuple[tuple[int, Loads], ...] = ()
    back: str = ""  # Django: the relation back to the object of the outer loop


@dataclass(frozen=True, slots=True)
class _Loop:
    target: ast.expr
    iter: ast.expr
    body: tuple[ast.AST, ...]
    line: int
    inner: tuple[_Loop, ...] = ()  # later generators of a comprehension


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


def _children(node: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a scope, without nested functions, lambdas and classes.

    In source order, depth first; without recursion, so that code nested
    deeper than the recursion limit (a long ``a + b + ...``) is no problem.
    """
    stack = [ast.iter_child_nodes(node)]
    while stack:
        for child in stack[-1]:
            if isinstance(child, _SCOPES):
                continue
            yield child
            stack.append(ast.iter_child_nodes(child))
            break
        else:
            stack.pop()


def _comprehension_loops(
    node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp,
) -> list[_Loop]:
    """One loop per generator; each sees the later generators as loops inside it.

    No loops for more than ``_MAX_GENERATORS``: following them costs the square
    of their number, and real code does not have that many.
    """
    if len(node.generators) > _MAX_GENERATORS:
        return []
    elts: tuple[ast.AST, ...]
    if isinstance(node, ast.DictComp):
        # {**d for d in ...} (Python 3.15, PEP 798) has no value
        elts = (node.key,) if node.value is None else (node.key, node.value)
    else:
        elts = (node.elt,)
    gens = node.generators
    plain = [
        _Loop(gen.target, gen.iter, (*gen.ifs, *gens[i + 1 :], *elts), node.lineno)
        for i, gen in enumerate(gens)
    ]
    return [replace(loop, inner=tuple(plain[i + 1 :])) for i, loop in enumerate(plain)]


def _loops(node: ast.AST) -> list[_Loop]:
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [_Loop(node.target, node.iter, tuple(node.body), node.lineno)]
    if isinstance(node, _COMPREHENSIONS):
        return _comprehension_loops(node)
    return []


def _name(node: ast.expr) -> str | None:
    """The last name of ``x`` or ``a.b.x``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _unwrap(node: ast.expr) -> ast.expr:
    while isinstance(node, ast.Await):
        node = node.value
    return node


def _dump(node: ast.AST) -> str:
    """``ast.dump``, or a string equal to no other for code nested too deeply."""
    try:
        return ast.dump(node)
    except RecursionError:
        return f"<deep {id(node)}>"


def _mentions(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))


_Step = tuple[str, list[ast.expr], list[ast.keyword]]


def _method_chain(
    node: ast.expr, name: str, methods: frozenset[str] = _SELECT_METHODS
) -> list[_Step] | None:
    """For ``name.a(...).b(...)`` of select() methods, [(a, args, keywords), ...].

    ``methods``: the methods it may have, those of select() by default.
    """
    steps: list[_Step] = []
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr not in methods:
            return None
        steps.insert(0, (node.func.attr, node.args, node.keywords))
        node = node.func.value
    if not (steps and isinstance(node, ast.Name) and node.id == name):
        return None
    if any(_mentions(arg, name) for _, args, kws in steps for arg in [*args, *kws]):
        return None
    return steps


class _Scope:
    """Names bound in one function (or the module) and how often."""

    def __init__(self, node: ast.AST) -> None:
        self.assigned: dict[str, list[ast.AST]] = {}
        self.unknown: set[str] = set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                self.unknown.add(arg.arg)
            for extra in (args.vararg, args.kwarg):
                if extra is not None:
                    self.unknown.add(extra.arg)
        for child in _children(node):
            if isinstance(child, ast.Name) and isinstance(
                child.ctx, (ast.Store, ast.Del)
            ):
                self.assigned.setdefault(child.id, []).append(child)
            elif isinstance(child, (ast.Global, ast.Nonlocal)):
                self.unknown.update(child.names)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    self.unknown.add((alias.asname or alias.name).split(".")[0])
            elif (
                isinstance(child, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
                and child.name
            ):
                self.unknown.add(child.name)
            elif isinstance(child, ast.MatchMapping) and child.rest:
                self.unknown.add(child.rest)
        self.values: dict[str, tuple[ast.expr, int]] = {}
        self.all_values: dict[str, list[tuple[ast.expr, int]]] = {}
        for child in _children(node):
            if isinstance(child, ast.Assign) and len(child.targets) == 1:
                target, value = child.targets[0], child.value
            elif isinstance(child, ast.AnnAssign) and child.value is not None:
                target, value = child.target, child.value
            else:
                continue
            if isinstance(target, ast.Name):
                self.values[target.id] = (value, child.lineno)
                self.all_values.setdefault(target.id, []).append((value, child.lineno))

    def value(self, name: str, before: int) -> tuple[ast.expr, int] | None:
        """(value, line) of a name assigned exactly once, above line ``before``.

        Names in the value are looked up above that line in turn, so a lookup
        always moves up the file and cannot go round in a circle.
        """
        if name in self.unknown or len(self.assigned.get(name, ())) != 1:
            return None
        found = self.values.get(name)
        if found is None or found[1] >= before:
            return None
        return found

    def steps(
        self, name: str, before: int, methods: frozenset[str] = _SELECT_METHODS
    ) -> list[tuple[ast.expr, int]] | None:
        """``x = start`` then only ``x = x.method(...)``, all above line ``before``.

        The (value, line) of each assignment in source order, or None when the
        name is bound in any other way, or again at or below ``before``.
        """
        if name in self.unknown:
            return None
        found = self.all_values.get(name, [])
        if len(found) < 2 or len(found) != len(self.assigned.get(name, ())):
            return None
        if any(line >= before for _, line in found):
            return None
        first, *rest = found
        if _mentions(first[0], name) or not all(
            _method_chain(value, name, methods) is not None for value, _ in rest
        ):
            return None
        return found


class _File:
    def __init__(self, path: str, source: str, models: Models) -> None:
        self.path = path
        self.models = models
        # the code's own warnings (an invalid escape) are not the check's
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.tree = ast.parse(source, filename=path)
        self.ignored = _ignored_lines(source)
        self.parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
        self.from_imports: dict[str, str] = {}  # name -> module.name
        self.module_imports: dict[str, str] = {}  # name -> module
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    full = f"{node.module}.{alias.name}"
                    self.from_imports[alias.asname or alias.name] = full
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.module_imports[alias.asname] = alias.name
                    else:
                        top = alias.name.split(".")[0]
                        self.module_imports[top] = top
        # names under which SQLAlchemy's functions are reached: sa, orm, ...
        self.namespaces = frozenset(
            name
            for name, full in [*self.module_imports.items(), *self.from_imports.items()]
            if full.split(".")[0] in _LIBRARIES
        ) | frozenset(self._flask_sqlalchemy())
        # the lines as ast numbers them: not str.splitlines, which also splits
        # at a form feed or a line separator inside a string or a comment
        self.lines = re.split(r"\r\n|\r|\n", source)
        self.findings: dict[tuple[int, tuple[str, ...]], Finding] = {}
        self.loaded: dict[str, int] = {}
        # the queries the scope runs, with what their options load
        self.executed: list[tuple[_Query, _Covered]] = []
        # lines of calls that may expire or drop loaded objects (commit, ...)
        self.expiring: list[int] = []
        self.suppressed: set[tuple[int, tuple[str, ...]]] = set()
        self.ignore_imported = any(
            full.split(".")[0] == "pytest_queryguard"
            for full in [*self.from_imports.values(), *self.module_imports.values()]
        )
        self.functions = {
            node.name: node
            for node in self.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.module_assigned = frozenset(_Scope(self.tree).assigned)
        self.prefetches_by_hand = any(
            isinstance(node, ast.Call)
            and _name(node.func) == "prefetch_related_objects"
            for node in ast.walk(self.tree)
        )

    # -- names --

    def mapped(self, node: ast.expr) -> MappedClass | None:
        """The mapped class an expression names, when it is unambiguous."""
        models = self.models
        if isinstance(node, ast.Name):
            full = self.from_imports.get(node.id)
            if full is not None:
                found = models.classes.get(full)
                return found or models.unique(full.rsplit(".", 1)[1])
            return models.unique(node.id)
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                module = self.module_imports.get(node.value.id, node.value.id)
                found = models.classes.get(f"{module}.{node.attr}")
                if found is not None:
                    return found
            return models.unique(node.attr)
        return None

    def _flask_sqlalchemy(self) -> Iterator[str]:
        """Module-level ``db = SQLAlchemy(...)``: ``db.select`` is SQLAlchemy's."""
        for node in self.tree.body:
            if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
                continue
            func = node.value.func
            if isinstance(func, ast.Name):
                full = self.from_imports.get(func.id, "")
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                module = self.module_imports.get(func.value.id, "")
                full = f"{module}.{func.attr}"
            else:
                continue
            if full == "flask_sqlalchemy.SQLAlchemy":
                yield from (t.id for t in node.targets if isinstance(t, ast.Name))

    @property
    def uses_sqlmodel(self) -> bool:
        """Whether the module imports SQLModel (whose sessions have ``exec``)."""
        imported = [*self.module_imports.values(), *self.from_imports.values()]
        return any(full.split(".")[0] == "sqlmodel" for full in imported)

    def is_sqlalchemy(self, func: ast.expr, name: str) -> bool:
        """Whether ``func`` is SQLAlchemy's (or SQLModel's) ``name``, by the imports."""
        if isinstance(func, ast.Name):
            full = self.from_imports.get(func.id, "")
            return full.split(".")[0] in _LIBRARIES and full.endswith(f".{name}")
        if isinstance(func, ast.Attribute) and func.attr == name:
            base: ast.expr = func.value
            while isinstance(base, ast.Attribute):
                base = base.value
            return isinstance(base, ast.Name) and base.id in self.namespaces
        return False

    # -- queries --

    def statement(
        self, node: ast.expr, scope: _Scope, line: int, depth: int = 0
    ) -> _Query | None:
        """``select(C)`` with methods that keep it a select of C."""
        if depth > _MAX_DEPTH:
            return None
        node = _unwrap(node)
        if isinstance(node, ast.Name):
            found = scope.value(node.id, line)
            if found is not None:
                return self.statement(found[0], scope, found[1], depth + 1)
            # stmt = select(C); stmt = stmt.where(...); stmt = stmt.options(...):
            # every step counts, also one in a branch (an option it may add is
            # taken as added, so it can only hide a finding)
            steps = scope.steps(node.id, line)
            if steps is None:
                return None
            (start, start_line), *rest = steps
            query = self.statement(start, scope, start_line, depth + 1)
            for value, _ in rest:
                for method, args, keywords in _method_chain(value, node.id) or ():
                    if query is None:
                        return None
                    query = query.then(method, args, keywords)
            return query
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        if self.is_sqlalchemy(func, "select"):
            if len(node.args) != 1 or node.keywords:
                return None
            cls = self.entity(node.args[0], scope, line)
            return None if cls is None else _Query(cls, (), node.lineno)
        if isinstance(func, ast.Attribute) and func.attr in _SELECT_METHODS:
            base = self.statement(func.value, scope, line, depth + 1)
            if base is None:
                return None
            return base.then(func.attr, node.args, node.keywords)
        return None

    def entity(self, node: ast.expr, scope: _Scope, line: int) -> MappedClass | None:
        """The class of ``C``, ``aliased(C)`` or ``with_polymorphic(C, ...)``.

        An alias is a variable assigned once in the function, or the call itself.
        """
        cls = self.mapped(node)
        if cls is not None and cls.django:
            return None  # a Django model in select() or query(): not followed
        if cls is not None or isinstance(node, ast.Attribute):
            return cls
        if isinstance(node, ast.Name):
            found = scope.value(node.id, line)
            if found is None:
                return None
            node = found[0]
        if (
            isinstance(node, ast.Call)
            and node.args
            and any(
                self.is_sqlalchemy(node.func, name)
                for name in ("aliased", "with_polymorphic")
            )
        ):
            cls = self.mapped(node.args[0])
            return None if cls is None or cls.django else cls
        return None

    def source(
        self, node: ast.expr, scope: _Scope, line: int, depth: int = 0
    ) -> tuple[str, _Query] | None:
        """("entities" | "rows" | "query", query) for an expression, or None."""
        if depth > _MAX_DEPTH:
            return None
        node = _unwrap(node)
        if isinstance(node, ast.Name):
            found = scope.value(node.id, line)
            if found is None:
                return self.queryset_steps(node.id, scope, line, depth)
            return self.source(found[0], scope, found[1], depth + 1)
        if isinstance(node, ast.Attribute):
            # a Django manager: Book.objects
            cls = self.mapped(node.value)
            if cls is not None and cls.django:
                loads = cls.managers.get(node.attr)
                if loads is None or self.rebound(node.value, scope):
                    return None
                return "manager", _Query(
                    cls, (), node.lineno, loads=loads, manager=node.attr
                )
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            # a slice of a Django queryset: Book.objects.all()[:10]
            base = self.source(node.value, scope, line, depth + 1)
            return base if base is not None and base[0] == "queryset" else None
        if isinstance(node, ast.Attribute) and node.attr == "query":
            # Flask-SQLAlchemy's Model.query
            cls = self.mapped(node.value)
            if cls is not None and not cls.django and "query" not in cls.attributes:
                # the scoped session of Flask-SQLAlchemy: the same for every class
                return "query", _Query(cls, (), node.lineno, session="Model.query")
            return None
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        if isinstance(func, ast.Name) and func.id in ("list", "tuple", "sorted"):
            if not node.args:
                return None
            inner = self.source(node.args[0], scope, line, depth + 1)
            if inner is None or inner[0] in ("rows", "manager"):
                return None
            return "entities", inner[1]
        if not isinstance(func, ast.Attribute):
            return None
        method = func.attr
        if method in ("scalars", "stream_scalars") and node.args:
            query = self.statement(node.args[0], scope, line)
            if query is None:
                return None
            return "entities", query.run_by(node, func.value)
        if method in ("execute", "stream") and node.args:
            query = self.statement(node.args[0], scope, line)
            return None if query is None else ("rows", query.run_by(node, func.value))
        if method == "exec" and node.args and self.uses_sqlmodel:
            # SQLModel's Session.exec(select(C)) returns C objects, not rows
            query = self.statement(node.args[0], scope, line)
            if query is None:
                return None
            return "entities", query.run_by(node, func.value)
        if method == "query":
            if len(node.args) != 1 or node.keywords:
                return None
            cls = self.entity(node.args[0], scope, line)
            if cls is None:
                return None
            return "query", _Query(cls, (), node.lineno, session=_dump(func.value))
        base = self.source(func.value, scope, line, depth + 1)
        if base is None:
            return None
        kind, query = base
        if kind in ("manager", "queryset"):
            if method not in _QUERYSET_METHODS:
                return None
            return "queryset", query.django(method, node.args, node.keywords)
        if method == "scalars" and not node.args and kind == "rows":
            return "entities", query
        if method in _RESULT_METHODS:
            return ("entities" if kind == "query" else kind), query
        if kind == "query" and method in _SELECT_METHODS:
            return kind, query.then(method, node.args, node.keywords)
        return None

    def rebound(self, node: ast.expr, scope: _Scope) -> bool:
        """Whether a name is assigned in the function or the module.

        ``Book = apps.get_model("library", "Book")`` in a migration, or
        another class of the same name: not the model it is taken for.
        """
        if not isinstance(node, ast.Name):
            return False
        return node.id in scope.assigned or node.id in self.module_assigned

    def queryset_steps(
        self, name: str, scope: _Scope, line: int, depth: int
    ) -> tuple[str, _Query] | None:
        """``qs = Book.objects.all()`` then only ``qs = qs.filter(...)`` and the like.

        As for a statement built in steps: a lookup added in any step, also
        in an ``if``, counts.
        """
        steps = scope.steps(name, line, _QUERYSET_METHODS)
        if steps is None:
            return None
        (start, start_line), *rest = steps
        found = self.source(start, scope, start_line, depth + 1)
        if found is None or found[0] not in ("manager", "queryset"):
            return None
        query = found[1]
        for value, _ in rest:
            chain = _method_chain(value, name, _QUERYSET_METHODS) or []
            for method, args, keywords in chain:
                query = query.django(method, args, keywords)
        return "queryset", query

    # -- loops --

    def scan(self) -> None:
        scopes = [(self.tree, "<module>"), *_functions(self.tree, "")]
        for node, function in scopes:
            scope = _Scope(node)
            self.executed = []
            self.expiring = [
                child.lineno
                for child in _children(node)
                if isinstance(child, ast.Call) and _name(child.func) in _EXPIRING
            ]
            self.loaded = self.queried(node, scope)
            by_hand = self.by_hand(node)
            # Django's prefetch_related_objects(objects, ...): which objects
            # and lookups is not followed, so no Django loop is reported in a
            # file that calls it
            follow_django = not self.prefetches_by_hand
            for child in _children(node):
                for loop in _loops(child):
                    var, iterable = _target(loop)
                    if var is None or iterable is None:
                        continue
                    found = self.source(iterable, scope, loop.line)
                    if found is None or found[0] in ("rows", "manager"):
                        continue
                    query = found[1]
                    if query.loads is not None and (
                        not follow_django or self.passed_on(iterable, node, loop.line)
                    ):
                        continue
                    sets = by_hand.get(_loop_key(loop, iterable), [])
                    binding = _Binding(
                        query.cls,
                        (),
                        (),
                        query,
                        loop.line,
                        frozenset(k for at, _, k in sets if at < loop.line),
                        tuple((line, k) for at, line, k in sets if at == loop.line),
                    )
                    self.loop(loop, var, binding, function)

    def passed_on(self, iterable: ast.expr, node: ast.AST, line: int) -> bool:
        """Whether a variable looped over was given to a function before the loop.

        That function may set or prefetch what its objects load
        (``prefetch_related_objects()`` in a helper); ``len()``, ``list()``
        and the like do not.
        """
        if not isinstance(iterable, ast.Name):
            return False
        for child in _children(node):
            if not (isinstance(child, ast.Call) and child.lineno < line):
                continue
            if isinstance(child.func, ast.Name) and child.func.id in _HARMLESS:
                continue
            values = [*child.args, *(k.value for k in child.keywords)]
            if any(
                isinstance(value, ast.Starred)
                and isinstance(value.value, ast.Name)
                and value.value.id == iterable.id
                or isinstance(value, ast.Name)
                and value.id == iterable.id
                for value in values
            ):
                return True
        return False

    def by_hand(self, node: ast.AST) -> dict[str, list[tuple[int, int, str]]]:
        """Per variable looped over, the relationships set on each of its objects.

        ``session.refresh(obj, ["rel"])`` or ``set_committed_value(obj, "rel",
        value)`` in a loop's body, with the loop variable, directly or through
        a function of the same module that the loop calls with it, or an
        assignment ``obj.rel = value``: the later loops over the same
        variable, and the reads after that call in the same loop, find it
        loaded. (line of the loop, line of the call, name).
        """
        found: dict[str, list[tuple[int, int, str]]] = {}
        for child in _children(node):
            for loop in _loops(child):
                var, iterable = _target(loop)
                if var is None or iterable is None:
                    continue
                sets = found.setdefault(_loop_key(loop, iterable), [])
                for part in loop.body:
                    for call in ast.walk(part):
                        if isinstance(call, ast.Call):
                            sets.extend(
                                (loop.line, call.lineno, key)
                                for key in self.names_set(call, var)
                            )
                        elif (
                            isinstance(call, ast.Attribute)
                            and isinstance(call.ctx, ast.Store)
                            and isinstance(call.value, ast.Name)
                            and call.value.id == var
                        ):
                            sets.append((loop.line, call.lineno, call.attr))
        return found

    def names_set(self, call: ast.Call, var: str, depth: int = 0) -> set[str]:
        """The relationships ``call`` sets on ``var`` (see ``by_hand``)."""
        positions = [
            i
            for i, arg in enumerate(call.args)
            if isinstance(arg, ast.Name) and arg.id == var
        ]
        if not positions:
            return set()
        name = _name(call.func)
        if name == "refresh" and positions == [0]:
            values = [
                *call.args[1:2],
                *(k.value for k in call.keywords if k.arg == "attribute_names"),
            ]
            return set(_strings(values))
        if name == "set_committed_value" and positions == [0]:
            return set(_strings(call.args[1:2]))
        function = (
            self.functions.get(call.func.id)
            if isinstance(call.func, ast.Name)
            else None
        )
        keys: set[str] = set()
        if depth or function is None:
            return keys
        params = [a.arg for a in [*function.args.posonlyargs, *function.args.args]]
        for i in positions:
            if i < len(params):
                for inner in ast.walk(function):
                    if isinstance(inner, ast.Call):
                        keys |= self.names_set(inner, params[i], depth + 1)
        return keys

    def held(self, call: ast.AST, node: ast.AST, scope: _Scope, query: _Query) -> bool:
        """Whether the objects a query loads stay in its Session's identity map.

        Its result is assigned to a variable (the identity map holds objects
        weakly), in a statement that always runs (not in an ``if`` or a loop),
        and its session and the names in its filters are bound once.
        """
        parent = self.parents.get(call)
        if not isinstance(parent, (ast.Assign, ast.AnnAssign)):
            return False
        stmt: ast.AST = parent
        while stmt is not node:
            up = self.parents.get(stmt)
            if up is None or not (
                up is node or isinstance(up, (ast.With, ast.AsyncWith, ast.Try))
            ):
                return False
            if isinstance(up, ast.Try) and not any(s is stmt for s in up.body):
                return False
            stmt = up
        names = {*query.criteria_names}
        if query.session_name is not None:
            names.add(query.session_name)
        return all(
            len(scope.assigned.get(name, ())) + (name in scope.unknown) <= 1
            for name in names
        )

    def queried(self, node: ast.AST, scope: _Scope) -> dict[str, int]:
        """The first line at which the scope queries all rows of each class."""
        loaded: dict[str, int] = {}
        for child in _children(node):
            if not isinstance(child, ast.Call):
                continue
            parent = self.parents.get(child)
            if isinstance(parent, ast.Attribute) and parent.value is child:
                continue  # part of a longer chain, which is looked at as a whole
            query = self.statement(child, scope, child.lineno + 1)
            if query is None:
                found = self.source(child, scope, child.lineno + 1)
                query = None if found is None else found[1]
                if query is not None and self.held(child, node, scope, query):
                    covered = _coverage(query.options, self.namespaces)
                    self.executed.append((query, covered))
            # (not Django's: it has no identity map, a row is loaded again)
            if query is not None and not query.filtered and not query.cls.django:
                old = loaded.get(query.cls.full, child.lineno)
                loaded[query.cls.full] = min(old, child.lineno)
        return loaded

    def loop(self, loop: _Loop, var: str, binding: _Binding, function: str) -> None:
        if _reassigned(loop.body, var):
            return
        names: list[ast.Name] = []
        inner: list[_Loop] = list(loop.inner)
        statements = [n for n in loop.body if isinstance(n, ast.stmt)]
        ends = _ends(statements, nested_loop=False)
        for node in loop.body:
            _collect(node, var, False, ends, names, inner)
        covered: _Covered | Loads = binding.query.loads or _coverage(
            binding.query.options, self.namespaces
        )
        for name in names:
            self.access(name, binding, function, covered)
        for nested in inner:
            nested_var, iterable = _target(nested)
            if nested_var is None or iterable is None:
                continue
            bound = self.follow(iterable, var, binding)
            if bound is not None and not bound[1].scalar:
                cls = self.models.classes.get(bound[1].target)
                if cls is None:
                    continue
                rel, outer = bound[1], bound[2]
                keys = (*outer.keys, rel.key)
                loads = self.target_loads(rel)
                child = _Binding(
                    cls,
                    (*outer.path, (f"{bound[0].name}.{rel.key}", False)),
                    keys,
                    binding.query,
                    nested.line,
                    lookups=(*outer.lookups, rel.lookup),
                    step_loads=outer.step_loads
                    + (() if loads is None else ((len(keys), loads),)),
                    back=rel.back,
                )
                self.loop(nested, nested_var, child, function)

    def target_loads(
        self,
        rel: Relationship,
        query: Loads | None = None,
        lookups: tuple[str, ...] = (),
    ) -> Loads | None:
        """What the objects of a Django relation load by their manager.

        None also for a step that the loop's query joins with
        select_related(): those objects come from the join, without a manager.
        """
        target = self.models.classes.get(rel.target)
        if target is None or (query is not None and query.joins(lookups)):
            return None
        return target.base_loads if rel.scalar else target.default_loads

    def follow(
        self, node: ast.expr, var: str, binding: _Binding
    ) -> tuple[MappedClass, Relationship, _Binding] | None:
        """For ``var.a.b`` (relationships), the last class, relationship and path.

        A Django related manager with its ``all()``: ``var.a.b.all()``.
        """
        node = _unwrap(node)
        called = _manager_call(node, ("all",))
        if called is not None:
            node = called
        attrs: list[str] = []
        while isinstance(node, ast.Attribute):
            attrs.insert(0, node.attr)
            node = node.value
        if not (isinstance(node, ast.Name) and node.id == var) or not attrs:
            return None
        cls, path, keys = binding.cls, binding.path, binding.keys
        lookups, step_loads, back = binding.lookups, binding.step_loads, binding.back
        if attrs[0] == "awaitable_attrs":
            attrs = attrs[1:]
        last: tuple[MappedClass, Relationship, _Binding] | None = None
        for i, attr in enumerate(attrs):
            rel = cls.relationships.get(attr)
            if rel is None or (back and attr == back):
                return None  # (back to an object of an outer loop: not followed)
            last = (
                cls,
                rel,
                _Binding(
                    cls,
                    path,
                    keys,
                    binding.query,
                    0,
                    lookups=lookups,
                    step_loads=step_loads,
                ),
            )
            if i < len(attrs) - 1:
                if not rel.scalar:
                    return None
                path = (*path, (f"{cls.name}.{attr}", True))
                keys = (*keys, attr)
                lookups = (*lookups, rel.lookup)
                loads = self.target_loads(rel, binding.query.loads, lookups)
                if loads is not None:
                    step_loads = (*step_loads, (len(keys), loads))
                back = rel.back
                target = self.models.classes.get(rel.target)
                if target is None:
                    return None
                cls = target
        if last is not None and last[1].manager != (called is not None):
            return None  # a manager without all(), or all() of something else
        return last

    def access(
        self,
        name: ast.Name,
        binding: _Binding,
        function: str,
        covered: _Covered | Loads,
    ) -> None:
        cls, path, keys = binding.cls, binding.path, binding.keys
        lookups, step_loads, back = binding.lookups, binding.step_loads, binding.back
        node: ast.AST = name
        parent = self.parents.get(node)
        if (
            isinstance(parent, ast.Attribute)
            and parent.value is node
            and parent.attr == "awaitable_attrs"
        ):
            node, parent = parent, self.parents.get(parent)
        while isinstance(parent, ast.Attribute) and parent.value is node:
            proxy = cls.proxies.get(parent.attr)
            rel = cls.relationships.get(parent.attr if proxy is None else proxy)
            if rel is None or not isinstance(parent.ctx, ast.Load):
                return
            if back and rel.key == back:
                # Django set it when it loaded this object: the object just
                # come from (book.author in a loop over author.books.all())
                return
            if rel.manager:
                # obj.tags runs nothing; obj.tags.all() (or count, exists) does,
                # and a prefetch_related() lookup answers it, unless a method
                # such as filter() makes a new query of it (not followed)
                up = self.parents.get(parent)
                call = self.parents.get(up) if up is not None else None
                if not (
                    isinstance(call, ast.Call)
                    and _manager_call(call, _PREFETCHED) is parent
                ):
                    return
                after = self.parents.get(call)
                if (
                    isinstance(after, ast.Attribute)
                    and after.value is call
                    and after.attr not in _PREFETCHED
                ):
                    return
            label = f"{cls.name}.{rel.key}"
            path = (*path, (label, rel.scalar))
            keys = (*keys, rel.key)
            lookups = (*lookups, rel.lookup)
            # a many-to-one whose targets the function loaded (all of them,
            # without a filter) before the loop is usually answered from the
            # identity map, without a query (not
            # counted when the target is the class of the loop's own query,
            # which may have been built before the loop)
            preloaded = (
                rel.scalar
                and rel.target != binding.query.cls.full
                and self.loaded.get(rel.target, 1 << 31) < binding.loop_line
            )
            # set or refreshed per object by the function (the loop's own
            # objects only), or loaded by an earlier query of the same rows
            preloaded = (
                preloaded
                or (
                    len(keys) == 1
                    and (
                        rel.key in binding.by_hand
                        or any(
                            line < parent.lineno and key == rel.key
                            for line, key in binding.set_in_loop
                        )
                    )
                )
                or any(
                    earlier.line < binding.query.line
                    and earlier.includes(binding.query)
                    and loads.covers(keys)
                    and not any(
                        earlier.line < line < binding.query.line
                        for line in self.expiring
                    )
                    for earlier, loads in self.executed
                )
            )
            # Django: loaded by the manager an object on the way came from
            preloaded = preloaded or any(
                loads.covers(keys[n:], lookups[n:]) for n, loads in step_loads
            )
            if isinstance(covered, Loads):
                loaded = covered.covers(keys, lookups)
            else:
                loaded = covered.covers(keys)
            if rel.lazy and not preloaded and not loaded:
                self.report(parent, binding, function, path, lookups)
            if not rel.scalar or proxy is not None:
                return
            target = self.models.classes.get(rel.target)
            if target is None:
                return
            loads = self.target_loads(rel, binding.query.loads, lookups)
            if loads is not None:
                step_loads = (*step_loads, (len(keys), loads))
            back = rel.back
            cls, node, parent = target, parent, self.parents.get(parent)

    def report(
        self,
        node: ast.Attribute,
        binding: _Binding,
        function: str,
        path: tuple[tuple[str, bool], ...],
        lookups: tuple[str, ...],
    ) -> None:
        if self.in_ignore_block(node, path[-1][0]):
            return
        key = (binding.loop_line, tuple(label for label, _ in path))
        line = getattr(node, "end_lineno", None) or node.lineno
        if (
            binding.loop_line in self.ignored
            or line in self.ignored
            or node.lineno in self.ignored
        ):
            self.suppressed.add(key)
            return
        end = getattr(node, "end_col_offset", None) or node.col_offset
        # the offsets of ast are in UTF-8 bytes; the columns are in characters
        start = end - len(node.attr.encode("utf-8"))
        text = self.lines[line - 1] if 0 < line <= len(self.lines) else ""
        column = len(text.encode("utf-8")[:start].decode("utf-8", "replace")) + 1
        finding = Finding(
            file=self.path,
            line=line,
            column=column,
            loop_line=binding.loop_line,
            query_line=binding.query.line,
            function=function,
            root=binding.query.cls.name,
            path=path,
            django=binding.query.loads is not None,
            manager=binding.query.manager,
            lookups=lookups,
        )
        old = self.findings.get(key)
        if old is None or (finding.line, finding.column) < (old.line, old.column):
            self.findings[key] = finding

    def in_ignore_block(self, node: ast.AST, label: str) -> bool:
        """Whether ``node`` runs inside pytest-queryguard's ``ignore()`` for this rule.

        A ``with ignore(...)`` block around it, or ``@ignore(...)`` on a function
        around it: the plugin leaves out a relationship-load whose lazy loads
        all ran there. ``label`` is the relationship the finding names.
        """
        if not self.ignore_imported:
            return False
        child, parent = node, self.parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                blocks = [item.context_expr for item in parent.items]
                inside = any(stmt is child for stmt in parent.body)
            elif isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                blocks, inside = parent.decorator_list, True
            else:
                blocks, inside = [], False
            if inside and any(self.ignores(block, label) for block in blocks):
                return True
            child, parent = parent, self.parents.get(parent)
        return False

    def ignores(self, node: ast.expr, label: str) -> bool:
        """Whether ``node`` is ``ignore(...)`` of pytest-queryguard for this rule.

        With ``label=``, also whether a pattern matches ``label``; arguments
        it cannot read may be for this finding, so they count as a match.
        """
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            full = self.from_imports.get(func.id, "")
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            full = f"{self.module_imports.get(func.value.id, '')}.{func.attr}"
        else:
            return False
        if full not in ("pytest_queryguard.ignore", "pytest_queryguard.blocks.ignore"):
            return False
        labels = next((kw.value for kw in node.keywords if kw.arg == "label"), None)
        if isinstance(labels, ast.Constant) and labels.value is None:
            labels = None  # label=None: no label
        options = any(kw.arg is None for kw in node.keywords)  # ignore(**options)
        if not _kind_may_match(node.args, labels is not None or options):
            return False
        if labels is None:
            return True  # a label in **options may be this one, or none
        return _label_may_match(labels, label)

    def results(self) -> list[Finding]:
        return [f for k, f in self.findings.items() if k not in self.suppressed]


def _kind_may_match(args: Sequence[ast.expr], labelled: bool) -> bool:
    """Whether the kinds of an ``ignore()`` call may match the plugin's kind."""
    if not args:
        return labelled  # ignore(label=...) is for every kind
    for arg in args:
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return True  # kinds it cannot read: may be this one
        if fnmatchcase(_PLUGIN_KIND, arg.value):
            return True
    return False


def _label_may_match(node: ast.expr, label: str) -> bool:
    """Whether ``label=`` of an ``ignore()`` call may match ``label``."""
    patterns = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
    for pattern in patterns:
        if not (isinstance(pattern, ast.Constant) and isinstance(pattern.value, str)):
            return True  # a pattern it cannot read: may be this one
        if label_matches(pattern.value, label):
            return True
    return False


def _functions(node: ast.AST, prefix: str) -> Iterator[tuple[ast.AST, str]]:
    """Every function below ``node`` with its qualified name, in source order."""
    stack = [(ast.iter_child_nodes(node), prefix)]
    while stack:
        children, prefix = stack[-1]
        for child in children:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + child.name
                yield child, name
                stack.append((ast.iter_child_nodes(child), f"{name}.<locals>."))
            elif isinstance(child, ast.ClassDef):
                stack.append((ast.iter_child_nodes(child), f"{prefix}{child.name}."))
            else:
                stack.append((ast.iter_child_nodes(child), prefix))
            break
        else:
            stack.pop()


def _manager_call(node: ast.expr, methods: Iterable[str]) -> ast.expr | None:
    """``x`` for ``x.method()`` without arguments, with ``method`` in ``methods``."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in methods
        and not node.args
        and not node.keywords
    ):
        return node.func.value
    return None


def _loop_key(loop: _Loop, iterable: ast.expr) -> str:
    """The variable a loop goes over, or the loop itself for anything else."""
    return iterable.id if isinstance(iterable, ast.Name) else f"<loop {id(loop.iter)}>"


def _target(loop: _Loop) -> tuple[str | None, ast.expr | None]:
    """(loop variable, iterable), looking through ``enumerate()``."""
    target, iterable = loop.target, loop.iter
    if isinstance(target, ast.Name):
        return target.id, iterable
    call = _unwrap(iterable)
    if (
        isinstance(target, ast.Tuple)
        and len(target.elts) == 2
        and isinstance(target.elts[1], ast.Name)
        and isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "enumerate"
        and call.args
    ):
        return target.elts[1].id, call.args[0]
    return None, None


def _reassigned(body: Iterable[ast.AST], var: str) -> bool:
    """Whether the loop body binds ``var`` again, in any way.

    A nested def or class binds its own name here, and rebinds ``var`` from
    its body only through ``nonlocal``; other bindings in its body are its
    own. A comprehension's target still counts (conservative).
    """
    stack = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, _SCOPES):
            if _binds(node, var) or any(
                isinstance(inner, ast.Nonlocal) and var in inner.names
                for inner in ast.walk(node)
            ):
                return True
            continue
        if _binds(node, var):
            return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _binds(node: ast.AST, var: str) -> bool:
    """Whether a node binds (or deletes) the name ``var``."""
    if isinstance(node, ast.Name):
        return node.id == var and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(
        node,
        (ast.MatchAs, ast.MatchStar, ast.ExceptHandler, ast.FunctionDef,
         ast.AsyncFunctionDef, ast.ClassDef),
    ):  # fmt: skip
        return node.name == var
    if isinstance(node, ast.MatchMapping):
        return node.rest == var
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return any(
            (alias.asname or alias.name.split(".")[0]) == var for alias in node.names
        )
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return var in node.names
    return False


def _ends(block: Sequence[ast.stmt], nested_loop: bool) -> bool:
    """Whether a block leaves the loop: it runs at most once per loop."""
    for stmt in block:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return True
        if isinstance(stmt, ast.Break) and not nested_loop:
            return True
        # the else of a nested loop runs in this loop: its break leaves this one
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)) and _ends(
            stmt.orelse, nested_loop
        ):
            return True
        if isinstance(stmt, ast.If) and _if_ends(stmt, nested_loop):
            return True
    return False


def _if_ends(stmt: ast.If, nested_loop: bool) -> bool:
    """Whether every branch of an if (and its elif chain) leaves the loop."""
    while _ends(stmt.body, nested_loop):
        orelse = stmt.orelse
        if len(orelse) == 1 and isinstance(orelse[0], ast.If):
            stmt = orelse[0]  # an elif: a loop, not one call per branch
            continue
        return _ends(orelse, nested_loop)
    return False


def _collect(
    node: ast.AST,
    var: str,
    nested_loop: bool,
    ends: bool,
    names: list[ast.Name],
    inner: list[_Loop],
) -> None:
    """Uses of ``var`` that run once per iteration, and the loops inside.

    In source order, without recursion (see ``_children``).
    """
    stack = [(node, nested_loop, ends)]
    while stack:
        node, nested_loop, ends = stack.pop()
        if isinstance(node, _SCOPES):
            continue
        if isinstance(node, ast.Name):
            if node.id == var and isinstance(node.ctx, ast.Load) and not ends:
                names.append(node)
            continue
        if not ends:
            inner.extend(_loops(node))
        is_loop = isinstance(node, (ast.For, ast.AsyncFor, ast.While))
        later: list[tuple[ast.AST, bool, bool]] = []
        for name, value in ast.iter_fields(node):
            if isinstance(value, list):
                if value and isinstance(value[0], ast.stmt):
                    # a break in a nested loop's body leaves only that loop
                    nested = nested_loop or (is_loop and name == "body")
                    block_ends = ends or _ends(value, nested)
                    later += [(item, nested, block_ends) for item in value]
                else:
                    later += [
                        (item, nested_loop, ends)
                        for item in value
                        if isinstance(item, ast.AST)
                    ]
            elif isinstance(value, ast.AST):
                later.append((value, nested_loop, ends))
        stack.extend(reversed(later))


@dataclass(frozen=True, slots=True)
class _Covered:
    everything: bool
    chains: tuple[tuple[tuple[str, str], ...], ...]

    def covers(self, keys: Sequence[str]) -> bool:
        """Whether the options load the last step of ``keys`` with the parents."""
        if self.everything:
            return True
        n = len(keys)
        named: list[str] = []  # strategies set for this path by name
        wildcard: list[str] = []  # ... and through a "*"
        for chain in self.chains:
            if len(chain) < n or chain[n - 1][1] == "defaultload":
                continue
            if all(chain[i][0] == keys[i] for i in range(n)):
                named.append(chain[n - 1][1])
            elif all(chain[i][0] in (keys[i], "*") for i in range(n)):
                wildcard.append(chain[n - 1][1])
        # lazyload(C.rel) overrides selectinload("*") for that relationship
        return any(s in _COVERING for s in (named or wildcard))


_Chain = tuple[tuple[str, str], ...]


def _coverage(options: Sequence[ast.expr], namespaces: frozenset[str]) -> _Covered:
    chains: list[_Chain] = []
    for option in options:
        parsed = _option(option, namespaces)
        if parsed is None:
            return _Covered(True, ())
        chains.extend(parsed[1])
    return _Covered(False, tuple(chains))


def _key(node: ast.expr) -> str | None:
    """The relationship key of ``C.rel``, ``C.rel.of_type(X)`` or ``"rel"``."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("of_type", "and_")
    ):
        node = node.func.value
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _option(
    node: ast.expr, namespaces: frozenset[str], depth: int = 0
) -> tuple[_Chain, list[_Chain]] | None:
    """(the current path, every path an option sets), or None if not understood.

    ``namespaces``: the names a function may be reached through (``orm`` in
    ``orm.selectinload``); a method of anything else (``opt.joinedload``, with
    ``opt`` a variable) is not understood.
    """
    if not isinstance(node, ast.Call) or depth > _MAX_DEPTH:
        return None
    func = node.func
    receiver: ast.expr | None = None
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Call):
            receiver = func.value
        else:
            base: ast.expr = func.value
            while isinstance(base, ast.Attribute):
                base = base.value
            if not (isinstance(base, ast.Name) and base.id in namespaces):
                return None
    name = _name(func)
    if name is None:
        return None
    if receiver is None:
        if name == "Load":
            return (), []
        if name in _COLUMN:
            return (), []
        if name in _COVERING or name in _LAZY:
            if len(node.args) != 1:
                return None
            key = _key(node.args[0])
            if key is None:
                return None
            first: _Chain = ((key, name),)
            return first, [first]
        return None
    parsed = _option(receiver, namespaces, depth + 1)
    if parsed is None:
        return None
    current, chains = parsed
    if name in _COLUMN:
        return current, chains
    if name in _COVERING or name in _LAZY:
        if len(node.args) != 1:
            return None
        key = _key(node.args[0])
        if key is None:
            return None
        path = (*current, (key, name))
        return path, [*chains, path]
    if name == "options":
        found = list(chains)
        for arg in node.args:
            sub = _option(arg, namespaces, depth + 1)
            if sub is None:
                return None
            found += [(*current, *chain) for chain in sub[1]]
        return current, found
    return None


def _strings(nodes: Iterable[ast.expr]) -> Iterator[str]:
    """String constants, also inside a list, tuple or set display."""
    for node in nodes:
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            yield from _strings(node.elts)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _ignored_lines(source: str) -> set[int]:
    lines: set[int] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT and _IGNORE.search(token.string):
                lines.add(token.start[0])
    except (tokenize.TokenError, SyntaxError):
        pass
    return lines


# --- files ---


def python_files(paths: Iterable[Path]) -> list[Path]:
    """The files to check, each once (``app app/models.py`` names one twice)."""
    found: list[Path] = []
    for path in paths:
        if path.is_dir():
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(
                    d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS
                )
                found += [Path(root, f) for f in sorted(files) if f.endswith(".py")]
        elif path.exists():
            found.append(path)
        else:
            raise LintError(f"{path} does not exist")
    seen: set[Path] = set()
    unique = []
    for path in found:
        key = path.resolve()
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def display_path(path: Path) -> str:
    """The path of a checked file in the report, the same however it was spelled.

    Relative to the working directory, from the resolved file (``.``, ``..``
    and symlinks taken out). One exception, as in ``_github_path``: a file
    named by a relative path through a symlink to a directory outside the
    working directory keeps that name (``../linked/a.py``) when it still
    leads to the same file. A file that has no relative path, on another
    Windows drive, is absolute.
    """
    cwd = os.getcwd()  # the physical directory, as abspath() and relpath() use
    try:
        resolved = os.path.realpath(path)
    except OSError:
        resolved = os.path.abspath(path)
    real_cwd = os.path.realpath(cwd)
    try:
        shown = os.path.relpath(resolved, real_cwd)
    except ValueError:  # another drive
        return Path(resolved).as_posix()
    if shown.startswith(os.pardir) and not path.is_absolute():
        written = os.path.relpath(os.path.abspath(path), cwd)
        if written != shown and os.path.realpath(os.path.join(cwd, written)) == (
            resolved
        ):
            shown = written
    return Path(shown).as_posix()


@dataclass(slots=True)
class Report:
    findings: list[Finding] = field(default_factory=list)
    files: int = 0
    errors: list[str] = field(default_factory=list)


def lint_source(source: str, path: str, models: Models) -> list[Finding]:
    """The findings in one file's source.

    Raises SyntaxError if it does not parse, and RecursionError when it is
    nested too deeply for :func:`ast.parse`.
    """
    file = _File(path, source, models)
    file.scan()
    return sorted(file.results(), key=lambda f: (f.line, f.column, f.path))


def lint(paths: Iterable[Path], models: Models) -> Report:
    report = Report()
    for path in python_files(paths):
        shown = display_path(path)
        report.files += 1
        try:
            # as Python reads it: a BOM or a PEP 263 coding declaration
            with tokenize.open(path) as handle:
                source = handle.read()
            report.findings += lint_source(source, shown, models)
        except (
            OSError,
            UnicodeDecodeError,
            SyntaxError,
            ValueError,
            RecursionError,  # code nested deeper than the recursion limit
        ) as exc:
            report.errors.append(f"{shown}: {exc}")
    report.findings.sort(key=lambda f: (f.file, f.line, f.column, f.path))
    return report


# --- output ---


def text(report: Report) -> str:
    lines: list[str] = []
    for f in report.findings:
        lines += [
            (
                f"{f.file}:{f.line}:{f.column}: {f.relationship} is lazy-loaded "
                "once per row (N+1)"
            ),
            (
                f"  in the loop at line {f.loop_line} over the query at line "
                f"{f.query_line} in {f.function}"
            ),
            f"  rule: {RULE_ID}  label: {f.relationship}",
            "  fix: load it with the parent query, e.g.",
            f"       {f.fix}",
            "",
        ]
    count = len(report.findings)
    lines.append(
        f"queryguard lint (experimental): {count} finding{'s' * (count != 1)} "
        f"in {report.files} file{'s' * (report.files != 1)}"
    )
    return "\n".join(lines) + "\n"


def to_json(report: Report) -> dict[str, Any]:
    return {
        "format": FORMAT_VERSION,
        "tool": {"name": "pytest-queryguard", "version": _version()},
        "files": report.files,
        "errors": report.errors,
        "findings": [f.to_json() for f in report.findings],
    }


_SARIF_RULE = {
    "id": RULE_ID,
    "name": "StaticRelationshipLoad",
    "shortDescription": {
        "text": "A lazy relationship is read in a loop over a query (experimental)"
    },
    "fullDescription": {
        "text": "Static check: a loop over the objects of an ORM query reads a "
        'lazy="select" relationship (or a Django relation), and the query has no '
        "loader option (select_related or prefetch_related lookup) for it, so "
        "each object may run one more query."
    },
    "help": {
        "text": "Load the relationship with the parent query: joinedload() for a "
        "many-to-one or one-to-one relationship, selectinload() for a collection; "
        "with Django, select_related() for a foreign key or one-to-one, "
        "prefetch_related() for a to-many relation.",
    },
    "helpUri": DOCS,
    "defaultConfiguration": {"level": sarif.LEVEL_WARNING},
    "properties": {"tags": ["performance", "database", "static"]},
}


def _sarif_uri(file: str, workspace: str | None) -> str | None:
    """The ``artifactLocation.uri`` of a finding's file.

    In GitHub Actions relative to the repository root, as the annotations of
    ``--format github`` are; outside it relative to the working directory. A
    file outside the repository (or, with no workspace, above the working
    directory) gets an absolute ``file://`` URI, which SARIF 2.1.0 allows
    without ``uriBaseId``, where a relative path with ``..`` would leave the
    base it is read against.
    """
    if workspace and not _inside(os.getcwd(), workspace):
        workspace = None  # another checkout, or a stale GITHUB_WORKSPACE
    path = _github_path(file, workspace)
    if os.path.isabs(path) or path == ".." or path.startswith("../"):
        return Path(os.path.abspath(file)).as_uri()
    return sarif.repo_path(path)


def _inside(path: str, root: str) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(root.strip()))
    except (ValueError, OSError):
        return False
    return True


def to_sarif(report: Report, *, workspace: str | None = None) -> dict[str, Any]:
    """The report as SARIF 2.1.0; ``workspace`` is ``GITHUB_WORKSPACE``.

    With the working directory outside the workspace, the paths stay relative
    to the working directory.

    The fingerprints come from the report's paths, which ``display_path``
    makes the same however a file was named on the command line.
    """
    results = []
    seen: dict[tuple[str, str, str | None, str | None], int] = {}
    for f in report.findings:
        path = _sarif_uri(f.file, workspace)
        if path is None:
            continue
        # not the line, which moves with every edit above it: the path, the
        # function and, for a repeat in the same function, its position
        identity = (RULE_ID, " -> ".join(f.labels), f.file, f.function)
        nth = seen[identity] = seen.get(identity, 0) + 1
        if nth > 1:
            identity = (*identity[:3], f"{f.function}#{nth}")
        digest = sarif.fingerprint(identity)
        results.append(
            {
                "ruleId": RULE_ID,
                "ruleIndex": 0,
                "level": sarif.LEVEL_WARNING,
                "message": {
                    "text": f"{f.relationship} is lazy-loaded once per row in the "
                    f"loop at line {f.loop_line}.\nFix: {f.fix}"
                },
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": path},
                            "region": {"startLine": f.line, "startColumn": f.column},
                        },
                        "logicalLocations": [{"name": f.function, "kind": "function"}],
                    }
                ],
                "partialFingerprints": {
                    "primaryLocationLineHash": f"{digest[:32]}:1",
                    sarif.FINGERPRINT_KEY: digest,
                },
                "properties": {"label": f.relationship, "loopLine": f.loop_line},
            }
        )
    return {
        "$schema": sarif.SCHEMA_URI,
        "version": sarif.SARIF_VERSION,
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "pytest-queryguard",
                        "version": _version(),
                        "informationUri": sarif.INFORMATION_URI,
                        "rules": [_SARIF_RULE],
                    }
                },
                "columnKind": "unicodeCodePoints",
                "results": results,
            }
        ],
    }


def _escape_data(value: str) -> str:
    """A workflow command's message: one line, with ``%`` escaped first."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    return _escape_data(value).replace(":", "%3A").replace(",", "%2C")


def _github_path(file: str, workspace: str | None) -> str:
    """The path of a finding relative to the repository root, for an annotation.

    In GitHub Actions (``workspace`` is ``GITHUB_WORKSPACE``) the file is
    made relative to the workspace, as the SARIF paths are: resolved, against
    the working directory when it is relative, or else as written (a symlink
    in the repository to a directory outside it). A file outside the
    workspace keeps its absolute path, and a relative one is made absolute
    (GitHub would read it from the repository root). A run outside GitHub
    Actions keeps the path the report has.
    """
    if not workspace or not workspace.strip():
        return file
    try:
        base = workspace.strip()
        absolute = os.path.abspath(file)
        for path, root in (
            (os.path.realpath(file), os.path.realpath(base)),
            (absolute, os.path.abspath(base)),
        ):
            try:
                return Path(path).relative_to(root).as_posix()
            except ValueError:
                pass
    except OSError:
        return file
    return file if os.path.isabs(file) else Path(absolute).as_posix()


def to_github(report: Report, workspace: str | None = None) -> str:
    """GitHub Actions workflow commands: one ``::warning`` annotation per finding.

    ``workspace`` is the value of ``GITHUB_WORKSPACE``, the repository root
    the paths are made relative to.
    """
    lines: list[str] = []
    for f in report.findings:
        path = _github_path(f.file, workspace)
        properties = ",".join(
            (
                f"file={_escape_property(path)}",
                f"line={f.line}",
                f"col={f.column}",
                f"title={_escape_property(f'N+1: {f.relationship} (queryguard)')}",
            )
        )
        message = (
            f"{f.relationship} is lazy-loaded once per row (N+1) in the loop at "
            f"line {f.loop_line} over the query at line {f.query_line} in "
            f"{f.function}.\nFix: load it with the parent query, e.g. {f.fix}\n"
            f"Rule: {RULE_ID}"
        )
        lines.append(f"::warning {properties}::{_escape_data(message)}")
    for error in report.errors:
        lines.append(f"::notice::{_escape_data(f'queryguard lint skipped {error}')}")
    count = len(report.findings)
    lines.append(
        f"queryguard lint (experimental): {count} finding{'s' * (count != 1)} "
        f"in {report.files} file{'s' * (report.files != 1)}"
    )
    return "\n".join(lines) + "\n"


def _version() -> str:
    from . import __version__

    return __version__


def render(report: Report, fmt: str) -> str:
    if fmt == "json":
        return json.dumps(to_json(report), indent=2, ensure_ascii=False) + "\n"
    if fmt == "sarif":
        return sarif.dumps(
            to_sarif(report, workspace=os.environ.get("GITHUB_WORKSPACE"))
        )
    if fmt == "github":
        return to_github(report, os.environ.get("GITHUB_WORKSPACE"))
    return text(report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pytest_queryguard.lint",
        description="Experimental static check: lazy relationships read in a loop "
        "over an ORM query (N+1). Imports the --models modules, or sets Django "
        "up with --django-settings.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="files or directories")
    parser.add_argument(
        "--models",
        action="append",
        default=[],
        metavar="MODULE",
        help="module that defines (or imports) the SQLAlchemy mapped classes; "
        "repeatable",
    )
    parser.add_argument(
        "--django-settings",
        metavar="MODULE",
        help="Django settings module (mysite.settings): sets Django up and reads "
        "the models of the installed apps",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "sarif", "github"),
        default="text",
        dest="fmt",
    )
    parser.add_argument("--output", type=Path, help="write the report here too")
    args = parser.parse_args(argv)
    if not args.models and not args.django_settings:
        parser.error("one of --models or --django-settings is required")
    # python -m puts the working directory on sys.path; a console script would not
    if "" not in sys.path and os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        models = load_models(args.models) if args.models else Models()
        if args.django_settings:
            from .lint_django import load_django_models

            load_django_models(args.django_settings, models)
        report = lint(args.paths, models)
    except LintError as exc:
        print(f"pytest-queryguard lint: {exc}", file=sys.stderr)
        return 2
    for error in report.errors:
        print(f"pytest-queryguard lint: skipped {error}", file=sys.stderr)
    output = render(report, args.fmt)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="backslashreplace")
    sys.stdout.write(output)
    if args.output is not None:
        try:
            args.output.write_text(output, encoding="utf-8")
        except OSError as exc:
            print(
                f"pytest-queryguard lint: cannot write {args.output}: {exc}",
                file=sys.stderr,
            )
            return 2
    return 1 if report.findings else 0


if __name__ == "__main__":
    # the main() of pytest_queryguard.lint, not of this copy run as __main__:
    # lint_django imports that one, and raises its LintError
    from pytest_queryguard.lint import main as _main

    raise SystemExit(_main())
