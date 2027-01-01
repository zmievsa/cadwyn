"""The trees of dependencies that FastAPI solves for a request to a version"""

import dataclasses
import functools
import itertools
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any, NamedTuple, Union, cast

from fastapi import Request
from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant
from fastapi.utils import get_path_param_names

from cadwyn.dependencies import current_dependency_solver
from cadwyn.structure.versions._compat import _get_cache_key, _get_oauth_scopes, _should_embed_body_fields
from cadwyn_core.structure.versions._common import _CADWYN_REQUEST_PARAM_NAME

from ._param_reads import get_dependency_name, get_recorded_request

_Overrides = Mapping[Any, Callable[..., Any]]


def iter_dependants(dependant: Dependant) -> Iterator[Dependant]:
    """Yield every dependency in the tree, sub-dependencies first, which is the order that FastAPI solves them in"""
    for sub_dependant in dependant.dependencies:
        yield from iter_dependants(sub_dependant)
        yield sub_dependant


def unwrap_versioned_callable(call: Any) -> Any:
    """Return the dependency or endpoint that a version's copy of it calls"""
    return getattr(call, "_original_callable", call)


def get_parameterless_dependants(dependant: Dependant) -> list[Dependant]:
    """Return the dependencies of `dependencies=[...]`, which come first and don't have a name"""
    return [sub_dependant for sub_dependant in dependant.dependencies if sub_dependant.name is None]


def get_dependency_keys(dependants: Sequence[Dependant]) -> list[object]:
    """Return what FastAPI caches the dependencies by. The versions of a dependency have the same key."""
    return [
        (cast("Any", _get_cache_key)(dependant=dependant), dependant.use_cache, dependant.scope)
        for dependant in dependants
    ]


def merge_head_dependant(
    version_dependant: Dependant, head_dependant: Dependant, *, has_head_only_dependencies: bool = True
) -> Dependant:
    """Return the tree that runs every dependency of a route of a version once, with the types of the head.

    First come the dependencies of `dependencies=[...]` in the order of the version's route, which also has the ones
    that only the app or the version has (e.g. the API version header). Then the ones that only the head's route has.
    Then the ones that the endpoint declares.

    FastAPI takes long to build a dependant, so we take it from the head's route or from the version's if we can.
    """
    head_parameterless = get_parameterless_dependants(head_dependant)
    head_keys = get_dependency_keys(head_parameterless)
    head_dependants = dict(zip(head_keys, head_parameterless, strict=True))
    versioned_dependants = get_parameterless_dependants(version_dependant)
    keys = get_dependency_keys(versioned_dependants)
    parameterless = [
        _get_with_head_types(dependant, head_dependants.get(key))
        for key, dependant in zip(keys, versioned_dependants, strict=True)
    ]
    head_only: list[Dependant] = []
    for key, dependant in zip(head_keys, head_parameterless, strict=True):
        if key in keys:
            keys.remove(key)  # A list can have the same dependency more than once
        elif has_head_only_dependencies:
            head_only.append(dependant)
    if _has_same_path_params(version_dependant, head_dependant):
        endpoint_dependant = dataclasses.replace(
            head_dependant,
            dependencies=[dependant for dependant in head_dependant.dependencies if dependant.name is not None],
        )
    else:
        endpoint_dependant = get_dependant(
            path=cast("str", version_dependant.path),
            call=cast("Callable[..., Any]", head_dependant.call),
            scope=version_dependant.scope,
        )
    endpoint_dependant.dependencies[:0] = [*parameterless, *head_only]
    return endpoint_dependant


def _get_with_head_types(dependant: Dependant, head_dependant: Union[Dependant, None]) -> Dependant:
    if not is_versioned(dependant):
        return dependant
    if (
        head_dependant is not None
        and _has_same_path_params(dependant, head_dependant)
        # Their order matters to `SecurityScopes`, but not to the key
        and dependant.own_oauth_scopes == head_dependant.own_oauth_scopes
        and dependant.concurrency == head_dependant.concurrency
    ):
        return head_dependant
    return get_dependant(
        path=cast("str", dependant.path),
        call=unwrap_versioned_callable(dependant.call),
        own_oauth_scopes=dependant.own_oauth_scopes,
        use_cache=dependant.use_cache,
        scope=dependant.scope,
        concurrency=dependant.concurrency,
    )


def is_versioned(dependant: Dependant) -> bool:
    """Whether the dependency is a version's own copy, which only takes the types of the version.

    Versions don't have copies of the dependencies that can't differ from the head's, or of the ones that a router adds
    when it includes the routes of the version.
    """
    return hasattr(dependant.call, "_original_callable")


