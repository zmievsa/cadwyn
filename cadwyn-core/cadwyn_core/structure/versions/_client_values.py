"""Finds the values of a request body that the serializers of its models have changed.

Cadwyn dumps the validated body of the client's version for the migrations and validates the migrated dump with the
latest models. So a serializer that masks a value, e.g. a password, would replace what the client has sent. The
migrations still get the value of the serializer, because users have written them against it, but the latest models
get what the client has sent.

We only do that where a field of the latest models validates the value exactly like the field of the client's version
that has accepted it. Anything else keeps the value of the serializer, e.g. because it is the format that the latest
version needs.
"""

import dataclasses
import functools
from collections.abc import (
    Iterator,
)
from enum import Enum
from types import CellType, FunctionType, MethodType
from typing import (
    Any,
    NamedTuple,
    Union,
    cast,
)

from pydantic import AliasPath, BaseModel, RootModel
from pydantic._internal._validators import forbid_inf_nan_check
from pydantic_core import PydanticKnownError, PydanticUndefined
from typing_extensions import override

from ._core_schema import (
    _ANY_SCHEMA,
    _CHILD_SCHEMA_KEYS,
    _KEYS_OF_SCHEMAS,
    _SCALAR_TYPES,
    _TYPES_WITH_FIELDS,
    _CoreSchema,
    _get_dumped_key,
    _get_extras_schema,
    _get_fields_schema,
    _get_head_model,
    _get_item_schema,
    _get_referred_schema,
    _get_schemas_of_same_value,
    _is_custom_serialization,
    _is_serializer_of_pydantic,
    _iter_fields,
    _iter_nested_schemas,
    _iter_schemas_of_value,
    _normalize_validation_alias,
    _overrides_dumping,
)
from ._migrations import _dump_request_body
from ._replacements import _KEPT, _copy_containers, _is_container, _is_equal, _Node, _Replacements, _ValuePlace

_CAN_DUMP_CHANGE_VALUES = "__cadwyn_can_dump_change_values__"
_FIELDS = "__cadwyn_fields_with_serializers__"
_TYPES_OF_VALIDATORS_BEFORE = frozenset(("function-before", "function-wrap", "function-plain", "chain", "json"))
_ORIGINAL = "__cadwyn_original_model__"
_TYPES_WITHOUT_ITEMS = frozenset(key for key, children in _CHILD_SCHEMA_KEYS.items() if not children) - {"any"}
# The settings of a model that don't change how it validates the values of its fields. All others can.
_SETTINGS_WITHOUT_VALIDATION = frozenset(
    (
        *("title", "extra_fields_behavior", "validate_by_alias", "validate_by_name", "populate_by_name"),
        *("loc_by_alias", "from_attributes", "frozen", "hide_input_in_errors", "validation_error_cause"),
        *("cache_strings", "validate_default", "serialize_by_alias", "polymorphic_serialization"),
        *("ser_json_timedelta", "ser_json_temporal", "ser_json_bytes", "ser_json_inf_nan"),
    )
)
_DIFFERENT_CONFIGS: dict[str, Any] = {"cadwyn_has_different_configs": True}
# The schemas whose child validates the same value, so that what they check later also holds for what the child returns
_TYPES_AROUND_VALUE = frozenset(("function-before", "function-after", "function-wrap", "nullable", "default", "chain"))
# What a schema has that doesn't change how it validates a value. `missing` is the `_missing_` of an enum: the copies of
# the enum wrap it, and we compare the enums themselves. Newer versions of Pydantic don't have it there.
_KEYS_WITHOUT_VALIDATION = frozenset(("metadata", "serialization", "ref", "model_name", "missing"))


@dataclasses.dataclass(frozen=True)
class _ClientValue:
    """What the client has sent for a value in the dump, and what its version has validated it with"""

    value: Any
    schema: _CoreSchema
    # The settings of the model that the value is in
    config: dict[str, Any]
    # Whether a validator can have chosen the default of the field instead of the value
    is_default: bool


