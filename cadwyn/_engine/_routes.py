"""What a version changes in a route, and the FastAPI handler that serves the route accordingly"""

import contextlib
import copy
import dataclasses
import functools
from collections.abc import Awaitable, Callable, Coroutine, Generator, Sequence
from collections.abc import Set as AbstractSet
from contextvars import ContextVar
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Self, Union

from fastapi import BackgroundTasks, Request, Response, params
from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, _effective_route_context_var
from pydantic import BaseModel

from cadwyn._internal.context_vars import CURRENT_DEPENDENCY_SOLVER_VAR, DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE
from cadwyn.exceptions import CadwynError, CadwynStructureError
from cadwyn.structure.versions._background import _DroppedBackgroundTasksWarning
from cadwyn.structure.versions._request_body import (
    _get_body,
    _get_strict_content_type,
    _outer_dependencies_embed_head_body_fields,
)
from cadwyn.structure.versions._requests import _BodiesOfRequest, _convert_endpoint_kwargs_to_version
from cadwyn.structure.versions._responses import _call_endpoint, _convert_endpoint_response_to_version
from cadwyn_core._dump_validation import JsonEncoding
from cadwyn_core.schema_generation._annotation_transformer import _get_models_of_dependency
from cadwyn_core.schema_generation._callables import is_async_gen_callable, is_gen_callable
from cadwyn_core.structure.common import VersionType
from cadwyn_core.structure.versions._common import _CADWYN_REQUEST_PARAM_NAME, _CADWYN_RESPONSE_PARAM_NAME
from cadwyn_core.structure.versions._migration_targets import (
    _get_request_body_target,
    _get_schema_migration_target,
    _has_union_member_migrations,
    _SchemaMigrationTarget,
)

from ._dependants import (
    DividedDependants,
    divide_dependants,
    get_dependency_keys,
    get_parameterless_dependants,
    is_body_embedded,
    is_versioned,
    iter_dependants,
    merge_head_dependant,
    override_dependencies,
    unwrap_versioned_callable,
    uses_current_dependency_solver,
)
from ._dependency_bodies import (
    BodyReader,
    BodyTargets,
    LostFields,
    ValidBody,
    find_fields_lost_in_second_run,
    get_alias_of_body,
    is_body_dumped,
    validate_body,
    warn_about_lost_fields,
    without_other_bodies,
)
from ._dump_validation import FieldsOfDumps
from ._invalid_requests import VALID_PARAMS, Convert, run_waiting_after_invalid_request
from ._param_reads import PARAM_READS, ParamReads, get_declared_params

if TYPE_CHECKING:
    from cadwyn_core.schema_generation import SchemaGenerator
    from cadwyn_core.structure.versions import VersionBundle
    from cadwyn_core.structure.versions._migrations import _RequestTarget

_Handler = Callable[[Request], Coroutine[Any, Any, Response]]
_ModelsOfDependencies = dict[Callable[..., Any], AbstractSet[type[Union[BaseModel, Enum]]]]
# The params that we add for ourselves, next to the ones of the endpoint
_REQUEST, _RESPONSE = _CADWYN_REQUEST_PARAM_NAME, _CADWYN_RESPONSE_PARAM_NAME
_BACKGROUND_TASKS = "cadwyn_background_tasks_param"
# Set on the routes whose version gives them a response model of its own with `endpoint(...).had(response_model=...)`
HAS_OWN_RESPONSE_MODEL_ATTR = "_cadwyn_has_own_response_model"


class EngineSettings(NamedTuple):
    serve_unchanged_routes_natively: bool
    run_dependencies_only_once: bool
    migrate_bodies_of_dependencies_by_schema: bool
    run_background_tasks_of_latest_version_dependencies: bool
    pass_on_fields_with_aliases: bool
    decode_json_fields_once: bool


