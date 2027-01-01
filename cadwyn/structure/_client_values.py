# pyright: reportImportCycles=false
"""Gives endpoints the values that clients have sent if serializers of the request model have replaced them

Cadwyn dumps the client's body for the migrations, so a `@field_serializer("password")` that returns "***" also hides
the password from the endpoint. Migrations still get the dump, and then we put back what the client has sent. We only do
so where the head surely validates the same value in the same way as the client's version. The rest stays as it is.
"""

import copy
import dataclasses
import json
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from enum import Enum
from functools import cached_property, partial
from types import CellType, FunctionType, MethodType
from typing import TYPE_CHECKING, Any, NamedTuple, Union

import fastapi
from fastapi import Request
from fastapi._compat import ModelField, get_cached_model_fields
from fastapi._compat.shared import field_annotation_is_sequence
from fastapi.dependencies import utils
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel, RootModel
from pydantic_core import PydanticKnownError
from starlette.datastructures import FormData

from cadwyn.structure._core_schemas import (
    _INNER_SCHEMA_KEYS,
    _UNKNOWN_SCHEMA,
    _CoreSchemas,
    _Field,
    _get_inner_schemas,
    _get_original_model,
    _get_param_schema,
    _is_from_pydantic,
    _is_resolved,
    _Schema,
    _UnwrappedSchema,
)

if TYPE_CHECKING:
    from cadwyn.structure.versions import VersionBundle

_CLIENT_VALUES_ATTR = "_cadwyn_client_values"
_VALIDATOR_TYPES = ("function-before", "function-after", "function-wrap", "function-plain")
# They don't change how pydantic validates data
_IGNORED_SCHEMA_KEYS = {
    "metadata",
    "ref",
    "serialization",
    "serialization_alias",
    "computed_fields",
    "title",
    "model_name",
    "json_schema_input_schema",
}
# Stands for what a form field has got if we can't tell
_UNKNOWN_VALUE = object()
# Newer versions of FastAPI also look into `type` aliases
_is_sequence_only: Callable[[Any], bool] = getattr(utils, "_is_sequence_only", field_annotation_is_sequence)
# If the client doesn't send a form field, these versions pass its default to pydantic, as if the client had sent it
_FASTAPI_FILLS_IN_DEFAULTS = tuple(map(int, fastapi.__version__.split(".")[:2])) < (0, 148)


class _ClientValue(NamedTuple):
    """What the client has sent instead of a serialized value"""

    serialized: Any
    sent: Any
    # The schema in the client's version that has validated what the client has sent
    schema: _Schema
    # Whether it validates the sent value itself, i.e. no other validator can have changed that value
    is_from_client: bool
    # Whether the validated value is the sent one
    is_unchanged: bool
    # Whether it can be the default, which validators can ask for with `PydanticUseDefault`
    is_default: bool


class _HeadField(NamedTuple):
    """A field of a model in the head, and what the client's version can have made of it"""

    # The keys of the migrated body that can have its value, in the order in which the head tries them
    keys: tuple[str, ...]
    schema: _Schema
    # The field with the same name in the client's version. Otherwise, any field that the head doesn't have can be it
    old_field: Union[_Field, None]
    # The type of the values that we look into
    container_type: Any


class _ModelPair(NamedTuple):
    """The same model in the head and in the client's version"""

    head_fields: dict[str, _HeadField]
    # The names of the head's fields by the keys that can have their values
    names_by_key: dict[str, list[str]]
    # The fields that the head doesn't have, by the ids of their schemas and by the types of their containers
    old_fields_by_schema: dict[int, list[_Field]]
    old_fields_by_type: dict[Any, list[_Field]]


class _Container:
    """A dict or a list of the migrated body that the same schemas validate wherever it is"""

    def __init__(self, data: Any) -> None:
        super().__init__()
        self.data = data
        self.copy: Any = None
        self.sent_values: dict[Any, Any] = {}
        # The containers that it is in, and its keys there
        self.places: list[tuple[_Container, Any]] = []


