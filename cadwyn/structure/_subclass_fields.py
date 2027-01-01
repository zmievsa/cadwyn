"""Keeps the fields that only a subclass of the response model has from clients

Cadwyn dumps the object that the endpoint returns for the migrations. If the response model has `extra="allow"`, it
would take the other fields of the object for extra keys, e.g. `hashed_password`, although FastAPI leaves them out.
Migrations still get them, and can put them where the version has a field for them.
"""

import types
from collections.abc import Iterable, Iterator, Mapping
from typing import Annotated, Any, NamedTuple, Union, get_args, get_origin

from fastapi.routing import APIRoute
from pydantic import AliasChoices, AliasPath, BaseModel, RootModel, SerializeAsAny
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from cadwyn.structure._core_schemas import _get_original_model

_ALLOWS_EXTRA_KEYS_ATTR = "_cadwyn_response_allows_extra_keys"
# For type checkers, `SerializeAsAny` is only a form of `Annotated`
_SERIALIZE_AS_ANY_TYPE: Any = SerializeAsAny
_UNION_TYPES = (Union, getattr(types, "UnionType", Union))
# The types that a value can have, e.g. of `list[User] | None`, by their ids. The models keep these objects alive
_Types = dict[int, Any]


class _TypesInside(NamedTuple):
    """What a model or a dict can have inside of it if FastAPI sends it with some types"""

    by_key: dict[Any, _Types]
    of_other_keys: _Types

    def get(self, key: Any) -> _Types:
        return self.by_key.get(key, self.of_other_keys)


class _DumpedDict(NamedTuple):
    """A dict in the dump of what the endpoint has returned"""

    # It must stay alive, because we find it by its id
    dump: dict[Any, Any]
    # The class of the object that it is the dump of
    cls: type[Any]
    # The values of the fields that only the subclass has
    values: dict[Any, Any]


class _Reader(NamedTuple):
    """A field of the version that can read its value from the key of another field"""

    aliases: list[Union[str, AliasPath]]
    # The key of its own value in the dump, or None if the latest model doesn't have the field like this, or if clients
    # don't get the field
    own_key: Union[str, None]
    is_required: bool


class _KeptKeys(NamedTuple):
    """Which keys clients get from the dump of an object at a place with some types"""

    # None for all of them
    keys: Union[set[str], None]
    readers: list[_Reader]


