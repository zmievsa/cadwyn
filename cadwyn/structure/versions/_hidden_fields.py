"""Removes the fields that the client's version hides from the bodies that Cadwyn takes as the client has sent them.

The version ignores the keys of these fields, but the models of newer versions and of the head would read them. We find
them in the core schemas alone, once per route. We never guess: wherever something might read a key in a way that the
schemas don't tell, e.g. a "before" validator, the body stays as it is.
"""

import dataclasses
import itertools
from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, Union, cast

from fastapi.routing import APIRoute
from pydantic import PydanticUserError
from starlette.datastructures import FormData

from cadwyn_core.schema_generation._common import _unwrap_model
from cadwyn_core.structure.common import VersionType
from cadwyn_core.structure.versions._core_schema import (
    _CORE_SCHEMA_DEFINITIONS,
    _get_fields_core_schema,
    _get_keys_read_by_fields,
    _is_renamed_key_check,
    _normalize_validation_alias,
    _register_core_schema_definitions,
)
from cadwyn_core.structure.versions._json import _JSON_LEAF_VALUE_TYPES

from ._compat import _get_form_models, _get_param_aliases, _should_embed_body_fields
from ._dependencies import _get_dependency_overrides, _iter_dependants_that_fastapi_solves

if TYPE_CHECKING:
    from cadwyn_core.structure.versions._bundle import VersionBundle

_Schema = dict[str, Any]
_HIDDEN_FIELDS_ATTR = "_cadwyn_hidden_fields"
# Where the core schemas of lists and dicts have the schema of their items or values
_ITEM_KEYS = {"list": "items_schema", "set": "items_schema", "frozenset": "items_schema", "dict": "values_schema"}
# Stands for everything that we don't look into
_UNKNOWN_SCHEMA: _Schema = {"type": "any"}


@dataclasses.dataclass(eq=False)
class _Place:
    """A place in the body. Several params or fields can read it, each with its own schema"""

    schemas: list[_Schema]
    hidden_keys: set[str] = dataclasses.field(default_factory=set)
    # The places of the values with these keys, if models read the data
    by_key: "dict[str, _Place]" = dataclasses.field(default_factory=dict)
    # The place of every item of a list or value of a dict
    of_items: "Union[_Place, None]" = None


def _remove_hidden_fields(
    versions: "VersionBundle", version: VersionType, route: APIRoute, body: Any, *, embed_body_fields: bool
) -> Any:
    """Return the body of the request without the fields that the version hides from its client"""
    # FastAPI builds the params of overrides on each request, so we only keep the place without them
    has_overrides = bool(_get_dependency_overrides(route))
    root: Union[_Place, None] = None if has_overrides else getattr(route, _HIDDEN_FIELDS_ATTR, None)
    if root is None:
        finder = _PlaceFinder(versions, version)
        root = finder.find(route, embed_body_fields=embed_body_fields)
        if not has_overrides and not finder.has_unresolved_types:
            setattr(route, _HIDDEN_FIELDS_ATTR, root)
    if isinstance(body, FormData):
        # The values of a form are strings and files, so only the form itself can have hidden fields
        if root.hidden_keys.isdisjoint(body):
            return body
        return FormData([(key, value) for key, value in body.multi_items() if key not in root.hidden_keys])
    stack: list[tuple[Any, _Place]] = [(body, root)]
    while stack:
        data, place = stack.pop()
        if place.of_items is not None:
            items = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
            stack.extend((item, place.of_items) for item in items)
        elif isinstance(data, dict):
            for key in place.hidden_keys:
                data.pop(key, None)
            stack.extend((data[key], child) for key, child in place.by_key.items() if key in data)
    return body


