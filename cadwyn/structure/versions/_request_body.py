import email.message
import json
from collections.abc import Iterable
from typing import (
    Any,
    Union,
    cast,
)

from fastapi import HTTPException, params
from fastapi import Request as FastapiRequest
from fastapi._compat import (
    ModelField,
)
from fastapi.datastructures import DefaultPlaceholder
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import _get_flat_body_params
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute, _EffectiveRouteContext, _get_scope_effective_route_context
from pydantic_core import (
    PydanticUndefined,
)

from cadwyn_core.exceptions import (
    CadwynError,
)

from ._compat import _should_embed_body_fields


def _get_served_route(request: FastapiRequest) -> Union[APIRoute, _EffectiveRouteContext]:
    """Return what FastAPI has served the request with, which isn't the versioned route that Cadwyn has generated.

    The served route also has what the app and the routers that include the versioned route add to it, such as their
    dependencies. A route in a tree of included routers gets its handler from its effective route context, which merges
    the values of the route and these routers, and any other route has its own values.
    """
    served_route = request.scope["route"]
    effective_route_context = _get_scope_effective_route_context(request.scope)
    if effective_route_context is not None and effective_route_context.original_route is served_route:
        return effective_route_context
    return served_route


def _should_embed_head_body_fields(request: FastapiRequest, route: APIRoute, head_dependant: Dependant) -> bool:
    """Return whether FastAPI would look the head's body params up under their names in the body of the request.

    The dependencies of the app and of the routers that include the versioned route aren't in the head's dependant, as
    FastAPI has already solved them. But the client has sent their bodies next to the bodies of the other dependencies,
    so we count them like FastAPI does.
    """
    served_route = _get_served_route(request)
    # FastAPI puts the dependencies of the including routers before those of the route
    outer_dependencies_count = len(served_route.dependencies) - len(route.dependencies)
    outer_dependencies = cast("Dependant", served_route.dependant).dependencies[:outer_dependencies_count]
    embeds = _outer_dependencies_embed_head_body_fields(outer_dependencies, head_dependant)
    return route._embed_body_fields if embeds is None else embeds


def _outer_dependencies_embed_head_body_fields(
    outer_dependencies: Iterable[Dependant], head_dependant: Dependant
) -> Union[bool, None]:
    """Return whether FastAPI embeds the bodies of the head next to the ones of the including routers' dependencies.

    Return None if either have no bodies.
    """
    head_body_params = _get_flat_body_params(head_dependant)
    outer_body_params = [field for dependant in outer_dependencies for field in _get_flat_body_params(dependant)]
    if not head_body_params or not outer_body_params:
        return None
    # The order matters to FastAPI: the params of the endpoint itself come first
    own_params_count = len(head_dependant.body_params)
    return _should_embed_body_fields(
        [*head_body_params[:own_params_count], *outer_body_params, *head_body_params[own_params_count:]]
    )


def _get_strict_content_type(request: FastapiRequest) -> bool:
    """Return the `strict_content_type` with which FastAPI has read the body of the request.

    FastAPI's request handler takes the value of a default placeholder.
    """
    strict_content_type = _get_served_route(request).strict_content_type
    # E.g. a router that a mounted router includes keeps the placeholder, because no app gives it a bool
    if isinstance(strict_content_type, DefaultPlaceholder):
        strict_content_type = strict_content_type.value
    if not isinstance(strict_content_type, bool):  # pragma: no cover # FastAPI only has bools here
        raise CadwynError(
            f"Cadwyn can't tell how FastAPI has read the request body: the route that serves the request has "
            f"strict_content_type={strict_content_type!r} instead of True or False. Please, open an issue on Cadwyn's "
            "GitHub."
        )
    return strict_content_type


# We use this instead of `.body()` to automatically guess body type and load the correct body, even if it's a form
async def _get_body(
    request: FastapiRequest, body_field: Union[ModelField, None], *, strict_content_type: bool
):  # pragma: no cover # This is from FastAPI
    is_body_form = body_field and isinstance(body_field.field_info, params.Form)
    try:
        body: Any = None
        if body_field:
            if is_body_form:
                # FastAPI has already parsed this form, so this returns its cached form. We close its files after the
                # response (`_UploadsToClose`), so background tasks can still read them
                body = await request.form()
            else:
                body_bytes = await request.body()
                if body_bytes:
                    json_body: Any = PydanticUndefined
                    content_type_value = request.headers.get("content-type")
                    if not content_type_value:
                        # Like FastAPI, we parse a body without a content type as JSON only if it's not strict
                        if not strict_content_type:
                            json_body = await request.json()
                    else:
                        message = email.message.Message()
                        message["content-type"] = content_type_value
                        if message.get_content_maintype() == "application":
                            subtype = message.get_content_subtype()
                            if subtype == "json" or subtype.endswith("+json"):
                                json_body = await request.json()
                    if json_body != PydanticUndefined:
                        body = json_body
                    else:
                        body = body_bytes
    except json.JSONDecodeError as e:
        raise RequestValidationError(
            [
                {
                    "type": "json_invalid",
                    "loc": ("body", e.pos),
                    "msg": "JSON decode error",
                    "input": {},
                    "ctx": {"error": e.msg},
                },
            ],
            body=e.doc,
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail="There was an error parsing the body") from e
    return body
