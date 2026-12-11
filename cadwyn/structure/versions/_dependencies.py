from collections.abc import (
    Hashable,
    Iterator,
)
from typing import (
    Any,
    Union,
    cast,
)

from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant
from fastapi.routing import APIRoute

try:  # FastAPI >= 0.158.2 drops the scopes of a dependency that doesn't use them from the cache key
    from fastapi.dependencies.models import _uses_scopes as _fastapi_uses_scopes
except ImportError:  # pragma: no cover # older FastAPI keys every scope
    _fastapi_uses_scopes = None


def _iter_dependants_that_fastapi_solves(  # pragma: no cover # FastAPI >= 0.158.2
    dependant: Dependant, route: APIRoute
) -> Iterator[Dependant]:
    """Yield the dependant and every sub-dependant in the tree that FastAPI solves for the route.

    Like FastAPI, we solve the dependant of an override instead of the overridden dependency.
    """
    dependency_overrides = _get_dependency_overrides(route)
    dependants = [dependant]
    while dependants:
        dependant = dependants.pop()
        yield dependant
        for sub_dependant in dependant.dependencies:
            if dependency_overrides and (call := dependency_overrides.get(sub_dependant.call)) is not None:
                sub_dependant = get_dependant(
                    path=cast("str", sub_dependant.path), call=call, name=sub_dependant.name, scope=sub_dependant.scope
                )
            dependants.append(sub_dependant)


def _get_dependency_overrides(route: APIRoute) -> dict[Any, Any]:
    return getattr(route.dependency_overrides_provider, "dependency_overrides", None) or {}


def _iter_dependencies(
    dependant: Dependant, dependency_overrides: dict[Any, Any]
) -> Iterator[tuple[Hashable, Union[Dependant, None]]]:
    """Yield a key of every dependency in the tree that FastAPI solves, with the dependency's dependant.

    The keys of the same dependency are equal in the trees of all versions. Like FastAPI's dependency cache keys,
    they consist of the callable that FastAPI calls, all security scopes of the dependency, and its scope. Versioned
    routes use copies of dependencies that compare equal to the originals, and FastAPI already hashes these
    callables. Overrides come from the same dict for every route but can be unhashable, so we key them by identity,
    together with the overridden callable (a key of that dict) because FastAPI keeps dependencies with the same
    override apart.
    FastAPI solves the dependant of an override instead of the overridden dependency, so for an overridden
    dependency we yield no dependant and skip its sub-dependencies.
    """
    for sub_dependant in dependant.dependencies:
        call = sub_dependant.call
        scopes = _scopes_of_cache_key(sub_dependant)
        # Same lookup as in FastAPI, which only looks up overrides when there are any
        if dependency_overrides and (override := dependency_overrides.get(call, call)) is not call:
            yield (_OVERRIDE_KEY, call, id(override), scopes, sub_dependant.scope), None
        else:
            yield (call, scopes, sub_dependant.scope), sub_dependant
            yield from _iter_dependencies(sub_dependant, dependency_overrides)


def _scopes_of_cache_key(sub_dependant: Dependant) -> tuple[str, ...]:
    """Return the security scopes that FastAPI keeps in the cache key of the dependency, in its order.

    FastAPI keys a dependency that uses scopes by all of its scopes, inherited ones included, and every other
    dependency without any, so a scope that a parent passes on does not make two calls of the same dependency
    equal when one of them has scopes of its own.
    """
    if not _scopes_are_in_cache_key(sub_dependant):
        return ()
    return tuple(sorted({*(sub_dependant.parent_oauth_scopes or ()), *(sub_dependant.own_oauth_scopes or ())}))


def _scopes_are_in_cache_key(sub_dependant: Dependant) -> bool:
    if _fastapi_uses_scopes is None:  # pragma: no cover # FastAPI < 0.158.2 keeps the scopes of every dependency
        return True
    return _fastapi_uses_scopes(dependant=sub_dependant)


# Overrides stay alive in the overrides dict, so their ids identify them while we compare the trees
_OVERRIDE_KEY = object()


def _has_other_body_readers(head_dependant: Dependant, head_route: APIRoute) -> bool:
    """Whether a dependency of the head reads the body with another type than the body param (e.g. a dict).

    It would read the JSON that we encode instead of what the client has sent. A dependency that reads the body into
    the same type validates it as the body param does. FastAPI builds the dependants of the overrides from what they
    are on each request (e.g. their signatures), so we check them on each request that we encode as well.
    """
    field_info = head_dependant.body_params[0].field_info
    return any(
        field.field_info.annotation is not field_info.annotation
        or len(field.field_info.metadata) != len(field_info.metadata)
        or any(
            item is not body_item
            for item, body_item in zip(field.field_info.metadata, field_info.metadata, strict=True)
        )
        for dependant in _iter_dependants_that_fastapi_solves(head_dependant, head_route)
        if dependant is not head_dependant
        for field in dependant.body_params
    )


def _has_several_body_readers(head_dependant: Dependant, head_route: APIRoute) -> bool:
    """Whether more than one param in the head's dependency tree reads the body.

    FastAPI builds the dependants of the overrides on each request, which runs code of users, so in apps with
    overrides we take it that several params read it. Without overrides, we check the dependants once per route.
    """
    if _get_dependency_overrides(head_route):
        return True
    cached = _HAS_SEVERAL_BODY_READERS.get(id(head_dependant))
    if cached is not None and cached[0] is head_dependant:
        return cached[1]
    readers = sum(
        len(dependant.body_params) for dependant in _iter_dependants_that_fastapi_solves(head_dependant, head_route)
    )
    _HAS_SEVERAL_BODY_READERS[id(head_dependant)] = head_dependant, readers > 1
    return readers > 1


_HAS_SEVERAL_BODY_READERS: dict[int, tuple[Dependant, bool]] = {}
