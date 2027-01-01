import contextlib
import copy
import functools
import http
import json
import types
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
from fastapi.dependencies.models import _is_coroutine_callable
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.utils import is_body_allowed_for_status_code
from pydantic import BaseModel
from starlette.datastructures import Headers, MutableHeaders
from typing_extensions import override

from cadwyn_core.exceptions import CadwynError
from cadwyn_core.structure.common import Endpoint, VersionType
from cadwyn_core.structure.data import (
    ResponseInfo,
)
from cadwyn_core.structure.versions._aliases import _rescue_body
from cadwyn_core.structure.versions._common import _CADWYN_RESPONSE_PARAM_NAME
from cadwyn_core.structure.versions._core_schema import _ANY_SCHEMA
from cadwyn_core.structure.versions._migration_targets import (
    _get_closest_union_member,
    _no_union_member,
    _SchemaMigrationTarget,
)
from cadwyn_core.structure.versions._migrations import (
    _has_newer_migrations,
    _keep_restored_dumps_of_head_models,
    _may_migrate_http_exception,
    _prepare_response_content,
)
from cadwyn_core.structure.versions._replacements import _Replacements
from cadwyn_core.structure.versions._returned_values import (
    _RESPONSE_SCHEMA_OF_ANYTHING,
    _find_returned_values,
    _ResponseSchema,
)

if TYPE_CHECKING:
    from cadwyn_core.structure.versions._bundle import VersionBundle
    from cadwyn_core.structure.versions._core_schema import _CoreSchema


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


def _get_body_of_http_exception(exc: HTTPException) -> dict[str, Any]:
    body = {"detail": exc.detail}
    try:
        return json.loads(json.dumps(body))
    except (TypeError, ValueError):
        # The app can have its own exception handler that encodes such a detail. FastAPI's one raises the error itself
        return copy.deepcopy(body)


_HEAP_TYPE_FLAG = 1 << 9


def _get_builtin_base(cls: type) -> type:
    """Return the closest builtin class that a class inherits from"""
    return next(base for base in cls.__mro__ if not base.__flags__ & _HEAP_TYPE_FLAG)


def _copy_attributes(source: object, target: object) -> None:
    """Copy the attributes without running code of the class, such as a property that rejects or changes the values"""
    vars(target).update(vars(source))
    for cls in type(source).__mro__:
        for slot in vars(cls).values():
            if isinstance(slot, types.MemberDescriptorType):
                with contextlib.suppress(AttributeError):  # It has no value
                    slot.__set__(target, slot.__get__(source))


def _can_copy_http_exception(exc: HTTPException) -> bool:
    """Return whether the copy has everything that the exception has, and shares nothing that migrations change.

    Other builtin classes, such as `OSError`, keep values that we can't copy, a `__del__` would also run for the copy,
    and a property can keep the headers in an object that the copy shares.
    """
    cls = type(exc)
    return (
        _get_builtin_base(cls) is Exception
        and not hasattr(exc, "__del__")
        and not any(isinstance(getattr(cls, name, None), property) for name in ("status_code", "detail", "headers"))
    )


def _copy_http_exception(exc: HTTPException) -> HTTPException:
    # The `__init__` and `__new__` of the class can have any parameters
    copied_exc = Exception.__new__(type(exc), *exc.args)
    _copy_attributes(exc, copied_exc)
    copied_exc.__cause__ = exc.__cause__
    copied_exc.__context__ = exc.__context__
    copied_exc.__suppress_context__ = exc.__suppress_context__
    return copied_exc.with_traceback(exc.__traceback__)


# What Starlette runs when it sends a response, and `__del__`. The other methods only run before that. A subclass that
# overrides `raw_headers` keeps the headers somewhere else
_NAMES_USED_WHEN_SENDING = {
    name
    for cls in (FastapiResponse, StreamingResponse, FileResponse)
    for name, value in vars(cls).items()
    if (callable(value) or isinstance(value, property | classmethod)) and not name.startswith("__")
} - {"render", "init_headers", "set_cookie", "delete_cookie"} | {"__call__", "__del__", "raw_headers"}


