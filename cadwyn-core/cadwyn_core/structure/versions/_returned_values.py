"""Finds the values that a response must not have, though the migrations get them.

Cadwyn dumps the models that the endpoint has returned for the migrations and validates the migrated dumps with the
response model of the client's version. So that response model gets data instead of the objects that it gets in
FastAPI, and two things of the objects would be lost:

* Their serializers for JSON. Where the response has no model, e.g. in an `Any` field, FastAPI dumps the objects as JSON
  themselves, but the dumps for the migrations are python ones. So a serializer that hides a value in JSON only, i.e.
  `when_used="json"`, wouldn't run.
* Their classes. An object of a subclass of the response model has more fields, which FastAPI leaves out. But in data,
  they look like the extra keys that a response model with `extra="allow"` takes.

The migrations still get these values, because users have written them against the dumps. We take care of the values
that the migrations have left as they are.
"""

import contextlib
import dataclasses
import functools
from collections import Counter, deque
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
)
from typing import (
    Any,
    NamedTuple,
    Union,
)

from pydantic import BaseModel, RootModel
from pydantic_core import PydanticSerializationError, to_jsonable_python
from typing_extensions import override

from ._core_schema import (
    _ANY_SCHEMA,
    _FIELDS_SCHEMA_TYPES,
    _NO_FIELDS,
    _SCALAR_TYPES,
    _UNION_SCHEMA_TYPES,
    _CoreSchema,
    _forgetting_definitions,
    _get_dumped_key,
    _get_extras_schema,
    _get_fields_schema,
    _get_head_model,
    _get_referred_schema,
    _get_validation_paths,
    _is_serialized_as_any,
    _is_serializer_of_pydantic,
    _iter_nested_schemas,
    _iter_schemas_of_value,
    _overrides_dumping,
)
from ._replacements import (
    _KEPT,
    _LEFT_OUT,
    _is_container,
    _iter_items,
    _Node,
    _Replacements,
    _ValuePlace,
)

_UNKNOWN: Any = object()
_DESCRIPTION = "__cadwyn_description_of_dumps__"
# How many more places and classes than schemas a `_ResponseSchema` remembers
_MAX_REMEMBERED = 250
# What pydantic only serializes with the functions and formats of a schema. `SerializeAsAny` and `Field(include=...)`
# work the same way in JSON and in the dump for the migrations.
_SERIALIZATIONS_WITHOUT_CHANGES = frozenset(("any", "include-exclude-sequence", "include-exclude-dict"))
# The types whose values are equal in Python and in JSON, unless a serializer changes them
_TYPES_IN_JSON = frozenset((str, int, float, bool, type(None)))
_CLASSES_OF_FIELDS = frozenset(("model", "dataclass"))
# The schemas whose values can be objects or iterators
_TYPES_OF_OBJECTS = _CLASSES_OF_FIELDS | {"any", "is-instance", "function-plain", "call", "generator"}
# What `model_dump(mode="json")` returns for the values that it can't serialize
_UNSERIALIZABLE = "<cadwyn: unserializable>"
_JSON_SETTINGS: dict[str, Any] = {"mode": "json", "by_alias": True}
_SETTINGS_OF_FALLBACK: dict[str, Any] = {"warnings": False, "fallback": lambda _: _UNSERIALIZABLE}
# The settings of a model for its JSON, and the ones of `to_jsonable_python` that they stand for. Responses without a
# model have never had these formats, so we don't take them for the work of a serializer.
_JSON_FORMATS = {
    "ser_json_inf_nan": "inf_nan_mode",
    "ser_json_timedelta": "timedelta_mode",
    "ser_json_temporal": "temporal_mode",
    "ser_json_bytes": "bytes_mode",
}


@dataclasses.dataclass(slots=True)
class _ReturnedValue:
    """A value in the dump of what the endpoint has returned"""

    # What it is in JSON, if a serializer has changed it there
    json: Any
    # Whether FastAPI only knows it as an attribute of the object, so that it isn't an extra key for a response model
    is_attribute: bool


_ATTRIBUTE = _ReturnedValue(_KEPT, is_attribute=True)


@dataclasses.dataclass(frozen=True)
class _Failure:
    """What we have instead of the JSON of a value whose serializer raises"""

    error: Exception


class _PartialJson(dict[Any, Any]):
    """The JSON of an object, but only for the keys whose values serializers can change"""


