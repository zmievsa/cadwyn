import functools
import warnings
import weakref
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Generic,
    Union,
    assert_never,
    cast,
)

import fastapi.routing
from fastapi import APIRouter, params
from fastapi._body_limit import wrap_app_with_body_limit
from fastapi.datastructures import _Unset
from fastapi.dependencies.utils import get_parameterless_sub_dependant
from fastapi.routing import (
    APIRoute,
    APIWebSocketRoute,
    _apply_router_form_limits,
    _EffectiveRouteContext,
    _IncludedRouter,
    _iter_routes_with_context,
)
from fastapi.utils import get_path_param_names
from pydantic import BaseModel
from starlette.routing import BaseRoute, Host, Mount, Route, compile_path
from starlette.types import ASGIApp, Receive, Scope, Send
from typing_extensions import TypeVar

from cadwyn._engine._app_dependencies import AppDependencies
from cadwyn._engine._dependency_bodies import (
    find_fields_lost_in_second_run,
    get_alias_of_body,
    get_body_schemas_of_dependencies,
    is_body_dumped,
    warn_about_lost_fields,
    without_other_bodies,
)
from cadwyn._engine._dump_validation import FieldsOfDumps
from cadwyn._engine._routes import (
    HAS_OWN_RESPONSE_MODEL_ATTR,
    ComparisonWithHead,
    EngineSettings,
    RouteEngine,
    RouteHandlerFactory,
)
from cadwyn._engine._unversioned_types import find_unversioned_types
from cadwyn.exceptions import (
    CadwynError,
    RouteAlreadyExistsError,
    RouteByPathConverterDoesNotApplyToAnythingError,
    RouteRequestBySchemaConverterDoesNotApplyToAnythingError,
    RouteResponseBySchemaConverterDoesNotApplyToAnythingError,
    RouterGenerationError,
    RouterPathParamsModifiedError,
)
from cadwyn.middleware import APIVersionLocation  # noqa: TC001 # Needed by runtime annotation introspection.
from cadwyn.structure.versions._background import (
    _DroppedBackgroundTasksWarning,
    _get_hidden_background_tasks_param_name,
)
from cadwyn.structure.versions._versioned_endpoints import _versioned
from cadwyn_core._utils import (
    DATACLASS_SLOTS,
    Sentinel,
    _callable_name,
    _schema_name,
    is_same_value,
    lenient_issubclass,
)
from cadwyn_core.schema_generation import SchemaGenerator, generate_versioned_models, get_models_that_routes_request
from cadwyn_core.schema_generation._callables import _add_request_and_response_params
from cadwyn_core.structure import Version, VersionBundle
from cadwyn_core.structure.common import Endpoint, VersionType
from cadwyn_core.structure.data import _AlterRequestByPathInstruction, _AlterResponseByPathInstruction
from cadwyn_core.structure.endpoints import (
    EndpointDidntExistInstruction,
    EndpointExistedInstruction,
    EndpointHadInstruction,
)
from cadwyn_core.structure.versions import VersionChange
from cadwyn_core.structure.versions._common import _DELETED_ROUTE_TAG
from cadwyn_core.structure.versions._migration_targets import _get_request_body_target, _get_schema_migration_target

if TYPE_CHECKING:
    from fastapi._form_limits import _FormLimits
    from fastapi.dependencies.models import Dependant


_Call = TypeVar("_Call", bound=Callable[..., Any])
_R = TypeVar("_R", bound=APIRouter)
_WR = TypeVar("_WR", bound=APIRouter, default=APIRouter)
_RouteT = TypeVar("_RouteT", bound=BaseRoute)
# This is a hack we do because we can't guarantee how the user will use the router.
_FLAT_DEPENDANT_ATTR: Final = "_flat_dependant"
_RoutePath = str
_RouteMethod = str
_RouteId = int


@dataclass(**DATACLASS_SLOTS, frozen=True, eq=True)
class _EndpointInfo:
    endpoint_path: str
    endpoint_methods: frozenset[str]


@dataclass(**DATACLASS_SLOTS, frozen=True)
class GeneratedRouters(Generic[_R, _WR]):
    endpoints: dict[VersionType, _R]
    webhooks: dict[VersionType, _WR]


def generate_versioned_routers(
    router: _R,
    versions: VersionBundle,
    *,
    webhooks: Union[_WR, None] = None,
    api_version_parameter_name: str = "X-API-Version",
    api_version_location: "APIVersionLocation" = "custom_header",
    run_background_tasks_of_latest_version_dependencies: bool = False,
    serve_unchanged_routes_natively: bool = False,
    run_dependencies_only_once: bool = False,
    migrate_bodies_of_dependencies_by_schema: bool = False,
    pass_on_fields_with_aliases: bool = False,
    decode_json_fields_once: bool = False,
) -> GeneratedRouters[_R, _WR]:
    return _generate_versioned_routers(
        router,
        versions,
        webhooks=webhooks,
        api_version_parameter_name=api_version_parameter_name,
        api_version_location=api_version_location,
        engine_settings=EngineSettings(
            serve_unchanged_routes_natively=serve_unchanged_routes_natively,
            run_dependencies_only_once=run_dependencies_only_once,
            migrate_bodies_of_dependencies_by_schema=migrate_bodies_of_dependencies_by_schema,
            run_background_tasks_of_latest_version_dependencies=run_background_tasks_of_latest_version_dependencies,
            pass_on_fields_with_aliases=pass_on_fields_with_aliases,
            decode_json_fields_once=decode_json_fields_once,
        ),
    )


def _generate_versioned_routers(
    router: _R,
    versions: VersionBundle,
    *,
    webhooks: Union[_WR, None],
    api_version_parameter_name: str,
    api_version_location: "APIVersionLocation",
    engine_settings: EngineSettings,
    # The app gives them to the routes when it includes the routers, but their bodies can have migrations too
    app_dependencies: Sequence[params.Dependency] = (),
) -> GeneratedRouters[_R, _WR]:
    if webhooks is None:
        webhooks = cast("_WR", APIRouter())
    return _EndpointTransformer(
        router,
        versions,
        webhooks,
        api_version_parameter_name,
        api_version_location,
        engine_settings,
        app_dependencies,
    ).transform()


