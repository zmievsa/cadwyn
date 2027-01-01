"""Puts other values into a migrated body where the migrations have left the values that they got.

Migrations get bodies as `model_dump()` returns them, with whatever the serializers of the models have changed. Users
have written migrations against these values, so they still get them. But they aren't always the values to pass on:
e.g. the endpoint must get the password that the client has sent instead of the mask that hides it in dumps.
"""

import copy
import dataclasses
import functools
from collections import Counter, deque
from collections.abc import (
    Callable,
    Iterable,
)
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import (
    Any,
    Union,
)
from uuid import UUID

from ._core_schema import (
    _SCALAR_TYPES,
    _CoreSchema,
    _get_dumped_key,
    _get_extras_schema,
    _get_item_schema,
    _iter_fields,
    _iter_schemas_of_value,
)

# What to do with a value instead of replacing it
_KEPT: Any = object()
_LEFT_OUT: Any = object()
_CONTAINER_TYPES = (dict, list, deque)
_TYPES_WITH_COPIES = frozenset((date, datetime, time, timedelta, UUID))


class _ValuePlace:
    """A place in the migrated body whose values are validated with one of the schemas"""

    def __init__(
        self, schemas: list[_CoreSchema], places: "Union[dict[frozenset[int], _ValuePlace], None]" = None
    ) -> None:
        super().__init__()
        # We find places by the ids of their schemas, so these must stay alive
        self.outer_schemas = schemas
        self._places = {} if places is None else places
        inner_schemas = (inner for schema in schemas for inner in _iter_schemas_of_value(schema))
        self._schemas = list({id(schema): schema for schema in inner_schemas}.values())
        self._schemas_by_key: dict[Any, list[_CoreSchema]] = {}
        self._places_of_fields: dict[Any, _ValuePlace] = {}
        # The schemas of the keys that aren't fields
        self._schemas_of_other_keys: list[tuple[frozenset[Any], _CoreSchema]] = []
        for schema in self._schemas:
            field_schemas = [] if schema["type"] == "dict" else self._index_fields(schema)
            other_schema = schema.get("values_schema") if schema["type"] == "dict" else _get_extras_schema(schema)
            if other_schema is not None:
                self._schemas_of_other_keys.append((frozenset(field_schemas), other_schema))

    def _index_fields(self, schema: _CoreSchema) -> list[Any]:
        model_fields = schema["cls"].model_fields if schema["type"] == "model" else {}
        keys: list[Any] = []
        for name, path, field_schema in _iter_fields(schema):
            dumped_key = _get_dumped_key(name, model_fields[name]) if name in model_fields else name
            for key in {dumped_key, path[0]}:
                self._schemas_by_key.setdefault(key, []).append(field_schema)
                keys.append(key)
        return keys

    def at(self, key: Any) -> "_ValuePlace":
        """Return the place of an item in the dict or list at this place"""
        if key in self._schemas_by_key:
            return self._get_place_of_field(key)
        # We must not keep the places by the keys, because clients choose these
        if not isinstance(key, int):
            return self._place_of_other_keys
        return self._get_place_of_index(key) if self._has_tuples else self._place_of_items

    @functools.cached_property
    def _has_tuples(self) -> bool:
        return any(schema["type"] == "tuple" for schema in self._schemas)

    @functools.cached_property
    def _place_of_other_keys(self) -> "_ValuePlace":
        return self._get_place([schema for _, schema in self._schemas_of_other_keys])

    @functools.cached_property
    def _place_of_items(self) -> "_ValuePlace":
        return self._get_place_of_index(0)

    def _get_place_of_index(self, index: int) -> "_ValuePlace":
        items = (_get_item_schema(schema, index) for schema in self._schemas if "items_schema" in schema)
        return self._get_place(
            [schema for _, schema in self._schemas_of_other_keys] + [schema for schema in items if schema is not None]
        )

    def _get_place_of_field(self, key: Any) -> "_ValuePlace":
        if key not in self._places_of_fields:
            other_schemas = [schema for fields, schema in self._schemas_of_other_keys if key not in fields]
            self._places_of_fields[key] = self._get_place([*self._schemas_by_key[key], *other_schemas])
        return self._places_of_fields[key]

    def _get_place(self, schemas: list[_CoreSchema]) -> "_ValuePlace":
        # Models can refer to themselves, so we make one place for the same schemas. If several models in a union do,
        # each of them leads to the same schemas again, so we only keep one of each.
        schemas_by_id = {id(schema): schema for schema in schemas}
        ids = frozenset(schemas_by_id)
        if ids not in self._places:
            self._places[ids] = self._make_place(list(schemas_by_id.values()))
        return self._places[ids]

    def _make_place(self, schemas: list[_CoreSchema]) -> "_ValuePlace":
        """Return a place for the values that one of the schemas validates"""
        raise NotImplementedError

    def get_item(self, key: Any, change: Any, owner: Union[type, None]) -> Any:
        """Return what to put at the key, or what else to do with the value there

        `owner` is the class of the object that the migrations have got as this dict.
        """
        return self.at(key).get_value(change)

    def get_value(self, change: Any) -> Any:
        """Return what to put at this place, or what else to do with the value there"""
        raise NotImplementedError