def _has_same_path_params(dependant: Dependant, other: Dependant) -> bool:
    """Whether FastAPI reads the same params from the path for both"""
    path, other_path = cast("str", dependant.path), cast("str", other.path)
    return path == other_path or get_path_param_names(path) == get_path_param_names(other_path)


def is_body_embedded(dependant: Dependant) -> bool:
    """Whether each body param of the tree, which has the head's types, reads its own key instead of the whole body"""
    return are_fields_embedded(
        [field for sub_dependant in (dependant, *iter_dependants(dependant)) for field in sub_dependant.body_params]
    )


def are_fields_embedded(fields: Sequence[ModelField]) -> bool:
    # FastAPI embeds form models with the same name that aren't the same type, but it compares the types by identity,
    # and types such as `Model | None` are other objects for each param
    return _should_embed_body_fields(
        [
            fields[0]
            if field.name == fields[0].name and field.field_info.annotation == fields[0].field_info.annotation
            else field
            for field in fields
        ]
    )


def override_dependencies(dependant: Dependant, overrides: _Overrides) -> Dependant:
    """Return the tree with the overrides in the place of the dependencies that they override.

    FastAPI overrides dependencies while it solves them, but it builds the overridden ones, and with them the types of
    the body params, again for each request. So we do it once per set of overrides. FastAPI caches the results by the
    overridden dependency, so an override that replaces two dependencies runs twice, and one that replaces the same
    dependency twice runs once. We keep that by giving each overridden dependency its own `partial` of the override.
    """
    if not overrides:
        return dependant
    return _override_dependencies(dependant, overrides, {})


def _override_dependencies(
    dependant: Dependant, overrides: _Overrides, first_replacements: dict[object, Dependant]
) -> Dependant:
    dependencies: list[Dependant] = []
    for sub_dependant in dependant.dependencies:
        # FastAPI gets the results of lifespan dependencies from the app's startup, which has already overridden them
        if sub_dependant.scope != "lifespan" and (override := overrides.get(sub_dependant.call)) is not None:
            key = cast("Any", _get_cache_key)(dependant=sub_dependant)
            replacement = get_dependant(
                path=cast("str", sub_dependant.path),
                call=override,
                name=sub_dependant.name,
                parent_oauth_scopes=cast("Any", _get_oauth_scopes)(dependant=sub_dependant),
                use_cache=sub_dependant.use_cache,
                # An omitted scope means "request" for generators, but the override can be another kind of function
                scope=key[2] or None,
                concurrency=sub_dependant.concurrency,
            )
            first_replacement = first_replacements.setdefault(key, replacement)
            if first_replacement is replacement:
                # Errors name the dependency by the attributes that this copies
                replacement.call = functools.update_wrapper(functools.partial(override), override)
            else:
                replacement.call = first_replacement.call
                if replacement.use_cache:
                    # Only the override can need the security scopes, which would then be a part of its key
                    replacement.parent_oauth_scopes = first_replacement.parent_oauth_scopes
            sub_dependant = replacement
        dependencies.append(_override_dependencies(sub_dependant, overrides, first_replacements))
    return dataclasses.replace(dependant, dependencies=dependencies)


def uses_current_dependency_solver(dependant: Dependant) -> bool:
    return any(
        unwrap_versioned_callable(sub_dependant.call) is current_dependency_solver
        for sub_dependant in iter_dependants(dependant)
    )


class WaitingDependant(NamedTuple):
    """A dependency that runs after the request migrations"""

    # Until then, a stand-in with this number validates its params with the types of the version
    number: int
    dependant: Dependant
    # Only the ones that wait too
    dependencies: "list[WaitingDependant]"
    # Otherwise, it only waits because of the order
    needs_migrations: bool


class DividedDependants(NamedTuple):
    """The trees that FastAPI solves before and after the request migrations. They run every dependency once."""

    # It has the params of the version's endpoint and the results of the dependencies in `early_names`
    before_migrations: Dependant
    # It has the params of the head's endpoint and the results of its other dependencies
    after_migrations: Dependant
    # The dependencies of `after_migrations` that the version has too
    waiting: list[WaitingDependant]
    early_names: list[str]
    # The dependencies that run before the migrations
    early_dependants: list[Dependant]
    # What runs right after the migrations. They are in `after_migrations` too
    checks_of_migrations: list[Dependant]
    # The params of the version for the bodies that the waiting dependencies read
    late_body_params: list[ModelField]