class VersionedAPIRouter(fastapi.routing.APIRouter):
    def only_exists_in_older_versions(self, endpoint: _Call) -> _Call:
        route = _get_route_from_func(self.routes, endpoint)
        if route is None:
            raise LookupError(
                f'Route not found on endpoint: "{_callable_name(endpoint)}". '
                "Are you sure it's a route and decorators are in the correct order?",
            )
        if _route_is_deleted(route):
            raise CadwynError(
                f'The route "{_callable_name(endpoint)}" was already deleted. You can\'t delete it again.'
            )
        _set_route_deleted(route, deleted=True)
        return endpoint


def copy_router(router: _R) -> _R:
    router = copy(router)
    router.routes = [
        _copy_route_with_limits(route, effective_route_context, max_body_size, form_limits)
        for (route, effective_route_context), (max_body_size, form_limits) in zip(
            _iter_routes_with_context(router.routes), _iter_inherited_limits(router.routes, None, {}), strict=True
        )
    ]
    router._mark_routes_changed()
    return router


def _iter_inherited_limits(
    routes: Sequence[BaseRoute], max_body_size: int | None, form_limits: "_FormLimits"
) -> Iterator[tuple[int | None, "_FormLimits"]]:
    """Yield the limits of the included routers around each route of `_iter_routes_with_context`

    The effective route contexts only have the `max_body_size` of `APIRoute`s: FastAPI applies the others when a request
    enters each router.
    """
    for route in routes:
        if not isinstance(route, _IncludedRouter):
            yield max_body_size, form_limits
            continue
        context = route.include_context
        inherited_form_limits: _FormLimits = {**form_limits, **context.form_limits}
        for candidate in route.effective_candidates():
            # FastAPI has several types for the candidates that are routes, and they depend on its version
            candidates = [candidate] if isinstance(candidate, _IncludedRouter) else [candidate.original_route]
            # The candidates that are routers already have the `max_body_size` of the routers around them
            yield from _iter_inherited_limits(candidates, context.max_body_size, inherited_form_limits)


def _copy_route_with_limits(
    route: _RouteT,
    effective_route_context: _EffectiveRouteContext | None,
    max_body_size: int | None,
    form_limits: "_FormLimits",
) -> _RouteT:
    new_route = copy_route(route, effective_route_context)
    if isinstance(new_route, APIRoute):
        if form_limits:
            new_route.form_limits = {**form_limits, **new_route.form_limits}
            _refresh_route_app(new_route)
    elif max_body_size is not None or form_limits:
        _limit_requests_of_route(new_route, max_body_size, form_limits)
    return new_route


def _limit_requests_of_route(route: BaseRoute, max_body_size: int | None, form_limits: "_FormLimits") -> None:
    """Apply the limits of the included routers to a route that isn't an `APIRoute`, which has no attributes for them

    FastAPI applies them around `route.handle`. When it includes the generated router, it copies mounts with all their
    attributes, but it makes new routes and hosts out of their endpoints and apps, so these have to carry the limits.
    """
    if isinstance(route, Mount):
        vars(route)["handle"] = _LimitedApp(route.handle, route.app, max_body_size, form_limits)
    elif isinstance(route, Host):
        route.app = _LimitedApp(route.app, route.app, max_body_size, form_limits)
    elif isinstance(route, Route):
        route.app = route.endpoint = functools.update_wrapper(
            _LimitedApp(route.app, route.endpoint, max_body_size, form_limits), route.endpoint, updated=()
        )


class _LimitedApp:
    def __init__(self, app: ASGIApp, original: Any, max_body_size: int | None, form_limits: "_FormLimits") -> None:
        self.app = wrap_app_with_body_limit(app, max_body_size)
        self.original = original
        self.form_limits = form_limits

    def __getattr__(self, name: str) -> Any:
        # E.g. `Host.url_path_for()` looks for `routes` in its app, and decorators mark endpoints with attributes.
        # `object` raises an error instead of calling this method again if there's no `original` yet
        return getattr(object.__getattribute__(self, "original"), name)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Starlette has put this object there, but the app, its middleware, and dependencies expect the original
        scope["endpoint"] = self.original
        # The app can be a FastAPI app, which inherits them
        _apply_router_form_limits(scope, self.form_limits)
        await self.app(scope, receive, send)


def _restore_endpoint_of_limited_route(route: BaseRoute) -> None:
    """Show the endpoint of the user again, e.g. in `request.scope["endpoint"]`, once nothing copies the route"""
    if isinstance(route, Host) and isinstance(route.app, _LimitedApp):
        vars(route)["handle"] = route.app
        route.app = route.app.original
    elif isinstance(route, Route) and isinstance(route.endpoint, _LimitedApp):
        # `route.app` keeps the limits
        route.endpoint = route.endpoint.original