class _Item(NamedTuple):
    """A value in the dump, next to what it's made from"""

    key: Any
    dump: Any
    # What the client's version has validated
    value: Any
    # What the client has sent, or a marker if we don't know
    sent: Any
    schema: _CoreSchema
    config: dict[str, Any]
    # Whether validators can have changed what the client has sent before the ones of this value got it
    is_validated_before: bool
    # Whether a serializer of a value around it has made the dump, so that the values in it can be at other places
    is_rebuilt: bool = False


class _Field(NamedTuple):
    """A field of a model whose value can change in the dump"""

    name: str
    dumped_key: str
    paths: tuple[AliasPath, ...]
    schema: _CoreSchema
    config: dict[str, Any]
    is_validated_before: bool
    is_rebuilt: bool
    # Whether the client can also send the field under the key that it has in the dump
    is_read_from_dumped_key: bool = True


class _LatestPlace(_ValuePlace):
    """A place in the migrated body that the latest models validate"""

    def __init__(
        self,
        schemas: list[_CoreSchema],
        places: Union[dict[frozenset[int], _ValuePlace], None] = None,
        configs: Union[dict[int, dict[str, Any]], None] = None,
    ) -> None:
        # The settings of the models that the schemas of the values are in, by the ids of these schemas
        self._configs = {} if configs is None else configs
        self._results: dict[tuple[int, bool, bool], bool] = {}
        super().__init__(schemas, places)

    @override
    def _index_fields(self, schema: _CoreSchema) -> list[Any]:
        config = _get_validation_config(schema)
        for field_schema in (
            *(field_schema for _, _, field_schema in _iter_fields(schema)),
            _get_extras_schema(schema),
        ):
            if field_schema is not None:
                self._configs[id(field_schema)] = config
        return super()._index_fields(schema)

    @override
    def _make_place(self, schemas: list[_CoreSchema]) -> _ValuePlace:
        # The items of a list or dict have the settings of the model that it's in
        configs = [self._configs.get(id(schema), {}) for schema in self.outer_schemas]
        config = configs[0] if all(config == configs[0] for config in configs) else _DIFFERENT_CONFIGS
        for schema in schemas:
            self._configs.setdefault(id(schema), config)
        return type(self)(schemas, self._places, self._configs)

    @override
    def get_value(self, change: _ClientValue) -> Any:
        """Return what the client has sent if the latest models validate it here in the same way as its version"""
        key = id(change.schema), change.value is None, change.is_default
        if key not in self._results:
            without_wrappers = functools.partial(
                _without_wrappers, is_none=change.value is None, is_default=change.is_default
            )
            self._results[key] = bool(self.outer_schemas) and all(
                # `Any` takes every value as it is
                (outer_schema["type"] == "any" or change.config == self._configs.get(id(outer_schema), {}))
                and _is_same_validation(without_wrappers(change.schema), without_wrappers(outer_schema), {})
                for outer_schema in self.outer_schemas
            )
        return change.value if self._results[key] else _KEPT


def _dump_client_body(body: BaseModel, sent_body: Any, *, finds_dumped_keys: bool = False) -> tuple[Any, _Replacements]:
    """Return the dump of the body, and the values of the client to put into it after the migrations.

    `sent_body` is the body as the client has sent it, before any validator could change it. With `finds_dumped_keys`,
    the latest models also read every field from the key that it has in the dump.
    """
    dump = _dump_request_body(body)
    node = _Node()
    if _can_dump_change_values(type(body)):
        schema = cast("_CoreSchema", body.__pydantic_core_schema__)
        _ClientValueFinder(finds_dumped_keys=finds_dumped_keys).add(
            node, _Item(0, dump, body, sent_body, schema, {}, is_validated_before=False)
        )
    return dump, _Replacements(node, only_by_identity=True)


