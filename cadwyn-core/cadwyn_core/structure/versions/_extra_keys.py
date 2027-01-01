"""Keeps the extra keys of a request body from replacing the values of its fields.

A model with `extra="allow"` can get both a field and an extra key that the latest models read the field from, e.g.
`{"accountId": 1, "account_id": 2}` for the field `account_id` with the alias `accountId`. Pydantic takes one of them as
the field and keeps the other one apart in `model_extra`, but Cadwyn passes the body on as a dict, where the extra key
would replace the value that the client's version has validated and the dependencies of the app have checked.

So if the client's version has read a field from one of its keys, we leave all other keys of the field out, and the
request works as if the client had only sent the first one. The same goes for the key under which the dump has the
field, even if no version reads the field from it: the extra key would replace the value there, too. We never compare
the values: an equal one can still become another value in the latest models, and validators can change or move whatever
we would compare it with.

We only do that if the latest model has a field with the same keys in the same order. Otherwise, the dependencies of the
app and the client's version can take different keys for the field, so neither of them tells which value is the right
one, and we pass on both as we always have.

With `pass_on_fields_with_aliases`, the latest models also read every field from the key that the dump has it under.
Clients can't set a field under a key that their version doesn't read, so we always leave out such an extra key then.
"""

import dataclasses
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple, Union, cast

from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from ._core_schema import (
    _SCALAR_TYPES,
    _CoreSchema,
    _get_dumped_key,
    _get_head_model,
    _get_validation_paths,
    _get_validation_settings,
    _iter_nested_schemas,
    _Path,
)
from ._replacements import _LEFT_OUT, _is_equal

_CAN_HAVE_EXTRA_KEYS = "__cadwyn_can_have_extra_keys__"
_FIELDS_WITH_SAME_KEYS = "__cadwyn_fields_with_same_keys__"
_UNREAD_DUMPED_KEYS = "__cadwyn_unread_dumped_keys__"
_FIELDS_OF_OTHER_MODELS = "__cadwyn_fields_with_same_keys_of_other_models__"


class _FieldWithSameKeys(NamedTuple):
    """A field that the client's version and the latest model read from the same keys in the same order"""

    paths: list[_Path]
    # Where the dump has the field, if no field is read from there
    dumped_key: Union[str, None]


@contextmanager
def _without_extra_keys_of_fields(body: BaseModel, *, finds_dumped_keys: bool = False) -> Generator[None]:
    """Leave the extra keys that are also keys of fields out of the dump.

    We change the models instead of their dump, because pydantic writes both values to the same key of the dump, and
    serializers can give the dump any shape. The dependencies of the client's version share the models with us, so they
    get their extra keys back. With `finds_dumped_keys`, the latest models also read every field from the key that
    it has in the dump.
    """
    original_extras: list[tuple[BaseModel, dict[str, Any]]] = []
    try:
        can_have_extra_keys = _can_have_extra_keys(type(body), finds_dumped_keys=finds_dumped_keys)
        other_models = _get_fields_of_other_models(type(body)) if can_have_extra_keys else {}
        for model in _iter_models(body) if can_have_extra_keys else ():
            extra = model.__pydantic_extra__
            fields = other_models.get(type(model)) if extra else None
            new_extra = _leave_out_keys_of_fields(model, extra, fields) if extra else extra
            if new_extra and finds_dumped_keys:
                for key in _get_unread_dumped_keys(type(model)):
                    new_extra = _leave_out(new_extra, (key,))
            if extra and new_extra is not extra:
                original_extras.append((model, extra))
                _set_extra(model, new_extra)
        yield
    finally:
        for model, extra in original_extras:
            _set_extra(model, extra)


def _set_extra(model: BaseModel, extra: Any) -> None:
    # The model can be frozen, or have its own `__setattr__`
    object.__setattr__(model, "__pydantic_extra__", extra)


