from collections.abc import (
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import (
    Any,
    TypeAlias,
    Union,
    cast,
)
from uuid import UUID

from pydantic import AliasChoices, AliasPath, BaseModel, RootModel
from pydantic.fields import ComputedFieldInfo, FieldInfo
from pydantic_core import (
    PydanticCustomError,
)

_CoreSchema: TypeAlias = dict[str, Any]
# The keys to a value in the data of a model
_Path: TypeAlias = tuple[Union[str, int], ...]
# Most values are of these types, so we don't look any further to be faster
_SCALAR_TYPES = frozenset((str, int, float, bool, bytes, type(None), datetime, date, time, timedelta, UUID, Decimal))
_TYPES_WITH_FIELDS = frozenset(("model", "dataclass", "typed-dict"))
_UNION_SCHEMA_TYPES = frozenset(("union", "tagged-union"))
# All keys of core schemas that have other schemas, or lists or dicts of them. Everything else is data that can look
# like a schema, e.g. defaults, literal values, metadata, or the context of an error.
_KEYS_OF_SCHEMAS = frozenset(
    (
        *("schema", "lax_schema", "strict_schema", "json_schema", "python_schema", "json_schema_input_schema"),
        *("items_schema", "keys_schema", "values_schema", "extras_schema", "extras_keys_schema", "fields"),
        *("choices", "steps", "definitions", "arguments_schema", "var_args_schema", "var_kwargs_schema"),
        *("serialization", "return_schema", "computed_fields"),
    )
)


def _get_schema_shape(schema: dict[str, Any]) -> object:
    """Return what kind of data an unwrapped core schema validates into, or None if we don't walk into such data.

    Models have the shape of the head's model that they are copies of. We don't walk into tuples, sets, and other
    containers: pydantic validates their data into them, and strict schemas reject lists, which our copies would be.
    """
    schema_type = schema["type"]
    if schema_type == "model":
        return "model", getattr(schema["cls"], "__cadwyn_original_model__", schema["cls"])
    if schema_type in ("list", "dict"):
        return schema_type
    return None


def _is_core_schema(node: dict[Any, Any]) -> bool:
    """Whether a dict in a core schema is a schema, and not e.g. a dict of fields, which can have any names.

    The type of a schema is a string, while a field with the name "type" has a schema there.
    """
    return isinstance(node.get("type"), str)


def _has_core_schema_of_types(
    schema: dict[str, Any],
    types: frozenset[str],
    *,
    allows_every_field_name: bool = False,
    skips_fields_named_type: bool = False,
) -> bool:
    """Whether the core schema, its definitions, or the ones it refers to have a schema of one of the types.

    It's found without recursion. Unless it `allows_every_field_name`, it takes the fields with the names "type",
    "default", "expected", and "metadata" for keys of schemas: it fails for the first one and skips the others. Cadwyn
    only decodes the `Json[...]` fields next to them once with `decode_json_fields_once`, because that changes requests
    that pass today. If it `skips_fields_named_type`, it skips the first one too.
    """
    stack: list[Any] = [schema]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list, tuple)) and id(node) not in seen:
            seen.add(id(node))
            if not isinstance(node, dict):
                stack.extend(node)
            elif allows_every_field_name and not _is_core_schema(node):
                stack.extend(node.values())
            elif skips_fields_named_type and not _is_core_schema(node):
                stack.extend(
                    value for key, value in node.items() if key not in ("type", "default", "expected", "metadata")
                )
            elif node.get("type") in types:
                return True
            elif node.get("type") == "definition-ref" and node.get("schema_ref") in _CORE_SCHEMA_DEFINITIONS:
                stack.append(_CORE_SCHEMA_DEFINITIONS[node["schema_ref"]])
            else:
                # Defaults, literal values, and metadata are data, not schemas
                stack.extend(value for key, value in node.items() if key not in ("default", "expected", "metadata"))
    return False