class _SubclassFields:
    """The fields of the returned objects that the response models don't have"""

    def __init__(self, route: APIRoute, head_route: APIRoute, content: Any, dump: Any) -> None:
        super().__init__()
        self._version_types = _split_types([route.response_model])
        # By the ids of the dicts
        self._dicts: dict[int, _DumpedDict] = {}
        # By the keys and ids of the values, because a migration can copy a dict
        self._dicts_by_value: dict[tuple[Any, int], _DumpedDict] = {}
        # Lists can have many similar objects
        self._types_inside: dict[Any, _TypesInside] = {}
        self._types_of_items: dict[Any, _Types] = {}
        self._kept_keys: dict[Any, _KeptKeys] = {}
        # The version can have fields that the head doesn't have, and the other way around
        response_types = _split_types([head_route.response_model, route.response_model])
        if not hasattr(route, _ALLOWS_EXTRA_KEYS_ATTR):
            setattr(route, _ALLOWS_EXTRA_KEYS_ATTR, _allow_extra_keys(response_types))
        if getattr(route, _ALLOWS_EXTRA_KEYS_ATTR):
            self._find(response_types, content, dump)

    def _find(self, response_types: _Types, content: Any, dump: Any) -> None:
        keys_by_class: dict[Any, set[str]] = {}
        stack = [(response_types, content, dump)]
        while stack:
            value_types, value, dumped = stack.pop()
            while isinstance(value, RootModel):
                value = value.root
            if isinstance(value, (list, tuple)) and isinstance(dumped, (list, tuple)):
                item_types = self._get_types_of_items(value_types)
                stack.extend((item_types, *items) for items in zip(value, dumped, strict=False) if item_types)
            elif isinstance(value, (dict, BaseModel)) and isinstance(dumped, dict):
                class_key = (type(value), *value_types)
                if class_key not in keys_by_class:
                    keys_by_class[class_key] = _get_keys_of_subclass(type(value), value_types)
                self._add(dumped, value, keys_by_class[class_key])
                items = [*value.items()] if isinstance(value, dict) else [*_iter_dumped_values(value)]
                if isinstance(value, dict) and len(value) == len(dumped):
                    # FastAPI can already have dumped the keys for JSON, but in the same order
                    items = [*zip(dumped, value.values(), strict=False)]
                types_inside = self._get_types_inside(value_types, is_dict=isinstance(value, dict))
                for key, item in items:
                    item_types = types_inside.get(key)
                    if item_types and key in dumped and isinstance(item, (list, tuple, dict, BaseModel)):
                        stack.append((item_types, item, dumped[key]))

    def _add(self, dump: dict[Any, Any], value: Any, keys: set[str]) -> None:
        extra_keys = getattr(value, "__pydantic_extra__", None) or ()
        dumped_dict = self._dicts[id(dump)] = _DumpedDict(dump, type(value), {})
        for key in keys:
            if key not in dump or key in extra_keys:
                continue
            item = dump[key]
            is_long_text = type(item) in (str, bytes) and len(item) > 1
            if is_long_text:
                # Something else can have the same object, but nothing else can have this copy
                item = dump[key] = item[:1] + item[1:]
            dumped_dict.values[key] = item
            # Python shares the other objects, so we couldn't tell where a copied dict has them from
            if is_long_text or isinstance(item, (list, dict)):
                self._dicts_by_value[key, id(item)] = dumped_dict

    def remove(self, body: Any) -> Any:
        """Return the migrated body without the fields, except where a migration changed them or the version has them"""
        if not any(dumped_dict.values for dumped_dict in self._dicts.values()):
            return body
        return self._remove(body)

    def _remove(self, body: Any) -> Any:
        # We return copies, because a migration can have put the same dict into places with different types. It can also
        # have put it into itself, so we only copy it once for the same types
        copies: dict[Any, Any] = {}
        root = [body]
        # Where a value goes, the value with its types, and the finished items of a tuple, which we can't fill later
        stack: list[tuple[Any, Any, Any, _Types, Union[list[Any], None]]] = [(root, 0, body, self._version_types, None)]
        while stack:
            container, key, value, value_types, items = stack.pop()
            copy_key = (id(value), *value_types)
            if items is not None:
                container[key] = copies[copy_key] = tuple(items)
            elif not value_types or not (isinstance(value, dict) or type(value) in (list, tuple)):
                container[key] = value
            elif copy_key in copies:
                container[key] = copies[copy_key]
            elif isinstance(value, dict):
                types_inside = self._get_types_inside(value_types, is_dict=True)
                # The keys of the result with the keys that have their values
                keys = {inner_key: inner_key for inner_key in value}
                for inner_key, own_key in self._get_hidden_keys(value, value_types).items():
                    if own_key is None:
                        del keys[inner_key]
                    else:
                        keys[inner_key] = own_key
                result = container[key] = copies[copy_key] = dict.fromkeys(keys)
                stack.extend(
                    (result, inner_key, value[own_key], types_inside.get(own_key), None)
                    for inner_key, own_key in keys.items()
                )
            else:
                item_types = self._get_types_of_items(value_types)
                items = [None] * len(value)
                if type(value) is tuple:
                    stack.append((container, key, value, value_types, items))
                else:
                    container[key] = copies[copy_key] = items
                stack.extend((items, index, item, item_types, None) for index, item in enumerate(value))
        return root[0]

    def _get_hidden_keys(self, container: dict[Any, Any], value_types: _Types) -> dict[Any, Union[str, None]]:
        """Return the keys to leave out, or to give the value of another key"""
        hidden_keys: dict[Any, Union[str, None]] = {}
        # Usually, all keys have the same ones
        found_readers: dict[int, list[_Reader]] = {}
        original = self._dicts.get(id(container))
        for key in container if original is None else original.values:
            dumped_dict = original or self._dicts_by_value.get((key, id(container[key])))
            if dumped_dict is None or key not in container or container[key] is not dumped_dict.values[key]:
                continue
            cache_key = (dumped_dict.cls, original is None, *value_types)
            if cache_key not in self._kept_keys:
                self._kept_keys[cache_key] = _get_kept_keys(dumped_dict.cls, value_types, is_copy=original is None)
            kept_keys = self._kept_keys[cache_key]
            if kept_keys.keys is not None and key not in kept_keys.keys:
                hidden_keys[key] = None
                found_readers[id(kept_keys.readers)] = kept_keys.readers
        read_keys = [
            (_get_read_key(reader, container), reader) for readers in found_readers.values() for reader in readers
        ]
        for (key, own_key), _ in read_keys:
            # The object has its own value for this field, so the field would get the one of another field
            if key in hidden_keys and own_key in container:
                hidden_keys[key] = own_key
        for (key, own_key), reader in read_keys:
            # The dump doesn't have the own value of e.g. a field with `exclude_if`
            if own_key is None or (reader.is_required and own_key not in container):
                hidden_keys.pop(key, None)
        return hidden_keys

    def _get_types_of_items(self, value_types: _Types) -> _Types:
        """Return the types that the items of a list can have"""
        cache_key = (*value_types,)
        if cache_key not in self._types_of_items:
            self._types_of_items[cache_key] = _split_types(_iter_types_of_items(value_types, in_dicts=False))
        return self._types_of_items[cache_key]

    def _get_types_inside(self, value_types: _Types, *, is_dict: bool) -> _TypesInside:
        cache_key = (is_dict, *value_types)
        if cache_key not in self._types_inside:
            self._types_inside[cache_key] = _get_types_inside(value_types, is_dict=is_dict)
        return self._types_inside[cache_key]