class _PlaceFinder:
    def __init__(self, versions: "VersionBundle", version: VersionType) -> None:
        from cadwyn_core.schema_generation import generate_versioned_models

        super().__init__()
        generators = generate_versioned_models(versions)
        newer_versions = versions.version_values[: versions.version_values.index(version)]
        self.newer_generators = [generators[newer_version] for newer_version in newer_versions]
        # By the ids of their schemas, which the places keep alive
        self.places: dict[frozenset[int], _Place] = {}
        self.places_to_fill: list[_Place] = []
        # Pydantic can still resolve them later, e.g. once their module is imported
        self.has_unresolved_types = False

    def find(self, route: APIRoute, *, embed_body_fields: bool) -> _Place:
        """Return the place of the whole body, which only leads to the places with hidden fields"""
        root = _Place([])
        params: list[tuple[str, _Schema]] = []
        for dependant in _iter_dependants_that_fastapi_solves(route.dependant, route):
            is_embedded = embed_body_fields or _should_embed_body_fields(dependant.body_params)
            for field in dependant.body_params:
                schema = cast("_Schema", field._type_adapter.core_schema)
                # Requests that send such a param fail before they get here, so it reads nothing
                if not self._is_resolved(schema):
                    continue
                # FastAPI reads the fields of a form model from the form itself
                if not is_embedded or _get_form_models(field):
                    root.schemas.append(_resolve_schema(schema))
                else:
                    params += [(alias, schema) for alias, _ in _get_param_aliases(field)]
        self._fill(root, params)
        while self.places_to_fill:
            self._fill(self.places_to_fill.pop(), [])
        # Drop the ways to places without hidden fields, so that we don't walk through them
        places = {root, *self.places.values()}
        outer_places: defaultdict[_Place, list[_Place]] = defaultdict(list)
        for place in places:
            for child in (*place.by_key.values(), *([] if place.of_items is None else [place.of_items])):
                outer_places[child].append(place)
        useful: set[_Place] = set()
        to_visit = [place for place in places if place.hidden_keys]
        while to_visit:
            place = to_visit.pop()
            if place not in useful:
                useful.add(place)
                to_visit.extend(outer_places[place])
        for place in places:
            place.by_key = {key: child for key, child in place.by_key.items() if child in useful}
            place.of_items = place.of_items if place.of_items in useful else None
        return root

    def _is_resolved(self, schema: Any) -> bool:
        """Whether pydantic could build the schema, which fails if e.g. a type is only imported for type checkers"""
        try:
            schema["type"]
        except PydanticUserError:
            self.has_unresolved_types = True
            return False
        return True

    def _get_place(self, schemas: Iterable[_Schema]) -> _Place:
        resolved_schemas = {id(schema): schema for schema in map(_resolve_schema, schemas)}
        key = frozenset(resolved_schemas)
        if key not in self.places:
            self.places[key] = _Place(list(resolved_schemas.values()))
            self.places_to_fill.append(self.places[key])
        return self.places[key]

    def _fill(self, place: _Place, params: list[tuple[str, _Schema]]) -> None:
        """Find what the place's schemas and the params, which are keys and the schemas of their values, read there"""
        schema_types = {schema["type"] for schema in place.schemas}
        if len(schema_types) == 1 and not params and (item_key := _ITEM_KEYS.get(*schema_types)):
            place.of_items = self._get_place(schema.get(item_key, _UNKNOWN_SCHEMA) for schema in place.schemas)
        # Anything else might read any key, and all params and fields that share the data must get the same data
        if not all(map(_is_plain_model, place.schemas)):
            return
        schemas_by_key: defaultdict[str, list[_Schema]] = defaultdict(list)
        for key, value_schema in itertools.chain(params, *map(_iter_read_keys, place.schemas)):
            schemas_by_key[key].append(value_schema)
        place.by_key = {key: self._get_place(schemas) for key, schemas in schemas_by_key.items()}
        # A model that allows extra keys shows all of them to the client
        if all(schema.get("config", {}).get("extra_fields_behavior") != "allow" for schema in place.schemas):
            hidden_keys = {key for schema in place.schemas for key in self._iter_hidden_keys(schema["cls"])}
            place.hidden_keys = hidden_keys - schemas_by_key.keys()

    def _iter_hidden_keys(self, model: Any) -> Iterator[str]:
        """Yield the keys of the fields that the copies of the model in newer versions or the head have, but not it"""
        head_model = _unwrap_model(model)
        for newer_model in (head_model, *(generator[head_model] for generator in self.newer_generators)):
            hidden_names = newer_model.model_fields.keys() - model.model_fields.keys()
            if hidden_names and self._is_resolved(newer_model.__pydantic_core_schema__):
                keys_by_field = _get_keys_read_by_fields(newer_model)
                yield from (key for name in hidden_names for key in keys_by_field[name])


def _is_plain_model(schema: _Schema) -> bool:
    """Whether the schema is of a model whose fields read the data before any code of users gets it"""
    return (
        schema["type"] == "model"
        and not schema.get("custom_init")
        and _get_fields_core_schema(schema)["type"] == "model-fields"
    )


def _iter_read_keys(schema: _Schema) -> Iterator[tuple[str, _Schema]]:
    """Yield the keys that the model reads with the schemas of their values"""
    field_schemas = _get_fields_core_schema(schema)["fields"]
    for name, keys in _get_keys_read_by_fields(schema["cls"]).items():
        paths = cast("list[Any]", _normalize_validation_alias(field_schemas[name].get("validation_alias")) or [])
        # An `AliasPath` reads something inside of the value
        is_path = any(len(path) > 1 for path in paths)
        yield from ((key, _UNKNOWN_SCHEMA if is_path else field_schemas[name]["schema"]) for key in keys)


def _resolve_schema(schema: _Schema) -> _Schema:
    """Return the schema that validates the data itself, before anything changes it"""
    seen: set[int] = set()
    # A root model can refer to itself, and then it only accepts a null
    while id(schema) not in seen:
        seen.add(id(schema))
        schema_type = schema["type"]
        if schema_type == "definitions":
            schema = _register_core_schema_definitions(schema)
        elif schema_type == "definition-ref":
            schema = _CORE_SCHEMA_DEFINITIONS[schema["schema_ref"]]
        elif schema_type == "union":
            choices = [choice[0] if isinstance(choice, tuple) else choice for choice in schema["choices"]]
            # If the other members are plain values, e.g. in `User | str`, only one can take lists and dicts
            choices = [choice for choice in choices if choice["type"] not in _JSON_LEAF_VALUE_TYPES]
            schema = choices[0] if len(choices) == 1 else _UNKNOWN_SCHEMA
        elif (
            schema_type in ("nullable", "default", "function-after")
            or _is_renamed_key_check(schema)
            or (schema_type == "model" and schema["root_model"] and not schema.get("custom_init"))
        ):
            schema = schema["schema"]
        else:
            return schema
    return _UNKNOWN_SCHEMA
