"""Keeps the extra keys of a request body from replacing the values of its fields

A model with `extra="allow"` can get several keys of the same field, e.g. `{"accountId": 1, "account": 2}` for a field
with `AliasChoices("accountId", "account")`. Pydantic reads the field from the first one and keeps the other one apart
in `model_extra`, but Cadwyn passes the body on as a dict, where the other one would replace the value that the client's
version has validated and the dependencies of the app have checked.

So we leave all other keys of the field out, whatever their values are. Then the request works as if the client had only
sent the first one. We only do that if the client's version and the head read the field from the same keys in the same
order. Otherwise, they can take different keys, so we pass on all of them as we always have.
"""

import dataclasses
from collections import deque
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple, Union

from fastapi import Request, params
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from pydantic import AliasPath, BaseModel
from pydantic_core import PydanticUndefined

from cadwyn.structure._client_values import _FASTAPI_FILLS_IN_DEFAULTS, _are_equal
from cadwyn.structure._core_schemas import _CoreSchemas, _get_original_model, _get_param_schema, _is_resolved, _Schema

_CAN_HAVE_EXTRA_KEYS = "__cadwyn_can_have_extra_keys__"
_FIELDS_WITH_SAME_KEYS = "__cadwyn_fields_with_same_keys__"
_HEAD_MODELS_ATTR = "_cadwyn_head_models"
_Extra = dict[str, Any]


class _SameField(NamedTuple):
    """A field that the client's version and the head read from the same keys in the same order"""

    name: str
    # Where both of them look for the value
    paths: tuple[AliasPath, ...]
    # Where the dump has the value, if the field isn't read from there. An extra key with this name replaces it, too
    dumped_path: Union[AliasPath, None]
    schema: _Schema


class _HeadModels(NamedTuple):
    """The models in the body of a route in the head"""

    models: frozenset[type[BaseModel]]
    # Where their fields look for their values, by the keys that they read
    paths_by_key: dict[Any, list[tuple[AliasPath, ...]]]


@contextmanager
def _without_extra_keys_of_fields(
    request: Request, route: APIRoute, head_dependant: Dependant, body: BaseModel
) -> Generator[None, None, None]:
    """Leave out the other keys of the fields that the client's version has read, for the dump

    We change the models instead of their dump, because pydantic writes both values to the same key of the dump, and
    serializers can give the dump any shape. The dependencies of the client's version share the models with us, so they
    get their extra keys back.
    """
    original_extras: list[tuple[BaseModel, _Extra]] = []
    fields: dict[type[BaseModel], tuple[_SameField, ...]] = {}
    try:
        for model in _iter_models(body) if _can_have_extra_keys(type(body)) else ():
            extra = model.__pydantic_extra__
            if extra:
                if type(model) not in fields:
                    fields[type(model)] = _get_fields_of_route(type(model), route, head_dependant)
                # Forms have no nested models, except for the ones in text
                form = _get_form_with_defaults(request, route) if model is body else None
                original_extras.append((model, extra))
                _set_extra(model, _remove_keys_of_fields(model, fields[type(model)], extra, form))
        yield
    finally:
        for model, extra in original_extras:
            _set_extra(model, extra)


def _set_extra(model: BaseModel, extra: _Extra) -> None:
    # The model can be frozen, or have its own `__setattr__`
    object.__setattr__(model, "__pydantic_extra__", extra)


def _get_form_with_defaults(request: Request, route: APIRoute) -> Union[_Extra, None]:
    """Return what the client has sent in a form if FastAPI has added the defaults of other fields to it"""
    is_form = isinstance(getattr(route.body_field, "field_info", None), params.Form)
    if not (_FASTAPI_FILLS_IN_DEFAULTS and is_form and request._form):
        return None
    return {key: request._form.getlist(key) for key in request._form}


def _get_fields_of_route(model: type[BaseModel], route: APIRoute, head_dependant: Dependant) -> tuple[_SameField, ...]:
    fields = _get_fields_with_same_keys(model)
    head_models = _get_head_models(route, head_dependant)
    if _get_original_model(model) in head_models.models:
        return fields
    # The version has another model than the head there, so any field of the head can read these keys in another order
    return tuple(
        field
        for field in fields
        if all(
            head_paths == field.paths
            for path in (*field.paths, field.dumped_path or field.paths[0])
            for head_paths in head_models.paths_by_key.get(path.path[0], ())
        )
    )


def _get_head_models(route: APIRoute, head_dependant: Dependant) -> _HeadModels:
    head_models: Union[_HeadModels, None] = getattr(route, _HEAD_MODELS_ATTR, None)
    if head_models is None:
        core_schemas = _CoreSchemas()
        schemas = [_get_param_schema(param) for param in head_dependant.body_params]
        models = {model for schema in schemas for model in core_schemas.iter_models(schema)}
        head_models = _HeadModels(frozenset(models), {})
        for model in models:
            for field in core_schemas.get_fields_of_model(model.__pydantic_core_schema__).values():
                for key in {*field.keys}:
                    head_models.paths_by_key.setdefault(key, []).append(field.all_paths)
        setattr(route, _HEAD_MODELS_ATTR, head_models)
    return head_models


