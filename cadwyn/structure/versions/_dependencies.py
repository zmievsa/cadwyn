from collections.abc import (
    Hashable,
    Iterator,
)
from collections.abc import Set as AbstractSet
from typing import (
    Any,
    Union,
    cast,
)

from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant
from fastapi.routing import APIRoute

from ._compat import _get_cache_key, _get_oauth_scopes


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
) -> Iterator[tuple[Hashable, bool, Union[Dependant, None]]]:
    """Yield a key of every dependency in the tree that FastAPI solves, with its `use_cache` and its dependant.

    Like FastAPI, which calls a dependency after its sub-dependencies, we yield the sub-dependencies first.

    Use FastAPI's own key so scopes and generator lifetimes match the installed version.
    Versioned callables compare equal to their originals. Overrides may be unhashable,
    so we also compare them by identity while retaining the original dependency's key.
    Count calls under overrides, but keep files read only by overrides out of the set of files to rewind.
    """
    for sub_dependant in dependant.dependencies:
        call = sub_dependant.call
        if _get_cache_key is None:  # pragma: no cover # FastAPI < 0.140.0
            key = getattr(sub_dependant, "cache_key")  # noqa: B009
        else:
            key = _get_cache_key(dependant=sub_dependant)
        # Same lookup as in FastAPI, which only looks up overrides when there are any
        if dependency_overrides and (override := dependency_overrides.get(call, call)) is not call:
            replacement = get_dependant(
                path=cast("str", sub_dependant.path),
                call=override,
                name=sub_dependant.name,
                parent_oauth_scopes=(
                    _get_oauth_scopes(dependant=sub_dependant)
                    if _get_oauth_scopes is not None
                    else getattr(sub_dependant, "oauth_scopes")  # noqa: B009
                ),
                scope=sub_dependant.scope,
            )
            for child_key, use_cache, _ in _iter_dependencies(replacement, dependency_overrides):
                yield child_key, use_cache, None
            yield (_OVERRIDE_KEY, key, id(override)), sub_dependant.use_cache, None
        else:
            yield from _iter_dependencies(sub_dependant, dependency_overrides)
            yield key, sub_dependant.use_cache, sub_dependant


# Overrides stay alive in the overrides dict, so their ids identify them while we compare the trees
_OVERRIDE_KEY = object()


def _has_other_body_readers(
    head_dependant: Dependant, head_route: APIRoute, readers_of_client_json: AbstractSet[int]
) -> bool:
    """Whether a dependency of the head reads the body with another type than the body param (e.g. a dict).

    It would read the JSON that we encode instead of what the client has sent. A dependency that reads the body into
    the same type validates it as the body param does. FastAPI builds the dependants of the overrides from what they
    are on each request (e.g. their signatures), so we check them on each request that we encode as well.

    The params with these ids of their infos read the JSON that the client has sent, and expect nothing else.
    """
    return any(
        id(field.field_info) not in readers_of_client_json and not _has_same_type(field, head_dependant.body_params[0])
        for dependant in _iter_dependants_that_fastapi_solves(head_dependant, head_route)
        if dependant is not head_dependant
        for field in dependant.body_params
    )


def _has_same_type(field: ModelField, other_field: ModelField) -> bool:
    field_info, other_field_info = field.field_info, other_field.field_info
    return (
        field_info.annotation is other_field_info.annotation
        and len(field_info.metadata) == len(other_field_info.metadata)
        and all(item is other for item, other in zip(field_info.metadata, other_field_info.metadata, strict=True))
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
