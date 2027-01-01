import dataclasses
import functools
import json
from collections.abc import (
    Callable,  # Needed by runtime annotation introspection.
)
from collections.abc import Set as AbstractSet
from contextlib import AsyncExitStack
from typing import (
    TYPE_CHECKING,
    Any,
    NamedTuple,
    Union,
    cast,
)

from fastapi import BackgroundTasks, params
from fastapi import Request as FastapiRequest
from fastapi import Response as FastapiResponse
from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_validation_alias, solve_dependencies
from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic_core import PydanticUndefined
from starlette.datastructures import FormData, QueryParams

from cadwyn._internal.context_vars import (
    CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE,
    CURRENT_DEPENDENCY_SOLVER_VAR,
    DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE,
)
from cadwyn_core.exceptions import (
    CadwynHeadRequestValidationError,
)
from cadwyn_core.structure.common import VersionType
from cadwyn_core.structure.data import (
    RequestInfo,
)
from cadwyn_core.structure.versions._aliases import _rescue_body
from cadwyn_core.structure.versions._client_values import (
    _can_dump_change_values,
    _dump_client_body,
    _hide_client_values,
    _LatestPlace,
)
from cadwyn_core.structure.versions._common import _CADWYN_REQUEST_PARAM_NAME
from cadwyn_core.structure.versions._enums import (
    _can_body_have_lazy_iterators,
    _can_lazy_items_be_plain_enum_copies,
    _get_lazy_item_walker,
    _to_head_values,
)
from cadwyn_core.structure.versions._extra_keys import _without_extra_keys_of_fields
from cadwyn_core.structure.versions._json import (
    _ClientJsonStrings,
    _copy_decoded_json_strings,
    _encode_planned_json_values,
    _get_route_json_values_plan,
)
from cadwyn_core.structure.versions._migration_targets import (
    _UNKNOWN_BODY,
    _get_union_member_of_body,
    _no_union_member,
    _raise_unknown_union_member_of_body,
)
from cadwyn_core.structure.versions._migrations import (
    _has_newer_migrations,
    _RequestTarget,
    _run_request_migrations,
)
from cadwyn_core.structure.versions._replacements import _Replacements

from ._body_inputs import _to_head_input
from ._compat import _OMITTED_BODY
from ._dependencies import _has_other_body_readers, _has_several_body_readers
from ._forms import (
    _body_is_in_kwargs,
    _embed_form_model,
    _fastapi_got_no_body,
    _FormModelLookup,
    _FormModelOmission,
    _get_data_of_form_model,
    _get_form_for_omitted_form_model,
    _get_form_model_lookup,
    _get_form_model_omission,
    _get_omitted_form_model_lookup,
    _migrated_body_supplies_omitted_form_model,
    _unembed_form_model_errors,
)
from ._hidden_fields import _remove_hidden_fields
from ._request_body import (
    _get_body,
    _get_served_route,
    _get_strict_content_type,
    _should_embed_head_body_fields,
)
from ._uploads import (
    _get_uploads_read_by_fastapi,
    _get_uploads_to_close,
    _rewind_uploads_read_by_fastapi,
    _UploadPositions,
)

if TYPE_CHECKING:
    from cadwyn_core.structure.versions._bundle import VersionBundle
    from cadwyn_core.structure.versions._core_schema import _CoreSchema


class _BodiesOfRequest(NamedTuple):
    """A request that has the endpoint's body, the only one that we migrate, next to those of the app or its routers"""

    # The key of the endpoint's body
    alias: str
    # Has the params that read the other bodies too
    head_dependant: Dependant
    # None for forms, because each param finds its fields in the form itself
    json: Union[dict[str, Any], None]

    def replace_body(self, body: Any) -> Any:
        if self.json is None:
            return body
        bodies = {key: value for key, value in self.json.items() if key != self.alias}
        return bodies if body is _OMITTED_BODY else {**bodies, self.alias: body}


def _get_path_of_body(bodies_of_request: Union[_BodiesOfRequest, None]) -> tuple[str, ...]:
    """Return where the errors of the head have the endpoint's body"""
    if bodies_of_request is None or bodies_of_request.json is None:
        return ("body",)
    return ("body", bodies_of_request.alias)