class _Node:
    """What to do with the items of a dict or list in a body"""

    __slots__ = ("changes", "nodes", "owner")

    def __init__(self, owner: Union[type, None] = None) -> None:
        super().__init__()
        # The replacements by the keys of the items. The places of the body know what they mean.
        self.changes: dict[Any, Any] = {}
        # The dicts and lists with replacements anywhere in them
        self.nodes: dict[Any, _Node] = {}
        # The class of the object that the migrations get as this dict
        self.owner = owner

    def add_node(self, key: Any, node: "_Node") -> None:
        if node.changes or node.nodes:
            self.nodes[key] = node


@dataclasses.dataclass(slots=True)
class _Record:
    """A dict or list as the migrations have got it"""

    container: Any
    values: dict[Any, Any]
    node: _Node
    # The records of its items
    records: "dict[Any, _Record]"


class _Replacements:
    """The values of a body that the migrations get, with the ones to put in the place of those that they don't change.

    A migration can move a value to another key, or copy a dict and change the copy. So the migrations get values that
    nothing else has, as far as Python lets us copy them, and we find these by their identity afterwards.

    If a migration rebuilds everything, e.g. from JSON, or sets a value that Python shares, e.g. None, we can only
    compare the values. A mask is the same for all users, so it doesn't tell whose value belongs there: with
    `only_by_identity`, such values stay as they are.
    """

    def __init__(self, node: Union[_Node, None] = None, *, only_by_identity: bool = False) -> None:
        """`node` is for a list that has the body as its only item, because the body itself can have a replacement"""
        super().__init__()
        self._node = node or _Node()
        # The list with the body as the migrations have got it, if they needed to
        self._root: Union[_Record, None] = None
        self._only_by_identity = only_by_identity
        # The dicts and lists with changes, by their ids
        self._records: dict[int, _Record] = {}
        # What the other dicts and lists in replaced values have looked like, by their ids
        self._copies: dict[int, Any] = {}
        # The records and keys of the values that nothing else has, by the ids of the values
        self._owners: dict[int, tuple[_Record, Any]] = {}
        self._comparisons: dict[tuple[int, int], bool] = {}

    def __bool__(self) -> bool:
        return bool(self._node.changes or self._node.nodes)

    def track(self, body: Any) -> Any:
        """Return a copy of the body for the migrations"""
        root = self._root = self._track([body], self._node)
        return root.container[0]

    def _track(self, value: Any, node: _Node, *, is_replaced: bool = False) -> _Record:
        """Return the record of a copy of the dict or list, whose values nothing else has"""
        items = dict(_iter_items(value))
        # If a migration copies a dict, the values without replacements tell where it comes from too
        is_whole = is_replaced or (node.changes and not self._only_by_identity)
        keys = list(items) if is_whole else [key for key in {**node.changes, **node.nodes} if key in items]
        records: dict[Any, _Record] = {}
        copied_keys: list[Any] = []
        for key in keys:
            item = items[key]
            is_item_replaced = is_replaced or key in node.changes
            if not _is_container(item):
                items[key] = _copy_scalar(item)
            elif key in node.nodes:
                records[key] = self._track(item, node.nodes[key], is_replaced=is_item_replaced)
                items[key] = records[key].container
            elif is_item_replaced:
                items[key] = _copy_with_items(item, {})
                self._copies[id(items[key])] = _copy_containers(item)
            # Python shares the values that we can't copy, e.g. None
            if items[key] is not item:
                copied_keys.append(key)
        container = (
            dict(items) if type(value) is dict else _copy_with_items(value, {key: items[key] for key in copied_keys})
        )
        record = _Record(container, items, node, records)
        self._records[id(container)] = record
        if node.changes:
            self._owners.update((id(items[key]), (record, key)) for key in copied_keys)
        return record

    def replace(self, body: Any, get_place: Callable[[], _ValuePlace], *, is_untouched: bool = False) -> Any:
        """Return a copy of the migrated body with the replacements, or the body itself if it gets none.

        `is_untouched` says that no migration has run, so every value is at its place.
        """
        if not self:
            return body
        root = _RootPlace(get_place())
        if is_untouched or self._root is None:
            return self._replace_all([body], self._node, root)[0]
        return self._replace([body], self._root, self._root, root)[0]

    def _replace_all(self, value: Any, node: _Node, place: "Union[_ValuePlace, _RootPlace]") -> Any:
        new_items: dict[Any, Any] = {}
        for key, nested_node in node.nodes.items():
            new_item = self._replace_all(value[key], nested_node, place.at(key))
            if new_item is not value[key]:
                new_items[key] = new_item
        for key, change in node.changes.items():
            new_item = place.get_item(key, change, node.owner)
            if new_item is not _KEPT:
                new_items[key] = new_item
        return _copy_with_items(value, new_items) if new_items else value

    def _replace(
        self,
        value: Any,
        record: Union[_Record, None],
        record_of_place: Union[_Record, None],
        place: "Union[_ValuePlace, _RootPlace]",
    ) -> Any:
        """Return the dict or list with its replacements.

        `record` is of the dict or list that a migration has made it from, and `record_of_place` of the one that was
        here before the migrations.
        """
        changes = record.node.changes if record is not None else {}
        new_items: dict[Any, Any] = {}
        for key, item in _iter_items(value):
            is_container = _is_container(item)
            if not is_container and key not in changes and id(item) not in self._owners:
                continue
            new_item = _KEPT
            if (
                record is not None
                and key in changes
                and key in record.values
                and self._is_left(item, record.values[key])
            ):
                new_item = place.get_item(key, changes[key], record.node.owner)
            if new_item is _KEPT and id(item) in self._owners:
                new_item = self._get_value_of_moved(item, place.at(key))
            if new_item is _KEPT and is_container:
                nested = record_of_place.records.get(key) if record_of_place is not None else None
                new_item = self._replace(item, self._find_record(item, nested), nested, place.at(key))
            if new_item is not _KEPT and new_item is not item:
                new_items[key] = new_item
        # A migration that has picked some of the values into a new dict doesn't want the missing ones
        if record is not None and isinstance(value, dict) and record.values.keys() <= value.keys():
            for key, change in changes.items():
                if key not in record.values and key not in value:
                    new_item = place.get_item(key, change, record.node.owner)
                    if new_item is not _KEPT:
                        new_items[key] = new_item
        return _copy_with_items(value, new_items) if new_items else value

    def _get_value_of_moved(self, item: Any, place: _ValuePlace) -> Any:
        """Return what to put in the place of a value that a migration has moved here"""
        record, key = self._owners[id(item)]
        if key not in record.node.changes or not self._is_unchanged(item, item):
            return _KEPT
        new_item = place.get_value(record.node.changes[key])
        # The migration wants something to be here
        return None if new_item is _LEFT_OUT else new_item

    def _find_record(self, value: Any, record_of_place: Union[_Record, None]) -> Union[_Record, None]:
        """Return the record of the dict or list, or of the one that a migration has made it from"""
        record = self._records.get(id(value))
        if record is not None or not isinstance(value, dict) or self._only_by_identity:
            return record
        owners = [self._owners.get(id(item)) for item in value.values()]
        originals = Counter(id(owner[0].container) for owner in owners if owner is not None)
        if originals:
            return self._records[originals.most_common(1)[0][0]]
        # The migrations might have moved the dicts, so another one might be at the place now
        if record_of_place is None:
            return None
        values = record_of_place.values
        common_keys = value.keys() & values.keys()
        is_same = common_keys and all(self._is_unchanged(value[key], values[key]) for key in common_keys)
        return record_of_place if is_same else None

    def _is_left(self, value: Any, original: Any) -> bool:
        """Whether a migration has left the value where it was"""
        if self._only_by_identity and (value is not original or id(value) not in self._owners):
            return False
        return self._is_unchanged(value, original)

    def _is_unchanged(self, value: Any, original: Any) -> bool:
        """Whether the value is still, or again, the original one"""
        if type(value) is not type(original):
            return False
        if not _is_container(value):
            return value is original or _is_equal(value, original)
        record = self._records.get(id(original))
        if record is None:
            return _is_equal(value, self._copies.get(id(original), original))
        ids = id(value), id(original)
        # Dicts in dicts are compared for each of them, so we do it once
        if ids not in self._comparisons:
            items = dict(_iter_items(value))
            self._comparisons[ids] = items.keys() == record.values.keys() and all(
                map(self._is_unchanged, items.values(), map(record.values.get, items))
            )
        return self._comparisons[ids]