class _ResponseSchema:
    """What the client's version validates and serializes the response with"""

    def __init__(self, schema: _CoreSchema, get_newest_model: Callable[[type[BaseModel]], type[BaseModel]]) -> None:
        super().__init__()
        self._get_newest_model = get_newest_model
        self.places: dict[frozenset[int], _ValuePlace] = {}
        self._declared_keys: dict[type[Any], frozenset[Any]] = {}
        self.place = _ResponsePlace(self, [schema])
        nested_schemas = list(_iter_nested_schemas([schema]))
        # The models that take extra keys. In a union, anything that takes other keys than a model can get its data.
        self.models_with_extras = {
            _get_class_of_objects(nested["cls"])
            for nested in nested_schemas
            if nested["type"] in _CLASSES_OF_FIELDS and _get_extras_schema(nested) is not None
        }
        self.has_places_without_type = bool(self.models_with_extras) or any(
            nested["type"] == "any" for nested in nested_schemas
        )
        self._classes = {nested["cls"] for nested in nested_schemas if nested["type"] in _CLASSES_OF_FIELDS}
        self._classes_with_extras = {
            cls
            for nested in nested_schemas
            if nested["type"] in (*_CLASSES_OF_FIELDS, *_UNION_SCHEMA_TYPES)
            for place in [_ResponsePlace(self, [nested])]
            if place.takes_extras
            for cls in place.classes
        }
        self.has_places_for_extras = bool(self._classes_with_extras)
        self._keys_that_stay: dict[type, frozenset[Any]] = {}
        self._can_hide_attributes: dict[type, bool] = {}
        # Whether objects of a class have nothing to replace, except for their extra keys
        self.plain_classes: dict[type, bool] = {}
        # The classes of values that never have anything to replace
        self.classes_to_skip: set[type] = set(_SCALAR_TYPES)
        self._max_remembered = len(nested_schemas) + _MAX_REMEMBERED

    @property
    def is_full(self) -> bool:
        """Whether it has to be replaced by a new one, because it remembers too much about earlier responses.

        An endpoint can make new classes for each request, and data in unions can lead to more and more places.
        """
        return len(self.places) + len(self.plain_classes) + len(self._can_hide_attributes) > self._max_remembered

    def get_keys_that_stay(self, owner: type) -> frozenset[Any]:
        """Return the keys that no place in the response hides if they are attributes of an object of the class"""
        if owner not in self._keys_that_stay:
            classes = {cls for cls in self._classes if issubclass(owner, _get_class_of_objects(cls))}
            all_keys = map(self.get_declared_keys, classes | self._classes_with_extras)
            self._keys_that_stay[owner] = frozenset.intersection(*all_keys)
        return self._keys_that_stay[owner]

    def can_hide_attributes_of(self, value: Any) -> bool:
        """Whether the dump of the object can have keys that a place in the response hides, except for nested ones"""
        return self.can_hide_attributes_of_class(type(value)) or (
            self.has_places_for_extras
            and bool(_get_extras(value))
            and not issubclass(_describe_class(type(value)).head_model, tuple(self.models_with_extras))
        )

    def can_hide_attributes_of_class(self, cls: type) -> bool:
        if cls not in self._can_hide_attributes:
            description = _describe_class(cls)
            self._can_hide_attributes[cls] = self.has_places_for_extras and (
                dataclasses.is_dataclass(cls)
                # It can add keys
                or description.has_own_serializer
                or description.overrides_dumping
                or not description.names.keys() <= self.get_keys_that_stay(description.head_model)
            )
        return self._can_hide_attributes[cls]

    def get_declared_keys(self, cls: type[Any]) -> frozenset[Any]:
        """Return the keys that a model of the version, or its copy in the newest version, has fields for.

        A client of an older version also gets the fields that newer versions have added to a model with extra keys.
        """
        if cls not in self._declared_keys:
            keys: set[Any] = (
                {field.name for field in dataclasses.fields(cls)} if dataclasses.is_dataclass(cls) else set()
            )
            models = (cls, self._get_newest_model(_get_head_model(cls))) if issubclass(cls, BaseModel) else ()
            for model in models:
                for name, field in model.model_fields.items():
                    keys |= {_get_dumped_key(name, field), *(p[0] for p in _get_validation_paths(model, name, field))}
                keys |= {field.alias or name for name, field in model.model_computed_fields.items()}
            self._declared_keys[cls] = frozenset(keys)
        return self._declared_keys[cls]