def _can_copy_response(response: FastapiResponse) -> bool:
    """Return whether nobody can tell that we send a copy of the response instead of the response itself.

    Code that runs while the response is sent can keep something in it for others, e.g. the number of sent bytes for
    a background task that has the original. We only know that there's no such code if Starlette does all the sending.
    """
    if isinstance(response, StreamingResponse) and hasattr(getattr(response, "body_iterator", None), "__anext__"):
        # The generator of the endpoint is such code too. It can only run once, so nobody can send this response again
        return False
    return _get_builtin_base(type(response)) is object and not any(
        name in _NAMES_USED_WHEN_SENDING
        for cls in type(response).__mro__
        if cls.__module__.partition(".")[0] not in {"starlette", "fastapi"}
        for name in vars(cls)
    )


def _copy_response(response: FastapiResponse) -> FastapiResponse:
    copied_response = object.__new__(type(response))
    _copy_attributes(response, copied_response)
    attributes = vars(copied_response)
    attributes["raw_headers"] = [*response.raw_headers]
    for name, value in attributes.items():
        # Starlette keeps the object that `Response.headers` returns, and it changes the list of the original
        if isinstance(value, MutableHeaders) and value.raw is response.raw_headers:
            attributes[name] = MutableHeaders(raw=attributes["raw_headers"])
    # Something can clean up when the original is garbage collected, e.g. a `weakref.finalize()` that deletes
    # a temporary file, so it must live until the copy is sent
    attributes["_cadwyn_original_response"] = response
    return copied_response


class _RepeatedHeaders(dict[str, str]):
    """The headers of a migrated exception, which can repeat a name, e.g. to set several cookies.

    Exception handlers always got a dict with the first value of each name, so it stays one. But responses take their
    headers from `items()`, so it gives them all values.
    """

    def __init__(self, headers: Headers) -> None:
        super().__init__(headers)
        self._values = {name: headers.getlist(name) for name in self}

    @override
    def items(self) -> Any:
        return [
            (name, value)
            for name, first_value in super().items()
            # An exception handler can set a header again or add one
            for value in (self._values[name] if self._values.get(name, [None])[0] == first_value else [first_value])
        ]


def _get_migrated_http_exception(exc: HTTPException, response_info: ResponseInfo) -> HTTPException:
    # The endpoint can raise the same exception object for every request, so we change a copy of it if we can
    can_copy = _can_copy_http_exception(exc)
    migrated_exc = _copy_http_exception(exc) if can_copy else exc

    body = response_info.body
    detail = body["detail"] if isinstance(body, dict) and "detail" in body else body
    if detail is None:
        detail = http.HTTPStatus(response_info.status_code).phrase
    migrated_exc.detail = cast("str", detail)
    headers = dict(response_info.headers)
    if can_copy and len(headers) < len(response_info.headers):
        # An exception that we change in place would collect the cookies of all clients, so it only gets the first one
        headers = _RepeatedHeaders(response_info.headers)
    migrated_exc.headers = headers
    migrated_exc.status_code = response_info.status_code
    return migrated_exc


_NOT_DECODED = object()