# What can validate a value in both versions, and whether nothing else can validate it differently: the schema in the
# client's version, the one in the head, and that. By the id of the first schema, so that we find the one of a value
_SchemaPair = tuple[_Schema, _Schema, bool]
_SchemaPairs = dict[int, dict[tuple[int, bool], _SchemaPair]]
_PairIds = frozenset[tuple[int, int, bool]]


class _RouteSchemas:
    """The core schemas of the body of a route in the client's version and in the head"""

    def __init__(self, body_param: ModelField, head_body_param: ModelField, versions: "VersionBundle") -> None:
        super().__init__()
        self._head_body_param = head_body_param
        self._versions = versions
        self.core_schemas = _CoreSchemas()
        self.schema: _Schema = _get_param_schema(body_param)
        self._comparisons: dict[tuple[int, int, bool, bool], bool] = {}
        self._model_pairs: dict[tuple[int, int], _ModelPair] = {}
        self._fields_by_dump_key: dict[int, dict[str, list[tuple[str, _Field]]]] = {}
        self.has_serializers = self._has_serializers()

    @cached_property
    def head_schema(self) -> _Schema:
        """The schema of a copy of the head, like the models of the versions are

        A copy can validate fields that no version changes in another way, e.g. constraints that come after a validator.
        """
        from cadwyn.schema_generation import _generate_copies_of_head_models

        models = _generate_copies_of_head_models(self._versions)
        head_body_param: Any = self._head_body_param
        field_info = copy.copy(head_body_param.field_info)
        field_info.annotation = models.annotation_transformer.change_version_of_annotation(field_info.annotation)
        return _get_param_schema(dataclasses.replace(head_body_param, field_info=field_info))

    def _has_serializers(self) -> bool:
        """Whether any serializer of users can change the dump of the body"""
        seen: set[int] = set()
        stack = [self.schema]
        while stack:
            schema, layers = self.core_schemas.unwrap(stack.pop())
            if any(map(_has_serializer, layers)):
                return True
            if id(schema) not in seen:
                seen.add(id(schema))
                stack.extend(child for _, child in self.iter_children(schema))
        return False

    def iter_children(self, schema: _Schema) -> Iterator[tuple[Union[str, None], _Schema]]:
        """Yield the schemas of the fields with their names, or the schema of the items of a list or a dict"""
        if schema["type"] == "model":
            yield from ((name, field.schema) for name, field in self.core_schemas.get_fields(schema).items())
        else:
            item_schema = schema.get("items_schema" if schema["type"] == "list" else "values_schema")
            if item_schema is not None:
                yield None, item_schema

    def get_fields_by_dump_key(self, model_schema: _Schema) -> dict[str, list[tuple[str, _Field]]]:
        """Return the names and the fields of the schema of a model by their keys in the dump"""
        fields = self._fields_by_dump_key.get(id(model_schema))
        if fields is None:
            fields = self._fields_by_dump_key[id(model_schema)] = {}
            for name, field in self.core_schemas.get_fields(model_schema).items():
                fields.setdefault(field.dump_key, []).append((name, field))
        return fields

    def get_model_pair(self, schema: _Schema, head_schema: _Schema) -> _ModelPair:
        key = id(schema), id(head_schema)
        if key not in self._model_pairs:
            self._model_pairs[key] = self._pair_models(schema, head_schema)
        return self._model_pairs[key]

    def _pair_models(self, schema: _Schema, head_schema: _Schema) -> _ModelPair:
        fields = self.core_schemas.get_fields(schema)
        head_fields = self.core_schemas.get_fields(head_schema)
        read_keys = {key for head_field in head_fields.values() for key in head_field.keys}
        pair = _ModelPair({}, {}, {}, {})
        for name, field in fields.items():
            if name not in head_fields:
                pair.old_fields_by_schema.setdefault(id(field.schema), []).append(field)
                pair.old_fields_by_type.setdefault(self._get_container_type(field.schema), []).append(field)
        for name, field in head_fields.items():
            keys = field.keys
            # Cadwyn can rename the dumped key later. Otherwise, it's an extra key or the value of another field
            if _get_config(head_schema).get("extra_fields_behavior") != "allow" and field.dump_key not in read_keys:
                keys += (field.dump_key,)
            container_type = self._get_container_type(field.schema)
            pair.head_fields[name] = _HeadField(keys, field.schema, fields.get(name), container_type)
            for key in {*keys}:
                pair.names_by_key.setdefault(key, []).append(name)
        return pair

    def _get_container_type(self, schema: _Schema) -> Any:
        """Return the model, or whether it's a list or a dict, and None if we don't look into the values"""
        schema = self.core_schemas.unwrap(schema).schema
        if schema["type"] == "model":
            return _get_original(schema["cls"])
        return schema["type"] if schema["type"] in ("list", "dict") else None

    def validate_the_same(self, value: _ClientValue, head_schema: _Schema) -> bool:
        """Whether the head makes the same of the value as the client's version"""
        is_none, is_default = value.sent is None, value.is_default
        key = id(value.schema), id(head_schema), is_none, is_default
        if key not in self._comparisons:
            self._comparisons[key] = self._compare(
                *(
                    self._unwrap(schema, is_none=is_none, is_default=is_default)
                    for schema in (value.schema, head_schema)
                )
            )
        return self._comparisons[key]

    def _compare(self, schema: _Schema, head_schema: _Schema) -> bool:
        # The pairs that we have seen, by the ids of their schemas, which must stay alive
        seen: dict[tuple[int, int], tuple[Any, Any]] = {}
        stack: list[tuple[Any, Any]] = [(schema, head_schema)]
        # What the schemas have apart from other schemas, e.g. constraints and validators
        settings: list[tuple[Any, Any]] = []
        while stack:
            pair = value, head_value = stack.pop()
            if (id(value), id(head_value)) in seen:
                continue
            seen[id(value), id(head_value)] = pair
            value, head_value = self._refer(value), self._refer(head_value)
            inner_schemas, head_inner_schemas = _get_inner_schemas(value), _get_inner_schemas(head_value)
            # We would have to encode the values of `Json` fields again
            if inner_schemas.keys() != head_inner_schemas.keys() or value.get("type") == "json":
                return False
            stack.extend((inner_schemas[place], head_inner_schemas[place]) for place in inner_schemas)
            settings.append((_get_settings(value), _get_settings(head_value)))
        return _are_same(settings)

    def _refer(self, schema: Any) -> _Schema:
        # Parameters have no type
        return self.core_schemas.refer(schema) if "type" in schema else schema

    def _unwrap(self, schema: _Schema, *, is_none: bool, is_default: bool) -> _Schema:
        """Skip what only matters for nulls and defaults if the value is none"""
        skipped_types = {"nullable": not is_none, "default": not is_default}
        while skipped_types.get((schema := self.core_schemas.refer(schema))["type"]):
            schema = schema["schema"]
        return schema