class ComparisonWithHead:
    """What a version validates or serializes differently than the head. The routes of the version share the answers."""

    def __init__(self, generator: "SchemaGenerator", models_of_dependencies: _ModelsOfDependencies) -> None:
        super().__init__()
        self._generator = generator
        # It takes long to evaluate the annotations of a dependency, so all versions share the models in them
        self._models_of_dependencies = models_of_dependencies
        self._answers: dict[tuple[str, Any], bool] = {}

    def is_dependency_different(self, dependency: Callable[..., Any]) -> bool:
        return self._get_answer("dependency", self._compare_dependency, dependency)

    def _compare_dependency(self, dependency: Callable[..., Any]) -> bool:
        try:
            models = self._models_of_dependencies.get(dependency)
        except TypeError:  # An endpoint can be unhashable, e.g. an object of a dataclass
            models = _get_models_of_dependency(dependency)
        else:
            if models is None:
                models = self._models_of_dependencies[dependency] = _get_models_of_dependency(dependency)
        return self._generator.validates_models_that_differ_from_head(models)

    def is_param_different(self, annotation: object) -> bool:
        return self._get_answer("param", self._generator.param_differs_from_head, annotation)

    def could_response_be_different(self, annotation: object) -> bool:
        return self._get_answer("response", self._generator.response_could_differ_from_head, annotation)

    def _get_answer(self, question: str, compare: Callable[[Any], bool], value: Any) -> bool:
        try:
            answer = self._answers.get((question, value))
        except TypeError:  # E.g. the metadata of `Annotated` can be unhashable
            return compare(value)
        if answer is None:
            answer = self._answers[question, value] = compare(value)
        return answer