class _ReturnedResponseInfo(ResponseInfo):
    """The `ResponseInfo` of a `Response` object that the endpoint has returned.

    It decodes the body when a migration asks for it, so without one, the body reaches the client as it is, even if
    it can't be decoded.

    The endpoint can return the same object for every request, so everything that can change the response, such as
    a migration, gets a copy of it from `_response` if we can copy it. If nothing asks for the copy,
    `_current_response` stays the object of the endpoint.
    """

    __slots__ = ("_body", "_current_response", "_decoded_body", "_is_copied", "_is_json", "_original_content_type")

    def __init__(self, response: FastapiResponse) -> None:
        self._body: Any = _NOT_DECODED
        self._decoded_body: Any = _NOT_DECODED
        # Only a body that we have decoded as JSON can be encoded back as JSON. The others stay text or bytes
        self._is_json = False
        self._is_copied = False
        self._current_response = response
        self._original_content_type = response.headers.get("content-type")

    @property
    @override
    def _response(self) -> FastapiResponse:
        if not self._is_copied:
            if _can_copy_response(self._current_response):
                self._current_response = _copy_response(self._current_response)
            self._is_copied = True
        return self._current_response

    @_response.setter
    @override
    def _response(self, value: FastapiResponse) -> None:
        self._current_response = value
        self._is_copied = True

    @property
    @override
    def status_code(self) -> int:
        return self._current_response.status_code

    @status_code.setter
    @override
    def status_code(self, value: int) -> None:
        self._response.status_code = value

    @property
    @override
    def body(self) -> Any:
        if self._decoded_body is _NOT_DECODED:
            self._body = self._decoded_body = self._decode()
        return self._body

    @body.setter
    @override
    def body(self, value: Any) -> None:
        if self._decoded_body is _NOT_DECODED:
            self._decoded_body = self._decode()
        self._body = value

    def _decode(self) -> Any:
        # TODO (https://github.com/zmievsa/cadwyn/issues/125): Add support for migrating `StreamingResponse`
        # TODO (https://github.com/zmievsa/cadwyn/issues/126): Add support for migrating `FileResponse`
        # Starlette breaks Liskov Substitution principle and doesn't define `body` for them
        body = getattr(self._current_response, "body", None)
        if not body or isinstance(self._current_response, StreamingResponse | FileResponse):
            return None
        if isinstance(body, memoryview):
            body = bytes(body)
        if isinstance(self._current_response, JSONResponse) and isinstance(body, str | bytes):
            # A subclass can render something else, e.g. compressed JSON
            with contextlib.suppress(ValueError):
                decoded_body = json.loads(body)
                self._is_json = True
                return decoded_body
        if isinstance(body, bytes):  # pragma: no branch # I don't see a good use case for other types yet
            # E.g. an image, or a charset that isn't an encoding of text
            with contextlib.suppress(UnicodeError, LookupError):
                return body.decode(self._current_response.charset)
        return body

    def _is_body_unchanged(self) -> bool:
        """Return whether the response still has the body that the endpoint has given it"""
        body = getattr(self._current_response, "body", None)
        if not isinstance(body, bytes | memoryview):
            # We encode the others, such as the string that a subclass of `Response` renders
            return False
        if self._decoded_body is _NOT_DECODED:
            return True
        if not self._is_json or isinstance(self._body, bytes):
            return type(self._body) is type(self._decoded_body) and self._body == self._decoded_body
        if type(self._current_response).render is JSONResponse.render and not isinstance(self._body, str):
            # `_encode_body` gives the same bytes, so we don't have to find out
            return False
        # Migrations usually change the JSON in place. A subclass can write it differently, e.g. with indentation
        return json.dumps(self._body) == json.dumps(json.loads(bytes(body)))

    def _is_sent_as_text(self) -> bool:
        """Return whether the migrations have turned a JSON string into plain text by changing its content type"""
        content_type = self._current_response.headers.get("content-type")
        return (
            content_type != self._original_content_type
            and not _is_json_content_type(content_type)
            and isinstance(self._current_response, JSONResponse)
            and isinstance(self.body, str)
            and self._is_json
        )

    def _update_response(self) -> None:
        """Give the response the body that the migrations have left"""
        # `JSONResponse(None)` has had no other value that a migration could have removed, so it stays `null`
        if self._body is None and self._decoded_body is not None:
            _remove_body(self)
        elif self._is_sent_as_text() or not self._is_body_unchanged():
            _set_body(self, is_json=self._is_json)
        elif self._current_response.body:
            _update_content_length(self)