class _ClientValues:
    """The values of a request that serializers have replaced in its dump"""

    def __init__(self, schemas: _RouteSchemas, body: BaseModel, dump: Any, *, has_migrations: bool) -> None:
        super().__init__()
        self._schemas = schemas
        self._body = body
        self._has_migrations = has_migrations
        self._values: dict[Any, _ClientValue] = {}
        self._root = [dump]
        self.has_restored_values = False

    async def read(self, request: Request) -> Any:
        """Find what the client has sent instead of the serialized values, and return the dump for the migrations"""
        try:
            if request._form is not None:
                sent, is_from_client = _read_form(request._form, self._schemas, self._body), True
            else:
                sent = json.loads(await request.body())
                # A dependency or a validator can have changed the parsed body
                is_from_client = _are_equal(sent, await request.json())
        except (ValueError, RecursionError):
            # A custom `Request` can read other formats, and we can't read all forms
            return self._root[0]
        has_own_dump = type(self._body).model_dump is not BaseModel.model_dump
        stack: list[Any] = [
            (self._schemas.schema, self._body, self._root, 0, sent, is_from_client, has_own_dump),
        ]
        while stack:
            schema, value, container, key, sent, is_from_client, is_changed_by_container = stack.pop()
            serialized = container[key]
            unwrapped_schema = self._schemas.core_schemas.unwrap(schema)
            inner_schema, layers = unwrapped_schema
            serializers = [layer for layer in layers if _has_serializer(layer)]
            while isinstance(value, RootModel):
                value = value.root
            # Only the validators of the containers can have changed what a schema validates
            are_items_from_client = is_from_client and not _has_validators(unwrapped_schema)
            if (
                isinstance(value, BaseModel)
                and isinstance(serialized, dict)
                and isinstance(sent, dict)
                and inner_schema["type"] == "model"
                and all(layer is inner_schema for layer in serializers)
            ):
                is_changed = is_changed_by_container or bool(serializers)
                # A model can have many more fields than the client has sent
                fields = self._schemas.get_fields_by_dump_key(inner_schema)
                for name, field in [item for dump_key in serialized for item in fields.get(dump_key, ())]:
                    sent_key = _get_key(field, sent)
                    if sent_key is not None and not field.paths:
                        stack.append(
                            (
                                field.schema,
                                value.__dict__.get(name),
                                serialized,
                                field.dump_key,
                                sent[sent_key],
                                are_items_from_client
                                and sent[sent_key] is not _UNKNOWN_VALUE
                                # FastAPI takes an empty form field for a missing one
                                and not (request._form and sent[sent_key] == ""),
                                is_changed,
                            )
                        )
            elif serializers or is_changed_by_container:
                if not _are_equal(value, serialized):
                    is_unchanged = _are_equal(value, sent)
                    is_default = not is_unchanged and any(_can_be_default(value, layer) for layer in layers)
                    client_value = _ClientValue(serialized, sent, schema, is_from_client, is_unchanged, is_default)
                    self._add(container, key, client_value)
            elif (
                isinstance(value, (list, dict))
                and inner_schema["type"] == type(value).__name__
                and type(value) is type(serialized) is type(sent)
                and len(value) == len(serialized) == len(sent)
            ):
                item_schema = next(self._schemas.iter_children(inner_schema), (None, _UNKNOWN_SCHEMA))[1]
                stack.extend(
                    (item_schema, item, serialized, item_key, sent_item, are_items_from_client, False)
                    for (_, item), (item_key, _), (_, sent_item) in zip(
                        _iter_items(value), _iter_items(serialized), _iter_items(sent), strict=False
                    )
                )
        return self._root[0]

    def _add(self, container: Any, key: Any, value: _ClientValue) -> None:
        if not self._has_migrations:
            self._values[id(container), key] = value
        # Python shares other objects, so we couldn't tell whether a migration has set them
        elif type(value.serialized) in (str, bytes) and len(value.serialized) > 1:
            unique_value = value.serialized[:1] + value.serialized[1:]
            container[key] = unique_value
            self._values[id(unique_value)] = value._replace(serialized=unique_value)

    def restore(self, body: Any) -> Any:
        """Return the migrated body with what the client has sent in the places where migrations have kept the dump"""
        # Any renamed field of the version can be any new field of the head, so a value can have several pairs of
        # schemas. We visit each value once with all of them: otherwise, each level of models multiplies the visits
        pairs: _SchemaPairs = {}
        _add_pair(pairs, (self._schemas.schema, self._schemas.head_schema, True))
        root = _Container([body] if self._has_migrations else self._root)
        # Migrations can put a container into several places, even into itself, so a body can have endless paths
        containers: dict[tuple[int, _PairIds], _Container] = {}
        changed: list[_Container] = []
        stack: list[tuple[_Container, Iterable[tuple[Any, _SchemaPairs]]]] = [(root, [(0, pairs)])]
        while stack:
            container, pairs_inside = stack.pop()
            for key, pairs in pairs_inside:
                data = container.data[key]
                value = self._get_value(container.data, key)
                if value is not None:
                    if any(
                        (value.is_unchanged or (value.is_from_client and is_validated_the_same))
                        and self._schemas.validate_the_same(value, head_schema)
                        for _, head_schema, is_validated_the_same in pairs.get(id(value.schema), {}).values()
                    ):
                        container.sent_values[key] = value.sent
                        changed.append(container)
                elif isinstance(data, (dict, list)):
                    pair_ids = frozenset((schema_id, *ids) for schema_id in pairs for ids in pairs[schema_id])
                    inner_container = containers.get((id(data), pair_ids))
                    if inner_container is None:
                        inner_container = containers[id(data), pair_ids] = _Container(data)
                        stack.append((inner_container, self._get_pairs_inside(pairs, data)))
                    inner_container.places.append((container, key))
        self.has_restored_values = bool(changed)
        _copy_containers(changed)
        return (root.copy or root.data)[0]

    def _get_value(self, container: Any, key: Any) -> Union[_ClientValue, None]:
        return self._values.get(id(container[key]) if self._has_migrations else (id(container), key))

    def _get_pairs_inside(self, pairs: _SchemaPairs, data: Any) -> Iterable[tuple[Any, _SchemaPairs]]:
        """Return the keys of a dict or a list with what validates their values in both versions"""
        core_schemas = self._schemas.core_schemas
        # Many pairs can be for the same model, list, or dict
        inner_pairs: _SchemaPairs = {}
        for schema, head_schema, is_validated_the_same in _iter_pairs(pairs):
            schema = core_schemas.unwrap(schema).schema
            unwrapped_head_schema = core_schemas.unwrap(head_schema)
            head_schema = unwrapped_head_schema.schema
            is_validated_the_same = (
                is_validated_the_same
                and not _has_validators(unwrapped_head_schema)
                and _get_config(schema) == _get_config(head_schema)
            )
            if schema["type"] == head_schema["type"]:
                _add_pair(inner_pairs, (schema, head_schema, is_validated_the_same))
        pairs_by_key: dict[Any, _SchemaPairs] = {}
        # All items have the same ones
        pairs_of_items: _SchemaPairs = {}
        for schema, head_schema, is_validated_the_same in _iter_pairs(inner_pairs):
            if head_schema["type"] == "model" and isinstance(data, dict):
                if _get_original(schema["cls"]) is _get_original(head_schema["cls"]):
                    for field_schema, head_field_schema, key in self._iter_fields(schema, head_schema, data):
                        new_pairs = pairs_by_key.setdefault(key, {})
                        _add_pair(new_pairs, (field_schema, head_field_schema, is_validated_the_same))
            elif head_schema["type"] == type(data).__name__:
                for (_, item_schema), (_, head_item_schema) in zip(
                    self._schemas.iter_children(schema), self._schemas.iter_children(head_schema), strict=False
                ):
                    _add_pair(pairs_of_items, (item_schema, head_item_schema, is_validated_the_same))
        if not pairs_of_items:
            return pairs_by_key.items()
        for new_pairs in pairs_by_key.values():
            for pair in _iter_pairs(pairs_of_items):
                _add_pair(new_pairs, pair)
        return ((key, pairs_by_key.get(key, pairs_of_items)) for key, _ in _iter_items(data))

    def _iter_fields(self, schema: _Schema, head_schema: _Schema, data: Any) -> Iterator[tuple[_Schema, _Schema, str]]:
        """Yield the schemas of fields with the same name, or that a version can have renamed, with their key"""
        model_pair = self._schemas.get_model_pair(schema, head_schema)
        # The data can have few of the fields of a model
        names = dict.fromkeys(name for data_key in data for name in model_pair.names_by_key.get(data_key, ()))
        for name in names:
            keys, head_field_schema, old_field, container_type = model_pair.head_fields[name]
            key = next(key for key in keys if key in data)
            value = self._get_value(data, key)
            if old_field is not None:
                old_fields = [old_field]
            elif value is not None:
                old_fields = model_pair.old_fields_by_schema.get(id(value.schema), [])
            else:
                old_fields = model_pair.old_fields_by_type.get(container_type, []) if container_type else []
            yield from ((field.schema, head_field_schema, key) for field in old_fields)

    def hide_in_errors(self, errors: list[Any], body: Any) -> list[Any]:
        """Return the errors of the head with the values of the migrated body instead of the ones of the client"""
        if not self.has_restored_values:
            return errors
        return [_hide_client_values(error, body) if error["loc"][0] == "body" else error for error in errors]