def _remove_keys_of_fields(
    model: BaseModel, fields: tuple[_SameField, ...], extra: _Extra, form: Union[_Extra, None]
) -> _Extra:
    # By their keys: whether to remove the whole value, or which keys to remove in it
    to_remove: dict[Any, Any] = {}
    for field in fields:
        if field.name not in model.__pydantic_fields_set__:
            continue
        # If the client hasn't sent any key before this one, the version has only got the default from FastAPI
        is_sent = form is None
        found: list[list[Any]] = []
        for path in field.paths:
            if is_sent:
                found.append(_find_keys_to_remove(extra, path))
            is_sent = is_sent or path.search_dict_for_path(form or {}) is not PydanticUndefined
        if field.dumped_path and is_sent and (any(found) or _is_read(field, model, extra)):
            found.append(_find_keys_to_remove(extra, field.dumped_path))
        for *outer_keys, key in filter(None, found):
            inner = to_remove
            for outer_key in outer_keys:
                inner = {} if inner.get(outer_key) is True else inner.setdefault(outer_key, {})
            inner[key] = True
    return _remove_keys(extra, to_remove) if to_remove else extra


def _is_read(field: _SameField, model: BaseModel, extra: _Extra) -> bool:
    """Whether the version has read the field, if there are no other keys of it. Otherwise, it has the default"""
    if field.name not in extra:
        return True
    # An extra key with the name of the field makes pydantic say that the field is set, so only the value can tell
    if field.schema["type"] != "default":
        return True
    # A factory can return something else each time
    return "default" in field.schema and not _are_equal(model.__dict__.get(field.name), field.schema["default"])


def _find_keys_to_remove(extra: _Extra, path: AliasPath) -> list[Any]:
    """Return the keys that lead to what has to go so that the path finds nothing, or no keys if it finds nothing now"""
    value: Any = extra
    keys: list[Any] = []
    # We can only take keys out of dicts. Without an item, the others of its list would move to other places
    is_in_dicts = True
    for key in path.path:
        if isinstance(value, BaseModel):
            value = value.model_dump(by_alias=True, exclude_unset=True)
            is_in_dicts = False
        elif dataclasses.is_dataclass(value):
            return keys
        is_in_dicts = is_in_dicts and isinstance(value, dict)
        if not isinstance(value, (dict, list, tuple, deque)):
            return []
        try:
            value = value[key]  # pyright: ignore[reportArgumentType, reportCallIssue]
        except (LookupError, TypeError):
            return []
        if is_in_dicts:
            keys.append(key)
    return keys


def _remove_keys(data: _Extra, to_remove: dict[Any, Any]) -> _Extra:
    """Return a copy, because the data belongs to the client"""
    return {
        key: _remove_keys(value, to_remove[key]) if key in to_remove else value
        for key, value in data.items()
        if to_remove.get(key) is not True
    }


def _get_fields_with_same_keys(model: type[BaseModel]) -> tuple[_SameField, ...]:
    # Validators can make a new class for each request, so nothing else may keep what belongs to a class
    fields: Union[tuple[_SameField, ...], None] = model.__dict__.get(_FIELDS_WITH_SAME_KEYS)
    if fields is None:
        fields = tuple(_iter_fields_with_same_keys(model))
        setattr(model, _FIELDS_WITH_SAME_KEYS, fields)
    return fields


def _iter_fields_with_same_keys(model: type[BaseModel]) -> Iterator[_SameField]:
    core_schemas = _CoreSchemas()
    schemas = [item.__pydantic_core_schema__ for item in (model, _get_original_model(model))]
    if not all(map(_is_resolved, schemas)):  # pragma: no cover
        return
    fields, head_fields = (core_schemas.get_fields_of_model(schema) for schema in schemas)
    # The head can have the field under another name
    head_paths = [field.all_paths for field in head_fields.values()]
    for name, field in fields.items():
        dumped_path = AliasPath(field.dump_key)
        if dumped_path in field.all_paths:
            dumped_path = None
        # If there is only one key, it never is an extra one
        if field.all_paths in head_paths and (dumped_path or len(field.all_paths) > 1):
            yield _SameField(name, field.all_paths, dumped_path, field.schema)


def _can_have_extra_keys(model: type[BaseModel]) -> bool:
    can_have_extra_keys = model.__dict__.get(_CAN_HAVE_EXTRA_KEYS)
    if can_have_extra_keys is None:
        can_have_extra_keys = any(
            nested.model_config.get("extra") == "allow" and bool(_get_fields_with_same_keys(nested))
            for nested in _CoreSchemas().iter_models(model.__pydantic_core_schema__)
        )
        setattr(model, _CAN_HAVE_EXTRA_KEYS, can_have_extra_keys)
    return can_have_extra_keys


def _iter_models(body: BaseModel) -> Iterator[BaseModel]:
    """Yield the body and the models in it, each of them before we look at what it has"""
    # Not recursive, because the data can be deeper than Python can recurse
    to_visit: list[Any] = [body]
    # We go by the ids of the values, so they must stay alive
    seen: dict[int, Any] = {}
    while to_visit:
        value = to_visit.pop()
        # Most values are of these types, so we don't look any further to be faster
        if type(value) in (str, int, float, bool, type(None)) or id(value) in seen:
            continue
        seen[id(value)] = value
        if isinstance(value, BaseModel):
            yield value
            # The dump doesn't have the other fields
            to_visit += [item for name, item in value.__dict__.items() if name in value.__pydantic_fields_set__]
            to_visit += (value.__pydantic_extra__ or {}).values()
        elif isinstance(value, dict):
            to_visit += value.values()
        elif isinstance(value, (list, tuple, set, frozenset, deque)):
            to_visit += value
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            to_visit += [getattr(value, field.name, None) for field in dataclasses.fields(value)]