def _iter_nested_schemas(schemas: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Yield the schemas and the ones in them, including the ones that they refer to"""
    stack: list[Any] = list(schemas)
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if not isinstance(node, Mapping | list | tuple) or id(node) in seen:
            continue
        seen.add(id(node))
        if not isinstance(node, Mapping):
            stack.extend(node)
            continue
        # The keys of other dicts can be anything, e.g. the names of the fields whose schemas they have
        if not isinstance(node.get("type"), str):
            stack.extend(node.values())
            continue
        _register_core_schema_definitions(node)
        yield node
        if node["type"] == "definition-ref":
            stack.append(_get_core_schema_definition(node["schema_ref"]))
        stack.extend(value for key, value in node.items() if key in _KEYS_OF_SCHEMAS)


def _get_referred_schema(schema: dict[str, Any]) -> dict[str, Any]:
    schema = _register_core_schema_definitions(schema)
    return _get_core_schema_definition(schema["schema_ref"]) if schema["type"] == "definition-ref" else schema


def _get_unchanging_model_core_schema(model: type[BaseModel]) -> Union[dict[str, Any], None]:
    """Return the fields core schema (or the root core schema) of a model that keeps its values as they are, or None.

    Besides what `_get_model_inner_core_schema` rejects, its validators of any kind and `model_post_init` could
    change the values: they wrap the model schema or its fields schema, or are its "post_init".
    """
    inner_schema = _get_model_inner_core_schema(model)
    if inner_schema is None:
        return None
    schema = _register_core_schema_definitions(cast("dict[str, Any]", model.__pydantic_core_schema__))
    if schema["type"] == "definition-ref":
        schema = _CORE_SCHEMA_DEFINITIONS[schema["schema_ref"]]
    # `_get_model_inner_core_schema` unwraps the "after" validators of the model and of its fields schema, so we check
    # that the model schema is the outermost one and that its fields schema is its own schema
    if schema["type"] != "model" or schema.get("post_init") or schema["schema"] is not inner_schema:
        return None
    return inner_schema


def _get_dumped_key(name: str, field: FieldInfo) -> str:
    # An empty alias is an alias too
    return name if field.serialization_alias is None else field.serialization_alias


def _get_dumped_key_of_computed_field(name: str, field: ComputedFieldInfo) -> str:
    return name if field.alias is None else field.alias


# Reading a core schema of an unexpected shape fails with one of these. We leave such models and fields as on main.
_CORE_SCHEMA_ERRORS = (LookupError, TypeError, AttributeError)
# The core schema types whose dumped values are their valid input, and their keys that hold child schemas as
# `(key, holds_several_schemas, is_optional)`. Any other type, such as "json" or the validators that get the raw input
# ("function-before", "function-wrap", "function-plain"), is unsafe.
# Data-valued keys such as defaults, literal values, metadata, or serializers are never walked.
_CHILD_SCHEMA_KEYS: dict[str, tuple[tuple[str, bool, bool], ...]] = {
    **dict.fromkeys(
        (
            *("any", "none", "bool", "int", "float", "decimal", "complex", "str", "bytes", "literal", "enum"),
            *("date", "time", "datetime", "timedelta", "uuid", "url", "multi-host-url", "missing-sentinel"),
            *("is-instance", "is-subclass", "callable"),
        ),
        (),
    ),
    **dict.fromkeys(("list", "set", "frozenset", "generator"), (("items_schema", False, True),)),
    **dict.fromkeys(
        (
            *("nullable", "default", "function-after", "custom-error", "model", "dataclass"),
            *("model-field", "dataclass-field", "typed-dict-field"),
        ),
        (("schema", False, False),),
    ),
    "tuple": (("items_schema", True, False),),
    "dict": (("keys_schema", False, True), ("values_schema", False, True)),
    "lax-or-strict": (("lax_schema", False, False), ("strict_schema", False, False)),
    "json-or-python": (("json_schema", False, False), ("python_schema", False, False)),
    "chain": (("steps", True, False),),
    "union": (("choices", True, False),),
    "tagged-union": (("choices", True, False),),
    "model-fields": (("fields", True, False), ("extras_schema", False, True)),
    "typed-dict": (("fields", True, False), ("extras_schema", False, True)),
    "dataclass-args": (("fields", True, False),),
}
# Parts of core schemas that are summarized separately because many schemas share them: definitions by their ref
# and models by their class. This keeps the reading of core schemas linear in their size.
_CoreSchemaUnit: TypeAlias = tuple[str, object]
_CORE_SCHEMA_DEFINITIONS: dict[str, dict[str, Any]] = {}
# The definitions of a class that we look at only once
_TEMPORARY_DEFINITIONS: ContextVar[Union[dict[str, dict[str, Any]], None]] = ContextVar(
    "_TEMPORARY_DEFINITIONS", default=None
)
_FIELDS_SCHEMA_TYPES = frozenset(("model-fields", "typed-dict", "dataclass-args"))
# The keys of the child schemas that validate the same value as their parent, e.g. as a validator or a nullable does
_KEYS_OF_SCHEMAS_OF_SAME_VALUE = ("schema", "lax_schema", "json_schema", "python_schema")
_NO_FIELDS: _CoreSchema = {"type": "model-fields", "fields": {}}
_ANY_SCHEMA: _CoreSchema = {"type": "any"}
_CORE_SCHEMA_MODELS: dict[object, dict[str, Any]] = {}
# Units are kept in the order the schema refers to them, so that the exploration order doesn't depend on hashing
_CORE_SCHEMA_UNIT_SUMMARIES: dict[_CoreSchemaUnit, tuple[bool, tuple[_CoreSchemaUnit, ...]]] = {}
_IS_CORE_SCHEMA_UNIT_SAFE: dict[_CoreSchemaUnit, bool] = {}


def _register_core_schema_definitions(schema: dict[str, Any]) -> dict[str, Any]:
    """Remember the definitions of a "definitions" core schema and return the schema that refers to them"""
    if schema["type"] != "definitions":
        return schema
    temporary_definitions = _TEMPORARY_DEFINITIONS.get()
    definitions = _CORE_SCHEMA_DEFINITIONS if temporary_definitions is None else temporary_definitions
    for definition in schema["definitions"]:
        definitions.setdefault(definition["ref"], definition)
    return schema["schema"]


def _get_core_schema_definition(ref: str) -> dict[str, Any]:
    temporary_definitions = _TEMPORARY_DEFINITIONS.get() or {}
    return temporary_definitions[ref] if ref in temporary_definitions else _CORE_SCHEMA_DEFINITIONS[ref]


@contextmanager
def _forgetting_definitions() -> Generator[None]:
    """Don't keep the definitions that the code in the context finds.

    An endpoint can make a new class for each request, which would stay in memory with its definitions forever.
    """
    token = _TEMPORARY_DEFINITIONS.set({})
    try:
        yield
    finally:
        _TEMPORARY_DEFINITIONS.reset(token)


def _do_compiled_aliases_match(field: FieldInfo, field_schema: object) -> bool:
    """Whether the compiled schema validates and dumps the field by the aliases of its field info.

    A custom `__get_pydantic_core_schema__` can change them, and then we don't know which keys the head reads.
    """
    return (
        isinstance(field_schema, dict)
        and _normalize_validation_alias(field_schema.get("validation_alias"))
        == _normalize_validation_alias(field.validation_alias)
        and field_schema.get("serialization_alias") == field.serialization_alias
    )


def _normalize_validation_alias(alias: object) -> object:
    if isinstance(alias, str):
        return [[alias]]
    if isinstance(alias, (AliasPath, AliasChoices)):
        alias = alias.convert_to_aliases()
    # Compiled `AliasChoices` are lists of paths, while a compiled `AliasPath` is a single path
    if isinstance(alias, list) and alias and not all(isinstance(path, list) for path in alias):
        alias = [alias]
    return alias


def _get_model_inner_core_schema(model: type[BaseModel]) -> Union[dict[str, Any], None]:
    """Return the fields core schema of the model (or the root core schema of a root model).

    Return None instead if a validator of the model gets the raw input, if the model has a model serializer,
    or if its core schema isn't shaped like the one of a plain model.
    """
    try:
        schema = _register_core_schema_definitions(cast("dict[str, Any]", model.__pydantic_core_schema__))
        if schema["type"] == "definition-ref":
            schema = _CORE_SCHEMA_DEFINITIONS[schema["schema_ref"]]
        # "after" model validators wrap the model schema and only get the validated model
        while schema["type"] == "function-after" or _is_renamed_key_check(schema):
            schema = schema["schema"]
        # A custom `__init__` might expect the input that the dump doesn't have
        if (
            schema["type"] != "model"
            or schema["cls"] is not model
            or schema.get("custom_init")
            or _is_custom_serialization(schema.get("serialization"))
            or _overrides_dumping(model)
            or not _do_compiled_settings_match(model, schema.get("config"))
        ):
            return None
        inner_schema = schema["schema"] if schema["root_model"] else _get_fields_core_schema(schema)
        # "wrap" and "plain" model validators wrap the model schema, while "before" ones wrap its fields schema
        if not schema["root_model"] and inner_schema["type"] != "model-fields":
            return None
    except _CORE_SCHEMA_ERRORS:
        return None
    return inner_schema


# The keys that the fields of a generated model lost because their aliases followed `alias`, which
# `_reject_keys_renamed_by_alias` rejects unless a field of the model reads them: `{field_name: renamed_keys}`
_KEYS_RENAMED_BY_ALIAS = "__cadwyn_keys_renamed_by_alias__"
# The checks that each model class makes, which we compute from its compiled core schema the first time it validates
_RENAMED_KEY_CHECKS = "__cadwyn_renamed_key_checks__"


def _reject_keys_renamed_by_alias(cls: type[BaseModel], data: Any, handler: Callable[[Any], Any]) -> Any:
    """Fail instead of silently giving a field its default when the data has the key that an alias instruction renamed.

    For example, `field("x").had(alias="old")` on `x: str = Field("", alias="new")` makes an older version use "old"
    instead of "new". So without migrations that rename the key, its clients that still send "new" and the responses
    that the latest version returns with "new" would lose the value of the field. We only look at the data as it
    comes in: it fails if it has the key that the field lost but none of the keys that the field reads now.
    """
    if isinstance(data, Mapping):
        for name, renamed_keys, keys_read_by_field in _get_renamed_key_checks(cls):
            renamed_key = next((renamed_key for renamed_key in renamed_keys if renamed_key in data), None)
            if renamed_key is not None and not any(key in data for key in keys_read_by_field):
                raise PydanticCustomError(
                    "renamed_key",
                    'The key "{renamed_key}" of "{field}" was renamed to "{key}" in this API version',
                    {"renamed_key": renamed_key, "field": f"{cls.__name__}.{name}", "key": keys_read_by_field[0]},
                )
    return handler(data)


def _get_renamed_key_checks(model: type[BaseModel]) -> tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]:
    """Return `(field_name, renamed_keys, keys_that_the_field_reads)` for the renamed keys that no field reads.

    The keys come from the compiled core schema of the model itself, so subclasses that change their fields and
    the settings that pydantic changes when it compiles them get their own.
    """
    checks = model.__dict__.get(_RENAMED_KEY_CHECKS)
    if checks is None:
        keys_read_by_fields = _get_keys_read_by_fields(model)
        keys_read_by_model = {key for keys in keys_read_by_fields.values() for key in keys}
        checks = tuple(
            (name, tuple(sorted(renamed_keys - keys_read_by_model)), keys_read_by_fields[name])
            for name, renamed_keys in getattr(model, _KEYS_RENAMED_BY_ALIAS).items()
            if name in keys_read_by_fields and not renamed_keys <= keys_read_by_model
        )
        setattr(model, _RENAMED_KEY_CHECKS, checks)
    return checks


def _get_keys_read_by_fields(model: type[BaseModel]) -> dict[str, tuple[str, ...]]:
    """Return the keys of the input that pydantic reads for each field, from the compiled core schema of the model"""
    schema = cast("dict[str, Any]", model.__pydantic_core_schema__)
    definitions: dict[str, dict[str, Any]] = {}
    if schema["type"] == "definitions":
        definitions = {definition["ref"]: definition for definition in schema["definitions"]}
        schema = schema["schema"]
    # Validators of the model, including `_reject_keys_renamed_by_alias`, wrap it
    while schema["type"] != "model":
        schema = definitions[schema["schema_ref"]] if schema["type"] == "definition-ref" else schema["schema"]
    config = schema.get("config", {})
    # Like pydantic-core, which reads the alias if it validates by alias, and the name if it validates by name or if
    # the field has no alias
    validate_by_alias, validate_by_name = config.get("validate_by_alias", True), config.get("validate_by_name", False)
    fields_schema = schema["schema"]
    # "before" and "after" validators of the model wrap its fields schema
    while fields_schema["type"] != "model-fields":
        fields_schema = fields_schema["schema"]
    keys_read_by_fields = {}
    for name, field_schema in fields_schema["fields"].items():
        alias = field_schema.get("validation_alias")
        paths = cast("list[list[str]]", _normalize_validation_alias(alias)) if alias is not None else []
        keys = [path[0] for path in paths] if validate_by_alias else []
        if alias is None or validate_by_name:
            keys.append(name)
        keys_read_by_fields[name] = tuple(keys)
    return keys_read_by_fields


def _is_renamed_key_check(schema: dict[str, Any]) -> bool:
    """Whether the core schema is the check that Cadwyn adds to the models whose alias instructions renamed keys.

    It only rejects some data and never changes any, so it's safe wherever the model that it wraps is.
    """
    return (
        schema["type"] == "function-wrap"
        and getattr(schema["function"]["function"], "__func__", None) is _reject_keys_renamed_by_alias
    )


def _get_fields_core_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return the fields core schema of a model or dataclass core schema"""
    fields_schema = schema["schema"]
    # "after" validators (including `root_validator(skip_on_failure=True)`) wrap the fields schema
    while fields_schema["type"] == "function-after":
        fields_schema = fields_schema["schema"]
    return fields_schema


def _overrides_dumping(cls: object) -> bool:
    """Whether a class overrides how pydantic dumps it, which its core schema doesn't describe"""
    return any(
        name in vars(base)
        for base in getattr(cls, "__mro__", ())
        if base not in (BaseModel, RootModel, object)
        for name in ("model_dump", "model_dump_json")
    )


def _is_field_schema_safe(schemas: dict[str, Any], key: str) -> bool:
    """Whether the dumped value of the field with the core schema at `schemas[key]` is its valid input"""
    units: dict[_CoreSchemaUnit, None] = {}
    try:
        if _has_unsafe_core_schema(schemas[key], units):
            return False
    except _CORE_SCHEMA_ERRORS:
        return False
    return all(_is_core_schema_unit_safe(unit) for unit in units)


def _is_core_schema_unit_safe(root: _CoreSchemaUnit) -> bool:
    """Whether nothing reachable from the core schema unit makes its dumped values invalid input.

    Each unit is explored once: if nothing unsafe is found, nothing is reachable from any of the explored units either.
    """
    if root in _IS_CORE_SCHEMA_UNIT_SAFE:
        return _IS_CORE_SCHEMA_UNIT_SAFE[root]
    explored: set[_CoreSchemaUnit] = set()
    parents: dict[_CoreSchemaUnit, _CoreSchemaUnit] = {}
    to_explore = [root]
    while to_explore:
        unit = to_explore.pop()
        is_safe = _IS_CORE_SCHEMA_UNIT_SAFE.get(unit)
        if unit in explored or is_safe:
            continue
        is_unsafe, units = (True, ()) if is_safe is False else _summarize_core_schema_unit(unit)
        if is_unsafe:
            # Everything on the way from the root reaches it too
            while True:
                _IS_CORE_SCHEMA_UNIT_SAFE[unit] = False
                if unit == root:
                    return False
                unit = parents[unit]
        explored.add(unit)
        for child in units:
            parents.setdefault(child, unit)
            to_explore.append(child)
    for unit in explored:
        _IS_CORE_SCHEMA_UNIT_SAFE[unit] = True
    return True


def _summarize_core_schema_unit(unit: _CoreSchemaUnit) -> tuple[bool, tuple[_CoreSchemaUnit, ...]]:
    if unit not in _CORE_SCHEMA_UNIT_SUMMARIES:
        kind, key = unit
        body = (_CORE_SCHEMA_DEFINITIONS if kind == "ref" else _CORE_SCHEMA_MODELS).get(key)
        units: dict[_CoreSchemaUnit, None] = {}
        try:
            # A definition that we haven't seen is unsafe
            is_unsafe = body is None or _has_unsafe_core_schema(body, units, is_unit_body=True)
        except _CORE_SCHEMA_ERRORS:
            is_unsafe = True
        _CORE_SCHEMA_UNIT_SUMMARIES[unit] = (is_unsafe, tuple(units))
    return _CORE_SCHEMA_UNIT_SUMMARIES[unit]


def _has_unsafe_core_schema(
    schema: dict[str, Any], units: dict[_CoreSchemaUnit, None], *, is_unit_body: bool = False
) -> bool:
    """Whether the core schema itself makes its dumped values invalid input. Collect the units it refers to.

    That's the case for custom serializers, `Json`, `OnErrorOmit`, models that forbid extra keys but dump computed
    fields, models with a custom `__init__`, validators that get the raw input, and core schema types we don't know.
    """
    # References and models can carry serializers too, e.g. `Annotated[Model, PlainSerializer(...)]`,
    # so we check them before we summarize the schemas that they refer to
    if _is_custom_serialization(schema.get("serialization")):
        return True
    # `OnErrorOmit` and other defaults that swallow errors make invalid data pass, so we can't tell what the dumped
    # keys break
    if schema.get("on_error", "raise") != "raise":
        return True
    schema_type = schema["type"]
    if schema_type == "definition-ref":
        units["ref", schema["schema_ref"]] = None
        return False
    if _is_renamed_key_check(schema):
        return _has_unsafe_core_schema(schema["schema"], units, is_unit_body=is_unit_body)
    if schema_type == "model" and not is_unit_body:
        _CORE_SCHEMA_MODELS.setdefault(schema["cls"], schema)
        units["model", schema["cls"]] = None
        return False
    if (
        schema_type not in _CHILD_SCHEMA_KEYS
        or schema.get("custom_init")
        or (schema_type == "model" and _overrides_dumping(schema["cls"]))
        or (
            schema_type in ("model", "dataclass")
            and schema.get("config", {}).get("extra_fields_behavior") == "forbid"
            and _get_fields_core_schema(schema).get("computed_fields")
        )
    ):
        return True
    return any(_has_unsafe_core_schema(child, units) for child in _get_child_core_schemas(schema))


def _get_child_core_schemas(schema: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for key, holds_several, is_optional in _CHILD_SCHEMA_KEYS[schema["type"]]:
        if is_optional and key not in schema:
            continue
        child = schema[key]
        if holds_several:
            for item in child.values() if isinstance(child, dict) else child:
                # Union choices can be `(schema, label)` tuples
                yield item[0] if isinstance(item, tuple) else item
        else:
            yield child


def _is_custom_serialization(serialization: object) -> bool:
    # Serializers that only run in JSON mode don't affect `model_dump()`
    return isinstance(serialization, dict) and serialization.get("when_used") not in ("json", "json-unless-none")


def _is_serializer_of_pydantic(serialization: dict[str, Any]) -> bool:
    """Whether pydantic itself has made the function that serializes the value, e.g. for URLs, paths, or IP addresses.

    These only write values in another format.
    """
    return str(getattr(serialization.get("function"), "__module__", "")).startswith("pydantic.")


def _get_validation_paths(model: type[BaseModel], name: str, field: FieldInfo) -> list[list[Union[str, int]]]:
    """Return the paths in the input data that the field validates, in the order Pydantic tries them"""
    alias = field.validation_alias
    validate_by_alias, validate_by_name, _ = _get_validation_settings(model)
    paths: list[list[Union[str, int]]] = []
    if not validate_by_alias or alias is None:
        paths.append([name])
    else:
        # Pydantic only accepts strings, `AliasPath`, and `AliasChoices`, which this turns into lists of paths
        paths.extend(cast("list[list[Union[str, int]]]", _normalize_validation_alias(alias)))
    if validate_by_name:
        paths.append([name])
    return paths


def _get_validation_settings(model: type[BaseModel]) -> tuple[bool, bool, str]:
    """Return `(validate_by_alias, validate_by_name, extra)` of the model's config, resolved like pydantic does"""
    config = model.model_config
    validate_by_alias = config.get("validate_by_alias", True)
    validate_by_name = config.get("validate_by_name")
    if validate_by_name is None:
        populate_by_name = config.get("populate_by_name")
        if populate_by_name is None:
            validate_by_name = not validate_by_alias
        else:
            validate_by_alias, validate_by_name = True, populate_by_name
    return validate_by_alias, validate_by_name, config.get("extra") or "ignore"


def _is_validate_by_alias_ignored(model: type[BaseModel]) -> bool:
    """Whether the model sets `validate_by_alias=False`, but pydantic ignores it because of `populate_by_name`.

    Cadwyn used to treat the settings of such models as unknown. Without `pass_on_fields_with_aliases`, and for
    `Json[...]` values also without `decode_json_fields_once`, we still do where that didn't make requests fail, so
    that endpoints don't get other values than before.
    """
    return model.model_config.get("validate_by_alias") is False and _get_validation_settings(model)[0]


def _do_compiled_settings_match(model: type[BaseModel], compiled_config: object) -> bool:
    """Whether the compiled schema validates the model's keys with the settings of its config, which we plan with.

    A custom `__get_pydantic_core_schema__` can change them.
    """
    return isinstance(compiled_config, dict) and _get_validation_settings(model) == (
        compiled_config.get("validate_by_alias", True),
        compiled_config.get("validate_by_name", False),
        compiled_config.get("extra_fields_behavior", "ignore"),
    )


def _get_head_model(model: type[BaseModel]) -> type[BaseModel]:
    return getattr(model, "__cadwyn_original_model__", model)


def _iter_schemas_of_value(schema: Any) -> Iterator[_CoreSchema]:
    """Yield the schemas that validate the value itself, without the ones around them that pass it on"""
    # Types can refer to the same type many times, also through other ones, so we look into each of them only once
    seen: set[tuple[str, bool]] = set()
    to_visit: list[tuple[_CoreSchema, Any]] = [(schema, None)]
    while to_visit:
        schema, serialization = to_visit.pop()
        schema = _register_core_schema_definitions(schema)
        if _is_serialized_as_any(schema):
            # `SerializeAsAny` can be on a reference to a model, but it matters for the model
            serialization = schema["serialization"]
        if schema["type"] == "definition-ref":
            ref = schema["schema_ref"], serialization is not None
            if ref not in seen:
                seen.add(ref)
                to_visit.append((_get_core_schema_definition(schema["schema_ref"]), serialization))
            continue
        children = _get_schemas_of_same_value(schema)
        if not children:
            yield schema if serialization is None else {**schema, "serialization": serialization}
        to_visit.extend((child, serialization) for child in reversed(children))


def _get_schemas_of_same_value(schema: _CoreSchema) -> list[_CoreSchema]:
    """Return the schemas in the schema that validate the same value, e.g. the ones that a union chooses from"""
    if schema["type"] in ("model", "dataclass", "json") and not schema.get("root_model"):
        return []
    choices = schema.get("choices", ())
    children = [
        *(schema[key] for key in _KEYS_OF_SCHEMAS_OF_SAME_VALUE if key in schema),
        *schema.get("steps", ()),
        *(choices.values() if isinstance(choices, dict) else choices),
    ]
    # Union choices can be `(schema, label)` tuples
    return [child[0] if isinstance(child, tuple) else child for child in children]


def _is_serialized_as_any(schema: _CoreSchema) -> bool:
    """Whether pydantic serializes the value by its own type instead of the one that has validated it"""
    return schema.get("serialization", {}).get("type") == "any"


def _get_extras_schema(schema: _CoreSchema) -> Union[_CoreSchema, None]:
    """Return the schema of the extra keys that a model, a dataclass, or a typed dict keeps, or None if it keeps none"""
    fields_schema = _get_fields_schema(schema)
    extra = fields_schema.get("extra_behavior") or schema.get("config", {}).get("extra_fields_behavior")
    return fields_schema.get("extras_schema", _ANY_SCHEMA) if extra == "allow" else None


def _get_fields_schema(schema: _CoreSchema) -> _CoreSchema:
    while schema["type"] not in _FIELDS_SCHEMA_TYPES:
        # A custom `__get_pydantic_core_schema__` can replace the fields. Root models have none and can refer to
        # themselves.
        schema = _NO_FIELDS if schema.get("root_model") else _get_referred_schema(schema.get("schema", _NO_FIELDS))
    return schema


def _iter_fields(schema: _CoreSchema) -> Iterator[tuple[str, _Path, _CoreSchema]]:
    """Yield the name, the path in the data, and the schema of each field of a model, a dataclass, or a typed dict.

    A field that reads one of several paths comes once for each of them.
    """
    fields = _get_fields_schema(schema)["fields"]
    model = schema["cls"] if schema["type"] == "model" else None
    config = schema.get("config", {})
    for field_name, field_schema in fields.items() if isinstance(fields, dict) else enumerate(fields):
        name = field_schema.get("name", field_name)
        # A custom `__get_pydantic_core_schema__` can add fields that the model doesn't know
        if model is not None and name in model.model_fields:
            paths = _get_validation_paths(model, name, model.model_fields[name])
        else:
            alias = field_schema.get("validation_alias")
            by_alias = alias is not None and config.get("validate_by_alias", True)
            paths = cast("list[list[Union[str, int]]]", _normalize_validation_alias(alias)) if by_alias else []
            if not by_alias or config.get("validate_by_name", False):
                paths = [*paths, [name]]
        for path in paths:
            yield name, tuple(path), field_schema["schema"]


def _get_item_schema(schema: _CoreSchema, index: int) -> Union[_CoreSchema, None]:
    """Return the schema of the item with the index, if the value can be a list"""
    items_schema: Any = schema.get("items_schema")
    if schema["type"] != "tuple":
        return items_schema
    # The last schema of a tuple can be the one of any number of items
    index = min(index, schema.get("variadic_item_index", index))
    return items_schema[index] if index < len(items_schema) else None