def _split_types(annotations: Iterable[Any]) -> _Types:
    """Return the types that a value can have, or nothing if clients can get all fields of any object there"""
    result: _Types = {}
    seen: set[int] = set()
    stack = [*annotations]
    while stack:
        annotation = stack.pop()
        annotation = getattr(annotation, "__value__", annotation)
        if id(annotation) in seen:
            continue
        seen.add(id(annotation))
        origin, args = get_origin(annotation), get_args(annotation)
        if (
            annotation in (None, Any, object)
            or any(isinstance(arg, _SERIALIZE_AS_ANY_TYPE) for arg in args)
            or (_is_model(annotation) and annotation.model_config.get("polymorphic_serialization"))
        ):
            return {}
        if origin is Annotated:
            stack.append(args[0])
        elif origin in _UNION_TYPES:
            stack.extend(args)
        elif _is_model(annotation) and issubclass(annotation, RootModel):
            stack.append(annotation.model_fields["root"].annotation)
        else:
            result[id(annotation)] = annotation
    return result


def _is_model(annotation: Any) -> bool:
    # In Python 3.10, `list[int]` is also an instance of `type`
    return isinstance(annotation, type) and not get_args(annotation) and issubclass(annotation, BaseModel)


def _iter_types_of_items(value_types: _Types, *, in_dicts: bool) -> Iterator[Any]:
    """Yield the types of the values of dicts, or of the items of lists"""
    for annotation in value_types.values():
        origin = get_origin(annotation)
        if isinstance(origin, type) and issubclass(origin, Iterable) and issubclass(origin, Mapping) is in_dicts:
            yield from (arg for arg in get_args(annotation)[-1 if in_dicts else 0 :] if arg is not ...)


def _get_types_inside(value_types: _Types, *, is_dict: bool) -> _TypesInside:
    annotations: dict[Any, list[Any]] = {}
    for model in filter(_is_model, value_types.values()):
        # If the version doesn't have a field of the head, clients get it as an extra key
        for name, field in {**_get_original_model(model).model_fields, **model.model_fields}.items():
            is_any = any(isinstance(item, _SERIALIZE_AS_ANY_TYPE) for item in field.metadata)
            for key in _get_keys_of_field(name, field):
                annotations.setdefault(key, []).append(Any if is_any else field.annotation)
            for key in _iter_keys_of_paths(field):
                # The field gets something inside of this value
                annotations.setdefault(key, []).append(Any)
    # A dict can be for a model or for a type like `dict[str, User]`
    other_types = [*_iter_types_of_items(value_types, in_dicts=True)] if is_dict else []
    return _TypesInside(
        {key: _split_types([*items, *other_types]) for key, items in annotations.items()}, _split_types(other_types)
    )


def _get_bases(cls: type[Any], value_types: _Types) -> list[type[BaseModel]]:
    return [model for model in value_types.values() if _is_model(model) and issubclass(cls, _get_original_model(model))]


def _get_keys_of_subclass(cls: type[Any], value_types: _Types) -> set[str]:
    """Return the keys in the dump of an object that aren't of the response model, if the object is of a subclass"""
    bases = _get_bases(cls, value_types)
    if not bases:
        return set()
    # A subclass can give a field another alias
    names = {name for model in bases for name in model.model_fields}
    keys = {key for name, key in _iter_dumped_keys(cls) if name not in names}
    return keys.difference(*map(_get_keys_in_dumps, bases))