def copy_route(route: _RouteT, effective_route_context: _EffectiveRouteContext | None = None) -> _RouteT:
    """Copy a route and materialize FastAPI's include-router context into the copy.

    FastAPI 0.137+ keeps included routers as tree nodes. Its _EffectiveRouteContext is the merged
    route state produced by that tree: prefix, dependencies, tags, responses, schema flags, etc.
    Cadwyn mutates copied routes per API version, so it must copy the original route and apply that
    effective state to the copy. The original router tree is left intact.
    """
    if (
        effective_route_context is not None
        and not isinstance(route, APIRoute)
        and effective_route_context.starlette_route is not None
    ):
        new_route = copy(effective_route_context.starlette_route)
        if isinstance(route, APIWebSocketRoute) and isinstance(new_route, APIWebSocketRoute):
            _set_route_deleted(new_route, deleted=_route_is_deleted(route))
            new_route.dependencies = list(new_route.dependencies)
        return cast("_RouteT", new_route)

    if not isinstance(route, APIRoute):
        new_route = copy(route)
        if isinstance(new_route, APIWebSocketRoute):
            new_route.dependencies = list(new_route.dependencies)
        return new_route

    # This is slightly wasteful in terms of resources but it makes it easy for us
    # to make sure that new versions of FastAPI are going to be supported even if
    # APIRoute gets new attributes.
    # Pre-populate deepcopy's memo so it returns the original objects for attributes
    # containing ModelField/TypeAdapter instances instead of recursing into them.
    # These can hold TypeAdapters for recursive types (e.g. JsonValue) that cause
    # infinite recursion during deepcopy.
    # FastAPI checks `example is not _Unset` by identity when building OpenAPI, so a copied sentinel
    # inside our endpoint wrappers' param defaults would be rendered as `"example": {}`.
    memo: dict[int, Any] = {id(_Unset): _Unset}
    for attr in (
        "dependant",
        _FLAT_DEPENDANT_ATTR,
        "body_field",
        "response_model",
        # Route versioning and FastAPI's include context each build their own response field.
        # Share the original until then to avoid deep copying its TypeAdapter.
        "response_field",
        "dependency_overrides_provider",
    ):
        obj = getattr(route, attr, None)
        if obj is not None:
            memo[id(obj)] = obj
    new_route = deepcopy(route, memo)
    if effective_route_context is not None:
        _apply_effective_route_context_to_route(new_route, effective_route_context)
        _refresh_route_app(new_route)
    else:
        new_route.dependant = copy(route.dependant)
        flat_dependant = getattr(route, _FLAT_DEPENDANT_ATTR, None)
        if flat_dependant is not None:
            setattr(new_route, _FLAT_DEPENDANT_ATTR, copy(flat_dependant))
        new_route.body_field = route.body_field
        new_route.dependencies = copy(route.dependencies)
    return new_route


def _apply_effective_route_context_to_route(route: APIRoute, effective_route_context: _EffectiveRouteContext) -> None:
    for attr_name, attr_value in vars(effective_route_context).items():
        if attr_name in {"original_route", "starlette_route"}:
            continue
        setattr(route, attr_name, _copy_effective_route_context_attr(attr_name, attr_value))


def _copy_effective_route_context_attr(attr_name: str, attr_value: Any) -> Any:
    if attr_name in {"dependant", _FLAT_DEPENDANT_ATTR} and attr_value is not None:
        return copy(attr_value)
    if isinstance(attr_value, dict | list | set):
        return copy(attr_value)
    return attr_value


def _warn_about_lost_fields(
    route: APIRoute,
    head_route: APIRoute,
    outer_dependencies: Sequence["Dependant"],
    routes_with_lost_fields: set[int],
    fields_of_dumps: FieldsOfDumps,
) -> None:
    alias = get_alias_of_body(route.dependant, head_route.dependant, outer_dependencies)
    warn_about_lost_fields(
        head_route,
        routes_with_lost_fields,
        find_fields_lost_in_second_run(route.dependant, head_route, outer_dependencies, alias),
    )
    if head_route.dependant.body_params and is_body_dumped(route.dependant, route, alias):
        head_dependant = head_route.dependant if alias is None else without_other_bodies(head_route.dependant, alias)
        fields_of_dumps.warn_about_lost_fields(
            head_route,
            head_dependant,
            head_route.dependant.body_params[0],
            route.dependant.body_params[0],
            json_encoding=fields_of_dumps.get_json_encoding(
                route, head_dependant, embed_body_fields=route._embed_body_fields and alias is None
            ),
        )


def _refresh_route_app(route: APIRoute) -> None:
    # APIRoute and FastAPI's include context both apply the limit around the handler, so a rebuilt app needs it too
    route.app = wrap_app_with_body_limit(
        fastapi.routing.request_response(route.get_route_handler()), route.max_body_size
    )


def _route_methods(route: APIRoute | APIWebSocketRoute) -> set[str]:
    if isinstance(route, APIWebSocketRoute):
        return {"WEBSOCKET"}
    return route.methods or set()


def _route_is_deleted(route: APIRoute | APIWebSocketRoute) -> bool:
    if isinstance(route, APIRoute):
        return _DELETED_ROUTE_TAG in route.tags
    return getattr(route, _DELETED_ROUTE_TAG, False)


def _set_route_deleted(route: APIRoute | APIWebSocketRoute, *, deleted: bool) -> None:
    if isinstance(route, APIRoute):
        if deleted:
            route.tags.append(_DELETED_ROUTE_TAG)
        else:
            route.tags.remove(_DELETED_ROUTE_TAG)
    else:
        setattr(route, _DELETED_ROUTE_TAG, deleted)


def _refresh_websocket_route(route: APIWebSocketRoute, dependency_overrides_provider: object) -> None:
    # FastAPI builds path matchers, dependants, embedding rules, and the handler closure together.
    # Copy all of that state, including fields added by newer FastAPI versions, but keep Cadwyn's marker.
    rebuilt = APIWebSocketRoute(
        route.path,
        route.endpoint,
        name=route.name,
        dependencies=route.dependencies,
        dependency_overrides_provider=dependency_overrides_provider,
    )
    vars(route).update(vars(rebuilt))


