import functools
import http
import json
from collections.abc import (
    Callable,  # noqa: TC003 # Needed by runtime annotation introspection.
)
from typing import (
    TYPE_CHECKING,
    Any,
    Union,
    cast,
)

from fastapi import HTTPException
from fastapi import Response as FastapiResponse
from fastapi._compat import (
    ModelField,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from cadwyn_core.exceptions import CadwynError
from cadwyn_core.structure.common import Endpoint, VersionType
from cadwyn_core.structure.data import (
    ResponseInfo,
)
from cadwyn_core.structure.versions._aliases import _rescue_body
from cadwyn_core.structure.versions._common import _CADWYN_RESPONSE_PARAM_NAME
from cadwyn_core.structure.versions._migration_targets import (
    _get_closest_union_member,
    _no_union_member,
    _SchemaMigrationTarget,
)
from cadwyn_core.structure.versions._migrations import (
    _keep_restored_dumps_of_head_models,
    _prepare_response_content,
    _VersionedChanges,
)

if TYPE_CHECKING:
    from cadwyn_core.structure.versions._bundle import VersionBundle


def _rescue_response(response_field: ModelField, head_response_model: object, content: Any, data: Any) -> Any:
    """Rescue the migrated `_prepare_response_content` of `content` if it surely fails validation due to dumped keys.

    That's the case when a required field, or a model that forbids extra keys, gets a dumped key instead of
    a validation key. We restore its validation aliases and let FastAPI validate the restored response, so its
    validators run once, like in FastAPI without Cadwyn. The response fails as it is anyway, or silently gets
    the defaults that the core schemas of the types of some fields give them (see `_get_failing_keys`), so if
    the restored response fails, FastAPI raises its errors. Otherwise, FastAPI validates the response as it is,
    as it always did, and responses that pass stay exactly as they are, even if a field gets its default instead
    of its value.
    """
    return _keep_restored_dumps_of_head_models(_rescue_body(response_field, data), data, head_response_model, content)


async def _convert_endpoint_response_to_version(  # noqa: C901
    versions: "VersionBundle",
    func_to_get_response_from: Endpoint,
    head_route: APIRoute,
    route: APIRoute,
    method: str,
    response_param_name: str,
    kwargs: dict[str, Any],
    fastapi_response_dependency: FastapiResponse,
    *,
    is_async: bool,
    response_target: "_SchemaMigrationTarget",
    get_response_changes: "Callable[[], _VersionedChanges]",
) -> Any:
    raised_exception = None
    if response_param_name == _CADWYN_RESPONSE_PARAM_NAME:
        kwargs.pop(response_param_name)
    try:
        if is_async:
            response_or_response_body: Union[FastapiResponse, object] = await func_to_get_response_from(**kwargs)
        else:
            response_or_response_body: Union[FastapiResponse, object] = await run_in_threadpool(
                func_to_get_response_from,
                **kwargs,
            )
    except HTTPException as exc:
        raised_exception = exc
        response_or_response_body = FastapiResponse(
            content=json.dumps({"detail": raised_exception.detail}),
            status_code=raised_exception.status_code,
            headers=raised_exception.headers,
        )
        if (raised_exception.headers or {}).get("content-length") is None:  # pragma: no branch
            del response_or_response_body.headers["content-length"]
    api_version = versions.api_version_var.get()
    if api_version is None:
        return response_or_response_body
    response_changes = get_response_changes()
    if (
        raised_exception is None
        and isinstance(response_or_response_body, FastapiResponse)
        and (
            not isinstance(response_or_response_body, JSONResponse)
            or _is_json_response_as_rendered(response_or_response_body)
        )
        and not _can_migrate_response_to(versions, response_changes, api_version)
    ):
        return response_or_response_body

    # Whether Cadwyn decoded the body of the returned response as JSON. Only such a body can be encoded back as JSON,
    # so the body of any other response that stays text reaches the client as the bytes that the endpoint returned.
    body_is_json = False
    if isinstance(response_or_response_body, FastapiResponse):
        # TODO (https://github.com/zmievsa/cadwyn/issues/125): Add support for migrating `StreamingResponse`
        # TODO (https://github.com/zmievsa/cadwyn/issues/126): Add support for migrating `FileResponse`
        # Starlette breaks Liskov Substitution principle and
        # doesn't define `body` for `StreamingResponse` and `FileResponse`
        if isinstance(response_or_response_body, StreamingResponse | FileResponse):
            body = None
        elif response_or_response_body.body:
            if (isinstance(response_or_response_body, JSONResponse) or raised_exception is not None) and isinstance(
                response_or_response_body.body, str | bytes
            ):
                body = json.loads(response_or_response_body.body)
                body_is_json = True
            elif isinstance(response_or_response_body.body, bytes):
                try:
                    body = response_or_response_body.body.decode(response_or_response_body.charset)
                except UnicodeDecodeError:
                    body = response_or_response_body.body
            else:
                body = response_or_response_body.body
        else:
            body = None

        response_info = ResponseInfo(response_or_response_body, body)
    else:
        if fastapi_response_dependency.status_code is not None:
            status_code = fastapi_response_dependency.status_code
        elif route.status_code is not None:
            status_code = route.status_code
        elif raised_exception is not None:
            raise NotImplementedError
        else:
            status_code = 200
        fastapi_response_dependency.status_code = status_code
        response_info = ResponseInfo(
            fastapi_response_dependency,
            _prepare_response_content(
                response_or_response_body,
                exclude_unset=head_route.response_model_exclude_unset,
                exclude_defaults=head_route.response_model_exclude_defaults,
                exclude_none=head_route.response_model_exclude_none,
            ),
        )

    response_info = versions._migrate_response(
        response_info,
        api_version,
        (method, route.methods or set()),
        response_target,
        response_changes,
        (
            functools.partial(
                _get_union_member_of_response,
                response_or_response_body,
                response_target.union_members,
                route,
                head_route,
            )
            if response_target.union_members
            else _no_union_member
        ),
    )

    if isinstance(response_or_response_body, FastapiResponse):
        # Decoding then re-encoding even valid text can change the bytes, e.g. by adding a byte order mark.
        if not body_is_json and not response_info._body_is_assigned:
            return response_or_response_body
        # Leave omitted bodies alone, but write an explicitly assigned null.
        if (
            response_info.body is not None or (response_info._body_is_assigned and raised_exception is None)
        ) and hasattr(response_info._response, "body"):
            media_type = response_info.headers.get("content-type", "").partition(";")[0].strip().lower()
            if isinstance(response_info.body, bytes | memoryview):
                response_info._response.body = response_info.body
            elif isinstance(response_info.body, str) and (not body_is_json or media_type != "application/json"):
                response_info._response.body = response_info.body.encode(response_info._response.charset)
            elif response_info.body is None and media_type != "application/json":
                response_info._response.body = b""
            else:
                response_info._response.body = json.dumps(
                    response_info.body,
                    ensure_ascii=False,
                    allow_nan=False,
                    indent=None,
                    separators=(",", ":"),
                ).encode("utf-8")
            if response_info.headers.get("content-length") is not None:
                # It makes sense to re-calculate content length because the previously calculated one
                # might slightly differ. If it differs -- uvicorn will break.
                response_info.headers["content-length"] = str(len(response_info._response.body))

        if raised_exception is not None and response_info.status_code >= 400:
            if isinstance(response_info.body, dict) and "detail" in response_info.body:
                detail = response_info.body["detail"]
            else:
                detail = response_info.body
            if detail is None:
                detail = http.HTTPStatus(response_info.status_code).phrase
            raised_exception.detail = cast("str", detail)
            raised_exception.headers = dict(response_info.headers)
            raised_exception.status_code = response_info.status_code

            raise raised_exception
        return response_info._response
    if route.response_field is None:
        return response_info.body
    return _rescue_response(
        route.response_field, head_route.response_model, response_or_response_body, response_info.body
    )


def _can_migrate_response_to(versions: "VersionBundle", changes: _VersionedChanges, version: VersionType) -> bool:
    """Whether any of the changes, the first of which is the newest, belongs to a newer version than this one"""
    return bool(changes) and changes[0][0] < versions.version_values.index(version)


def _is_json_response_as_rendered(response: object) -> bool:
    """Whether decoding the body of the response and encoding it again gives the same JSON.

    Without migrations, we pass such a response on as it is, which saves a lot of time for large bodies. Subclasses can
    render JSON in their own way (e.g. with indents), and endpoints can replace the body after it's rendered. Clients
    get these bodies as Cadwyn encodes them, so we keep encoding them. We also leave out the bodies that aren't objects
    or arrays, because Cadwyn sends strings without quotes for some content types.
    """
    return (
        type(response) is JSONResponse
        and type(response.body) is bytes
        and response.body.startswith((b"{", b"["))
        and response.headers.get("content-length") == str(len(response.body))
    )


def _get_union_member_of_response(
    returned: object, members: tuple[type[BaseModel], ...], route: APIRoute, head_route: APIRoute
) -> Union[type[BaseModel], None]:
    """Return the member of the union that the endpoint has returned.

    FastAPI validates the response after the migrations, with the models of the client's version, so we can't reuse
    that validation. Validating the response before the migrations would run the validators of its models twice, so
    we only tell the member by the type of what the endpoint returns: a model object (or None, which is no member).
    """
    if returned is None:
        return None
    if isinstance(returned, BaseModel):
        member = _get_closest_union_member(returned, members, head_route.response_model)
        if member is not None:
            return member
    if isinstance(returned, FastapiResponse):
        reason = f"has returned a {type(returned).__name__}, which FastAPI doesn't validate"
    else:
        reason = (
            f"has returned a {type(returned).__name__} object instead of an object of a member, and Cadwyn would have "
            "to validate it to find out which member it becomes, which would run its validators twice"
        )
    raise CadwynError(
        f"Cadwyn can't tell which member of {head_route.response_model!r} the response of "
        f"{sorted(route.methods or ())} {route.path} is because the endpoint {reason}. So it can't tell which of "
        "their schema migrations to run. Return an object of the member's model instead, or migrate this endpoint "
        "by its path instead."
    )