def _is_form_route(route: APIRoute) -> bool:
    return route.body_field is not None and isinstance(route.body_field.field_info, params.Form)


async def _migrate_request(
    versions: "VersionBundle",
    body_target: "_RequestTarget",
    head_dependant: Dependant,
    request: FastapiRequest,
    response: FastapiResponse,
    request_info: RequestInfo,
    current_version: VersionType,
    head_route: APIRoute,
    *,
    route: APIRoute,
    exit_stack: AsyncExitStack,
    embed_body_fields: bool,
    background_tasks: Union[BackgroundTasks, None],
    dumped_body: Union[BaseModel, None],
    body_is_omitted: bool,
    form_model_omission: "_FormModelOmission",
    uploads_read_by_fastapi: "Union[_UploadPositions, None]",
    get_body_union_member: "Callable[[], Union[type[BaseModel], None]]",
    client_json_strings: "_ClientJsonStrings",
    dependency_overrides_provider: Any,
    body_params_of_endpoint: Union[list[ModelField], None],
    bodies_of_request: Union[_BodiesOfRequest, None],
    finds_dumped_keys: bool,
    decode_json_fields_once: bool,
    readers_of_client_json: AbstractSet[int],
    replacements: "_Replacements",
) -> dict[str, Any]:
    # Migrations can put new uploads into the form or the form model, which FastAPI doesn't know about
    uploads = _get_uploads_to_close(request) if _is_form_route(route) else None
    has_run_migrations = _run_request_migrations(
        versions, request_info, current_version, body_target, get_body_union_member, head_route, uploads
    )
    if has_run_migrations:
        client_json_strings.forget_shared_strings()
        _apply_migrated_query_params(request.query_params)
    body = replacements.replace(
        request_info.body,
        lambda: _LatestPlace([cast("_CoreSchema", head_dependant.body_params[0]._type_adapter.core_schema)]),
        is_untouched=not has_run_migrations,
    )

    request.scope["headers"] = tuple((key.encode(), value.encode()) for key, value in request_info.headers.items())
    del request._headers
    # This gives us the ability to tell the user whether cadwyn is running its dependencies or FastAPI
    if not hasattr(exit_stack, DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE):
        CURRENT_DEPENDENCY_SOLVER_VAR.set("cadwyn")

    form_model_lookup = _FormModelLookup(head_dependant)
    # Request migrations got the members of the copies of enums, as they always did, but the head gets its own ones.
    # Each param that reads the body gets its own iterator over each lazy value, as in plain FastAPI.
    body_with_head_members = _get_head_values(versions, body, route, head_dependant, head_route)
    if request_info._form is not None:
        if uploads_read_by_fastapi:
            await _rewind_uploads_read_by_fastapi(request_info._form, uploads_read_by_fastapi)
        body_for_solving = FormData(request_info._form)
    elif (  # pragma: no cover # FastAPI >= 0.158.2
        form_model_omission is _FormModelOmission.OMITTED_NEXT_TO_OTHER_FORM_PARAMS
        and (
            body_with_head_members is None
            or not _migrated_body_supplies_omitted_form_model(
                head_dependant, head_route, body_with_head_members, embed_body_fields=embed_body_fields
            )
        )
    ):
        # The form model stays omitted, so every other param reads the form that the client would have sent
        body_for_solving = await _get_form_for_omitted_form_model(
            request, head_dependant, head_route, body_with_head_members, embed_body_fields=embed_body_fields
        )
    # A body is omitted if the request had none for FastAPI, or if a migration has set it to None
    elif body is None and (request_info._body_is_assigned or body_is_omitted):
        body_for_solving = _OMITTED_BODY
    elif (  # pragma: no cover # FastAPI >= 0.158.2
        form_model_omission is _FormModelOmission.OMITTED_NEXT_TO_OTHER_FORM_PARAMS
    ):
        # The migrated body supplies the form model. There is no model dump to restore, but the migrated body and the
        # untouched form keys must reach every reader just as they do for a supplied form model.
        body_for_solving = body_with_head_members
        form_model_lookup = await _get_form_model_lookup(
            request,
            head_dependant,
            head_route,
            body_for_solving,
            None,
            embed_body_fields=embed_body_fields,
            is_migrated=has_run_migrations,
        )
    elif form_model_omission is _FormModelOmission.OMITTED:  # pragma: no cover # FastAPI >= 0.158.2
        # A migration has set the body of an omitted form model. It isn't a dump, so we don't restore its aliases
        body_for_solving = body
        form_model_lookup = _get_omitted_form_model_lookup(
            head_dependant, head_route, body_for_solving, embed_body_fields=embed_body_fields
        )
    elif dumped_body is not None:
        # The plan has the keys of the dump, which `_rescue_body` can rename
        body_for_solving = await _encode_json_values(
            request,
            head_dependant,
            head_route,
            route,
            body_with_head_members,
            client_json_strings,
            embed_body_fields=embed_body_fields,
            finds_dumped_keys=finds_dumped_keys,
            decode_json_fields_once=decode_json_fields_once,
            readers_of_client_json=readers_of_client_json,
        )
        body_for_solving = _rescue_body(head_dependant.body_params[0], body_for_solving)
        form_model_lookup = await _get_form_model_lookup(
            request,
            head_dependant,
            head_route,
            body_for_solving,
            dumped_body,
            embed_body_fields=embed_body_fields,
            is_migrated=has_run_migrations,
        )
    else:
        body_for_solving = await _encode_json_values(
            request,
            head_dependant,
            head_route,
            route,
            # The models that we replace with data can have members of copies of enums and lazy values too
            _get_head_values(
                versions,
                _to_head_input(
                    route,
                    head_dependant,
                    head_route,
                    body,
                    embed_body_fields=embed_body_fields,
                    finds_dumped_keys=finds_dumped_keys,
                ),
                route,
                head_dependant,
                head_route,
            ),
            client_json_strings,
            embed_body_fields=embed_body_fields,
            finds_dumped_keys=finds_dumped_keys,
            decode_json_fields_once=decode_json_fields_once,
            readers_of_client_json=readers_of_client_json,
        )

    # Remember this: if len(body_params) == 1, then route.body_schema == route.dependant.body_params[0]
    # We solve the head's dependencies exactly once, because solving them again would run the dependencies
    # that aren't cached, e.g. `use_cache=False` and `yield` ones, once more. If the head rejects the restored body,
    # we report its errors instead of solving again with the body as it is, which would also hide the client's
    # values behind the defaults that some fields get from their core schemas.
    solved_dependant = form_model_lookup.dependant
    solved_body = _embed_form_model(body_for_solving, form_model_lookup)
    if bodies_of_request is not None:
        if bodies_of_request.json is not None:
            solved_dependant = bodies_of_request.head_dependant
        solved_body = bodies_of_request.replace_body(solved_body)
        embed_body_fields = True
    if body_params_of_endpoint is not None:
        solved_dependant = dataclasses.replace(solved_dependant, body_params=body_params_of_endpoint)
    solver_of_request = getattr(request, CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE, "fastapi")
    setattr(request, CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE, "cadwyn")
    try:
        result = await solve_dependencies(
            request=request,
            body=solved_body,
            response=response,
            dependant=solved_dependant,
            dependency_overrides_provider=dependency_overrides_provider,
            async_exit_stack=exit_stack,
            embed_body_fields=embed_body_fields,
            background_tasks=background_tasks,
        )
    finally:
        # A custom `APIRoute` can run its handler again with the same request, e.g. to retry
        setattr(request, CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE, solver_of_request)
    if result.errors:
        errors = _unembed_form_model_errors(result.errors, form_model_lookup.aliases)
        # Apps log this error, so it must have the dumped values, e.g. the mask of a password
        if body is not request_info.body:
            errors = _hide_client_values(errors, request_info.body, _get_path_of_body(bodies_of_request))
        raise CadwynHeadRequestValidationError(errors, body=request_info.body, version=current_version)
    return result.values