class RouteEngine:
    """Serves a route in one version. The routers that include the route can give it more than one handler."""

    def __init__(
        self,
        settings: EngineSettings,
        versions: "VersionBundle",
        version: VersionType,
        comparison: ComparisonWithHead,
        # The route in each version, from the latest one to `version`
        routes: Sequence[APIRoute],
        head_route: APIRoute,
        # The head's model of the only body param of the version's route, if there's only one
        template_body_field: object,
        dropped_background_tasks_warning: _DroppedBackgroundTasksWarning,
        # The ids of the head's routes that we have already warned about. All routes share it
        routes_with_lost_fields: set[int],
        # All routes share it too
        fields_of_dumps: FieldsOfDumps,
    ) -> None:
        super().__init__()
        route = routes[-1]
        self.routes_with_lost_fields = routes_with_lost_fields
        self._fields_of_dumps = fields_of_dumps
        self._lost_fields: Union[LostFields, None] = None
        self.settings = settings
        self.versions = versions
        self.version = version
        self.comparison = comparison
        self.head_route = head_route
        self.endpoint = head_route.endpoint
        self.template_body_field = template_body_field
        self.dropped_background_tasks_warning = dropped_background_tasks_warning
        # FastAPI's handler also gets the dependencies of the routers that include the route
        self._dependant = route.dependant
        # Each change migrates requests from the next older version
        self._migrated_routes = [
            (change, migrated_route)
            for newer_version, migrated_route in zip(versions.versions, routes[1:], strict=False)
            for change in newer_version.changes
        ]
        self.newer_changes = [change for change, _ in self._migrated_routes]
        # The dependency's param that decides what migrations get as the body, if it's not the endpoint's
        self.body_reader: Union[BodyReader, None] = None
        # The params that decide what the head gets as the body, if the version has another type for it. Then the
        # version can hide fields from the endpoint, and a dependency must not check what the client has sent for them
        self._changed_bodies: list[BodyReader] = []
        # The key of the endpoint's body, if the routers that include the route make the client send others next to it
        self._alias_of_body: Union[str, None] = None
        # Whether these routers make FastAPI look the head's bodies up under their names, or None if they don't matter
        self._embeds_head_body_fields: Union[bool, None] = None
        target_of_endpoint = self._without_unused_members(
            _get_request_body_target(template_body_field, head_route), "alter_request_by_schema_instructions"
        )
        self.request_target: Union[_SchemaMigrationTarget, BodyTargets] = target_of_endpoint
        self.response_target = self._without_unused_members(
            _get_schema_migration_target(head_route.response_model), "alter_response_by_schema_instructions"
        )
        self.has_request_converters = self._has_converters_by_schema(
            target_of_endpoint, "alter_request_by_schema_instructions"
        ) or any(id(head_route) in change._route_to_request_migration_mapping for change in self.newer_changes)
        self.has_response_converters = self._has_converters_by_schema(
            self.response_target, "alter_response_by_schema_instructions"
        ) or any(id(head_route) in change._route_to_response_migration_mapping for change in self.newer_changes)
        self.has_same_dependencies_as_head = get_dependency_keys(
            get_parameterless_dependants(route.dependant)
        ) == get_dependency_keys(get_parameterless_dependants(head_route.dependant))
        self.is_response_unchanged = (
            not self.has_response_converters
            and not getattr(route, HAS_OWN_RESPONSE_MODEL_ATTR, False)
            and not comparison.could_response_be_different(head_route.response_model)
            and not comparison.could_response_be_different(route.stream_item_type)
        )

    def _without_unused_members(self, target: _SchemaMigrationTarget, instructions: str) -> _SchemaMigrationTarget:
        # Only routes whose union members have migrations need to know which member a body or a response is
        if _has_union_member_migrations(target, (getattr(change, instructions) for change in self.newer_changes)):
            return target
        return target._replace(union_members=())

    def _has_converters_by_schema(self, target: _SchemaMigrationTarget, instructions: str) -> bool:
        return any(
            key in getattr(change, instructions)
            for change in self.newer_changes
            for key in (*target.keys, *target.union_members)
        )

    def _is_request_unchanged(self, version_dependant: Dependant, head_dependant: Dependant) -> bool:
        """Whether FastAPI can give the head endpoint the request to the version as it is"""
        return (
            not self.has_request_converters
            and self.has_same_dependencies_as_head
            and not self.comparison.is_dependency_different(self.endpoint)
            and not any(
                self.comparison.is_dependency_different(unwrap_versioned_callable(dependant.call))
                for dependant in get_parameterless_dependants(version_dependant)
                if is_versioned(dependant)
            )
            # It tells dependencies which of the two runs they are in, so they expect both of them
            and not uses_current_dependency_solver(head_dependant)
        )

    def get_handler(self, route: APIRoute) -> _Handler:
        """Return the handler of the route, which has everything that the routers that include it give it"""
        try:
            engine = copy.copy(self)
            outer_dependencies = self._get_outer_dependencies(route.dependant)
            engine._alias_of_body = get_alias_of_body(self._dependant, self.head_route.dependant, outer_dependencies)
            engine._embeds_head_body_fields = _outer_dependencies_embed_head_body_fields(
                outer_dependencies, self.head_route.dependant
            )
            return engine._with_bodies_of_dependencies(route)._get_handler(route)
        except CadwynStructureError as exc:
            raise CadwynStructureError(
                f"Cadwyn can't serve {sorted(route.methods or ())} {route.path} in version {self.version}: {exc}"
            ) from exc

    def _with_bodies_of_dependencies(self, route: APIRoute) -> "RouteEngine":
        """Return the engine that also knows the bodies that the dependencies of the route declare"""
        by_schema = self.settings.migrate_bodies_of_dependencies_by_schema
        if not by_schema and not self.settings.run_dependencies_only_once:
            return self
        targets = BodyTargets(
            route,
            self.head_route,
            self._get_outer_dependencies(route.dependant),
            self._migrated_routes,
            self._alias_of_body,
            embeds_head_body_fields=self._embeds_head_body_fields is True,
            migrates_bodies_of_dependencies=by_schema,
        )
        targets.validate_models()
        engine = copy.copy(self)
        engine._changed_bodies = [
            source
            for source in targets.sources
            if self.comparison.is_param_different(source.field.field_info.annotation)
        ]
        lost_fields = targets.lost_fields
        if lost_fields is not None:
            has_converters = self.has_request_converters or targets.has_converters_of_dependencies
            if self.settings.run_dependencies_only_once and not has_converters:
                # Dependencies that the version doesn't change run before everything else
                lost_fields = lost_fields.only_of(lambda reader: engine._is_body_changed_for(reader.field))
        if lost_fields is not None and self.settings.run_dependencies_only_once:
            lost_fields.validate()
        engine._lost_fields = lost_fields
        engine.body_reader = targets.body_reader
        if targets.has_converters_of_dependencies or targets.body_reader is not None:
            engine.request_target = targets
        if targets.has_converters_of_dependencies:
            engine.has_request_converters = True
        return engine

    def _is_body_changed_for(self, param: ModelField) -> bool:
        return self.comparison.is_param_different(param.field_info.annotation) or any(
            source.decides_what_is_read_by(param) for source in self._changed_bodies
        )

    def _get_outer_dependencies(self, dependant: Dependant) -> Sequence[Dependant]:
        """Return the dependencies that the routers that include the route give it"""
        return dependant.dependencies[: len(dependant.dependencies) - len(self._dependant.dependencies)]

    async def get_target_of_request(
        self, request: Request, route: APIRoute, body: Union[ValidBody, None]
    ) -> "_RequestTarget":
        if isinstance(self.request_target, BodyTargets):
            return await self.request_target.of_request(request, route, body)
        return self.request_target

    def _get_handler(self, route: APIRoute) -> _Handler:
        version_dependant = route.dependant
        head_dependant = merge_head_dependant(version_dependant, self.head_route.dependant)
        # FastAPI has compared the types of the version, where some params have copies of their models and others don't
        route._embed_body_fields = is_body_embedded(
            merge_head_dependant(version_dependant, self.head_route.dependant, has_head_only_dependencies=False)
        )
        is_request_unchanged = self._is_request_unchanged(version_dependant, head_dependant)
        is_response_unchanged = self.is_response_unchanged
        is_native = self.settings.serve_unchanged_routes_natively
        if is_gen_callable(self.endpoint) or is_async_gen_callable(self.endpoint):
            if not (is_request_unchanged and is_response_unchanged):
                raise CadwynStructureError(
                    "its endpoint is a generator, which streams its response, and the version changes its request or "
                    "its response. Cadwyn can't convert streams. Return a `StreamingResponse` instead."
                )
            # FastAPI only streams the endpoints that it calls itself
            is_native = True

        converts_response = not (is_native and is_response_unchanged)
        if not converts_response:
            route.response_field = self.head_route.response_field
        respond = functools.partial(self._respond, copy.copy(route), converts_response=converts_response)

        if is_native and is_request_unchanged:
            route.dependant = (
                self._get_dependant_that_responds(head_dependant, respond) if converts_response else head_dependant
            )
            return _with_current_dependency_solver("none", _get_fastapi_handler(route))
        handler = self._get_converting_handler(route, version_dependant, head_dependant, respond)
        return _with_current_dependency_solver(
            "none" if self.settings.run_dependencies_only_once else "fastapi", handler
        )

    def _get_dependant_that_responds(self, head_dependant: Dependant, respond: "_Respond") -> Dependant:
        """Return the dependant that solves the params of the endpoint, but calls `respond` with them"""
        request_name = head_dependant.request_param_name or _REQUEST
        response_name = head_dependant.response_param_name or _RESPONSE

        @functools.wraps(self.endpoint)
        async def call_with_converted_response(**kwargs: Any) -> Any:
            request, response = kwargs[request_name], kwargs[response_name]
            kwargs.pop(_REQUEST, None)
            kwargs.pop(_RESPONSE, None)
            return await respond(request, response, kwargs)

        return dataclasses.replace(
            head_dependant,
            call=call_with_converted_response,
            request_param_name=request_name,
            response_param_name=response_name,
        )

    async def _respond(
        self,
        route: APIRoute,
        request: Request,
        response: Response,
        kwargs: dict[str, Any],
        *,
        converts_response: bool,
    ) -> Any:
        if not converts_response:
            return await _call_endpoint(self.endpoint, kwargs)
        return await _convert_endpoint_response_to_version(
            self.versions,
            self.endpoint,
            self.head_route,
            route,
            request.method,
            "",
            kwargs,
            response,
            response_target=self.response_target,
            api_version=self.version,
        )

    def _get_converting_handler(
        self, route: APIRoute, version_dependant: Dependant, head_dependant: Dependant, respond: "_Respond"
    ) -> _Handler:
        """Return the handler that validates the request of the version and then converts it for the head"""
        self._warn_about_lost_fields(version_dependant)
        if not self.settings.run_dependencies_only_once:
            converted_route = copy.copy(route)
            # HEAD's tree doesn't have the dependencies of the routers that include the route, so we compare it with
            # the one that doesn't have them either
            converted_route.dependant = self._dependant
            convert = self._get_converter(converted_route, self.head_route.dependant, ())
            route.dependant = self._get_converting_dependant(version_dependant, convert, respond)
            return _get_fastapi_handler(route)

        provider = route.dependency_overrides_provider

        def get_handler(overrides: dict[Any, Any]) -> _Handler:
            return self._get_handler_with_overrides(
                copy.copy(route), version_dependant, head_dependant, respond, overrides
            )

        # Without overrides, everything that can fail fails when the app starts
        current: tuple[dict[Any, Any], _Handler] = ({}, get_handler({}))

        async def handle(request: Request) -> Response:
            nonlocal current
            overrides = getattr(provider, "dependency_overrides", None) or {}
            overrides_of_handler, handler = current
            if overrides != overrides_of_handler:
                overrides = dict(overrides)
                handler = get_handler(overrides)
                current = overrides, handler
            return await handler(request)

        return handle

    def _warn_about_lost_fields(self, version_dependant: Dependant) -> None:
        lost_fields = self._lost_fields
        if not (self.settings.run_dependencies_only_once or self.settings.migrate_bodies_of_dependencies_by_schema):
            lost_fields = find_fields_lost_in_second_run(
                self._dependant,
                self.head_route,
                self._get_outer_dependencies(version_dependant),
                self._alias_of_body,
            )
        warn_about_lost_fields(self.head_route, self.routes_with_lost_fields, lost_fields)

    def _get_handler_with_overrides(
        self,
        route: APIRoute,
        version_dependant: Dependant,
        head_dependant: Dependant,
        respond: "_Respond",
        overrides: dict[Any, Any],
    ) -> _Handler:
        head_dependant = override_dependencies(head_dependant, overrides)
        _reject_current_dependency_solver(head_dependant)
        divided = self._divide_dependants(override_dependencies(version_dependant, overrides), head_dependant)
        version_dependant = divided.before_migrations
        outer_dependencies = head_dependant.dependencies[: len(self._get_outer_dependencies(route.dependant))]
        convert = self._get_converter(copy.copy(route), divided.after_migrations, outer_dependencies)
        if divided.waiting:
            route_of_version = copy.copy(route)

            def get_converter(dependencies: list[Dependant]) -> Convert:
                return self._get_converter(
                    route_of_version,
                    dataclasses.replace(
                        divided.after_migrations, dependencies=[*divided.checks_of_migrations, *dependencies]
                    ),
                    outer_dependencies,
                )

            version_dependant = run_waiting_after_invalid_request(
                route_of_version, version_dependant, divided.waiting, get_converter
            )
        route.dependant = self._get_converting_dependant(version_dependant, convert, respond, divided.early_names)
        # We have already overridden the dependencies
        route.dependency_overrides_provider = None
        return _get_fastapi_handler(route)

    def _divide_dependants(self, version_dependant: Dependant, head_dependant: Dependant) -> DividedDependants:
        """Return the trees that run every dependency once: some before the request migrations, and the rest after"""

        def needs_migrations(dependant: Dependant) -> bool:
            # Migrations can change every part of the body, whatever type a dependency reads it as
            return any(
                self.has_request_converters or self._is_body_changed_for(param) for param in dependant.body_params
            ) or any(
                # The version can know types that the head doesn't, e.g. in `list["Item"]`
                not param._type_adapter.pydantic_complete
                or self.comparison.is_param_different(param.field_info.annotation)
                for param in (
                    *dependant.path_params,
                    *dependant.query_params,
                    *dependant.header_params,
                    *dependant.cookie_params,
                    *dependant.body_params,
                )
            )

        divided = divide_dependants(
            version_dependant,
            head_dependant,
            needs_migrations,
            records_param_reads=self.has_request_converters,
        )
        if not (self.has_request_converters and divided.early_dependants):
            return divided
        declared_params = get_declared_params(divided.early_dependants)

        async def record_param_reads(request: Request) -> None:
            ParamReads(request)

        async def check_param_reads(request: Request) -> None:
            ParamReads.of(request).check(declared_params)

        divided.before_migrations.dependencies.insert(
            0, Dependant(call=record_param_reads, request_param_name="request")
        )
        divided.checks_of_migrations.append(Dependant(call=check_param_reads, request_param_name="request"))
        divided.after_migrations.dependencies[:0] = divided.checks_of_migrations
        return divided

    def _get_converting_dependant(
        self,
        version_dependant: Dependant,
        convert: Convert,
        respond: "_Respond",
        # The dependencies of the endpoint that run before the request migrations
        early_names: Sequence[str] = (),
    ) -> Dependant:
        runs_background_tasks = (
            self.settings.run_dependencies_only_once
            or self.settings.run_background_tasks_of_latest_version_dependencies
            or self.head_route.dependant.background_tasks_param_name is not None
        )

        @functools.wraps(self.endpoint)
        async def convert_and_respond(**kwargs: Any) -> Any:
            request: Request = kwargs.pop(_REQUEST)
            response: Response = kwargs.pop(_RESPONSE)
            # FastAPI runs these after the response
            background_tasks: BackgroundTasks = kwargs.pop(_BACKGROUND_TASKS)
            kwargs = request.scope.pop(VALID_PARAMS, kwargs)
            if not runs_background_tasks:
                background_tasks = BackgroundTasks()
            if PARAM_READS in request.scope:
                ParamReads.of(request).remember_params_of_client()
            head_kwargs = await convert(request, response, background_tasks, kwargs)
            head_kwargs.update((name, kwargs[name]) for name in early_names)
            result = await respond(request, response, head_kwargs)
            if (
                not runs_background_tasks
                and background_tasks.tasks
                and not (isinstance(result, Response) and result.background is not None)
            ):
                await self.dropped_background_tasks_warning.warn_after_the_response(request)
            return result

        return dataclasses.replace(
            version_dependant,
            call=convert_and_respond,
            request_param_name=_REQUEST,
            response_param_name=_RESPONSE,
            background_tasks_param_name=_BACKGROUND_TASKS,
            http_connection_param_name=None,
            security_scopes_param_name=None,
        )

    def _get_converter(
        self,
        route: APIRoute,
        head_dependant: Dependant,
        # The dependencies in the tree that the routers that include the route give it
        outer_dependencies: Sequence[Dependant],
    ) -> Convert:
        reader = self.body_reader
        head_body_field, route_with_body, head_dependant_with_body = self.template_body_field, route, head_dependant
        if reader is not None:
            head_body_field = reader.head_field.field_info.annotation
            route_with_body = copy.copy(route)
            route_with_body.dependant = dataclasses.replace(route.dependant, body_params=[reader.field])
            head_dependant_with_body = dataclasses.replace(head_dependant, body_params=[reader.head_field])
        alias = self._alias_of_body
        head_dependant_with_all_bodies = head_dependant_with_body
        is_form = route.body_field is not None and isinstance(route.body_field.field_info, params.Form)
        if alias is not None and not is_form:
            head_dependant_with_body = without_other_bodies(head_dependant_with_body, alias)
        body_field_alias = route.body_field.alias if route.body_field is not None else None
        if alias is not None:
            # FastAPI has made one field of all bodies
            body_field_alias = route_with_body.dependant.body_params[0].name
        head_dependant_with_client_body = head_dependant
        # Without the settings, the outer dependencies only get the client's body, so they don't keep us from encoding
        # the endpoint's `Json[...]` fields
        readers_of_client_json = frozenset(
            id(field.field_info)
            for outer_dependency in outer_dependencies
            for dependant in (outer_dependency, *iter_dependants(outer_dependency))
            for field in dependant.body_params
        )
        source = None if reader is None else reader.head_field
        if reader is None and is_body_dumped(self._dependant, route, alias):
            source = next(iter(self.head_route.dependant.body_params), None)
        json_encoding = JsonEncoding()
        if source is not None:
            json_encoding = self._fields_of_dumps.get_json_encoding(
                route_with_body,
                head_dependant_with_body,
                embed_body_fields=route._embed_body_fields and alias is None,
                readers_of_client_json=readers_of_client_json,
            )
            self._fields_of_dumps.warn_about_lost_fields(
                self.head_route,
                head_dependant_with_body,
                source,
                route_with_body.dependant.body_params[0],
                json_encoding=json_encoding,
            )
        finds_dumped_keys = self.settings.pass_on_fields_with_aliases and source is not None
        if finds_dumped_keys:
            replace = functools.partial(
                self._fields_of_dumps.replace_in, alias=alias, source=source, json_encoding=json_encoding
            )
            head_dependant = replace(head_dependant)
            head_dependant_with_body = replace(head_dependant_with_body)
            head_dependant_with_all_bodies = replace(head_dependant_with_all_bodies)
        embeds_head_body_fields = self._embeds_head_body_fields
        if embeds_head_body_fields is None:
            embeds_head_body_fields = route._embed_body_fields

        # The dependencies of the app have the types of the head, so they don't tell what the version hides
        route_of_client = copy.copy(route)
        route_of_client.dependant = self._dependant

        async def convert(
            request: Request, response: Response, background_tasks: BackgroundTasks, kwargs: dict[str, Any]
        ) -> dict[str, Any]:
            body = None
            if reader is not None:
                body = await validate_body(request, route, reader.field, is_embedded=alias is not None)
                if body is not None:
                    kwargs = {**kwargs, reader.field.name: body.value}
            # If an override accepts a body that the reader doesn't, no param has validated it, so it stays as it is
            has_body = reader is None or body is not None
            bodies_of_request = None
            if alias is not None and has_body:
                json = None
                if not is_form:
                    json = await _get_body(
                        request, route.body_field, strict_content_type=_get_strict_content_type(request)
                    )
                    # E.g. `null`, which FastAPI takes like no bodies if all of them have defaults
                    json = json if isinstance(json, dict) else {}
                bodies_of_request = _BodiesOfRequest(alias, head_dependant_with_all_bodies, json)
            return await _convert_endpoint_kwargs_to_version(
                self.versions,
                head_body_field,
                body_field_alias,
                head_dependant_with_body if has_body else head_dependant_with_client_body,
                _REQUEST,
                {**kwargs, _REQUEST: request},
                response,
                route_with_body if has_body else route,
                self.head_route,
                exit_stack=request.scope["fastapi_inner_astack"],
                embed_body_fields=route._embed_body_fields and bodies_of_request is None,
                background_tasks=background_tasks,
                request_target=await self.get_target_of_request(request, route, body),
                api_version=self.version,
                runs_dependencies_only_once=self.settings.run_dependencies_only_once,
                body_params_of_endpoint=None if reader is None or not has_body else head_dependant.body_params,
                bodies_of_request=bodies_of_request,
                embeds_head_body_fields=embeds_head_body_fields,
                finds_dumped_keys=finds_dumped_keys,
                decode_json_fields_once=self.settings.decode_json_fields_once,
                route_of_client=route_of_client,
                readers_of_client_json=readers_of_client_json,
            )

        return convert