class _EndpointTransformer(Generic[_R, _WR]):
    def __init__(
        self,
        parent_router: _R,
        versions: VersionBundle,
        webhooks: _WR,
        api_version_parameter_name: str,
        api_version_location: "APIVersionLocation",
        engine_settings: EngineSettings,
        app_dependencies: Sequence[params.Dependency],
    ) -> None:
        super().__init__()
        self.parent_router = parent_router
        self.engine_settings = engine_settings
        self.app_dependencies = app_dependencies
        # Without any of the settings that need it, routes are served as before
        self.uses_engine = (
            engine_settings.serve_unchanged_routes_natively
            or engine_settings.run_dependencies_only_once
            or engine_settings.migrate_bodies_of_dependencies_by_schema
            or engine_settings.pass_on_fields_with_aliases
        )
        self.versions = versions
        self.parent_webhooks_router = webhooks
        self.api_version_parameter_name = api_version_parameter_name
        self.api_version_location: APIVersionLocation = api_version_location
        self.schema_generators = generate_versioned_models(versions)
        self.head_router = copy_router(parent_router)
        # The older versions mostly have the same ones, so we only warn about the newest version that has them
        self.reported_unversioned_types: list[Any] = []

        self.routes_that_never_existed = [
            route
            for route in self.head_router.routes
            if isinstance(route, APIRoute | APIWebSocketRoute) and _route_is_deleted(route)
        ]

    def transform(self) -> GeneratedRouters[_R, _WR]:
        # Copy MUST keep the order and number of routes. Otherwise, a ton of code below will break.
        router = copy_router(self.parent_router)
        webhook_router = copy_router(self.parent_webhooks_router)
        routers: dict[VersionType, _R] = {}
        webhook_routers: dict[VersionType, _WR] = {}
        # The schemas of the request bodies that the endpoints of each version declare
        bodies_of_endpoints: list[set[Any]] = []

        for version in self.versions:
            for version_router in (router, webhook_router):
                for route in version_router.routes:
                    if isinstance(route, APIWebSocketRoute) and not _route_is_deleted(route):
                        _refresh_websocket_route(route, version_router.dependency_overrides_provider)
            schema_generator = self.schema_generators[str(version.value)]
            # All routes of the version must be known before any of them is versioned so that the decisions about
            # the models that refer to each other do not depend on the order of the routes
            route_models = get_models_that_routes_request([router, webhook_router])
            with schema_generator.versioning_routes(route_models) as annotation_transformer:
                annotation_transformer.migrate_router_to_version(router)
                annotation_transformer.migrate_router_to_version(webhook_router)

            self._warn_about_unversioned_types([*router.routes, *webhook_router.routes], schema_generator, version)

            bodies_of_endpoints.append(self._attach_routes_to_data_converters(router, self.head_router, version))

            routers[version.value] = router
            webhook_routers[version.value] = webhook_router
            # Applying changes for the next version
            router = copy_router(router)
            webhook_router = copy_router(webhook_router)
            self._apply_endpoint_changes_to_router(router.routes + webhook_router.routes, version)

        if self.engine_settings.migrate_bodies_of_dependencies_by_schema:
            self._validate_converters_with_bodies_of_dependencies(list(routers.values()), bodies_of_endpoints)

        if self.routes_that_never_existed:
            raise RouterGenerationError(
                "Every route you mark with "
                f"@VersionedAPIRouter.{VersionedAPIRouter.only_exists_in_older_versions.__name__} "
                "must be restored in one of the older versions. Otherwise you just need to delete it altogether. "
                "The following routes have been marked with that decorator but were never restored: "
                f"{self.routes_that_never_existed}",
            )

        models_of_dependencies: dict[Any, Any] = {}
        routes_with_lost_fields: set[int] = set()
        fields_of_dumps = FieldsOfDumps(
            pass_on_fields_with_aliases=self.engine_settings.pass_on_fields_with_aliases,
            decode_json_fields_once=self.engine_settings.decode_json_fields_once,
        )
        outer_dependencies = [
            get_parameterless_sub_dependant(depends=dependency, path="") for dependency in self.app_dependencies
        ]
        comparisons = {
            version: ComparisonWithHead(self.schema_generators[str(version)], models_of_dependencies)
            for version in routers
        }
        dependencies_of_app = AppDependencies(outer_dependencies, self.versions, comparisons, self.engine_settings)
        for route_index, head_route in enumerate(self.head_router.routes):
            if not isinstance(head_route, APIRoute):
                continue
            _validate_no_http_error_migrations_of_union_members(
                head_route, _get_version_changes_that_migrate_route(route_index, self.versions, routers)
            )
            routes_of_versions = {
                version: cast("APIRoute", router.routes[route_index]) for version, router in routers.items()
            }
            dependencies_of_app.compare_with_route(
                head_route,
                {version: route for version, route in routes_of_versions.items() if not _route_is_deleted(route)},
            )
            if not self.uses_engine:
                _add_request_and_response_params(head_route)
            copy_of_dependant = copy(head_route.dependant)
            dropped_background_tasks_warning = _DroppedBackgroundTasksWarning(
                f'"{list(_route_methods(head_route))} {head_route.path}"'
            )

            create_engines = functools.partial(
                self._create_engines,
                head_route,
                routes_of_versions,
                comparisons,
                dropped_background_tasks_warning,
                routes_with_lost_fields,
                fields_of_dumps,
                outer_dependencies,
            )
            engines = create_engines() if self.uses_engine else {}

            for version_value, older_router in routers.items():
                older_route = older_router.routes[route_index]

                # We know they are APIRoutes because of the check at the very beginning of the top loop.
                # I.e. Because head_route is an APIRoute, both routes are  APIRoutes too
                older_route = cast("APIRoute", older_route)
                if _DELETED_ROUTE_TAG in older_route.tags:
                    continue
                if self.uses_engine:
                    older_route.get_route_handler = RouteHandlerFactory(engines[version_value], older_route)
                    _refresh_route_app(older_route)
                    continue
                template_older_body_model = _get_template_body_model(older_route)
                _warn_about_lost_fields(
                    older_route, head_route, outer_dependencies, routes_with_lost_fields, fields_of_dumps
                )
                _add_data_migrations_to_route(
                    older_route,
                    # NOTE: The fact that we use latest here assumes that the route can never change its response schema
                    head_route,
                    template_older_body_model,
                    older_route.body_field.alias if older_route.body_field is not None else None,
                    copy_of_dependant,
                    self.versions,
                    run_background_tasks_of_latest_version_dependencies=(
                        self.engine_settings.run_background_tasks_of_latest_version_dependencies
                    ),
                    dropped_background_tasks_warning=dropped_background_tasks_warning,
                    decode_json_fields_once=self.engine_settings.decode_json_fields_once,
                )
        dependencies_of_app.warn()
        for router in routers.values():
            router.routes = [
                route
                for route in router.routes
                if not (isinstance(route, APIRoute | APIWebSocketRoute) and _route_is_deleted(route))
            ]
        for webhook_router in webhook_routers.values():
            webhook_router.routes = [
                route
                for route in webhook_router.routes
                if not (isinstance(route, APIRoute | APIWebSocketRoute) and _route_is_deleted(route))
            ]
        return GeneratedRouters(routers, webhook_routers)

    def _create_engines(
        self,
        head_route: APIRoute,
        # From the latest version to the oldest one
        routes: Mapping[VersionType, APIRoute],
        comparisons: Mapping[VersionType, ComparisonWithHead],
        dropped_background_tasks_warning: _DroppedBackgroundTasksWarning,
        routes_with_lost_fields: set[int],
        fields_of_dumps: FieldsOfDumps,
        outer_dependencies: Sequence["Dependant"],
    ) -> dict[VersionType, RouteEngine]:
        """Return the engine of the route for each version that has it"""
        engines: dict[VersionType, RouteEngine] = {}

        routes_of_versions = list(routes.values())
        for version_index, (version, route) in enumerate(routes.items()):
            if _route_is_deleted(route):
                continue
            engines[version] = RouteEngine(
                self.engine_settings,
                self.versions,
                version,
                comparisons[version],
                routes_of_versions[: version_index + 1],
                head_route,
                _get_template_body_model(route),
                dropped_background_tasks_warning,
                routes_with_lost_fields,
                fields_of_dumps,
            )
        return engines

    def _warn_about_unversioned_types(
        self, routes: Sequence[BaseRoute], generator: SchemaGenerator, version: Version
    ) -> None:
        existing_routes = [route for route in routes if isinstance(route, APIRoute) and not _route_is_deleted(route)]
        for unversioned_type in find_unversioned_types(existing_routes, generator):
            if unversioned_type.type_ in self.reported_unversioned_types:
                continue
            self.reported_unversioned_types.append(unversioned_type.type_)
            warnings.warn(
                f"{unversioned_type.describe(str(version.value))} Cadwyn 10 will raise an error instead.",
                FutureWarning,
                stacklevel=1,
            )

    def _attach_routes_to_data_converters(
        self, router: APIRouter, head_router: APIRouter, version: Version
    ) -> set[Any]:
        """Attach the converters by path to the routes, and return the schemas of the bodies of the endpoints"""
        # This method is way out of its league in terms of complexity. We gotta refactor it.

        path_to_route_methods_mapping, head_response_models, head_request_bodies = (
            self._extract_all_routes_identifiers_for_route_to_converter_matching(router, head_router)
        )

        for version_change in version.changes:
            for by_path_converters in [
                *version_change.alter_response_by_path_instructions.values(),
                *version_change.alter_request_by_path_instructions.values(),
            ]:
                for by_path_converter in by_path_converters:
                    self._attach_routes_by_path_converter(
                        head_router, path_to_route_methods_mapping, version_change, by_path_converter
                    )

            # With the setting, we need the routers of all versions for this, so `transform` does it
            if not self.engine_settings.migrate_bodies_of_dependencies_by_schema:
                self._validate_request_by_schema_converters(version_change, head_request_bodies, [router])
            for by_schema_converters in version_change.alter_response_by_schema_instructions.values():
                for by_schema_converter in by_schema_converters:
                    if not by_schema_converter.check_usage:  # pragma: no cover
                        continue
                    missing_models = set(by_schema_converter.schemas) - head_response_models
                    if missing_models:
                        raise RouteResponseBySchemaConverterDoesNotApplyToAnythingError(
                            f"Response by response model converter "
                            f'"{version_change.__name__}.{_callable_name(by_schema_converter.transformer)}" '
                            f"failed to find routes with the following response models: "
                            f"{[_schema_name(m) for m in missing_models]}. "
                            f"This means that you are trying to apply this converter to non-existing endpoint(s). "
                            "If this is intentional and this converter really does not apply to any endpoints, then "
                            "pass check_usage=False argument to "
                            f"{version_change.__name__}.{_callable_name(by_schema_converter.transformer)}"
                        )

        return head_request_bodies

    def _validate_converters_with_bodies_of_dependencies(
        self, routers: Sequence[APIRouter], bodies_of_endpoints: Sequence[set[Any]]
    ) -> None:
        for index, (version, bodies) in enumerate(zip(self.versions, bodies_of_endpoints, strict=True)):
            for version_change in version.changes:
                # Only the version that the converters migrate from can have the dependency that declares the body
                self._validate_request_by_schema_converters(version_change, bodies, routers[index : index + 2])

    def _validate_request_by_schema_converters(
        self,
        version_change: type[VersionChange],
        # The schemas of the bodies that endpoints declare
        head_request_bodies: set[Any],
        # The routers whose routes can declare the bodies in dependencies
        routers: Sequence[APIRouter],
    ) -> None:
        for by_schema_converters in version_change.alter_request_by_schema_instructions.values():
            for by_schema_converter in by_schema_converters:
                if not by_schema_converter.check_usage:  # pragma: no cover
                    continue
                missing_models = set(by_schema_converter.schemas) - head_request_bodies
                if not missing_models:
                    continue
                bodies_of_dependencies, bodies_of_app = self._get_body_schemas_of_dependencies(routers)
                hint = ""
                if self.engine_settings.migrate_bodies_of_dependencies_by_schema:
                    missing_models -= bodies_of_dependencies
                    if not missing_models:
                        continue
                elif missing_models & bodies_of_dependencies:
                    names = [_schema_name(m) for m in missing_models & bodies_of_dependencies]
                    hint = (
                        f"Only dependencies declare {names} as the request body, and converters by schema don't run "
                        "for them by default. Pass `migrate_bodies_of_dependencies_by_schema=True` to `Cadwyn` to "
                        "run them, or migrate the requests by path."
                    )
                if not hint and missing_models & bodies_of_app:
                    names = [_schema_name(m) for m in missing_models & bodies_of_app]
                    hint = (
                        f"Only `Cadwyn(dependencies=[...])` declares {names} as the request body. The clients of every "
                        "version send the latest version of it, so there is nothing to convert. Remove the converter, "
                        "or declare the body in the dependencies of a router instead."
                    )
                raise RouteRequestBySchemaConverterDoesNotApplyToAnythingError(
                    f"Request by body schema converter "
                    f'"{version_change.__name__}.{_callable_name(by_schema_converter.transformer)}" '
                    f"failed to find routes with the following body schemas: "
                    f"{[_schema_name(m) for m in missing_models]}. "
                    f"This means that you are trying to apply this converter to non-existing endpoint(s). {hint}"
                )

    def _get_body_schemas_of_dependencies(self, routers: Sequence[APIRouter]) -> tuple[set[Any], set[Any]]:
        return get_body_schemas_of_dependencies(
            (
                (route, cast("APIRoute", head_route))
                for router in routers
                for route, head_route in zip(router.routes, self.head_router.routes, strict=True)
                if isinstance(route, APIRoute)
            ),
            self.app_dependencies,
        )

    def _attach_routes_by_path_converter(
        self,
        head_router: APIRouter,
        path_to_route_methods_mapping: dict[_RoutePath, dict[_RouteMethod, set[_RouteId]]],
        version_change: type[VersionChange],
        by_path_converter: Union[_AlterResponseByPathInstruction, _AlterRequestByPathInstruction],
    ):
        missing_methods = set()
        # A route can have several of the methods, but the migration must run only once for it
        route_indexes: set[int] = set()
        for method in by_path_converter.methods:
            if method in path_to_route_methods_mapping[by_path_converter.path]:
                route_indexes |= path_to_route_methods_mapping[by_path_converter.path][method]
            else:
                missing_methods.add(method)

        mapping: dict[_RouteId, list[Any]] = (
            version_change._route_to_response_migration_mapping
            if isinstance(by_path_converter, _AlterResponseByPathInstruction)
            else version_change._route_to_request_migration_mapping
        )
        for route_index in route_indexes:
            route = head_router.routes[route_index]
            mapping[id(route)].append(by_path_converter)
            # Python can give the id of a freed route to a route of another app with the same versions
            weakref.finalize(route, mapping.pop, id(route), None).atexit = False

        if missing_methods:
            raise RouteByPathConverterDoesNotApplyToAnythingError(
                f"{by_path_converter.repr_name} "
                f'"{version_change.__name__}.{_callable_name(by_path_converter.transformer)}" '
                f"failed to find routes with the following methods: {list(missing_methods)}. "
                f"This means that you are trying to apply this converter to non-existing endpoint(s). "
                "Please, check whether the path and methods are correct. (hint: path must include "
                "all path variables and have a name that was used in the version that this "
                "VersionChange resides in)"
            )

    def _extract_all_routes_identifiers_for_route_to_converter_matching(
        self, router: APIRouter, head_router: APIRouter
    ) -> tuple[dict[_RoutePath, dict[_RouteMethod, set[_RouteId]]], set[Any], set[Any]]:
        # int is the index of the route in the router.routes list.
        # So we essentially keep track of which routes have which response models and request bodies.
        # and their indices in the router.routes list. The indices will allow us to match them to the same
        # routes in the head version. This gives us the ability to later apply changes to these routes
        # without thinking about any renamings or response model changes.

        response_models = set()
        request_bodies = set()
        path_to_route_methods_mapping: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))

        for index, route in enumerate(router.routes):
            if isinstance(route, APIRoute):
                if route.response_model is not None and lenient_issubclass(route.response_model, BaseModel):
                    response_models.add(route.response_model)
                # Migrations are looked up by the latest version of the route, e.g. for a union or a type alias.
                # The routers of all versions have the same routes in the same order, so it's an APIRoute too
                head_route = cast("APIRoute", head_router.routes[index])
                response_target = _get_schema_migration_target(head_route.response_model)
                response_models.update(response_target.keys, response_target.union_members)
                # Not sure if it can ever be None when it's a simple schema. Eh, I would rather be safe than sorry
                if _route_has_a_simple_body_schema(route) and route.body_field is not None:
                    annotation = route.body_field.field_info.annotation
                    if annotation is not None and lenient_issubclass(annotation, BaseModel):
                        request_bodies.add(annotation)
                    request_target = _get_request_body_target(annotation, head_route)
                    request_bodies.update(request_target.keys, request_target.union_members)
                for method in _route_methods(route):
                    path_to_route_methods_mapping[route.path][method].add(index)

        head_response_models = {getattr(model, "__cadwyn_original_model__", model) for model in response_models}
        head_request_bodies = {getattr(body, "__cadwyn_original_model__", body) for body in request_bodies}

        return path_to_route_methods_mapping, head_response_models, head_request_bodies

    def _apply_endpoint_changes_to_router(
        self,
        routes: Union[list[BaseRoute], list[APIRoute]],
        version: Version,
    ):
        for version_change in version.changes:
            for instruction in version_change.alter_endpoint_instructions:
                self._apply_endpoint_instruction(routes, instruction, version_change.__name__)

    def _apply_endpoint_instruction(
        self,
        routes: Union[list[BaseRoute], list[APIRoute]],
        instruction: Union[EndpointDidntExistInstruction, EndpointExistedInstruction, EndpointHadInstruction],
        version_change_name: str,
    ) -> None:
        path = instruction.endpoint_path
        selector = (path, instruction.endpoint_methods, instruction.endpoint_func_name)
        existing_routes = _get_routes(routes, *selector, is_deleted=False)
        deleted_routes = _get_routes(routes, *selector, is_deleted=True)

        def error(methods: Iterable[str], action: str, problem: str) -> RouterGenerationError:
            return RouterGenerationError(
                f'Endpoint "{list(methods)} {path}" you tried to {action} in "{version_change_name}" {problem}'
            )

        # We take the methods of the routes before changing them because had(methods=...) changes them
        if isinstance(instruction, EndpointDidntExistInstruction):
            action, problem_of_missing_methods = "delete", "doesn't exist in a newer version"
            if deleted_routes:
                problem = "was already deleted in a newer version. " + _func_name_advice(
                    "were already deleted", deleted_routes
                )
                raise error(_get_methods(deleted_routes), action, problem)
            changed_methods = _get_methods(existing_routes)
            for route in existing_routes:
                _set_route_deleted(route, deleted=True)
        elif isinstance(instruction, EndpointExistedInstruction):
            action, problem_of_missing_methods = "restore", "wasn't among the deleted routes"
            if existing_routes:
                problem = "already existed in a newer version. " + _func_name_advice("already existed", existing_routes)
                raise error(_get_methods(existing_routes), action, problem)
            try:
                _validate_no_repetitions_in_routes(deleted_routes)
            except RouteAlreadyExistsError as e:
                problem = f"has {len(e.routes)} applicable routes that could be restored. " + _func_name_advice(
                    "can be restored", e.routes
                )
                raise error(instruction.endpoint_methods, action, problem) from e
            changed_methods = _get_methods(deleted_routes)
            for route in deleted_routes:
                _set_route_deleted(route, deleted=False)
                self._forget_restored_endpoint(route, version_change_name)
        elif isinstance(instruction, EndpointHadInstruction):
            action, problem_of_missing_methods = "change", "doesn't exist"
            changed_methods = _get_methods(existing_routes)
            for route in existing_routes:
                _apply_endpoint_had_instruction(
                    version_change_name,
                    instruction,
                    route,
                    api_version_parameter_name=self.api_version_parameter_name,
                    api_version_location=self.api_version_location,
                )
        else:
            assert_never(instruction)
        if missing_methods := instruction.endpoint_methods - changed_methods:
            raise error(missing_methods, action, problem_of_missing_methods)
        changed_routes = deleted_routes if isinstance(instruction, EndpointExistedInstruction) else existing_routes
        # FastAPI allows routes without methods if they have an operation_id. They respond to all methods.
        if not instruction.endpoint_methods and not changed_routes:
            problem = 'has no methods, so it matches no endpoint. Pass the methods of the endpoint, e.g. ["GET"].'
            raise error([], action, problem)

    def _forget_restored_endpoint(self, route: APIRoute | APIWebSocketRoute, version_change_name: str) -> None:
        methods = _route_methods(route)
        matching_routes = _get_routes(
            self.routes_that_never_existed, route.path, methods, _callable_name(route.endpoint), is_deleted=True
        )
        if len(matching_routes) > 1:  # pragma: no cover
            # I am not sure if it's possible to get to this error but I also don't want
            # to remove it because I like its clarity very much
            raise RouterGenerationError(
                f'Endpoint "{list(methods)} {route.path}" you tried to restore in "{version_change_name}" has '
                f"{len(matching_routes)} applicable routes with the same function name and path that could be "
                "restored. This can cause problems during version generation. Specifically, Cadwyn won't be able "
                "to warn you when you deleted a route and never restored it. Please, make sure that functions for "
                f"all these routes have different names: "
                f"{[f'{r.endpoint.__module__}.{_callable_name(r.endpoint)}' for r in matching_routes]}",
            )
        if matching_routes:
            self.routes_that_never_existed.remove(matching_routes[0])