def _apply_migrated_query_params(query_params: QueryParams) -> None:
    """Make `getlist()` and `multi_items()` return the query params that the request migrations have left.

    `RequestInfo.query_params` is the dict of these query params, which has only the last value of each key. Starlette
    keeps all values in a separate list, which FastAPI reads for list params and for the extra keys of param models.
    Like in Starlette's `MultiDict`, a value that a migration sets replaces all values of its key. The keys that no
    migration has changed keep all of theirs.
    """
    migrated = query_params._dict
    last_values = dict(query_params._list)
    if migrated == last_values:
        return
    unchanged_keys = {key for key, value in last_values.items() if key in migrated and migrated[key] == value}
    query_params._list = [
        *((key, value) for key, value in query_params._list if key in unchanged_keys),
        *((key, value) for key, value in migrated.items() if key not in unchanged_keys),
    ]


async def _convert_endpoint_kwargs_to_version(
    versions: "VersionBundle",
    head_body_field: object,
    body_field_alias: Union[str, None],
    head_dependant: Dependant,
    request_param_name: str,
    kwargs: dict[str, Any],
    response: FastapiResponse,
    route: APIRoute,
    head_route: APIRoute,
    *,
    exit_stack: AsyncExitStack,
    embed_body_fields: bool,
    background_tasks: Union[BackgroundTasks, None],
    request_target: "_RequestTarget",
    # The version of the route, if we don't take it from the context of the request
    api_version: Union[VersionType, None] = None,
    # With `run_dependencies_only_once`, `head_dependant` already has the overrides instead of what they override
    runs_dependencies_only_once: bool = False,
    # The body params of the head's endpoint, if `route` and `head_dependant` have the one of a dependency, or none,
    # instead, so that we migrate the body as if the endpoint declared it like that
    body_params_of_endpoint: Union[list[ModelField], None] = None,
    # If the request has other JSON bodies too, `head_dependant` only has the params that read the endpoint's one
    bodies_of_request: Union[_BodiesOfRequest, None] = None,
    # Whether the head's params look their bodies up under their names in the whole body of the request, or None to
    # find it out from the route that serves the request
    embeds_head_body_fields: Union[bool, None] = None,
    # Whether the head's params also find the fields of a dump under the keys that they are dumped to
    finds_dumped_keys: bool = False,
    decode_json_fields_once: bool = False,
    # The route with all params that read what the client has sent, if `route` doesn't have them (see above)
    route_of_client: Union[APIRoute, None] = None,
    # The ids of the infos of the params that don't keep us from encoding `Json[...]` fields, whatever their type is
    readers_of_client_json: AbstractSet[int] = frozenset(),
) -> dict[str, Any]:
    request: FastapiRequest = kwargs[request_param_name]
    if request_param_name == _CADWYN_REQUEST_PARAM_NAME:
        kwargs.pop(request_param_name)
    if _is_form_route(route):
        # FastAPI has already parsed this form, so this returns its cached form
        _get_uploads_to_close(request).add((await request.form()).multi_items())

    if api_version is None:
        api_version = versions.api_version_var.get()
    if api_version is None:
        return kwargs

    # The class of the model whose dump the body is, e.g. the member of a union that the request matches
    dumped_body: Union[BaseModel, None] = None
    form_model_omission = _FormModelOmission.NOT_OMITTED
    uploads_read_by_fastapi: Union[_UploadPositions, None] = None
    # The validated body that tells which member of a union body the request matches, if we have it
    validated_body: object = _UNKNOWN_BODY
    # The copies of the strings that the client has sent in `Json[...]` fields, by their paths in the body
    client_json_strings = _ClientJsonStrings()
    # The values of the client that the serializers of its body have changed in the dump
    replacements = _Replacements()
    # This is a kind of body param you get when you define a single pydantic schema in your route's body
    if (
        len(route.dependant.body_params) == 1
        and head_body_field is not None
        and body_field_alias is not None
        and (
            _body_is_in_kwargs(route, body_field_alias, embed_body_fields=embed_body_fields)
            or _is_body_embedded_by_outer_dependencies(request, route, embed_body_fields=embed_body_fields)
        )
    ):
        # FastAPI keys the kwargs by param names, so a kwarg named after the body's alias can be another param
        raw_body: Union[BaseModel, None] = kwargs[route.dependant.body_params[0].name]
        validated_body = raw_body
        if raw_body is None:
            body = None
            form_model_omission = await _get_form_model_omission(request, route)
        # It means we have a dict or a list instead of a full model.
        # This covers the following use case in the endpoint definition: "payload: dict = Body(None)"
        elif not isinstance(raw_body, BaseModel):
            body = raw_body
        else:
            sent_body = (
                await _get_sent_body(request, route, raw_body, bodies_of_request)
                if _can_dump_change_values(type(raw_body))
                else None
            )
            with _without_extra_keys_of_fields(raw_body, finds_dumped_keys=finds_dumped_keys):
                body, replacements = _dump_client_body(raw_body, sent_body, finds_dumped_keys=finds_dumped_keys)
            if replacements and _has_newer_migrations(versions, api_version, request_target, head_route, "request"):
                body = replacements.track(body)
            dumped_body = raw_body
        if body is not None:
            plans = _get_route_json_values_plan(
                head_dependant,
                route,
                embed_body_fields=embed_body_fields,
                finds_dumped_keys=finds_dumped_keys,
                decodes_once=decode_json_fields_once,
            )
            body = _copy_decoded_json_strings(plans, body, client_json_strings)
    else:
        # This is for requests without body or with complex body such as form or file
        embeds_body_fields_of_client = (
            embed_body_fields
            # If the engine serves the route, `embed_body_fields` has the dependencies of the including routers too
            or (embeds_head_body_fields is None and bool(_get_served_route(request)._embed_body_fields))
        )
        # The head gets the whole body of the request, so its params must look their values up like FastAPI has
        embed_body_fields = (
            _should_embed_head_body_fields(request, route, head_dependant)
            if embeds_head_body_fields is None
            else embeds_head_body_fields
        )
        body = await _get_body(request, route.body_field, strict_content_type=_get_strict_content_type(request))
        if body is not None:
            body = _remove_hidden_fields(
                versions, api_version, route_of_client or route, body, embed_body_fields=embeds_body_fields_of_client
            )
        # When dependencies run once, files are already where FastAPI would leave them for the endpoint
        if isinstance(body, FormData) and not runs_dependencies_only_once:
            uploads_read_by_fastapi = _get_uploads_read_by_fastapi(route, head_route, head_dependant, body)

    body_is_omitted = body is None and (
        form_model_omission is _FormModelOmission.OMITTED
        or await _fastapi_got_no_body(request, route, embed_body_fields=embed_body_fields)
    )
    request_info = RequestInfo(request, body)
    if not request_target.union_members:
        get_body_union_member = _no_union_member
    elif validated_body is _UNKNOWN_BODY:
        get_body_union_member = functools.partial(_raise_unknown_union_member_of_body, route, body_field_alias)
    else:
        get_body_union_member = functools.partial(
            _get_union_member_of_body, validated_body, request_target.union_members, head_body_field
        )
    new_kwargs = await _migrate_request(
        versions,
        request_target,
        head_dependant,
        request,
        response,
        request_info,
        api_version,
        head_route,
        route=route,
        exit_stack=exit_stack,
        embed_body_fields=embed_body_fields,
        background_tasks=background_tasks,
        dumped_body=dumped_body,
        body_is_omitted=body_is_omitted,
        form_model_omission=form_model_omission,
        uploads_read_by_fastapi=uploads_read_by_fastapi,
        get_body_union_member=get_body_union_member,
        client_json_strings=client_json_strings,
        dependency_overrides_provider=None if runs_dependencies_only_once else head_route.dependency_overrides_provider,
        body_params_of_endpoint=body_params_of_endpoint,
        bodies_of_request=bodies_of_request,
        finds_dumped_keys=finds_dumped_keys,
        decode_json_fields_once=decode_json_fields_once,
        readers_of_client_json=readers_of_client_json,
        replacements=replacements,
    )
    # Because we re-added it into our kwargs when we did solve_dependencies
    if _CADWYN_REQUEST_PARAM_NAME in new_kwargs:
        new_kwargs.pop(_CADWYN_REQUEST_PARAM_NAME)

    return new_kwargs