_Respond = Callable[[Request, Response, dict[str, Any]], Awaitable[Any]]


def _get_fastapi_handler(route: APIRoute) -> _Handler:
    # A route class can have its own `get_route_handler`
    return type(route).get_route_handler(route)


def _reject_current_dependency_solver(dependant: Dependant) -> None:
    if uses_current_dependency_solver(dependant):
        raise CadwynStructureError(
            "it depends on `current_dependency_solver`, which tells the two runs of a dependency apart, but with "
            "`run_dependencies_only_once=True` every dependency only runs once. Remove `current_dependency_solver` and "
            "do in the dependency what it did in both runs together."
        )


def _with_current_dependency_solver(solver: Literal["fastapi", "none"], handler: _Handler) -> _Handler:
    """Start each request with the solver, because it can get the one of another request from its context.

    With "none", the request fails when a dependency calls `current_dependency_solver` in its body, which we can't see
    when the app starts.
    """

    async def handle(request: Request) -> Response:
        exit_stack = request.scope["fastapi_inner_astack"]
        if solver == "none":
            setattr(exit_stack, DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE, True)
        token = CURRENT_DEPENDENCY_SOLVER_VAR.set(solver)
        # Dependencies with `yield` still run after the response. The first callback of the stack runs after them
        exit_stack.callback(CURRENT_DEPENDENCY_SOLVER_VAR.reset, token)
        return await handler(request)

    return handle