class _ResponsePlace(_ValuePlace):
    """A place in the migrated body that the client's version validates with one of the schemas"""

    def __init__(self, response_schema: _ResponseSchema, schemas: list[_CoreSchema]) -> None:
        super().__init__(schemas, response_schema.places)
        self._response_schema = response_schema
        self._has_no_type = any(schema["type"] == "any" for schema in self._schemas)
        self.classes = [schema["cls"] for schema in self._schemas if schema["type"] in _CLASSES_OF_FIELDS]
        # Pydantic serializes the objects of subclasses with all of their fields then
        self._keeps_fields_of_subclasses = any(
            _is_serialized_as_any(schema) or schema.get("config", {}).get("polymorphic_serialization")
            for schema in self._schemas
        )
        self.takes_extras = bool(self.classes) and any(
            schema["type"] in ("any", "dict") or _get_extras_schema(schema) is not None for schema in self._schemas
        )

    @override
    def _make_place(self, schemas: list[_CoreSchema]) -> _ValuePlace:
        return _ResponsePlace(self._response_schema, schemas)

    @override
    def at(self, key: Any) -> _ValuePlace:
        return self if self._has_no_type else super().at(key)

    @override
    def get_value(self, change: _ReturnedValue) -> Any:
        if not self._has_no_type:
            return _KEPT
        if isinstance(change.json, _Failure):
            # FastAPI fails here too, and we don't know what the serializer hides
            raise change.json.error
        return change.json

    @override
    def get_item(self, key: Any, change: _ReturnedValue, owner: Union[type, None]) -> Any:
        if change.is_attribute and owner is not None and self._hides(key, owner):
            return _LEFT_OUT
        return super().get_item(key, change, owner)

    def _hides(self, key: Any, owner: type) -> bool:
        """Whether FastAPI wouldn't send this attribute of the object, because no model that the object has has it"""
        if not self.takes_extras or self._keeps_fields_of_subclasses:
            return False
        classes = [cls for cls in self.classes if issubclass(owner, _get_class_of_objects(cls))]
        if not classes:
            # E.g. `dict[str, Any]` in a union takes objects that aren't of its models
            if self._has_no_type or any(schema["type"] == "dict" for schema in self._schemas):
                return False
            classes = self.classes
        return not any(key in self._response_schema.get_declared_keys(cls) for cls in classes)


def _find_returned_values(
    content: Any,
    dump: Any,
    response_schema: _ResponseSchema,
    *,
    can_lose_type: bool = False,
    **exclude_settings: bool,
) -> _Replacements:
    """Return what to do with the values in `_prepare_response_content` of the content after the migrations.

    `can_lose_type` is for bodies that might not be validated with the schema.
    """
    if not can_lose_type and not response_schema.has_places_without_type:
        return _Replacements()
    node = _Node()
    _Collector(response_schema, exclude_settings).add(node, 0, content, dump)
    return _Replacements(node)


class _Class(NamedTuple):
    """What the core schema of a model or a dataclass tells about its objects.

    Most objects have nothing to replace, and their classes already tell us so.
    """

    head_model: type[Any]
    # The names of the fields and the computed fields by their keys in the dump
    names: dict[str, str]
    # Whether a serializer can change the JSON of the whole object
    has_own_serializer: bool
    # The keys whose JSON serializers can change
    keys_with_serializers: frozenset[str]
    # The keys whose values can be objects or iterators, or have them in them. The classes of the objects can be others
    # than the ones in the schema.
    keys_of_objects: frozenset[str]
    # Whether its own method dumps it
    overrides_dumping: bool
    # How the config tells pydantic to write the values of standard types in JSON
    json_format: dict[str, Any]


def _describe_class(cls: type[Any]) -> _Class:
    description = cls.__dict__.get(_DESCRIPTION)
    if description is None:
        with _forgetting_definitions():
            description = _make_description(cls)
        setattr(cls, _DESCRIPTION, description)
    return description