async def _find_client_values(
    request: Request,
    route: APIRoute,
    head_dependant: Dependant,
    versions: "VersionBundle",
    body: BaseModel,
    dump: Any,
    *,
    has_migrations: bool,
) -> tuple[Any, Union[_ClientValues, None]]:
    """Return the dump of the body for the migrations, and what the client has sent if serializers could change it"""
    schemas: Union[_RouteSchemas, None] = getattr(route, _CLIENT_VALUES_ATTR, None)
    if schemas is None:
        head_params = head_dependant.body_params
        if len(head_params) != 1 or not _is_resolved(_get_param_schema(head_params[0])):
            return dump, None
        schemas = _RouteSchemas(route.dependant.body_params[0], head_params[0], versions)
        setattr(route, _CLIENT_VALUES_ATTR, schemas)
    if not schemas.has_serializers and type(body).model_dump is BaseModel.model_dump:
        return dump, None
    client_values = _ClientValues(schemas, body, dump, has_migrations=has_migrations)
    return await client_values.read(request), client_values


def _read_form(form: FormData, schemas: _RouteSchemas, body: BaseModel) -> dict[str, Any]:
    """Return the form as FastAPI validates it: it only has all values of a key if the field takes several values"""
    sent: dict[str, Any] = dict(form)
    values_by_key: dict[str, list[Any]] = {}
    for key, value in form.multi_items():
        values_by_key.setdefault(key, []).append(value)
    model_schema = schemas.core_schemas.unwrap(schemas.schema).schema
    if model_schema["type"] != "model":
        raise ValueError("The form is e.g. a union of models, so we can't tell which fields take several values")
    form_fields = {form_field.name: form_field for form_field in get_cached_model_fields(model_schema["cls"])}
    fields = schemas.core_schemas.get_fields(model_schema)
    # Each of the fields can get other values from the same key
    counts = Counter(key for field in fields.values() for key in {*field.keys})
    shared_keys = {key for key in sent if counts[key] > 1}
    for name, field in fields.items():
        for key in {*_iter_ignored_form_keys(form_fields[name], field, sent)} - shared_keys:
            sent.pop(key, None)
        annotation: Any = form_fields[name].field_info.annotation
        takes_several_values = field_annotation_is_sequence(annotation) or _is_sequence_only(annotation)
        has_several_values = isinstance(body.__dict__.get(name), (list, tuple, set, frozenset, deque))
        is_sure = len(field.keys) == 1 or not schemas.core_schemas.unwrap(field.schema).has_validators_before
        for key in sent.keys() & field.keys:
            values = values_by_key[key]
            if takes_several_values and has_several_values and is_sure:
                sent[key] = values
            # Older versions of FastAPI only know one of the keys of a field. For the others, they pass a list if there
            # are several values, whatever the type of the field is, so we can't tell what the field has got
            elif takes_several_values or (has_several_values and len(values) > 1):
                sent[key] = _UNKNOWN_VALUE
    return {**sent, **dict.fromkeys(shared_keys, _UNKNOWN_VALUE)}


