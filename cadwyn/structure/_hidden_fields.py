# pyright: reportImportCycles=false
"""Removes the fields that the client's version hides from the bodies that Cadwyn passes on as the client has sent them

The version ignores the keys of these fields, but the models of newer versions and of the head would read them. We find
the keys in the core schemas alone, once per route. We never guess: wherever something might read a key in a way that
the schemas don't tell, e.g. a "before" validator, the body stays as it is.
"""

import dataclasses
from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, Union, cast

from fastapi import params
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant
from fastapi.routing import APIRoute
from starlette.datastructures import FormData

from cadwyn.structure._core_schemas import _UNKNOWN_SCHEMA, _CoreSchemas, _get_original_model, _is_resolved, _Schema

if TYPE_CHECKING:
    from cadwyn.structure.versions import VersionBundle

_HIDDEN_FIELDS_ATTR = "_cadwyn_hidden_fields"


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
    versions: "VersionBundle",
    version: str,
    route: APIRoute,
    head_route: APIRoute,
    body: Any,
    *,
    embed_body_fields: bool,
) -> Any:
    """Return the body of the request without the fields that the version hides from its client"""
    # The route of the version can have an outdated copy of them
    overrides = getattr(head_route.dependency_overrides_provider, "dependency_overrides", None) or {}
    # FastAPI builds the params of overrides on each request, so we only keep the place without them
    root: Union[_Place, None] = None if overrides else getattr(route, _HIDDEN_FIELDS_ATTR, None)
    if root is None:
        finder = _PlaceFinder(versions, version)
        root = finder.find(route.dependant, overrides, embed_body_fields=embed_body_fields)
        if not overrides and not finder.has_unresolved_types:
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
            # The body can have many small dicts, and the model many fields
            for key in data.keys() & place.hidden_keys:
                del data[key]
            stack.extend((data[key], place.by_key[key]) for key in data.keys() & place.by_key.keys())
    return body


