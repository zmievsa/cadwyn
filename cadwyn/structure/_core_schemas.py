"""Reads the core schemas of pydantic, which tell how it validates and dumps data and where it runs code of users"""

from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from pydantic import AliasPath, BaseModel, PydanticUserError

_Schema = dict[str, Any]
# Stands for everything that we don't look into
_UNKNOWN_SCHEMA: _Schema = {"type": "any"}
# Data of these types is never a dict or a list in JSON
_LEAF_TYPES = {"none", "bool", "int", "float", "decimal", "str", "date", "time", "datetime", "timedelta", "uuid"}
# A reference can have its own serializer
_REFERENCE_TYPES = ("definitions", "definition-ref")
# Where other schemas are in a schema for validation. Any other key can have data that looks like a schema
_INNER_SCHEMA_KEYS = {
    "arguments_schema",
    "choices",
    "extras_keys_schema",
    "extras_schema",
    "fields",
    "items_schema",
    "json_schema",
    "keys_schema",
    "lax_schema",
    "python_schema",
    "return_schema",
    "schema",
    "steps",
    "strict_schema",
    "values_schema",
    "var_args_schema",
    "var_kwargs_schema",
}


class _Field(NamedTuple):
    """A field of a model"""

    # The keys of the data that pydantic reads the field from, in the order in which it tries them
    keys: tuple[str, ...]
    # The same as paths, also with what an `AliasPath` reads inside of the values
    all_paths: tuple[AliasPath, ...]
    # The paths that go inside of the values, by their first keys
    paths: dict[str, list[AliasPath]]
    # The key of the field in dumps
    dump_key: str
    # Whether dumps can leave out the field
    can_be_excluded: bool
    # What validates and dumps the value
    schema: _Schema


class _UnwrappedSchema(NamedTuple):
    # The schema of the model, list, or dict that validates the data itself, or an unknown one
    schema: _Schema
    # All schemas from the outermost one to that one, e.g. of its validators
    layers: tuple[_Schema, ...]

    @property
    def has_validators_before(self) -> bool:
        """Whether a validator can change the data before the schema validates it"""
        return any(layer["type"] in ("function-before", "function-wrap", "function-plain") for layer in self.layers)


class _CoreSchemas:
    """Core schemas that refer to each other. Its results are cached by the ids of the schemas, which it keeps alive"""

    def __init__(self) -> None:
        super().__init__()
        self._definitions: dict[str, _Schema] = {}
        self._unwrapped_schemas: dict[int, _UnwrappedSchema] = {}
        self._fields: dict[int, dict[str, _Field]] = {}

    def refer(self, schema: _Schema) -> _Schema:
        """Return the schema itself instead of a reference to it"""
        while schema["type"] in _REFERENCE_TYPES:
            schema = self.follow_reference(schema)
        return schema

    def follow_reference(self, schema: Mapping[str, Any]) -> _Schema:
        """Return what a schema of `_REFERENCE_TYPES` refers to, which can be another reference"""
        if schema["type"] == "definition-ref":
            return self._definitions[schema["schema_ref"]]
        for definition in schema["definitions"]:
            self._definitions.setdefault(definition["ref"], definition)
        return schema["schema"]

    def unwrap(self, schema: _Schema) -> _UnwrappedSchema:
        """Go through everything around the model, list, or dict that the schema is for"""
        if id(schema) not in self._unwrapped_schemas:
            self._unwrapped_schemas[id(schema)] = self._unwrap(schema)
        return self._unwrapped_schemas[id(schema)]

    def _unwrap(self, schema: _Schema) -> _UnwrappedSchema:
        layers = []
        # A root model can refer to itself, and then it only accepts a null
        seen: set[int] = set()
        while id(schema) not in seen:
            seen.add(id(schema))
            # We also keep the schema alive here, because we cache by ids
            layers.append(schema)
            schema_type = schema["type"]
            if schema_type in _REFERENCE_TYPES:
                schema = self.follow_reference(schema)
            elif schema_type == "union":
                choices = [choice[0] if isinstance(choice, tuple) else choice for choice in schema["choices"]]
                # If the other members are plain values, e.g. in `User | str`, only one can take lists and dicts
                choices = [choice for choice in choices if choice["type"] not in _LEAF_TYPES]
                if len(choices) != 1:
                    break
                schema = choices[0]
            elif schema_type == "model" and schema.get("custom_init"):
                break
            elif schema_type == "model" and not schema.get("root_model"):
                fields_schema = schema["schema"]
                while fields_schema["type"] in ("function-after", "function-before", "function-wrap"):
                    layers.append(fields_schema)
                    fields_schema = fields_schema["schema"]
                return _UnwrappedSchema(
                    schema if fields_schema["type"] == "model-fields" else _UNKNOWN_SCHEMA, tuple(layers)
                )
            elif schema_type in ("list", "dict"):
                return _UnwrappedSchema(schema, tuple(layers))
            elif schema_type in ("nullable", "default", "function-after", "function-before", "function-wrap", "model"):
                schema = schema["schema"]
            else:
                break
        return _UnwrappedSchema(_UNKNOWN_SCHEMA, tuple(layers))

    def get_fields(self, model_schema: _Schema) -> dict[str, _Field]:
        """Return the fields of the schema of a model by their names"""
        if id(model_schema) not in self._fields:
            fields_schema = model_schema["schema"]
            while fields_schema["type"] != "model-fields" and "schema" in fields_schema:
                fields_schema = fields_schema["schema"]
            config = model_schema.get("config", {})
            self._fields[id(model_schema)] = {
                name: _read_field(name, field_schema, config)
                for name, field_schema in fields_schema.get("fields", {}).items()
            }
        return self._fields[id(model_schema)]

    def get_fields_of_model(self, schema: Any) -> dict[str, _Field]:
        """Return the fields of the core schema of a model, which can have validators around it"""
        while (schema := self.refer(schema))["type"] != "model" and "schema" in schema:
            schema = schema["schema"]
        return self.get_fields(schema) if schema["type"] == "model" else {}

    def iter_models(self, schema: Any) -> Iterator[type[BaseModel]]:
        """Yield all models in the schema, including the ones that it refers to"""
        stack: list[Any] = [schema] if _is_resolved(schema) else []
        seen: set[int] = set()
        while stack:
            schema = stack.pop()
            if id(schema) in seen:
                continue
            seen.add(id(schema))
            if schema.get("type") in _REFERENCE_TYPES:
                stack.append(self.follow_reference(schema))
            elif schema.get("type") == "model" and issubclass(schema["cls"], BaseModel):
                yield schema["cls"]
            stack.extend(_get_inner_schemas(schema).values())