def _iter_ignored_form_keys(form_field: ModelField, field: _Field, sent: dict[str, Any]) -> Iterator[str]:
    """Yield the keys of a field that pydantic doesn't look at, because FastAPI passes the default with another key"""
    field_info = form_field.field_info
    can_have_default = field_info.default_factory is not None or field_info.default is not None
    form_key = getattr(form_field, "validation_alias", None) or form_field.alias
    if (
        _FASTAPI_FILLS_IN_DEFAULTS
        and can_have_default
        and not field_info.is_required()
        and form_key in field.keys
        and form_key not in sent
    ):
        yield from field.keys[field.keys.index(form_key) + 1 :]


def _has_serializer(schema: _Schema) -> bool:
    """Whether a function of users makes the value for the dump"""
    serialization = schema.get("serialization", {})
    return (
        serialization.get("type") in ("function-plain", "function-wrap")
        and serialization.get("when_used") not in ("json", "json-unless-none")
        # E.g. pydantic has its own ones for `SecretStr`, which keep the value
        and not _is_from_pydantic(serialization)
    )


def _can_be_default(value: Any, schema: _Schema) -> bool:
    # A factory can return something else each time
    return schema["type"] == "default" and ("default_factory" in schema or _are_equal(value, schema["default"]))


def _has_validators(schema: _UnwrappedSchema) -> bool:
    return any(layer["type"] in _VALIDATOR_TYPES or layer.get("post_init") for layer in schema.layers)