def _get_methods(routes: Iterable[APIRoute | APIWebSocketRoute]) -> set[str]:
    return set[str]().union(*map(_route_methods, routes))


def _func_name_advice(routes_description: str, routes: Iterable[APIRoute | APIWebSocketRoute]) -> str:
    return (
        'If you really have two routes with the same paths and methods, please, use "endpoint(..., func_name=...)" '
        f"to distinguish between them. Function names of endpoints that {routes_description}: "
        f"{[_callable_name(route.endpoint) for route in routes]}"
    )


def _validate_no_repetitions_in_routes(routes: list[APIRoute | APIWebSocketRoute]):
    route_map = {}

    for route in routes:
        route_info = _EndpointInfo(route.path, frozenset(_route_methods(route)))
        if route_info in route_map:
            raise RouteAlreadyExistsError(route, route_map[route_info])
        route_map[route_info] = route


def _add_data_migrations_to_route(
    route: APIRoute,
    head_route: Any,
    # A single body parameter can also use a primitive, union, or generic annotation.
    template_body_field: object,
    template_body_field_name: Union[str, None],
    dependant_for_request_migrations: "Dependant",
    versions: VersionBundle,
    *,
    run_background_tasks_of_latest_version_dependencies: bool,
    dropped_background_tasks_warning: _DroppedBackgroundTasksWarning,
    decode_json_fields_once: bool,
):
    if not (route.dependant.request_param_name and route.dependant.response_param_name):  # pragma: no cover
        raise CadwynError(
            f"{route.dependant.request_param_name=}, {route.dependant.response_param_name=} "
            f"for route {list(_route_methods(route))} {route.path} which should not be possible. "
            "Please, contact my author.",
        )
    # The solve of the latest version needs the BackgroundTasks that FastAPI runs after the response. FastAPI only
    # creates one if something asks for it, so with the flag we ask for it if the endpoint doesn't.
    background_tasks_param_name = route.dependant.background_tasks_param_name
    hidden_background_tasks_param_name = None
    if background_tasks_param_name is None and run_background_tasks_of_latest_version_dependencies:
        hidden_background_tasks_param_name = _get_hidden_background_tasks_param_name(route.endpoint)
        route.dependant.background_tasks_param_name = hidden_background_tasks_param_name

    route.endpoint = _versioned(
        versions,
        template_body_field,
        template_body_field_name,
        route,
        head_route,
        dependant_for_request_migrations,
        request_param_name=route.dependant.request_param_name,
        background_tasks_param_name=background_tasks_param_name,
        hidden_background_tasks_param_name=hidden_background_tasks_param_name,
        response_param_name=route.dependant.response_param_name,
        dropped_background_tasks_warning=dropped_background_tasks_warning,
        decode_json_fields_once=decode_json_fields_once,
    )(route.endpoint)
    route.dependant.call = route.endpoint