def _get_kept_keys(cls: type[Any], value_types: _Types, *, is_copy: bool) -> _KeptKeys:
    bases = _get_bases(cls, value_types)
    models = [*filter(_is_model, value_types.values())]
    if bases:
        keys = {key for model in bases for key in _get_keys_in_dumps(model)}
        readers = [reader for model in bases for reader in _iter_readers(model)]
        if len(models) > 1:
            # Another model of the union can read the same key, so we can't put another value there
            readers = [reader._replace(own_key=None) for reader in readers]
        return _KeptKeys(keys, readers)
    # Migrations can put some of the values into a dict of their own for another model
    if is_copy or not models:
        return _KeptKeys(None, [])
    fields = [item for model in models for item in model.model_fields.items()]
    keys = {key for name, field in fields for key in (*_get_keys_of_field(name, field), *_iter_keys_of_paths(field))}
    return _KeptKeys(keys, [])


def _iter_readers(model: type[BaseModel]) -> Iterator[_Reader]:
    head_model = _get_original_model(model)
    if model is head_model:
        # The version doesn't have the field with this object, so clients get it as an extra key that nothing reads
        return
    head_fields = head_model.model_fields
    config = model.model_config
    reads_names = config.get("populate_by_name") or config.get("validate_by_name")
    for name, field in model.model_fields.items():
        aliases = _get_validation_aliases(field)
        if aliases and config.get("validate_by_alias") is not False:
            # If the version has another alias than the latest model, it's there to read this key
            is_same = name in head_fields and _get_validation_aliases(head_fields[name]) == aliases
            own_key = field.serialization_alias or name if is_same and not field.exclude else None
            yield _Reader([*aliases, name] if reads_names else aliases, own_key, field.is_required())


def _get_read_key(reader: _Reader, data: dict[Any, Any]) -> tuple[Union[str, None], Union[str, None]]:
    """Return the key that pydantic reads a field from, and the one that has the field's own value"""
    for alias in reader.aliases:
        if isinstance(alias, str):
            if alias in data:
                return alias, reader.own_key
        elif alias.search_dict_for_path(data) is not PydanticUndefined:
            # The field only gets a part of this value, so we can't put its own value there
            return _get_key_of_path(alias), None
    return None, None


def _allow_extra_keys(response_types: _Types) -> bool:
    """Whether any model in a response has `extra="allow"`"""
    seen: _Types = {}
    stack = [response_types]
    while stack:
        for type_id, annotation in stack.pop().items():
            if type_id in seen:
                continue
            seen[type_id] = annotation
            if not _is_model(annotation):
                stack.extend(_split_types([arg]) for arg in get_args(annotation))
            elif annotation.model_config.get("extra") == "allow":
                return True
            else:
                stack.extend(_split_types([field.annotation]) for field in annotation.model_fields.values())
    return False


def _iter_dumped_values(model: BaseModel) -> Iterator[tuple[str, Any]]:
    for name, field in type(model).model_fields.items():
        yield field.serialization_alias or name, model.__dict__.get(name)


def _iter_dumped_keys(model: Any) -> Iterator[tuple[str, str]]:
    """Yield the names of the fields with their keys in dumps"""
    for name, field in model.model_fields.items():
        yield name, field.serialization_alias or name
    for name, computed_field in model.model_computed_fields.items():
        yield name, computed_field.alias or name


def _get_keys_in_dumps(model: type[BaseModel]) -> set[str]:
    """Return the names and the keys of the fields. A subclass can use the other keys that they are read from"""
    return {key for name_and_key in _iter_dumped_keys(model) for key in name_and_key}


def _get_keys_of_field(name: str, field: FieldInfo) -> set[str]:
    """Return the keys of a field in dumps and in data"""
    aliases = _get_validation_aliases(field)
    return {name, field.serialization_alias or name, *(alias for alias in aliases if isinstance(alias, str))}


def _iter_keys_of_paths(field: FieldInfo) -> Iterator[str]:
    return (_get_key_of_path(alias) for alias in _get_validation_aliases(field) if isinstance(alias, AliasPath))


def _get_key_of_path(path: AliasPath) -> str:
    # Pydantic doesn't allow other types for the first part
    return str(path.path[0])


def _get_validation_aliases(field: FieldInfo) -> list[Union[str, AliasPath]]:
    alias = field.validation_alias
    return alias.choices if isinstance(alias, AliasChoices) else [] if alias is None else [alias]