def divide_dependants(
    version_dependant: Dependant,
    head_dependant: Dependant,
    needs_migrations: Callable[[Dependant], bool],
    *,
    records_param_reads: bool,
) -> DividedDependants:
    """Decide which dependencies of `head_dependant`, which is merged with the version's, run before the migrations.

    The dependencies that need the migrations, and what depends on them, run after the migrations with the types of the
    head. Before the migrations, we only validate their params with the types of the version. The dependencies that only
    the head has also run after the migrations, because clients of the version know nothing about them.

    FastAPI only knows that a request is invalid once all dependencies that can run have run. So if it's invalid, the
    ones that wait still have to run if their own params are valid (`get_dependants_after_invalid_request()`).
    """
    return _DependantDivider(needs_migrations, records_param_reads=records_param_reads).divide(
        version_dependant, head_dependant
    )


def get_dependants_after_invalid_request(
    waiting: Sequence[WaitingDependant], request: Request, *, has_migrated: bool
) -> list[WaitingDependant]:
    """Return the dependencies that FastAPI would still run for a request that is invalid for the version.

    Those are the ones whose own params, and the params of what they depend on, are valid. If one of them can't run,
    what it depends on still can. Without the migrations, the ones that need them can't run.
    """
    valid_numbers = request.scope.get(_VALID_DEPENDANTS, ())
    dependants: list[WaitingDependant] = []
    for dependant in waiting:
        if dependant.number in valid_numbers and (has_migrated or not dependant.needs_migrations):
            dependants.append(dependant)
        else:
            dependants += get_dependants_after_invalid_request(
                dependant.dependencies, request, has_migrated=has_migrated
            )
    return dependants