def _apply_endpoint_had_instruction(
    version_change_name: str,
    instruction: EndpointHadInstruction,
    original_route: APIRoute | APIWebSocketRoute,
    api_version_parameter_name: str,
    api_version_location: "APIVersionLocation",
):
    for attr_name in instruction.attributes.__dataclass_fields__:
        attr = getattr(instruction.attributes, attr_name)
        if attr is not Sentinel:
            if is_same_value(getattr(original_route, attr_name), attr):
                raise RouterGenerationError(
                    f'Expected attribute "{attr_name}" of endpoint'
                    f' "{list(_route_methods(original_route))} {original_route.path}"'
                    f' to be different in "{version_change_name}", but it was the same.'
                    " It means that your version change has no effect on the attribute"
                    " and can be removed.",
                )
            if attr_name == "path":
                path_parts = compile_path(attr)
                if isinstance(original_route, APIWebSocketRoute):
                    original_path_params = set(original_route.param_convertors)
                    new_path_params = set(path_parts[2])
                    if api_version_location == "path":
                        parameter_name = api_version_parameter_name.replace("-", "_")
                        original_path_params.discard(parameter_name)
                        new_path_params.discard(parameter_name)
                else:
                    original_path_params = {p.alias for p in original_route.dependant.path_params}
                    # FastAPI also reads the names from the path without the convertors, such as `:path`
                    new_path_params = get_path_param_names(path_parts[1])
                    if api_version_location == "path":
                        new_path_params.discard(api_version_parameter_name)
                if new_path_params != original_path_params:
                    raise RouterPathParamsModifiedError(
                        f'When altering the path of "{list(_route_methods(original_route))} {original_route.path}" '
                        f'in "{version_change_name}", you have tried to change its path params '
                        f'from "{list(original_path_params)}" to "{list(new_path_params)}". It is not allowed to '
                        "change the path params of a route because the endpoint was created to handle the old path "
                        "params. In fact, there is no need to change them because the change of path params is "
                        "not a breaking change. If you really need to change the path params, you should create a "
                        "new route with the new path params and delete the old one.",
                    )
                if isinstance(original_route, APIRoute):
                    # FastAPI 0.168.5+ reuses the compiled path when including a route without a prefix.
                    original_route.path_regex, original_route.path_format, original_route.param_convertors = path_parts
            if attr_name == "callbacks" and attr is not None:
                # Callback routes are migrated in place; keep the caller's routes unchanged.
                attr = [copy_route(callback) for callback in attr]
            setattr(original_route, attr_name, attr)
            if attr_name == "response_model":
                setattr(original_route, HAS_OWN_RESPONSE_MODEL_ATTR, True)