def _get_settings(schema: _Schema) -> dict[str, Any]:
    """Return what tells how a schema validates data, without the schemas in it"""
    settings = {key: value for key, value in schema.items() if key not in _IGNORED_SCHEMA_KEYS | _INNER_SCHEMA_KEYS}
    return {**settings, "config": _get_config(schema)} if "config" in schema else settings


def _get_config(schema: _Schema) -> dict[str, Any]:
    return {key: value for key, value in schema.get("config", {}).items() if key != "title"}


def _get_key(field: _Field, data: dict[str, Any]) -> Union[str, None]:
    """Return the key that pydantic reads the field from"""
    return next((key for key in field.keys if key in data), None)


def _iter_items(container: Any) -> Any:
    return container.items() if isinstance(container, dict) else enumerate(container)


def _get_function_values(function: FunctionType) -> tuple[Any, ...]:
    """Return the values that make a function different from other functions with the same code"""
    cells = [cell for cell in function.__closure__ or () if cell != CellType()]
    return function.__defaults__, function.__kwdefaults__, function.__dict__, *(cell.cell_contents for cell in cells)


def _get_original(value: Any) -> Any:
    """Return the same object for the copies of a model in all versions"""
    return _get_original_model(value) if isinstance(value, type) else value


def _are_same(to_compare: list[tuple[Any, Any]]) -> bool:
    """Whether the settings of validation are the same, although each version can have its own copies of them"""
    # By the ids of the values, which must stay alive
    seen: dict[tuple[int, int], tuple[Any, Any]] = {}
    while to_compare:
        pair = value, other = to_compare.pop()
        if value is other or (id(value), id(other)) in seen:
            continue
        seen[id(value), id(other)] = pair
        if isinstance(value, dict) and isinstance(other, dict):
            if value.keys() != other.keys():
                return False
            to_compare += [(item, other[key]) for key, item in value.items()]
        elif isinstance(value, (list, tuple)) and isinstance(other, (list, tuple)):
            if len(value) != len(other):
                return False
            to_compare += zip(value, other, strict=False)
        elif isinstance(value, MethodType) and isinstance(other, MethodType):
            to_compare += [(value.__func__, other.__func__), (value.__self__, other.__self__)]
        # Pydantic makes a new function for each field of some types, e.g. of `HttpUrl`
        elif isinstance(value, FunctionType) and value.__code__ is getattr(other, "__code__", None):
            to_compare.append((_get_function_values(value), _get_function_values(other)))
        # Pydantic makes them for constraints that come after a validator
        elif isinstance(value, partial) and isinstance(other, partial):
            to_compare += [(value.func, other.func), (value.args, other.args), (value.keywords, other.keywords)]
        elif isinstance(value, Enum) and isinstance(other, Enum) and value.name == other.name:
            to_compare += [(type(value), type(other)), (value.value, other.value)]
        elif _get_original(value) is not _get_original(other):
            state, other_state = _get_state(value), _get_state(other)
            # Equal objects can have different states, e.g. with `dataclasses.field(compare=False)`
            if state is not None and other_state is not None:
                to_compare.append((state, other_state))
            elif not _are_equal(value, other):
                return False
    return True