def _hide_client_values(errors: list[Any], body: Any, path_of_body: tuple[str, ...]) -> list[Any]:
    """Return the errors of the latest models with the values of the dumped body instead of the ones of the client"""
    new_errors: list[Any] = []
    for error in errors:
        new_error = dict(error)
        if error["loc"][: len(path_of_body)] == path_of_body:
            value = body
            for key in error["loc"][len(path_of_body) :]:
                # It also has keys that aren't in the data, e.g. of missing fields and members of unions
                if key in (value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ()):
                    value = value[key]
            new_error["input"] = value
            if not _is_error_of_pydantic(error):
                new_error.pop("ctx", None)
                new_error["msg"] = "This message can have values that a serializer hides, so Cadwyn leaves it out"
        new_errors.append(new_error)
    return new_errors


def _is_error_of_pydantic(error: Any) -> bool:
    """Whether Pydantic has written the message. Validators can write any values into theirs, under any type"""
    context = error.get("ctx", {})
    if error["type"] in ("value_error", "assertion_error") or "error" in context or "tag" in context:
        return False
    try:
        known_error = PydanticKnownError(error["type"], context or None)
        # It keeps every key of the context, even those that no message of Pydantic has
        has_known_context = all(f"{{{key}}}" in known_error.message_template for key in context)
        return has_known_context and known_error.message() == error["msg"]
    except (KeyError, TypeError):
        # Pydantic has no such type, or it has another context
        return False


def _copy_sent_body(body: Any, model: type[BaseModel]) -> Any:
    """Return the body as it is before the model validates it, because validators can change it in place"""
    return _copy_containers(body) if _can_dump_change_values(model) else PydanticUndefined


def _can_dump_change_values(model: type[BaseModel]) -> bool:
    can_change = model.__dict__.get(_CAN_DUMP_CHANGE_VALUES)
    if can_change is None:
        can_change = _has_serializers(cast("_CoreSchema", model.__pydantic_core_schema__))
        setattr(model, _CAN_DUMP_CHANGE_VALUES, can_change)
    return can_change


