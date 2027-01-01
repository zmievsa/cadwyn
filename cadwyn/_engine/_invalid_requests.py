"""What runs for a request that is invalid for its version.

FastAPI only raises the validation errors after it has run all dependencies whose own params, and the params of what
they depend on, are valid. If one of them raises an error, the client gets that one. So the dependencies that wait for
the request migrations still have to run. The migrations are written for valid requests, so if they fail, it's as if
they hadn't run, and only the dependencies that don't need them run.
"""

import dataclasses
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Union

from fastapi import BackgroundTasks, Request, Response
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import request_body_to_args, solve_dependencies
from fastapi.routing import APIRoute

from cadwyn.exceptions import CadwynHeadRequestValidationError
from cadwyn.structure.versions._compat import _OMITTED_BODY
from cadwyn.structure.versions._request_body import _get_body, _get_strict_content_type
from cadwyn_core.structure.versions._common import _CADWYN_REQUEST_PARAM_NAME

from ._dependants import WaitingDependant, get_dependants_after_invalid_request, iter_dependants
from ._param_reads import PARAM_READS, ClientRequest, ParamReads

# Migrates the request, and solves the dependant that it's for
Convert = Callable[[Request, Response, BackgroundTasks, dict[str, Any]], Awaitable[dict[str, Any]]]
# Where the scope of a valid request has the params of the endpoint until the migrations need them
VALID_PARAMS = "cadwyn_valid_params"
_HAS_MIGRATED = "cadwyn_has_migrated_invalid_request"


def run_waiting_after_invalid_request(
    route: APIRoute,
    before_migrations: Dependant,
    waiting: Sequence[WaitingDependant],
    # Returns the converter that runs these dependencies after the migrations
    get_converter: Callable[[list[Dependant]], Convert],
) -> Dependant:
    """Return `before_migrations` that also runs the waiting dependencies if the request is invalid for it"""
    # By the numbers of the dependencies
    converters: dict[tuple[int, ...], Convert] = {}

    async def keep_params(**kwargs: Any) -> None:
        request: Request = kwargs.pop(_CADWYN_REQUEST_PARAM_NAME)
        request.scope[VALID_PARAMS] = kwargs

    async def run_if_invalid(request: Request, response: Response, background_tasks: BackgroundTasks) -> None:
        if VALID_PARAMS in request.scope:
            return
        dependants = get_dependants_after_invalid_request(waiting, request, has_migrated=True)
        body = await _get_body(request, route.body_field, strict_content_type=_get_strict_content_type(request))
        if body is None and not await request.body():  # JSON can be `null`
            body = _OMITTED_BODY
        if any(dependant.needs_migrations for dependant in dependants):
            body_params = await _validate_body(route, before_migrations, body)
            if body_params is not None:
                numbers = tuple(dependant.number for dependant in dependants)
                if numbers not in converters:
                    converters[numbers] = get_converter(
                        [Dependant(call=_finish_migrations, request_param_name="request")]
                        + [dependant.dependant for dependant in dependants]
                    )
                if await _migrate_and_run(converters[numbers], request, response, background_tasks, body_params):
                    return
            dependants = get_dependants_after_invalid_request(waiting, request, has_migrated=False)
        await solve_dependencies(
            request=request,
            dependant=Dependant(dependencies=[dependant.dependant for dependant in dependants]),
            body=body,
            background_tasks=background_tasks,
            response=response,
            async_exit_stack=request.scope["fastapi_inner_astack"],
            embed_body_fields=route._embed_body_fields,
        )

    return Dependant(
        dependencies=[
            dataclasses.replace(
                before_migrations,
                call=keep_params,
                request_param_name=_CADWYN_REQUEST_PARAM_NAME,
                http_connection_param_name=None,
                response_param_name=None,
                background_tasks_param_name=None,
                security_scopes_param_name=None,
            ),
            Dependant(
                call=run_if_invalid,
                request_param_name="request",
                response_param_name="response",
                background_tasks_param_name="background_tasks",
            ),
        ],
        path=before_migrations.path,
    )


async def _validate_body(route: APIRoute, dependant: Dependant, body: Any) -> Union[dict[str, Any], None]:
    """Return the body params of the endpoint, or None if the body is invalid for any param"""
    values: dict[str, Any] = {}
    for sub_dependant in (*iter_dependants(dependant), dependant):
        values = {}
        if sub_dependant.body_params:
            values, errors = await request_body_to_args(
                body_fields=sub_dependant.body_params,
                received_body=body,
                embed_body_fields=route._embed_body_fields,
            )
            if errors:
                return None
    return values


async def _finish_migrations(request: Request) -> None:
    request.scope[_HAS_MIGRATED] = True


async def _migrate_and_run(
    convert: Convert, request: Request, response: Response, background_tasks: BackgroundTasks, params: dict[str, Any]
) -> bool:
    """Migrate the request and run the dependencies. Return False if the migrations have failed, so none has run."""
    if PARAM_READS in request.scope:
        ParamReads.of(request).remember_params_of_client()
    client_request = ClientRequest(request)
    try:
        await convert(request, response, background_tasks, params)
    except Exception as error:
        has_migrated = _HAS_MIGRATED in request.scope
        # The endpoint's own params can be invalid for the head too. Everything else is an error of a dependency
        if has_migrated and not isinstance(error, CadwynHeadRequestValidationError):
            raise
    else:
        has_migrated = True
    # The validation errors are about the request that the client has sent
    client_request.restore()
    return has_migrated