def _set_body(response_info: ResponseInfo, *, is_json: bool) -> None:
    # a webserver (uvicorn for instance) calculates the body at the endpoint level.
    # if an endpoint returns no "body", its content-length will be set to 0
    # json.dumps(None) results into "null", and content-length should be 4,
    # but it was already calculated to 0 which causes
    # `RuntimeError: Response content longer than Content-Length` or
    # `Too much data for declared Content-Length`, based on the protocol
    # which is why we skip the None case.

    # We skip cases without "body" attribute because of StreamingResponse and FileResponse
    # that do not have it. We don't support it too.
    body = response_info.body
    if body is None or not hasattr(response_info._response, "body"):
        return
    response = response_info._response
    if isinstance(body, bytes):
        response.body = body
    elif isinstance(body, str) and (not is_json or _is_encoded(body, response.headers.get("content-type"))):
        response.body = body.encode(response.charset)
    else:
        response.body = json.dumps(
            body,
            ensure_ascii=False,
            allow_nan=False,
            indent=None,
            separators=(",", ":"),
        ).encode("utf-8")
    _update_content_length(response_info)


def _is_json_content_type(content_type: Union[str, None]) -> bool:
    media_type = (content_type or "").partition(";")[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def _is_encoded(body: str, content_type: Union[str, None]) -> bool:
    """Return whether the string that replaces JSON is the text of the new body, not a string to encode as JSON"""
    if content_type == "application/json":
        return False
    if not _is_json_content_type(content_type):
        return True
    # Cadwyn used to send all strings as they are with these content types, e.g. "application/problem+json", so
    # migrations can encode the JSON on their own. A string such as "1" could be both, so it stays as it is too.
    return _is_json(body)


def _is_json(body: str) -> bool:
    try:
        json.loads(body or "null")
    except ValueError:
        return False
    return True


def _set_content_type_of_json(response_info: ResponseInfo) -> None:
    """Set the content type of an error that became a successful response, if the migrations have left it out"""
    body = response_info.body
    if body is None or body == "" or isinstance(body, bytes) or "content-type" in response_info.headers:
        return
    response_info.headers["content-type"] = "application/json"
    if isinstance(body, str) and _is_json(body):
        # The migration has encoded it on its own (see _is_encoded)
        response_info.body = body.encode()


def _update_content_length(response_info: ResponseInfo) -> None:
    response = (
        response_info._current_response if isinstance(response_info, _ReturnedResponseInfo) else response_info._response
    )
    content_length = str(len(response.body))
    if response.headers.get("content-length", content_length) != content_length:
        # It makes sense to re-calculate content length because the previously calculated one
        # might slightly differ. If it differs -- uvicorn will break.
        response_info.headers["content-length"] = content_length


def _remove_body(response_info: ResponseInfo) -> None:
    response_info._response.body = b""
    if is_body_allowed_for_status_code(response_info.status_code):
        response_info.headers["content-length"] = "0"
    else:
        del response_info.headers["content-length"]


async def _call_endpoint(endpoint: Endpoint, kwargs: dict[str, Any]) -> Any:
    # Like FastAPI, we await a sync decorator of an async endpoint
    if _is_coroutine_callable(endpoint):
        return await endpoint(**kwargs)
    # The endpoint can have a param with the same name as the ones of run_in_threadpool, e.g. `func`
    return await run_in_threadpool(functools.partial(endpoint, **kwargs))


async def _convert_endpoint_response_to_version(
    versions: "VersionBundle",
    func_to_get_response_from: Endpoint,
    head_route: APIRoute,
    route: APIRoute,
    method: str,
    response_param_name: str,
    kwargs: dict[str, Any],
    fastapi_response_dependency: FastapiResponse,
    *,
    response_target: "_SchemaMigrationTarget",
    # The version of the route, if we don't take it from the context of the request
    api_version: Union[VersionType, None] = None,
) -> Any:
    raised_exception = None
    if response_param_name == _CADWYN_RESPONSE_PARAM_NAME:
        kwargs.pop(response_param_name)
    if api_version is None:
        api_version = versions.api_version_var.get()
    try:
        response_or_response_body: Union[FastapiResponse, object] = await _call_endpoint(
            func_to_get_response_from, kwargs
        )
    except HTTPException as exc:
        # The app's exception handlers must get the exception as it is, unless migrations change it
        if api_version is None or not _may_migrate_http_exception(
            versions, exc.status_code, api_version, head_route, response_target
        ):
            raise
        raised_exception = exc
        response_or_response_body = FastapiResponse(status_code=exc.status_code, headers=exc.headers)
        # Migrations can change the length
        del response_or_response_body.headers["content-length"]
    if api_version is None:
        return response_or_response_body

    # What to do with the values that the endpoint has returned, after the migrations have got them
    replacements = _Replacements()
    response_schema = _RESPONSE_SCHEMA_OF_ANYTHING
    if isinstance(response_or_response_body, FastapiResponse):
        if raised_exception is not None:
            response_info = ResponseInfo(response_or_response_body, _get_body_of_http_exception(raised_exception))
        else:
            response_info = _ReturnedResponseInfo(response_or_response_body)
    else:
        if fastapi_response_dependency.status_code is None:
            fastapi_response_dependency.status_code = 200 if route.status_code is None else route.status_code
        exclude_settings = {
            "exclude_unset": head_route.response_model_exclude_unset,
            "exclude_defaults": head_route.response_model_exclude_defaults,
            "exclude_none": head_route.response_model_exclude_none,
        }
        body = _prepare_response_content(response_or_response_body, **exclude_settings)
        response_schema = _get_response_schema(versions, route)
        replacements = _find_returned_values(response_or_response_body, body, response_schema, **exclude_settings)
        if replacements and _has_newer_migrations(versions, api_version, response_target, head_route, "response"):
            body = replacements.track(body)
        response_info = ResponseInfo(fastapi_response_dependency, body)

    response_info = versions._migrate_response(
        response_info,
        api_version,
        head_route,
        response_target,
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

    if raised_exception is not None and response_info.status_code >= 400:
        raise _get_migrated_http_exception(raised_exception, response_info)

    if isinstance(response_info, _ReturnedResponseInfo):
        response_info._update_response()
        return response_info._current_response
    if raised_exception is not None:
        if response_info.body is None:
            _remove_body(response_info)
        _set_content_type_of_json(response_info)
        _set_body(response_info, is_json=True)
        return response_info._response
    body = replacements.replace(response_info.body, lambda: response_schema.place)
    if route.response_field is None:
        return body
    return _rescue_response(route.response_field, head_route.response_model, response_or_response_body, body)


_RESPONSE_SCHEMA_ATTR = "_cadwyn_response_schema"


def _get_response_schema(versions: "VersionBundle", route: APIRoute) -> _ResponseSchema:
    """Return what the version validates and serializes the response with.

    We keep it on the route, so that it goes away with it (see `_get_body_checks`), until it remembers too much.
    """
    from cadwyn_core.schema_generation import generate_versioned_models

    response_schema: Union[_ResponseSchema, None] = getattr(route, _RESPONSE_SCHEMA_ATTR, None)
    if response_schema is None or response_schema.is_full:
        newest_models = generate_versioned_models(versions)[versions.version_values[0]]
        response_field = route.response_field
        core_schema = _ANY_SCHEMA if response_field is None else response_field._type_adapter.core_schema
        response_schema = _ResponseSchema(cast("_CoreSchema", core_schema), newest_models.__getitem__)
        setattr(route, _RESPONSE_SCHEMA_ATTR, response_schema)
    return response_schema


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