def _make_description(cls: type[Any]) -> _Class:
    config = getattr(cls, "model_config", None) or getattr(cls, "__pydantic_config__", None) or {}
    json_format = {mode: config[key] for key, mode in _JSON_FORMATS.items() if key in config}
    schema = getattr(cls, "__pydantic_core_schema__", None)
    if schema is None or issubclass(cls, RootModel):
        names = ["root"] if schema is not None else [field.name for field in dataclasses.fields(cls)]
        has_serializers = schema is not None and _has_json_serializers(schema)
        return _Class(
            _get_head_model(cls),
            dict(zip(names, names, strict=True)),
            has_serializers,
            frozenset(),
            frozenset(names),
            _overrides_dumping(cls),
            json_format,
        )
    names: dict[str, str] = {}
    keys_with_serializers: set[str] = set()
    types: dict[str, set[str]] = {}
    fields = cls.model_fields if issubclass(cls, BaseModel) else {}
    for class_schema in _iter_schemas_of_value(schema):
        fields_schema = _get_fields_schema(class_schema)
        field_schemas = fields_schema["fields"]
        for field_name, field_schema in (
            field_schemas.items() if isinstance(field_schemas, dict) else enumerate(field_schemas)
        ):
            name = field_schema.get("name", field_name)
            key = _get_dumped_key(name, fields[name]) if name in fields else name
            names[key] = name
            # Fields that aren't in the dump can refer to their owner
            if not field_schema.get("serialization_exclude"):
                types[key] = _get_types(field_schema["schema"])
                if _has_json_serializers(field_schema["schema"]):
                    keys_with_serializers.add(key)
        for computed_field in fields_schema.get("computed_fields", ()):
            key = computed_field.get("alias", computed_field["property_name"])
            names[key] = computed_field["property_name"]
            # We don't have the objects that these return
            if _get_types(computed_field["return_schema"]) & _TYPES_OF_OBJECTS or _has_json_serializers(
                computed_field["return_schema"]
            ):
                keys_with_serializers.add(key)
    return _Class(
        _get_head_model(cls),
        names,
        _has_own_json_serializer(schema),
        frozenset(keys_with_serializers),
        frozenset(key for key in types if types[key] & _TYPES_OF_OBJECTS),
        _overrides_dumping(cls),
        json_format,
    )


def _get_types(schema: Any) -> set[str]:
    """Return the types of the schemas in the schema, and the ones of its serializers that aren't functions"""
    return {
        nested["type"]
        for nested in _iter_nested_schemas([schema])
        if not (nested["type"].startswith("function-") and callable(nested["function"]))
    }


def _has_json_serializers(schema: Any) -> bool:
    return any(map(_is_json_serializer, _iter_nested_schemas([schema])))


def _is_json_serializer(schema: _CoreSchema) -> bool:
    """Whether a serializer of the schema can make other JSON than what pydantic makes of the dumped value"""
    serialization = schema.get("serialization", {})
    return serialization.get("type", "any") not in _SERIALIZATIONS_WITHOUT_CHANGES and not _is_serializer_of_pydantic(
        serialization
    )


def _has_own_json_serializer(schema: _CoreSchema) -> bool:
    """Whether the schema of the model has a serializer that isn't one of a field"""
    while not _is_json_serializer(schema):
        if schema["type"] in _FIELDS_SCHEMA_TYPES:
            return _has_json_serializers(schema.get("extras_schema", _ANY_SCHEMA))
        # A custom `__get_pydantic_core_schema__` can replace the fields
        schema = _get_referred_schema(schema.get("schema", _NO_FIELDS))
    return True