def _get_routes(
    routes: Sequence[BaseRoute],
    endpoint_path: str,
    endpoint_methods: set[str],
    endpoint_func_name: Union[str, None] = None,
    *,
    is_deleted: bool = False,
) -> list[APIRoute | APIWebSocketRoute]:
    endpoint_path = endpoint_path.rstrip("/")
    return [
        route
        for route in routes
        if (
            isinstance(route, APIRoute | APIWebSocketRoute)
            and route.path.rstrip("/") == endpoint_path
            # A WEBSOCKET selector matches only WebSocket routes, and an HTTP selector matches only HTTP routes
            and ("WEBSOCKET" in endpoint_methods) == isinstance(route, APIWebSocketRoute)
            and _route_methods(route).issubset(endpoint_methods)
            and (endpoint_func_name is None or _callable_name(route.endpoint) == endpoint_func_name)
            and _route_is_deleted(route) == is_deleted
        )
    ]


def _get_route_from_func(
    routes: Sequence[BaseRoute],
    endpoint: Endpoint,
) -> APIRoute | APIWebSocketRoute | None:
    websocket_route = None
    for route, _effective_route_context in _iter_routes_with_context(routes):
        if isinstance(route, APIRoute) and route.endpoint == endpoint:
            return route
        if isinstance(route, APIWebSocketRoute) and route.endpoint == endpoint and websocket_route is None:
            websocket_route = route
    # Preserve the decorator's HTTP selection when the same function serves both protocols.
    return websocket_route