class _ClientValueFinder:
    """Finds the values that the client has sent for the ones that serializers have changed in the dump.

    We only look for them where the dump, the validated value, and the sent one have the same items. A serializer of a
    list or dict can also move the items, e.g. sort them, and we can't tell which of them are the same. So we only
    replace such a value as a whole. Otherwise, the password of one user could end up at another one.
    """

    def __init__(self, *, finds_dumped_keys: bool) -> None:
        super().__init__()
        self._finds_dumped_keys = finds_dumped_keys
        # The results of `_has_validators_before` with the schemas, by the ids of these
        self._validators_before: dict[int, tuple[_CoreSchema, bool]] = {}
        # The same for `_has_serializer_around`, and for whether there is one around any value with items
        self._serializers_around: dict[int, tuple[_CoreSchema, bool]] = {}
        self._serializers_of_items: dict[int, tuple[_CoreSchema, bool]] = {}

    def add(self, node: _Node, item: "_Item") -> None:
        items = self._iter_items(item)
        if items is not None:
            nested_node = _Node()
            for nested_item in items:
                self.add(nested_node, nested_item)
            node.add_node(item.key, nested_node)
        # We can't look into lazy values without taking their items
        elif (
            item.sent is not PydanticUndefined
            and not isinstance(item.value, Iterator)
            and not _is_same(item.dump, item.value)
            and (not item.is_validated_before or _is_same(item.sent, item.value))
        ):
            sent = _with_dumped_keys(item.sent, item.schema) if self._finds_dumped_keys else item.sent
            if sent is not PydanticUndefined:
                is_default = _can_be_default(item.value, item.schema)
                node.changes[item.key] = _ClientValue(sent, item.schema, item.config, is_default)

    def _iter_items(self, item: "_Item") -> Union[Iterator["_Item"], None]:
        """Yield the items in the value, or return None if it has none"""
        value, dump, schema, config = item.value, item.dump, item.schema, item.config
        if type(value) in _SCALAR_TYPES or item.is_rebuilt:
            return None
        is_validated_before = item.is_validated_before or self._has_validators_before(schema)
        is_rebuilt = self._has_serializer_around(schema)
        if isinstance(value, RootModel):
            value, schema = value.root, cast("_CoreSchema", type(value).__pydantic_core_schema__)
            is_validated_before = is_validated_before or self._has_validators_before(schema)
            is_rebuilt = is_rebuilt or self._has_serializer_around(schema)
        if isinstance(value, BaseModel):
            sent_fields = item.sent if isinstance(item.sent, dict) else {}
            return (
                _iter_changed_fields(
                    value,
                    dump,
                    sent_fields,
                    is_validated_before,
                    is_rebuilt,
                    finds_dumped_keys=self._finds_dumped_keys,
                )
                if isinstance(dump, dict)
                else None
            )
        is_same_type = isinstance(dump, dict) if isinstance(value, dict) else type(dump) is type(value)
        if is_rebuilt or not _is_container(value) or not is_same_type or len(dump) != len(value):
            return None
        schemas = list(_iter_schemas_of_value(schema))
        if len(schemas) != 1:
            # Any member of a union can have validated the value, so we don't know the schemas of its items
            is_rebuilt = self._has_serializer_of_items(schema)
            schema = _ANY_SCHEMA
        else:
            schema = schemas[0]
        # Validation can change the keys of a dict, but it keeps their order
        sent: Any = item.sent.values() if isinstance(item.sent, dict) else item.sent
        if not isinstance(item.sent, dict if isinstance(value, dict) else list) or len(sent) != len(value):
            sent = [PydanticUndefined] * len(value)
        if isinstance(value, dict):
            item_schema = schema.get("values_schema", _ANY_SCHEMA)
            return (
                _Item(*items, item_schema, config, is_validated_before, is_rebuilt)
                for items in zip(dump, dump.values(), value.values(), sent, strict=True)
            )
        return (
            _Item(*items, _get_item_schema(schema, items[0]) or _ANY_SCHEMA, config, is_validated_before, is_rebuilt)
            for items in zip(range(len(dump)), dump, value, sent, strict=True)
        )

    def _has_validators_before(self, schema: _CoreSchema) -> bool:
        if id(schema) not in self._validators_before:
            self._validators_before[id(schema)] = schema, _has_validators_before(schema)
        return self._validators_before[id(schema)][1]

    def _has_serializer_around(self, schema: _CoreSchema) -> bool:
        if id(schema) not in self._serializers_around:
            self._serializers_around[id(schema)] = schema, _has_serializer_around(schema)
        return self._serializers_around[id(schema)][1]

    def _has_serializer_of_items(self, schema: _CoreSchema) -> bool:
        if id(schema) not in self._serializers_of_items:
            self._serializers_of_items[id(schema)] = (
                schema,
                any(
                    self._has_serializer_around(nested)
                    and any(value["type"] not in _TYPES_WITHOUT_ITEMS for value in _iter_schemas_of_value(nested))
                    for nested in _iter_nested_schemas([schema])
                ),
            )
        return self._serializers_of_items[id(schema)][1]


def _iter_changed_fields(
    model: BaseModel,
    dump: dict[Any, Any],
    sent: dict[Any, Any],
    is_validated_before: bool,
    is_rebuilt: bool,
    *,
    finds_dumped_keys: bool,
) -> Iterator["_Item"]:
    fields = type(model).__dict__.get(_FIELDS)
    if fields is None:
        fields = _find_fields_with_serializers(type(model))
        setattr(type(model), _FIELDS, fields)
    # We don't use `getattr`, because a model can override it
    values = model.__dict__
    for field in fields:
        # A validator can take a key that the client can't use for the format of the serializer
        is_read = field.is_read_from_dumped_key or (finds_dumped_keys and not field.is_validated_before)
        if (
            is_read
            and field.name in model.model_fields_set
            and field.name in values
            and field.dumped_key in dump
            and dump[field.dumped_key] is not values[field.name]
        ):
            # Pydantic takes the value of the first path that the client has sent
            sent_values = (path.search_dict_for_path(sent) for path in field.paths)
            sent_value = next((value for value in sent_values if value is not PydanticUndefined), PydanticUndefined)
            yield _Item(
                field.dumped_key,
                dump[field.dumped_key],
                values[field.name],
                sent_value,
                field.schema,
                field.config,
                is_validated_before or field.is_validated_before,
                is_rebuilt or field.is_rebuilt,
            )