def _is_body_embedded_by_outer_dependencies(
    request: FastapiRequest, route: APIRoute, *, embed_body_fields: bool
) -> bool:
    """Return whether the client embeds the endpoint's body only because of the dependencies of the app or its routers.

    The body of the request then has their bodies next to the endpoint's, and only the kwarg holds the endpoint's one.
    """
    return (
        not embed_body_fields
        and _get_served_route(request)._embed_body_fields
        # Forms have no nested bodies, so FastAPI takes every form model from the whole form
        and route.body_field is not None
        and not isinstance(route.body_field.field_info, params.Form)
    )


async def _get_sent_body(
    request: FastapiRequest, route: APIRoute, body: BaseModel, bodies_of_request: Union[_BodiesOfRequest, None]
) -> Any:
    """Return the data that FastAPI has validated as the body, or a marker if we don't have it"""
    param = route.dependant.body_params[0]
    if _is_form_route(route):
        return await _get_data_of_form_model(param, type(body), await request.form())
    # Validators can have changed the data that FastAPI has parsed, so we parse it again
    try:
        sent_body = json.loads(await request.body())
    except ValueError:
        return PydanticUndefined
    if bodies_of_request is not None or _is_body_embedded_by_outer_dependencies(
        request, route, embed_body_fields=False
    ):
        alias = get_validation_alias(param)
        return sent_body.get(alias, PydanticUndefined) if isinstance(sent_body, dict) else PydanticUndefined
    return sent_body