def _leave_out_keys_of_fields(
    model: BaseModel, extra: dict[str, Any], fields: Union[dict[str, _FieldWithSameKeys], None]
) -> dict[str, Any]:
    """Return the extra keys without the ones of the fields that the client has sent, or the same dict if it has none"""
    for name, field in (_get_fields_with_same_keys(type(model)) if fields is None else fields).items():
        if name not in model.model_fields_set:
            continue
        original_extra = extra
        for path in field.paths:
            extra = _leave_out(extra, path)
        if (
            field.dumped_key is not None
            and field.dumped_key in extra
            and (extra is not original_extra or _is_sent(name, model, original_extra))
        ):
            extra = _leave_out(extra, (field.dumped_key,))
    return extra


def _is_sent(name: str, model: BaseModel, extra: dict[str, Any]) -> bool:
    """Whether the client has sent the field, if pydantic says so and none of its other keys is an extra one.

    An extra key with the name of the field makes pydantic say that the field is set. Then only its value can tell. If
    it's the default, the dependencies of the app have checked the default too, and we keep the key for migrations.
    """
    field = type(model).model_fields[name]
    return name not in extra or not (
        # A factory can return something else each time
        field.default_factory is not None
        or (field.default is not PydanticUndefined and _is_equal(model.__dict__.get(name), field.default))
    )


def _leave_out(value: Any, path: _Path) -> Any:
    """Return a copy of the value without what is at the path, or the value itself if there is nothing.

    Without an item of a list, the latest model would find the next one at its index, so we leave out the whole list.
    """
    key, *rest = path
    if type(value) is list:
        if not isinstance(key, int) or not -len(value) <= key < len(value):
            return value
    elif type(value) is not dict:
        # Extra keys can have types, so it can be an object that is a dict in the dump
        return value if type(value) in _SCALAR_TYPES else _LEFT_OUT
    elif key not in value:
        return value
    item = _leave_out(value[key], tuple(rest)) if rest else _LEFT_OUT
    if item is value[key]:
        return value
    if type(value) is list and item is _LEFT_OUT:
        return _LEFT_OUT
    value = value.copy()
    if item is _LEFT_OUT:
        del value[key]
    else:
        value[key] = item
    return value


def _get_fields_with_same_keys(model: type[BaseModel]) -> dict[str, _FieldWithSameKeys]:
    """Return the fields that the latest model reads from the same keys, and that an extra key can replace"""
    fields: Union[dict[str, _FieldWithSameKeys], None] = model.__dict__.get(_FIELDS_WITH_SAME_KEYS)
    if fields is None:
        # Versions can have a field under another name
        head_keys = list(_get_keys_of_fields(_get_head_model(model)).values())
        fields = _find_fields_with_same_keys(model, lambda paths: paths in head_keys)
        setattr(model, _FIELDS_WITH_SAME_KEYS, fields)
    return fields


def _find_fields_with_same_keys(
    model: type[BaseModel], has_same_keys: Callable[[list[_Path]], bool]
) -> dict[str, _FieldWithSameKeys]:
    keys = _get_keys_of_fields(model)
    fields: dict[str, _FieldWithSameKeys] = {}
    for name, paths in keys.items():
        dumped_key = _get_dumped_key(name, model.model_fields[name])
        # A key of another field isn't an extra one
        is_key = any(
            path[0] == dumped_key for other, other_paths in keys.items() if other != name for path in other_paths
        )
        if has_same_keys(paths) and (len(paths) > 1 or not (is_key or (dumped_key,) in paths)):
            fields[name] = _FieldWithSameKeys(paths, None if is_key or (dumped_key,) in paths else dumped_key)
    return fields