def _with_dumped_keys(sent: Any, schema: _CoreSchema) -> Any:
    """Return what the client has sent with each field under the key that the dump has it under, like the other fields.

    The latest models look for the keys of the dump, so the client's ones could set other fields. Return a marker if we
    can't tell which keys the fields have.
    """
    nested_schemas = list(_iter_nested_schemas([schema]))
    if not any(map(_has_fields_with_other_dumped_keys, nested_schemas)):
        return sent
    if type(sent) not in (dict, list):
        # A string can be the JSON of anything
        return PydanticUndefined if any(nested["type"] == "json" for nested in nested_schemas) else sent
    schemas = [inner for inner in _iter_schemas_of_value(schema) if inner["type"] not in _TYPES_WITHOUT_ITEMS]
    if len(schemas) != 1 or _has_validators_before(schema):
        return PydanticUndefined
    [schema] = schemas
    if isinstance(sent, dict) and schema["type"] not in (*_TYPES_WITH_FIELDS, "dict"):
        return PydanticUndefined  # pragma: no cover # No type with such fields that we know of takes a dict otherwise
    if isinstance(sent, list):
        items = [_with_dumped_keys(item, _get_item_schema(schema, i) or _ANY_SCHEMA) for i, item in enumerate(sent)]
        return PydanticUndefined if PydanticUndefined in items else items
    if schema["type"] in _TYPES_WITH_FIELDS:
        return _with_dumped_keys_of_fields(sent, schema)
    values = {key: _with_dumped_keys(value, schema.get("values_schema", _ANY_SCHEMA)) for key, value in sent.items()}
    return PydanticUndefined if PydanticUndefined in values.values() else values


def _with_dumped_keys_of_fields(sent: dict[Any, Any], schema: _CoreSchema) -> Any:
    dumped_keys = _get_dumped_keys(schema)
    if len(set(dumped_keys.values())) != len(dumped_keys) or None in dumped_keys.values():
        return PydanticUndefined
    values: dict[Any, Any] = {}
    keys_of_fields: set[Any] = set(dumped_keys.values())
    for name, path, field_schema in _iter_fields(schema):
        keys_of_fields.add(path[0])
        value = AliasPath(*cast("tuple[str, ...]", path)).search_dict_for_path(sent)
        # Pydantic takes the value of the first path that the client has sent
        if value is not PydanticUndefined and dumped_keys[name] not in values:
            values[dumped_keys[name]] = _with_dumped_keys(value, field_schema)
    if _get_extras_schema(schema) is not None:
        values.update((key, value) for key, value in sent.items() if key not in keys_of_fields)
    return PydanticUndefined if PydanticUndefined in values.values() else values


def _has_fields_with_other_dumped_keys(schema: _CoreSchema) -> bool:
    """Whether the schema has fields that the latest models also have to look for under the keys of the dump"""
    if schema["type"] not in _TYPES_WITH_FIELDS or schema.get("root_model"):
        return False
    by_alias = schema.get("config", {}).get("validate_by_alias", True)
    dumped_keys = _get_dumped_keys(schema)
    # A field that is also read by its name still needs the key, because the name can be a key of another field
    return any(
        [dumped_keys[name]] not in cast("list[Any]", _normalize_validation_alias(alias if by_alias and alias else name))
        for name, field in _iter_raw_fields(schema)
        for alias in [field.get("validation_alias")]
    )


def _get_dumped_keys(schema: _CoreSchema) -> dict[str, Union[str, None]]:
    """Return the keys that the dump has the fields of the type under, or None for the ones that it doesn't have"""
    return {
        name: None if field.get("serialization_exclude") else field.get("serialization_alias", name)
        for name, field in _iter_raw_fields(schema)
    }