def _get_head_values(
    versions: "VersionBundle", body: Any, route: APIRoute, head_dependant: Dependant, head_route: APIRoute
) -> Any:
    """Return the migrated body with the values that the head needs (see `_to_head_values`)"""
    replace_enum_members = versions._has_versioned_plain_enums
    # A single param can't share the iterators with anyone
    replay_lazy_iterators = _can_body_have_lazy_iterators(route, in_lazy_items=False) and _has_several_body_readers(
        head_dependant, head_route
    )
    if not replace_enum_members and not replay_lazy_iterators:
        return body
    replace_lazy_enum_members = replace_enum_members and _can_lazy_items_be_plain_enum_copies(route)
    walk_lazy_items = replace_lazy_enum_members or (
        replay_lazy_iterators and _can_body_have_lazy_iterators(route, in_lazy_items=True)
    )
    return _to_head_values(
        body,
        replace_enum_members=replace_enum_members,
        replay_lazy_iterators=replay_lazy_iterators,
        walk_lazy_item=_get_lazy_item_walker(
            replace_enum_members=replace_lazy_enum_members, replay_lazy_iterators=replay_lazy_iterators
        )
        if walk_lazy_items
        else None,
    )


async def _encode_json_values(
    request: FastapiRequest,
    head_dependant: Dependant,
    head_route: APIRoute,
    route: APIRoute,
    body: Any,
    client_json_strings: _ClientJsonStrings,
    *,
    embed_body_fields: bool,
    finds_dumped_keys: bool,
    decode_json_fields_once: bool,
    readers_of_client_json: AbstractSet[int],
) -> Any:
    """Return a copy of the migrated body with the parsed values of the head's `Json[...]` fields encoded as JSON.

    We dump bodies in Python mode, so `Json[...]` fields get their parsed values, which they reject because they only
    accept strings and bytes, or decode once more if they are strings. Request migrations see these parsed values,
    so we encode them only for the head. We only encode the values that we can find for sure: anything else stays as
    it is and fails as before. With `decode_json_fields_once`, all other params that read the body get JSON there too,
    like the client has sent it.
    """
    plans = _get_route_json_values_plan(
        head_dependant,
        route,
        embed_body_fields=embed_body_fields,
        finds_dumped_keys=finds_dumped_keys,
        decodes_once=decode_json_fields_once,
    )
    # FastAPI gives the body param its default without validating it if the request has no body, so the values of
    # the default might not have the types that the request's version validates them into
    if plans is not None and not await _fastapi_got_no_body(request, route, embed_body_fields=embed_body_fields):
        body = _encode_planned_json_values(
            plans,
            body,
            client_json_strings,
            lambda: (
                not decode_json_fields_once
                and _has_other_body_readers(head_dependant, head_route, readers_of_client_json)
            ),
        )
    return client_json_strings.unmark(body)