def _get_state(value: Any) -> Any:
    """Return all that makes the object different from others of its class, or None if we can't tell"""
    cls: Any = type(value)
    default: Any = object
    if (
        isinstance(value, type)
        or cls.__reduce__ is not default.__reduce__
        or cls.__reduce_ex__ is not default.__reduce_ex__
        # Python 3.10 and older don't have a default one
        or getattr(cls, "__getstate__", None) is not getattr(default, "__getstate__", None)
        # Numbers, strings, and tuples have it. They are their own state
        or hasattr(cls, "__getnewargs__")
        or hasattr(cls, "__getnewargs_ex__")
    ):
        return None
    try:
        # It fails if the object has something that Python code doesn't see
        return object.__reduce_ex__(value, 2)[1:]
    except TypeError:
        return None


def _are_equal(value: Any, other_value: Any) -> bool:
    try:
        return type(value) is type(other_value) and bool(value == other_value)
    except Exception:  # noqa: BLE001 # The types of users can fail in any way
        return False


def _iter_pairs(pairs: _SchemaPairs) -> Iterator[_SchemaPair]:
    return (pair for pairs_of_schema in pairs.values() for pair in pairs_of_schema.values())


def _add_pair(pairs: _SchemaPairs, pair: _SchemaPair) -> None:
    schema, head_schema, is_validated_the_same = pair
    pairs.setdefault(id(schema), {})[id(head_schema), is_validated_the_same] = pair