def _get_inner_schemas(schema: Mapping[str, Any]) -> dict[tuple[str, Any], Any]:
    """Return the schemas right inside of the schema, or of a parameter in it, by their places. The rest is data"""
    inner_schemas: dict[tuple[str, Any], Any] = {}
    for key in _INNER_SCHEMA_KEYS & schema.keys():
        value = schema[key]
        if isinstance(value, (list, tuple)):
            # The members of a union can have labels
            items = enumerate(item[0] if isinstance(item, tuple) else item for item in value)
        else:
            items = value.items() if key in ("fields", "choices") else [(None, value)]
        # The schema of a dataclass has the names of its fields in "fields"
        inner_schemas.update({(key, place): item for place, item in items if isinstance(item, Mapping)})
    return inner_schemas


def _read_field(name: str, field_schema: _Schema, config: dict[str, Any]) -> _Field:
    alias = field_schema.get("validation_alias")
    if isinstance(alias, str):
        alias = [alias]
    # Compiled `AliasChoices` are lists of paths, while a compiled `AliasPath` is a single path
    paths = [alias] if alias and not isinstance(alias[0], list) else alias or []
    all_paths = [AliasPath(*path) for path in paths] if config.get("validate_by_alias", True) else []
    if not paths or config.get("validate_by_name"):
        all_paths.append(AliasPath(name))
    keys = tuple(str(path.path[0]) for path in all_paths)
    paths_by_key: dict[str, list[AliasPath]] = {}
    for path in paths:
        if len(path) > 1:
            paths_by_key.setdefault(path[0], []).append(AliasPath(*path))
    # An empty alias is an alias, too
    dump_key = field_schema.get("serialization_alias", name)
    can_be_excluded = bool(field_schema.get("serialization_exclude") or field_schema.get("serialization_exclude_if"))
    return _Field(keys, tuple(all_paths), paths_by_key, dump_key, can_be_excluded, field_schema["schema"])


def _get_param_schema(param: Any) -> Any:
    """Return the schema of a body param. FastAPI's own types don't have it in all of its versions"""
    return param._type_adapter.core_schema


def _get_original_model(model: Any) -> Any:
    """Return the model of the head for its copies in all versions"""
    while hasattr(model, "__cadwyn_original_model__"):
        model = model.__cadwyn_original_model__
    return model


def _is_from_pydantic(serialization: dict[str, Any]) -> bool:
    """Whether a serializer only writes a value of some type in another way, e.g. the one of `SecretStr`"""
    module = str(getattr(serialization.get("function"), "__module__", None))
    return "function" not in serialization or module == "pydantic" or module.startswith("pydantic.")


def _is_resolved(schema: Any) -> bool:
    """Whether pydantic could build the schema, which fails if e.g. a type is only imported for type checkers"""
    try:
        schema["type"]
    except PydanticUserError:  # pragma: no cover
        return False
    return True