class _Collector:
    """Compares the returned objects with their dumps for the migrations and with their JSON"""

    def __init__(self, response_schema: _ResponseSchema, exclude_settings: dict[str, bool]) -> None:
        super().__init__()
        self._response_schema = response_schema
        self._exclude_settings = exclude_settings
        self._classes_to_skip = response_schema.classes_to_skip
        self._collects_attributes = response_schema.has_places_for_extras
        self._models_with_extras = tuple(response_schema.models_with_extras)
        # Whether serializers can change the JSON of the objects and containers, by their ids
        self._has_other_json: dict[int, bool] = {}
        self._comparer = _Comparer()

    def add(self, node: _Node, key: Any, content: Any, dump: Any) -> None:
        """Add what `_prepare_response_content` has made from the content"""
        if isinstance(content, dict | list):
            if self._classes_to_skip.issuperset(map(type, content.values() if isinstance(content, dict) else content)):
                return
            nested_node = _Node()
            for nested_key, item in _iter_items(content):
                if type(item) not in self._classes_to_skip:
                    self.add(nested_node, nested_key, item, dump[nested_key])
            node.add_node(key, nested_node)
        elif isinstance(content, BaseModel) and not self._is_plain(content):
            json_items = self._add_change(node, key, dump, self._dump_as_json(content, dump), {})
            if json_items is not None:
                node.add_node(key, self._compare_items(content, dump, json_items, {}))

    def _add_change(
        self, node: _Node, key: Any, dump: Any, json: Any, json_format: dict[str, Any], *, is_attribute: bool = False
    ) -> Union[dict[Any, Any], None]:
        """Compare the value in the dump with its JSON, if we have it.

        Return the JSON for its items if we have to look at them.
        """
        json_items = _PartialJson() if json is _UNKNOWN else _get_json_items(dump, json)
        json_of_moved_items = self._comparer.get_json_of_moved_items(dump, json) if json_items is not None else None
        if json_of_moved_items is not None:
            json_items = json_of_moved_items or None
        if json_of_moved_items is not None or (
            json_items is None
            and (json is _LEFT_OUT or isinstance(json, _Failure) or not _is_json_of(dump, json, json_format))
        ):
            node.changes[key] = _ReturnedValue(json, is_attribute)
        elif is_attribute:
            node.changes[key] = _ATTRIBUTE
        if not _is_container(dump):
            return None
        if self._collects_attributes and json_items is None:
            return _PartialJson()
        return json_items if self._collects_attributes or json is not _UNKNOWN else None

    def _compare_items(self, value: Any, dump: Any, json_items: dict[Any, Any], json_format: dict[str, Any]) -> _Node:
        while isinstance(value, RootModel):
            value = value.root
        node = _Node()
        # The keys of the values that we have to look at
        keys: Any = dump if isinstance(dump, dict) else range(len(dump))
        # Only objects have attributes, and only response models with extra keys hide them
        attributes: Any = ()
        # The values that the ones in the dump are made of, if we need them
        get_values: Callable[[], dict[Any, Any]] = dict
        if isinstance(dump, dict) and _is_model_or_dataclass(value):
            get_values = functools.partial(_get_values_by_key, value)
            description = _describe_class(type(value))
            json_format = description.json_format
            node.owner = description.head_model
            extras: Any = _get_extras(value)
            if self._response_schema.can_hide_attributes_of(value):
                attributes = dump.keys() - self._response_schema.get_keys_that_stay(node.owner)
                # The object can also be of a response model that takes its extra keys
                if extras and issubclass(node.owner, self._models_with_extras):
                    attributes -= extras.keys()
            if type(json_items) is _PartialJson:
                keys = json_items.keys() | attributes
                if self._collects_attributes:
                    keys |= (description.keys_of_objects | extras.keys()) & dump.keys()
        elif type(value) is type(dump) and len(value) == len(dump):
            get_values = functools.partial(dict, _iter_items(value))
        elif type(json_items) is _PartialJson:
            return node
        values: Union[dict[Any, Any], None] = None
        default = _UNKNOWN if type(json_items) is _PartialJson else _LEFT_OUT
        for key in keys:
            item = dump[key]
            json = json_items.get(key, default)
            is_attribute = key in attributes
            item_value = _UNKNOWN
            if type(item) not in _SCALAR_TYPES:
                values = get_values() if values is None else values
                item_value = values.get(key, _UNKNOWN)
                is_same = json is _UNKNOWN and self._is_plain(item_value)
            else:
                is_same = json is _UNKNOWN or (
                    type(item) is type(json) and type(item) in _TYPES_IN_JSON and item == json
                )
            if is_attribute or not is_same:
                nested_items = self._add_change(node, key, item, json, json_format, is_attribute=is_attribute)
                if nested_items is not None:
                    node.add_node(key, self._compare_items(item_value, item, nested_items, json_format))
        if isinstance(dump, dict) and type(json_items) is not _PartialJson:
            for key in json_items.keys() - dump.keys():
                node.changes[key] = _ReturnedValue(json_items[key], is_attribute=False)
        return node

    def _is_plain(self, value: Any) -> bool:
        """Whether nothing in the value can have a replacement, as far as its class and its extra keys tell"""
        cls = type(value)
        is_plain = self._is_plain_class(cls)
        extras = value.__pydantic_extra__ if is_plain else None
        return is_plain and (
            not extras
            or (
                (not self._collects_attributes or issubclass(_describe_class(cls).head_model, self._models_with_extras))
                and all(type(item) in _SCALAR_TYPES for item in extras.values())
            )
        )

    def _is_plain_class(self, cls: type[Any]) -> bool:
        plain_classes = self._response_schema.plain_classes
        if cls not in plain_classes:
            plain_classes[cls] = issubclass(cls, BaseModel) and self._has_no_replacements(cls)
            if plain_classes[cls] and cls.model_config.get("extra") != "allow":
                self._classes_to_skip.add(cls)
        return plain_classes[cls]

    def _has_no_replacements(self, cls: type[BaseModel]) -> bool:
        description = _describe_class(cls)
        return not (
            description.has_own_serializer
            or description.overrides_dumping
            or description.keys_with_serializers
            or description.keys_of_objects
            or (self._collects_attributes and self._response_schema.can_hide_attributes_of_class(cls))
        )

    def _can_have_other_json(self, value: Any) -> bool:
        """Whether serializers can change the JSON of the value, or of anything in it"""
        if type(value) in _SCALAR_TYPES:
            return False
        is_object = _is_model_or_dataclass(value)
        if is_object:
            description = _describe_class(type(value))
            if description.has_own_serializer or description.keys_with_serializers:
                return True
            if not description.keys_of_objects and not _get_extras(value):
                return False
        if id(value) not in self._has_other_json:
            # The values of an object can refer to it if they aren't in the dump
            self._has_other_json[id(value)] = False
            items: Iterable[Any] = ()
            if is_object:
                items = _get_objects(value, _describe_class(type(value))).values()
            elif isinstance(value, dict):
                items = value.values()
            elif isinstance(value, list | tuple | set | frozenset | deque):
                items = value
            # Most values are of classes that we know already
            self._has_other_json[id(value)] = not self._classes_to_skip.issuperset(map(type, items)) and any(
                map(self._can_have_other_json, items)
            )
        return self._has_other_json[id(value)]

    def _dump_as_json(self, model: BaseModel, dump: Any) -> Any:
        """Return the JSON for the dump, with a marker for what serializers can't change, or only the marker.

        We don't have the JSON of lazy values either, because it would take their items, which can only be read once.
        """
        description = _describe_class(type(model))
        if description.overrides_dumping:
            return _UNKNOWN if _has_lazy_values(dump) else self._dump_with_own_method(model)
        can_change = description.has_own_serializer or description.keys_with_serializers
        if not (can_change or description.keys_of_objects or _get_extras(model)):
            return _UNKNOWN
        values = _get_objects(model, description)
        keys = {key for key, value in values.items() if self._can_have_other_json(value)} if values else set()
        if isinstance(model, RootModel) or not isinstance(dump, dict):
            is_unchanged = not keys and not description.has_own_serializer
            return _UNKNOWN if is_unchanged or _has_lazy_values(dump) else self._dump(model, None)
        keys = set(dump) if description.has_own_serializer else (keys | description.keys_with_serializers) & dump.keys()
        if not keys:
            return _UNKNOWN
        can_be_lazy = keys if description.has_own_serializer else keys & values.keys()
        lazy_keys = {key for key in can_be_lazy if _has_lazy_values(dump[key])}
        if description.has_own_serializer and not lazy_keys:
            return self._dump(model, None)
        keys -= lazy_keys
        json = self._dump(model, _get_names(description, keys))
        if isinstance(json, _Failure) and not description.has_own_serializer:
            # The migrations and the response model might not want the field that fails, but its siblings.
            # A client can send any number of extra keys, so we don't dump each of these.
            extra_keys = keys & _get_extras(model).keys()
            json = {}
            for some_keys in (extra_keys, *({key} for key in keys - extra_keys)):
                some_json = self._dump(model, _get_names(description, some_keys))
                json |= dict.fromkeys(some_keys, some_json) if isinstance(some_json, _Failure) else some_json
        if not isinstance(json, dict):
            return json
        return _PartialJson({**dict.fromkeys(keys, _LEFT_OUT), **json})

    def _dump(self, model: BaseModel, include: "Union[set[str], None]") -> Any:
        # The dump for the migrations has warned already, and they can remove the values that JSON can't have
        try:
            return model.model_dump(
                include=include, **_JSON_SETTINGS, **_SETTINGS_OF_FALLBACK, **self._exclude_settings
            )
        # The serializers of users can raise anything
        except Exception as exc:  # noqa: BLE001
            return _Failure(exc)

    def _dump_with_own_method(self, model: BaseModel) -> Any:
        """Return the JSON of a model that overrides `model_dump()`, or a marker if that can't dump JSON"""
        for settings in (_SETTINGS_OF_FALLBACK, {}):
            try:
                return model.model_dump(**_JSON_SETTINGS, **settings, **self._exclude_settings)
            except PydanticSerializationError as exc:
                # Without the fallback, it also fails for the values that FastAPI can still encode
                is_unserializable = not settings and str(exc).startswith("Unable to serialize unknown type")
                return _UNKNOWN if is_unserializable else _Failure(exc)
            except Exception:  # noqa: BLE001, S112
                continue
        return _UNKNOWN


