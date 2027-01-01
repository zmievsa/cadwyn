"""The startup and shutdown hooks of versioned routers, which Cadwyn 9 never runs"""

import inspect
from collections.abc import Callable, Iterator
from typing import Any

from fastapi import routing

# The functions that wrap lifespans, and the variables of theirs that have the wrapped ones. Our docs tell apps to call
# `add_pagination(router)`, which only needs its lifespan for the routes that the app adds later.
_LIFESPANS_IN_WRAPPERS = {
    ("fastapi.routing", "_merge_lifespan_context"): ("original_context", "nested_context"),
    ("fastapi_pagination.api", "add_pagination"): ("_original_lifespan_context",),
}


def find_hooks(lifespan: Callable[[Any], Any]) -> Iterator[tuple[str, str]]:
    """Yield the hooks that a lifespan runs, each with the name of the argument that sets it on a router"""
    if isinstance(lifespan, routing._DefaultLifespan):
        for kind in ("on_startup", "on_shutdown"):
            yield from ((kind, _get_name(handler)) for handler in getattr(lifespan._router, kind))
        return
    function = inspect.unwrap(lifespan)
    wrapper = _get_name(function).partition(".")[0]
    names_of_wrapped = _LIFESPANS_IN_WRAPPERS.get((getattr(function, "__module__", ""), wrapper))
    if names_of_wrapped is None:
        yield "lifespan", _get_name(lifespan)
        return
    for name in names_of_wrapped:
        yield from find_hooks(inspect.getclosurevars(function).nonlocals[name])


def _get_name(function: Callable[..., Any]) -> str:
    # E.g. objects with `__call__` have no name of their own
    return getattr(function, "__qualname__", type(function).__qualname__)