class _PlaceFinder:
    def __init__(self, versions: "VersionBundle", version: str) -> None:
        from cadwyn.schema_generation import generate_versioned_models

        super().__init__()
        generators = generate_versioned_models(versions)
        newer_versions = versions.version_values[: versions.version_values.index(version)]
        self.newer_generators = [generators[newer_version] for newer_version in newer_versions]
        self.core_schemas = _CoreSchemas()
        # By the ids of their schemas, which the places keep alive
        self.places: dict[frozenset[int], _Place] = {}
        self.places_to_fill: list[_Place] = []
        # Pydantic can still resolve them later, e.g. once their module is imported
        self.has_unresolved_types = False

    def find(self, dependant: Dependant, overrides: dict[Any, Any], *, embed_body_fields: bool) -> _Place:
        """Return the place of the whole body, which only leads to the places with hidden fields"""
        root = _Place([])
        params_by_key: list[tuple[str, _Schema]] = []
        for solved_dependant in _iter_solved_dependants(dependant, overrides):
            is_embedded = embed_body_fields or len(solved_dependant.body_params) > 1
            for field in solved_dependant.body_params:
                schema = self._get_param_schema(field)
                # Requests that send such a param fail before they get here, so it reads nothing
                if schema is None:  # pragma: no cover
                    continue
                unwrapped_schema = self._unwrap(schema)
                # FastAPI reads the fields of a form model from the form itself
                is_form_model = isinstance(field.field_info, params.Form) and unwrapped_schema["type"] == "model"
                if not is_embedded or is_form_model:
                    root.schemas.append(unwrapped_schema)
                else:
                    # FastAPI versions differ in which of these they read
                    keys = {field.alias, getattr(field.field_info, "validation_alias", None)}
                    params_by_key += [(key, schema) for key in keys if isinstance(key, str)]
        self._fill(root, params_by_key)
        while self.places_to_fill:
            self._fill(self.places_to_fill.pop(), [])
        # Drop the ways to places without hidden fields, so that we don't walk through them
        useful: set[_Place] = set()
        places = {root, *self.places.values()}
        while found := {
            place
            for place in places - useful
            if place.hidden_keys or place.of_items in useful or not useful.isdisjoint(place.by_key.values())
        }:
            useful |= found
        for place in places:
            place.by_key = {key: child for key, child in place.by_key.items() if child in useful}
            place.of_items = place.of_items if place.of_items in useful else None
        return root

    def _get_param_schema(self, field: Any) -> Union[_Schema, None]:
        # Only params of pydantic 2 have a type adapter
        type_adapter = getattr(field, "_type_adapter", None)
        return self._check_resolved(type_adapter.core_schema) if type_adapter else _UNKNOWN_SCHEMA

    def _check_resolved(self, schema: Any) -> Union[_Schema, None]:
        """Return the schema, or None if pydantic couldn't build it"""
        if not _is_resolved(schema):  # pragma: no cover
            self.has_unresolved_types = True
            return None
        return schema

    def _unwrap(self, schema: _Schema) -> _Schema:
        unwrapped_schema = self.core_schemas.unwrap(schema)
        # The validator might read any key
        return _UNKNOWN_SCHEMA if unwrapped_schema.has_validators_before else unwrapped_schema.schema

    def _get_place(self, schemas: Iterable[_Schema]) -> _Place:
        unwrapped_schemas = {id(schema): schema for schema in map(self._unwrap, schemas)}
        key = frozenset(unwrapped_schemas)
        if key not in self.places:
            self.places[key] = _Place(list(unwrapped_schemas.values()))
            self.places_to_fill.append(self.places[key])
        return self.places[key]

    def _fill(self, place: _Place, params: list[tuple[str, _Schema]]) -> None:
        """Find what the place's schemas and the params, which are keys and the schemas of their values, read there"""
        schema_types = {schema["type"] for schema in place.schemas}
        if not params and schema_types in ({"list"}, {"dict"}):
            item_key = "items_schema" if schema_types == {"list"} else "values_schema"
            place.of_items = self._get_place(schema.get(item_key, _UNKNOWN_SCHEMA) for schema in place.schemas)
        # Anything else might read any key, and all params and fields that share the data must get the same data
        if not schema_types <= {"model"}:
            return
        schemas_by_key: defaultdict[str, list[_Schema]] = defaultdict(list)
        for key, schema in params:
            schemas_by_key[key].append(schema)
        for model_schema in place.schemas:
            for field in self.core_schemas.get_fields(model_schema).values():
                for key in field.keys:
                    schemas_by_key[key].append(_UNKNOWN_SCHEMA if field.paths else field.schema)
        place.by_key = {key: self._get_place(schemas) for key, schemas in schemas_by_key.items()}
        # A model that allows extra keys shows all of them to the client
        if all(schema.get("config", {}).get("extra_fields_behavior") != "allow" for schema in place.schemas):
            hidden_keys = {key for schema in place.schemas for key in self._iter_hidden_keys(schema["cls"])}
            place.hidden_keys = hidden_keys - schemas_by_key.keys()

    def _iter_hidden_keys(self, model: Any) -> Iterator[str]:
        """Yield the keys of the fields that the copies of the model in newer versions or the head have, but not it"""
        head_model = _get_original_model(model)
        for newer_model in (head_model, *(generator[head_model] for generator in self.newer_generators)):
            hidden_names = newer_model.model_fields.keys() - model.model_fields.keys()
            schema = self._check_resolved(newer_model.__pydantic_core_schema__) if hidden_names else None
            # The model can have its own `__init__`, and then the schema only tells the keys that it passes on
            layers = self.core_schemas.unwrap(schema).layers if schema is not None else ()
            for layer in layers:
                if layer["type"] == "model":
                    fields = self.core_schemas.get_fields(layer)
                    yield from (key for name in hidden_names if name in fields for key in fields[name].keys)


def _iter_solved_dependants(dependant: Dependant, overrides: dict[Any, Any]) -> Iterator[Dependant]:
    """Yield the dependant and all of its dependencies as FastAPI solves them"""
    yield dependant
    for sub_dependant in dependant.dependencies:
        call = overrides.get(sub_dependant.call, sub_dependant.call)
        if call is not sub_dependant.call:
            sub_dependant = get_dependant(
                path=cast("str", sub_dependant.path), call=call, name=sub_dependant.name, scope=sub_dependant.scope
            )
        yield from _iter_solved_dependants(sub_dependant, overrides)