def _get_objects(value: Any, description: _Class) -> dict[str, Any]:
    """Return the values of an object that can have objects or iterators in them, by their keys in the dump"""
    # A model can override `getattr`
    get_value = vars(value).get if isinstance(value, BaseModel) else functools.partial(getattr, value)
    values = {key: get_value(description.names[key], None) for key in description.keys_of_objects}
    return {**values, **_get_extras(value)}


def _get_names(description: _Class, keys: Iterable[str]) -> set[str]:
    """Return the names of the fields and the extra keys that have these keys in the dump"""
    return {description.names.get(key, key) for key in keys}


def _get_extras(value: Any) -> dict[str, Any]:
    return getattr(value, "__pydantic_extra__", None) or {}


def _get_class_of_objects(cls: type[Any]) -> type[Any]:
    """Return the class whose objects pydantic takes for the model of a version, with their extra keys"""
    head_model = _get_head_model(cls)
    # E.g. it also takes a `Page[Admin]` for `Page[User]`
    return getattr(head_model, "__pydantic_generic_metadata__", {}).get("origin") or head_model


def _is_model_or_dataclass(value: Any) -> bool:
    return isinstance(value, BaseModel) or (dataclasses.is_dataclass(value) and not isinstance(value, type))


def _get_values_by_key(value: Any) -> dict[Any, Any]:
    """Return the values in a model or a dataclass by their keys in its dump"""
    if not isinstance(value, BaseModel):
        return {field.name: getattr(value, field.name, None) for field in dataclasses.fields(value)}
    fields, values = type(value).model_fields, vars(value)
    items = {_get_dumped_key(name, fields[name]): values[name] for name in fields if name in values}
    return {**items, **_get_extras(value)}


