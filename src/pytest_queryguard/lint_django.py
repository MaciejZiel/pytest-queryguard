"""Django models for the static check: ``--django-settings mysite.settings``.

Sets Django up with the settings module, as ``manage.py`` does, and reads the
relations of every installed model from its ``_meta``: a forward foreign key
or one-to-one and a reverse one-to-one are single objects that a read loads
(``select_related``), a reverse foreign key, a many-to-many and a
``GenericRelation`` are related managers whose ``all()`` loads them
(``prefetch_related``), and a ``GenericForeignKey`` is a single object that
only ``prefetch_related`` loads. It also reads what the queryset of each
manager already loads (a manager whose ``get_queryset()`` calls
``select_related``), without running a query.
"""

from __future__ import annotations

import os
from typing import Any

from .lint import LintError, Loads, MappedClass, Models, Relationship


def _full_name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def load_django_models(settings: str, models: Models | None = None) -> Models:
    """Set Django up with ``settings`` and add every installed model to ``models``."""
    try:
        import django
        from django.apps import apps
    except ImportError as exc:
        raise LintError(f"--django-settings needs Django installed: {exc}") from None
    os.environ["DJANGO_SETTINGS_MODULE"] = settings
    try:
        django.setup()
    except Exception as exc:  # noqa: BLE001  # the user's settings can raise anything
        raise LintError(f"cannot set Django up with {settings}: {exc!r}") from None
    found = Models() if models is None else models
    count = 0
    for model in apps.get_models():
        found.add(_mapped(model))
        count += 1
    if not count:
        raise LintError(f"no models found in the installed apps of {settings}")
    return found


def _mapped(model: Any) -> MappedClass:
    fields = model._meta.get_fields()
    relationships = _relationships(fields)
    names = {getattr(f, "name", "") for f in fields} | set(relationships)
    managers = _managers(model)
    default = model._meta.default_manager
    return MappedClass(
        name=model.__name__,
        full=_full_name(model),
        relationships=relationships,
        attributes=frozenset(names - {""}),
        django=True,
        managers=managers,
        # a related manager starts from the default manager's queryset, a
        # foreign key or one-to-one from the base manager's (when it is not
        # known: taken as loading everything)
        default_loads=managers.get(getattr(default, "name", ""))
        or Loads(everything=True),
        base_loads=_manager_loads(model._base_manager) or Loads(everything=True),
    )


def _relationships(fields: Any) -> dict[str, Relationship]:
    from django.db.models import ForeignObjectRel

    found: dict[str, Relationship] = {}
    for field in fields:
        if not field.is_relation:
            continue
        reverse = isinstance(field, ForeignObjectRel)
        name = field.get_accessor_name() if reverse else field.name
        if not name:
            continue  # related_name="+": no accessor
        target = field.related_model
        if target is not None and not isinstance(target, type):
            continue  # a model Django could not resolve ("app.Missing")
        if field.many_to_one or field.one_to_one:
            if target is None:
                # a GenericForeignKey: one object, of any model, which
                # select_related() cannot load (scalar False: prefetch_related)
                found[name] = Relationship(name, True, False, "")
            elif reverse:
                # a reverse one-to-one: select_related() takes its query name;
                # the object it loads has its way back set
                found[name] = Relationship(
                    name,
                    True,
                    True,
                    _full_name(target),
                    query_name=field.field.related_query_name(),
                    back=field.field.name,
                )
            elif not field.remote_field.parent_link:
                # (not the link to the parent of multi-table inheritance,
                # which Django builds from the row without a query); a
                # one-to-one sets the reverse side of the object it loads
                back = (
                    field.remote_field.get_accessor_name() if field.one_to_one else ""
                )
                found[name] = Relationship(
                    name, True, True, _full_name(target), back=back or ""
                )
        elif target is not None:  # a related manager
            # the objects of a reverse foreign key's manager have their
            # foreign key back set (also when prefetched); not many-to-many's
            back = field.field.name if reverse and field.one_to_many else ""
            found[name] = Relationship(
                name, True, False, _full_name(target), manager=True, back=back
            )
    return found


def _managers(model: Any) -> dict[str, Loads]:
    """What the queryset of each manager loads, by the manager's name.

    A manager whose ``get_queryset()`` raises, runs a query or does not
    return model instances (``values()``) is left out: a loop over it is not
    followed.
    """
    found: dict[str, Loads] = {}
    for manager in model._meta.managers:
        loads = _manager_loads(manager)
        if loads is not None:
            found[manager.name] = loads
    default = model._meta.default_manager
    if default is not None and default.name in found:
        found["_default_manager"] = found[default.name]
    return found


def _manager_loads(manager: Any) -> Loads | None:
    """What ``manager.get_queryset()`` loads, or None when it is not known.

    Called with every database connection refusing to run a statement: a
    ``get_queryset()`` that would run one is left out, not run.
    """
    from contextlib import ExitStack

    from django.db import connections
    from django.db.models.query import ModelIterable

    def refuse(*args: Any) -> Any:
        raise RuntimeError("the static check runs no query")

    try:
        with ExitStack() as stack:
            for connection in connections.all():
                stack.enter_context(connection.execute_wrapper(refuse))
            queryset = manager.get_queryset()
            if getattr(queryset, "_iterable_class", None) is not ModelIterable:
                return None
            return _loads(queryset)
    except Exception:  # noqa: BLE001  # a custom manager can raise anything
        return None


def _loads(queryset: Any) -> Loads:
    mode = getattr(queryset, "_fetch_mode", None)  # Django 6.1
    tree = queryset.query.select_related
    if mode is not None and type(mode).__name__ != "FetchOne":
        return Loads(everything=True)
    select: set[tuple[str, ...]] = set()
    walk: list[tuple[tuple[str, ...], Any]] = [((), tree)]
    while walk:
        path, branch = walk.pop()
        if isinstance(branch, dict):
            for name, below in branch.items():
                select.add((*path, name))
                walk.append(((*path, name), below))
    prefetch: set[tuple[str, ...]] = set()
    deep: set[tuple[str, ...]] = set()
    for lookup in queryset._prefetch_related_lookups:
        if isinstance(lookup, str):
            prefetch.add(tuple(lookup.split("__")))
            continue
        through = getattr(lookup, "prefetch_through", None)
        if not isinstance(through, str):
            return Loads(everything=True)
        own = lookup.queryset is not None or bool(lookup.to_attr)
        (deep if own else prefetch).add(tuple(through.split("__")))
    return Loads(
        False,
        frozenset(select),
        frozenset(prefetch),
        frozenset(deep),
        select_all=tree is True,  # select_related() without arguments
    )