class _RootPlace:
    """The place of the list that has the body as its only item"""

    def __init__(self, place: _ValuePlace) -> None:
        super().__init__()
        self._place = place

    def at(self, _key: Any) -> _ValuePlace:
        return self._place

    def get_item(self, _key: Any, change: Any, _owner: Union[type, None]) -> Any:
        return self._place.get_value(change)


def _is_container(value: Any) -> bool:
    """Whether the value is of a type whose items we can replace"""
    return type(value) not in _SCALAR_TYPES and (isinstance(value, _CONTAINER_TYPES) or type(value) is tuple)


def _copy_with_items(container: Any, items: dict[Any, Any]) -> Any:
    """Return a copy of the container with other items at the keys"""
    if type(container) is dict:
        new_container: Any = container.copy()
    else:
        new_container = list(container) if type(container) in (list, tuple) else copy.copy(container)
    for key, item in items.items():
        if item is _LEFT_OUT:
            del new_container[key]
        else:
            new_container[key] = item
    return tuple(new_container) if type(container) is tuple else new_container


def _copy_containers(value: Any) -> Any:
    """Return a copy of the value with copies of the dicts and lists in it"""
    if type(value) is dict:
        return {key: _copy_containers(item) for key, item in value.items()}
    if type(value) is list:
        return [_copy_containers(item) for item in value]
    if not _is_container(value):
        return value
    return _copy_with_items(value, {key: _copy_containers(item) for key, item in _iter_items(value)})


def _iter_items(container: Any) -> Iterable[tuple[Any, Any]]:
    return container.items() if isinstance(container, dict) else enumerate(container)


def _is_equal(value: Any, other: Any) -> bool:
    # Values can be of any class, e.g. arrays, which have no truth value
    try:
        return bool(value == other)
    except Exception:  # noqa: BLE001
        return False


def _copy_scalar(value: Any) -> Any:
    """Return an equal value of the same type that nothing else has, or the value itself if we can't make one"""
    value_type = type(value)
    if value_type is str and len(value) > 1:
        return value[:1] + value[1:]
    if value_type is bytes and len(value) > 1:
        return bytes(bytearray(value))
    if value_type is int:
        # Python returns the same object for small integers
        return 0 - (0 - value)
    if value_type is float:
        return value * 1.0
    if value_type is Decimal:
        return Decimal(value.as_tuple())
    return copy.copy(value) if value_type in _TYPES_WITH_COPIES else value