class _DependantDivider:
    def __init__(self, needs_migrations: Callable[[Dependant], bool], *, records_param_reads: bool) -> None:
        super().__init__()
        self._must_wait = needs_migrations
        self._records_param_reads = records_param_reads
        # Whether every dependency from here on waits
        self._have_migrations_run = False
        self._early_dependants: list[Dependant] = []
        self._late_body_params: list[ModelField] = []
        # The trees of the early dependencies that FastAPI would cache, by what it caches their results by
        self._cached_dependants: dict[object, Dependant] = {}
        # The numbers of the results that late dependencies need, by the ids of the early trees that give them
        self._results: dict[int, int] = {}
        self._numbers = itertools.count()

    def divide(self, version_dependant: Dependant, head_dependant: Dependant) -> DividedDependants:
        dependencies = list(head_dependant.dependencies)
        # The ones that only the head has are the last ones of `dependencies=[...]`
        start = len(get_parameterless_dependants(version_dependant))
        end = start + len(dependencies) - len(version_dependant.dependencies)
        head_only = dependencies[start:end]
        del dependencies[start:end]

        before: list[Dependant] = []
        waiting: list[WaitingDependant] = []
        early_names: list[str] = []
        for index, (version_dependency, dependency) in enumerate(
            zip(version_dependant.dependencies, dependencies, strict=True)
        ):
            if index == start and head_only:
                self._have_migrations_run = True
            if self._waits(dependency):
                validating, waiting_dependant = self._divide_waiting(version_dependency, dependency)
                before.append(validating)
                waiting.append(waiting_dependant)
            else:
                before.append(self._run_early(dependency))
                if dependency.name is not None:
                    early_names.append(dependency.name)
        after = [dependant.dependant for dependant in waiting]
        parameterless = [dependant for dependant in after if dependant.name is None]
        return DividedDependants(
            dataclasses.replace(version_dependant, dependencies=before),
            dataclasses.replace(
                head_dependant,
                dependencies=[
                    *parameterless,
                    *(self._run_head_only(dependant) for dependant in head_only),
                    *after[len(parameterless) :],
                ],
            ),
            waiting,
            early_names,
            self._early_dependants,
            [],
            self._late_body_params,
        )

    def _waits(self, dependant: Dependant) -> bool:
        return self._have_migrations_run or self._needs_migrations(dependant)

    def _needs_migrations(self, dependant: Dependant) -> bool:
        return self._must_wait(dependant) or any(self._needs_migrations(child) for child in dependant.dependencies)

    def _divide_waiting(
        self, version_dependant: Dependant, head_dependant: Dependant
    ) -> tuple[Dependant, WaitingDependant]:
        """Return the stand-in that validates the params of the dependency, and the dependency"""
        before: list[Dependant] = []
        after: list[Dependant] = []
        waiting: list[WaitingDependant] = []
        for version_child, head_child in zip(version_dependant.dependencies, head_dependant.dependencies, strict=True):
            if self._waits(head_child):
                validating, waiting_child = self._divide_waiting(version_child, head_child)
                before.append(validating)
                after.append(waiting_child.dependant)
                waiting.append(waiting_child)
            else:
                child = self._run_early(head_child)
                before.append(child)
                after.append(self._create_dependant_of_result(child))
        self._have_migrations_run = True
        if not (head_dependant.use_cache and _get_result_key(head_dependant) in self._cached_dependants):
            self._late_body_params += version_dependant.body_params
        number = next(self._numbers)
        validating = Dependant(
            path_params=version_dependant.path_params,
            query_params=version_dependant.query_params,
            header_params=version_dependant.header_params,
            cookie_params=version_dependant.cookie_params,
            body_params=version_dependant.body_params,
            dependencies=before,
            call=functools.partial(_remember_that_dependant_is_valid, number),
            request_param_name=_CADWYN_REQUEST_PARAM_NAME,
        )
        return validating, WaitingDependant(
            number, self._run_late(head_dependant, after), waiting, self._needs_migrations(head_dependant)
        )

    def _run_early(self, dependant: Dependant) -> Dependant:
        """Return the tree that runs the dependency and everything that it depends on"""
        dependencies = [self._run_early(child) for child in dependant.dependencies]
        self._early_dependants.append(dependant)
        early_dependant = dataclasses.replace(dependant, dependencies=dependencies)
        if self._records_param_reads:
            dependencies += [
                _create_dependant_of_recorded_request(name, dependant.call)
                for name in (dependant.request_param_name, dependant.http_connection_param_name)
                if name is not None
            ]
            early_dependant.request_param_name = early_dependant.http_connection_param_name = None
        self._cached_dependants.setdefault(_get_result_key(dependant), early_dependant)
        return early_dependant

    def _run_late(self, dependant: Dependant, dependencies: list[Dependant]) -> Dependant:
        """Return the tree that runs the dependency, unless FastAPI would have cached the result of an early one"""
        early_dependant = self._cached_dependants.get(_get_result_key(dependant)) if dependant.use_cache else None
        if early_dependant is None:
            return dataclasses.replace(dependant, dependencies=dependencies)
        # FastAPI also solves what a cached dependency depends on
        return dataclasses.replace(self._create_dependant_of_result(early_dependant, dependencies), name=dependant.name)

    def _run_head_only(self, dependant: Dependant) -> Dependant:
        return self._run_late(dependant, [self._run_head_only(child) for child in dependant.dependencies])

    def _create_dependant_of_result(self, dependant: Dependant, dependencies: Sequence[Dependant] = ()) -> Dependant:
        """Return the dependant that gives the result of an early one to a dependency that runs after the migrations"""
        result = self._results.get(id(dependant))
        if result is None:
            result = self._results[id(dependant)] = len(self._results)
            kept_dependant = dataclasses.replace(dependant, name="value")
            keeping_dependant = Dependant(
                name=dependant.name,
                call=functools.partial(_keep_result, result),
                request_param_name="request",
                dependencies=[kept_dependant],
            )
            # The dependant is already in the tree
            for field in dataclasses.fields(Dependant):
                setattr(dependant, field.name, getattr(keeping_dependant, field.name))
        _, scopes, _ = cast("Any", _get_result_key(dependant.dependencies[0]))
        return Dependant(
            name=dependant.name,
            call=functools.partial(_get_result, result),
            request_param_name="request",
            dependencies=[dataclasses.replace(child, name=None) for child in dependencies],
            # FastAPI caches a dependency by its security scopes if anything that it depends on uses them
            own_oauth_scopes=list(scopes),
        )


def _get_result_key(dependant: Dependant) -> object:
    return cast("Any", _get_cache_key)(dependant=dependant)


_VALID_DEPENDANTS = "cadwyn_valid_dependants"


async def _remember_that_dependant_is_valid(number: int, /, **params: Any) -> None:
    """Stand in for a dependency whose params we only validate. FastAPI doesn't call it if any of them is invalid."""
    params[_CADWYN_REQUEST_PARAM_NAME].scope.setdefault(_VALID_DEPENDANTS, set()).add(number)


_RESULTS = "cadwyn_dependency_results"


async def _keep_result(result: int, /, request: Request, value: Any) -> Any:
    request.scope.setdefault(_RESULTS, {})[result] = value
    return value


async def _get_result(result: int, /, request: Request, **_: object) -> Any:
    return request.scope[_RESULTS][result]


def _create_dependant_of_recorded_request(name: str, dependency: object) -> Dependant:
    async def get_request(request: Request) -> Request:
        return get_recorded_request(request, get_dependency_name(dependency))

    return Dependant(name=name, call=get_request, request_param_name="request")