_ARE_HANDLERS_POSTPONED: ContextVar[bool] = ContextVar("cadwyn_are_handlers_postponed", default=False)


@contextlib.contextmanager
def postpone_handlers() -> Generator[None]:
    """Don't make any handlers of versioned routes, because the routes will be copied and get their handlers later"""
    token = _ARE_HANDLERS_POSTPONED.set(True)
    try:
        yield
    finally:
        _ARE_HANDLERS_POSTPONED.reset(token)


async def _fail_without_handler(_: Request) -> Response:  # pragma: no cover # Only copies of the routes get requests
    raise CadwynError("Cadwyn hasn't made the handler of this route yet. Please, report this as a bug.")


class RouteHandlerFactory:
    """The `get_route_handler` of the routes of a version.

    FastAPI calls it each time it needs a handler for the route, e.g. when a router includes the route, and only then
    knows everything about the route.
    """

    def __init__(self, engine: RouteEngine, route: APIRoute) -> None:
        super().__init__()
        self._engine = engine
        self._route = route

    def __call__(self) -> _Handler:
        if _ARE_HANDLERS_POSTPONED.get():
            return _fail_without_handler
        route = copy.copy(self._route)
        del route.__dict__["get_route_handler"]
        context = _effective_route_context_var.get()
        if context is not None:
            vars(route).update(vars(context))
        return self._engine.get_handler(route)

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        # Copying a route copies its attributes, and the copy is already in the memo by then
        return type(self)(self._engine, memo[id(self._route)])