def _get_version_changes_that_migrate_route(
    route_index: int, versions: VersionBundle, routers: "Mapping[VersionType, APIRouter]"
) -> list[type[VersionChange]]:
    """Return the version changes whose migrations run for the requests to a route in the versions it exists in.

    A request to a version runs the migrations of every newer version, so these are the changes of the versions that
    are newer than the oldest version that has the route.
    """
    version_list = list(versions)
    existing_indices = [
        index
        for index, version in enumerate(version_list)
        if _DELETED_ROUTE_TAG not in cast("APIRoute", routers[version.value].routes[route_index]).tags
    ]
    if not existing_indices:  # pragma: no cover # Route generation fails for routes that exist in no version
        return []
    return [change for version in version_list[: max(existing_indices)] for change in version.changes]


def _validate_no_http_error_migrations_of_union_members(
    head_route: APIRoute, version_changes: Sequence[type[VersionChange]]
) -> None:
    """Fail if a schema migration of a member of a union response model migrates HTTP errors of this route.

    An error isn't any member of the union, so we can't tell whether the migration should run for it.
    Responses are migrated by the response model of the latest version, so that's the one we check.
    """
    target = _get_schema_migration_target(head_route.response_model)
    for version_change in version_changes:
        schema_instructions = version_change.alter_response_by_schema_instructions
        if any(key in schema_instructions for key in target.keys):
            continue
        for member in target.union_members:
            for instruction in schema_instructions.get(member, ()):
                if instruction.migrate_http_errors:
                    raise RouterGenerationError(
                        f'Response by response model converter "{version_change.__name__}.'
                        f'{_callable_name(instruction.transformer)}" migrates HTTP errors of {member.__name__}, '
                        f"but {list(_route_methods(head_route))} {head_route.path} responds with a union of it and "
                        f"other types ({head_route.response_model!r}). Cadwyn can't tell which member of the union "
                        "an HTTP error is, so it can't tell whether this converter should run for it. Pass "
                        "migrate_http_errors=False, and migrate the errors of this endpoint by its path."
                    )


def _route_has_a_simple_body_schema(route: APIRoute) -> bool:
    # Remember this: if len(body_params) == 1, then route.body_schema == route.dependant.body_params[0]
    return len(route.dependant.body_params) == 1


def _get_template_body_model(route: APIRoute) -> object:
    """Return the head's model of the only body param of the route, or None if there isn't exactly one"""
    if route.body_field is None or not _route_has_a_simple_body_schema(route):
        return None
    annotation = route.body_field.field_info.annotation
    return getattr(annotation, "__cadwyn_original_model__", annotation)