def _copy_containers(changed: list[_Container]) -> None:
    """Copy these containers and all around them, with the values that the client has sent. The body stays as it is"""
    copied: list[_Container] = []
    while changed:
        container = changed.pop()
        if container.copy is None:
            container.copy = copy.copy(container.data)
            copied.append(container)
            changed.extend(outer for outer, _ in container.places)
    for container in copied:
        for key, value in container.sent_values.items():
            container.copy[key] = value
        for outer, key in container.places:
            outer.copy[key] = container.copy


def _hide_client_values(error: dict[str, Any], body: Any) -> dict[str, Any]:
    value = body
    for key in error["loc"][1:]:
        # It also has keys that aren't in the data, e.g. of missing fields and members of unions
        if key in (value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ()):
            value = value[key]
    error = {**error, "input": value}
    if not _is_error_from_pydantic(error):
        error.pop("ctx", None)
        error["msg"] = "This message can have values that a serializer hides, so Cadwyn leaves it out"
    return error


def _is_error_from_pydantic(error: dict[str, Any]) -> bool:
    """Whether pydantic has made the message. The ones of validators can have what the client has sent"""
    context = error.get("ctx", {})
    # These have what a parser or validator says about the value, or a part of the value
    if "error" in context or "tag" in context:
        return False
    try:
        # Validators can also raise custom errors with the types of pydantic
        known_error = PydanticKnownError(error["type"], context or None)
    except (KeyError, TypeError):
        return False
    return known_error.message() == error["msg"] and all(
        f"{{{key}}}" in known_error.message_template for key in context
    )