def _get_json_items(dump: Any, json: Any) -> Union[dict[Any, Any], None]:
    """Return the JSON for each item of the dumped container, or None if the JSON isn't made from its items"""
    if type(json) is _PartialJson:
        return json
    if isinstance(json, _Failure):
        # The migrations can change the items, so none of them may stay
        return {key: json for key, _ in _iter_items(dump)} or None if _is_container(dump) else None
    if isinstance(dump, dict) != isinstance(json, dict) or not (_is_container(dump) and _is_container(json)):
        return None
    if not isinstance(dump, dict):
        return dict(enumerate(json)) if len(dump) == len(json) else None
    if dump.keys() == json.keys() or all(isinstance(key, str) or key in json for key in dump):
        return json
    # JSON has strings instead of other keys, e.g. of numbers
    return dict(zip(dump, json.values(), strict=True)) if len(dump) == len(json) else None


# What `_Comparer` has for None
_DESCRIPTION_OF_NONE = (type(None), "None")


class _Comparer:
    """Compares the values of a dump with the ones of its JSON.

    Lists can be in the items of other lists. So we look into each dict and list only once and give it a number, which
    is the same for the ones with the same content. Otherwise, a client could send a deep tree that takes us minutes.
    """

    def __init__(self) -> None:
        super().__init__()
        self._numbers: dict[Any, int] = {}
        # By the ids of the dicts and lists, which must stay alive
        self._numbers_of_containers: dict[int, tuple[Any, int]] = {}
        # The JSON of the other values that have items in it, e.g. sets, by their ids
        self._json: dict[int, tuple[Any, Any]] = {}

    def get_json_of_moved_items(self, dump: Any, json: Any) -> Union[dict[Any, Any], None]:
        """Return the JSON for each item of a list whose items a serializer has moved, e.g. sorted.

        It's empty if nothing tells the items apart, and None if they are where they were.
        """
        if not isinstance(json, list) or len(json) < 2:
            return None
        keys = dump[0].keys() if all(isinstance(item, dict) for item in (*dump, *json)) else None
        columns, json_columns = self._get_columns(dump, keys), self._get_columns(json, keys)
        # A serializer that moves the items keeps the values of some of their keys
        kept_keys = [
            key
            for key, column in columns.items()
            for json_column in [json_columns.get(key, {})]
            if column == json_column or Counter(column.values()) == Counter(json_column.values())
        ]
        if all(columns[key] == json_columns[key] for key in kept_keys):
            return None
        values = self._get_values_of_items(columns, kept_keys, len(dump))
        json_values = self._get_values_of_items(json_columns, kept_keys, len(json))
        json_by_values = dict(zip(json_values, json, strict=True))
        # Items with the same values can be any of these, unless their JSON is the same too
        is_clear = json_by_values.keys() == set(values) and all(
            self._describe(json_by_values[value]) == self._describe(item)
            for value, item in zip(json_values, json, strict=True)
        )
        return {index: json_by_values[value] for index, value in enumerate(values)} if is_clear else {}

    def _get_columns(self, items: Iterable[Any], keys: Any) -> dict[Any, dict[int, Any]]:
        """Return what tells the values at each of the keys apart, by the indexes of their items.

        Items that have nothing or None at a key aren't in its column. A client can send an item with thousands of keys
        next to thousands of empty items, so the columns must not be larger than the items themselves.
        """
        if keys is None:
            return {None: dict(enumerate(map(self._describe, items)))}
        columns: dict[Any, dict[int, Any]] = {}
        for index, item in enumerate(items):
            for key, value in item.items():
                if key in keys and (description := self._describe(value)) != _DESCRIPTION_OF_NONE:
                    columns.setdefault(key, {})[index] = description
        return columns

    def _get_values_of_items(
        self, columns: dict[Any, dict[int, Any]], keys: list[Any], count: int
    ) -> list[tuple[tuple[Any, Any], ...]]:
        values: list[list[tuple[Any, Any]]] = [[] for _ in range(count)]
        for key in keys:
            for index, description in columns[key].items():
                values[index].append((key, description))
        return list(map(tuple, values))

    def _describe(self, value: Any) -> Any:
        """Return something hashable that only equal values of the same type have"""
        if type(value) is str:
            return value
        if type(value) not in _TYPES_IN_JSON and not _is_container(value):
            value = self._get_json(value)
        if not _is_container(value):
            # `1 == True`, and `nan != nan`
            return value if type(value) is str else (type(value), repr(value))
        if id(value) not in self._numbers_of_containers:
            self._number_containers(value)
        return self._numbers_of_containers[id(value)][1]

    def _number_containers(self, value: Any) -> None:
        # Not recursive, because the data can be deeper than Python can recurse
        to_visit = [value]
        while to_visit:
            container = to_visit[-1]
            items = container.values() if isinstance(container, dict) else container
            new_containers = [
                item
                for item in items
                if type(item) not in _TYPES_IN_JSON
                and _is_container(item)
                and id(item) not in self._numbers_of_containers
            ]
            if new_containers:
                to_visit.extend(new_containers)
                continue
            to_visit.pop()
            content: Any = tuple(map(self._describe, items))
            if isinstance(container, dict):
                # JSON only has strings as keys
                content = frozenset(zip(map(str, container), content, strict=True))
            number = self._numbers.setdefault(content, len(self._numbers))
            self._numbers_of_containers[id(container)] = container, number

    def _get_json(self, value: Any) -> Any:
        if id(value) in self._json:
            return self._json[id(value)][1]
        json = value
        # E.g. bytes that aren't UTF-8 have no JSON
        with contextlib.suppress(Exception):
            json = to_jsonable_python(value, fallback=lambda _: _UNSERIALIZABLE)
        if _is_container(json):
            self._json[id(value)] = value, json
        return json


def _has_lazy_values(data: Any) -> bool:
    if not _is_container(data):
        return isinstance(data, Iterator)
    return any(map(_has_lazy_values, data.values() if isinstance(data, dict) else data))


def _is_json_of(value: Any, json: Any, json_format: dict[str, Any]) -> bool:
    """Whether pydantic writes the dumped value in JSON like this without the serializers of users.

    FastAPI doesn't write some of these values like pydantic does where the response has no type, e.g. a `Decimal` as
    a number, and clients rely on that. So we only use the JSON of pydantic for the values that a serializer changes.
    """
    if json == _UNSERIALIZABLE:
        return True
    if type(value) is str:
        return type(json) is str and value == json
    with contextlib.suppress(Exception):
        settings: dict[str, Any] = {"inf_nan_mode": "null", **json_format}
        value = to_jsonable_python(value, fallback=lambda _: _UNSERIALIZABLE, **settings)
        return type(value) is type(json) and value == json
    return False


# For the responses that have no type
_RESPONSE_SCHEMA_OF_ANYTHING = _ResponseSchema(_ANY_SCHEMA, lambda model: model)