def _get_fields_of_other_models(body_type: type[BaseModel]) -> dict[type[BaseModel], dict[str, _FieldWithSameKeys]]:
    """Return the same as `_get_fields_with_same_keys` for the models that the latest body doesn't have.

    A version can have another model in a field, e.g. with `schema(Order).field("user").had(type=OldUser)`. Migrations
    can turn it into any model of the latest body, so none of these may read the keys in another order.
    """
    other_models = body_type.__dict__.get(_FIELDS_OF_OTHER_MODELS)
    if other_models is None:
        latest_models = set(_iter_models_in_schema(_get_head_model(body_type)))
        latest_keys = [paths for model in latest_models for paths in _get_keys_of_fields(model).values()]

        def has_same_keys(paths: list[_Path]) -> bool:
            keys = {path[0] for path in paths}
            return all(paths == others for others in latest_keys if not keys.isdisjoint(path[0] for path in others))

        other_models = {
            model: _find_fields_with_same_keys(model, has_same_keys)
            for model in _iter_models_in_schema(body_type)
            if _get_head_model(model) not in latest_models
        }
        setattr(body_type, _FIELDS_OF_OTHER_MODELS, other_models)
    return other_models


def _get_keys_of_fields(model: type[BaseModel]) -> dict[str, list[_Path]]:
    return {
        name: [tuple(path) for path in _get_validation_paths(model, name, field)]
        for name, field in model.model_fields.items()
    }


def _get_unread_dumped_keys(model: type[BaseModel]) -> frozenset[str]:
    """Return the keys that the dump has fields under, but that no field is read from"""
    unread_keys: Union[frozenset[str], None] = model.__dict__.get(_UNREAD_DUMPED_KEYS)
    if unread_keys is None:
        # A field that is read from inside of the value of a key, e.g. with `AliasPath`, doesn't take the value itself
        read_keys = {path[0] for paths in _get_keys_of_fields(model).values() for path in paths if len(path) == 1}
        dumped_keys = {_get_dumped_key(name, field) for name, field in model.model_fields.items()}
        unread_keys = frozenset(dumped_keys - read_keys)
        setattr(model, _UNREAD_DUMPED_KEYS, unread_keys)
    return unread_keys


def _can_have_extra_keys(model: type[BaseModel], *, finds_dumped_keys: bool) -> bool:
    answers: Union[tuple[bool, bool], None] = model.__dict__.get(_CAN_HAVE_EXTRA_KEYS)
    if answers is None:
        models = [nested for nested in _iter_models_in_schema(model) if _get_validation_settings(nested)[2] == "allow"]
        has_fields = any(map(_get_fields_with_same_keys, models))
        answers = has_fields, has_fields or any(map(_get_unread_dumped_keys, models))
        setattr(model, _CAN_HAVE_EXTRA_KEYS, answers)
    return answers[finds_dumped_keys]


def _iter_models_in_schema(model: type[BaseModel]) -> Iterator[type[BaseModel]]:
    """Yield the model and the models in its fields"""
    for schema in _iter_nested_schemas([cast("_CoreSchema", model.__pydantic_core_schema__)]):
        if schema["type"] == "model":
            yield schema["cls"]


def _iter_models(body: BaseModel) -> Iterator[BaseModel]:
    """Yield the body and the models in it, each of them before we look at what it has"""
    to_visit: list[Any] = [body]
    seen: set[int] = set()
    while to_visit:
        value = to_visit.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, BaseModel):
            yield value
        to_visit.extend(item for item in _get_items(value) if type(item) not in _SCALAR_TYPES)


def _get_items(value: Any) -> Iterable[Any]:
    """Return what is in the value, or nothing for values that we don't look into, e.g. lazy ones"""
    if isinstance(value, dict):
        return value.values()
    if isinstance(value, (list, tuple, deque, set, frozenset)):
        return value
    if isinstance(value, BaseModel):
        # Only these are in the dump
        fields = [item for name, item in value.__dict__.items() if name in value.model_fields_set]
        return [*fields, *(value.__pydantic_extra__ or {}).values()]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [getattr(value, field.name, None) for field in dataclasses.fields(value)]
    return ()