def _iter_raw_fields(schema: _CoreSchema) -> Iterator[tuple[str, dict[str, Any]]]:
    fields: Any = _get_fields_schema(schema)["fields"]
    yield from fields.items() if isinstance(fields, dict) else ((field["name"], field) for field in fields)


def _find_fields_with_serializers(model: type[BaseModel]) -> tuple["_Field", ...]:
    """Return the fields whose values can change in the dump"""
    schema = cast("_CoreSchema", model.__pydantic_core_schema__)
    # The dump that the latest models get doesn't tell what the validators of the client's version have done
    has_validators_of_head = (
        model.__pydantic_decorators__.model_validators.keys()
        == _get_head_model(model).__pydantic_decorators__.model_validators.keys()
    )
    fields: dict[str, _Field] = {}
    for class_schema in _iter_schemas_of_value(schema):
        has_own_serializer = _overrides_dumping(model) or _is_serializer_of_user(class_schema.get("serialization"))
        for name, path, field_schema in _iter_fields(class_schema):
            if name in model.model_fields and (has_own_serializer or _has_serializers(field_schema)):
                key = _get_dumped_key(name, model.model_fields[name])
                is_validated_before = not has_validators_of_head or _has_validators_before(schema)
                config = _get_validation_config(class_schema)
                new_field = _Field(name, key, (), field_schema, config, is_validated_before, has_own_serializer)
                field = fields.get(name, new_field)
                fields[name] = field._replace(paths=(*field.paths, AliasPath(*cast("tuple[str, ...]", path))))
    return tuple(
        field._replace(is_read_from_dumped_key=AliasPath(field.dumped_key) in field.paths) for field in fields.values()
    )


def _has_serializer_around(schema: _CoreSchema, seen: Union[set[int], None] = None) -> bool:
    """Whether a serializer makes the dump of the whole value, not only of the values in it"""
    schema = _get_referred_schema(schema)
    seen = set() if seen is None else seen
    # Root models and types can refer to themselves, and to the same type many times
    if id(schema) in seen:
        return False
    seen.add(id(schema))
    serialization = schema.get("serialization", {})
    return (str(serialization.get("type")).startswith("function-") and _is_serializer_of_user(serialization)) or any(
        _has_serializer_around(child, seen) for child in _get_schemas_of_same_value(schema)
    )


def _is_serializer_of_user(serialization: Any) -> bool:
    return _is_custom_serialization(serialization) and not _is_serializer_of_pydantic(serialization)


def _has_serializers(schema: _CoreSchema) -> bool:
    return any(
        _is_serializer_of_user(nested.get("serialization"))
        or (nested["type"] == "model" and _overrides_dumping(nested["cls"]))
        for nested in _iter_nested_schemas([schema])
    )


def _has_validators_before(schema: _CoreSchema, seen: Union[set[int], None] = None) -> bool:
    """Whether validators can change what the client has sent before the fields or the items of the value read it"""
    schema = _get_referred_schema(schema)
    seen = set() if seen is None else seen
    while schema["type"] not in _TYPES_OF_VALIDATORS_BEFORE:
        # Root models and types can refer to themselves
        if id(schema) in seen:
            return False
        seen.add(id(schema))
        if "schema" not in schema:
            # The models in a union have validators of their own
            choices = schema.get("choices", ())
            return any(
                _has_validators_before(choice, seen)
                for choice in (choices.values() if isinstance(choices, dict) else choices)
                for choice in [_get_referred_schema(choice[0] if isinstance(choice, tuple) else choice)]
                if choice["type"] != "model"
            )
        schema = _get_referred_schema(schema["schema"])
    return True


def _get_validation_config(schema: _CoreSchema) -> dict[str, Any]:
    """Return the settings that change how the model validates the values of its fields"""
    config = schema.get("config") or {}
    return {name: setting for name, setting in config.items() if name not in _SETTINGS_WITHOUT_VALIDATION}


def _can_be_default(value: Any, schema: _CoreSchema) -> bool:
    """Whether the value can be the default of the schema. Validators can raise `PydanticUseDefault` to take it"""
    schema = _get_referred_schema(schema)
    return schema["type"] == "default" and ("default" not in schema or _is_same(value, schema["default"]))


def _without_wrappers(schema: _CoreSchema, *, is_none: bool, is_default: bool) -> _CoreSchema:
    """Return the schema that validates the value if the client has sent it, and if it's not None or the default"""
    schema = _get_referred_schema(schema)
    while (schema["type"] == "default" and not is_default) or (schema["type"] == "nullable" and not is_none):
        schema = _get_referred_schema(schema["schema"])
    return schema


def _is_same_validation(
    schema: Any,
    other: Any,
    seen: dict[tuple[Any, ...], tuple[Any, Any]],
    *,
    is_schema: bool = True,
    constraints: Union[dict[str, Any], None] = None,
) -> bool:
    """Whether the core schema of a version, or a part of it, validates every value in the same way as the latest one.

    `seen` has the objects of its keys, too, because Python uses the ids of deleted ones again. Without `is_schema`,
    it's data that can look like a schema, e.g. of a validator. `constraints` are the ones that the value has to meet
    after the schemas have validated it.
    """
    schema, other = _unwrap_default_factory(schema), _unwrap_default_factory(other)
    constraints = constraints or {}
    key = id(schema), id(other), is_schema, *constraints
    if schema is other or key in seen:
        return True
    seen[key] = schema, other
    if type(schema) is type(other) is dict:
        # The keys of other dicts can be anything, e.g. the names of the fields whose schemas they have
        if is_schema and isinstance(schema.get("type"), str) and isinstance(other.get("type"), str):
            return _is_same_schema(schema, other, seen, constraints)
        return schema.keys() == other.keys() and all(
            _is_same_validation(value, other[key], seen, is_schema=is_schema) for key, value in schema.items()
        )
    if type(schema) is type(other) and isinstance(schema, list | tuple):
        return len(schema) == len(other) and all(
            # Only the first step of a chain comes before its constraints
            _is_same_validation(item, other_item, seen, is_schema=is_schema, constraints=constraints if not i else None)
            for i, (item, other_item) in enumerate(zip(schema, other, strict=True))
        )
    if isinstance(schema, type) and isinstance(other, type):
        # The models of a version are copies of the latest ones
        return getattr(schema, _ORIGINAL, schema) is getattr(other, _ORIGINAL, other)
    parts, other_parts = _get_parts(schema), _get_parts(other)
    # Objects can be equal although they do something else
    if parts is None or other_parts is None:
        return _is_same(schema, other)
    return _is_same_validation(parts, other_parts, seen, is_schema=False)


def _is_same_schema(
    schema: _CoreSchema, other: _CoreSchema, seen: dict[tuple[Any, ...], tuple[Any, Any]], constraints: dict[str, Any]
) -> bool:
    """`_is_same_validation` for two core schemas.

    If a constraint comes after a validator, e.g. in `Annotated[str, AfterValidator(check), Field(max_length=9)]`, the
    field of every version also has it before the validator. So the version can have constraints that the latest schema
    doesn't have there, if the value has to meet the same ones later.
    """
    if "schema_ref" in schema and "schema_ref" in other:
        schema, other = _get_referred_schema(schema), _get_referred_schema(other)
    later = _get_constraints(other)
    repeated = _get_constraints(schema)
    if repeated and repeated != later and schema["type"] == "function-after" and _has_all(constraints, repeated):
        return _is_same_validation(schema["schema"], other, seen, constraints=constraints)
    schema, other = _without_keys_for_others(schema), _without_keys_for_others(other)
    schema = {k: value for k, value in schema.items() if k in other or not _has_all(constraints, {k: value})}
    later = {**constraints, **later}
    keys_of_same_value = ("schema", "steps") if schema["type"] in _TYPES_AROUND_VALUE else ()
    return schema.keys() == other.keys() and all(
        _is_same_validation(
            value,
            other[key],
            seen,
            is_schema=key in _KEYS_OF_SCHEMAS,
            constraints=later if key in keys_of_same_value else None,
        )
        for key, value in schema.items()
    )


def _get_constraints(schema: _CoreSchema) -> dict[str, Any]:
    """Return the constraints that the schema checks after the one in it, without those that can change the value"""
    if schema["type"] == "chain":
        patterns = [step["schema"]["pattern"] for step in schema["steps"][1:] if "pattern" in step.get("schema", ())]
        return {"pattern": patterns[0]} if patterns else {}
    function = schema["function"]["function"] if schema["type"] == "function-after" else None
    if function is forbid_inf_nan_check:
        return {"allow_inf_nan": False}
    if isinstance(function, functools.partial) and function.func.__module__ == forbid_inf_nan_check.__module__:
        return function.keywords
    return {}


def _has_all(constraints: dict[str, Any], others: dict[str, Any]) -> bool:
    return all(name in constraints and _is_same(constraints[name], value) for name, value in others.items())


def _without_keys_for_others(schema: _CoreSchema) -> _CoreSchema:
    """Return the schema without what doesn't change how it validates a value, e.g. the name of a model in errors"""
    return {
        key: {name: setting for name, setting in value.items() if name != "title"} if key == "config" else value
        for key, value in schema.items()
        if key not in _KEYS_WITHOUT_VALIDATION
    }


def _unwrap_default_factory(factory: object) -> Any:
    # Copies of models wrap the default factories of the head's models. `schema_generation` imports this module.
    from cadwyn_core.schema_generation._callables import _CallableWrapper

    return factory._original_callable if isinstance(factory, _CallableWrapper) else factory


def _get_parts(value: Any) -> Union[list[Any], None]:
    """Return everything that makes the value do what it does, or None if it's only the same if it's equal"""
    if isinstance(value, Enum):
        # The enums of a version are copies of the latest ones if any version changes them
        return [type(value), value.name, value.value]
    if isinstance(value, MethodType):
        # Validators of a class are bound to the model, and other ones can be bound to an object
        owner = value.__self__
        return [value.__func__, (None if isinstance(owner, type) else _get_state(owner)) or owner]
    if isinstance(value, FunctionType):
        # Types can make a function for each schema, e.g. the ones of URLs do
        cells = value.__closure__ or ()
        # A cell is empty if its variable has no value yet
        values = [cell.cell_contents if cell != CellType() else cell for cell in cells]
        # Functions of different modules can have equal code
        return [id(value.__code__), value.__defaults__, value.__kwdefaults__, values, value.__dict__]
    if isinstance(value, functools.partial):
        # Pydantic makes them for constraints that come after a validator
        return [value.func, value.args, list(value.keywords.items())]
    state = _get_state(value)
    # Validators can compare an object that has nothing in it by its identity, e.g. a marker for missing values
    return state if state is not None and (callable(value) or any(state[1:])) else None


def _get_state(value: Any) -> Union[list[Any], None]:
    """Return the class of the object and all that it has, or None if we can't tell.

    Versions have copies of validators that are objects, e.g. `AfterValidator(MinLength(3))`. Python refuses to return
    the state of objects that have more than it can see, e.g. of the ones that are written in C.
    """
    cls = type(value)
    if hasattr(cls, "__getnewargs__") or any(
        getattr(cls, name) is not getattr(object, name) for name in ("__reduce_ex__", "__reduce__", "__getstate__")
    ):
        return None
    try:
        _, _, attributes, items, pairs = value.__reduce_ex__(2)
    except TypeError:
        return None
    return [cls, attributes, list(items or ()), list(pairs or ())]


def _is_same(value: Any, other: Any) -> bool:
    # Values of different types can be equal, e.g. 1 and True
    return value is other or (type(value) is type(other) and _is_equal(value, other))
