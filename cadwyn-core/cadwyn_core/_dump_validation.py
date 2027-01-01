"""The head's validation of the migrated body, in which every field is found under the key that Cadwyn passes it on as.

Cadwyn validates the body for the client's version, dumps it for the migrations, and validates that for the head. A
field can be dumped to another key than the ones that it's validated from, e.g. with `validation_alias` or a separate
`serialization_alias`, and Pydantic ignores keys that it doesn't know. So we build the validator of the head's body
once more, from the same core schema, but with the dumped key of each field as one more alias, after its own ones.

A body that isn't a model itself, e.g. `list[Model]`, isn't dumped. Pydantic can read the attributes of its models
then, so the additional alias is the name of the field.
"""

import inspect
import itertools
import json
import threading
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple, TypeAlias, Union, cast

from pydantic import BaseModel, TypeAdapter
from pydantic.errors import PydanticUserError
from pydantic_core import SchemaError, SchemaValidator

from cadwyn_core._utils import lenient_issubclass
from cadwyn_core.structure.versions._aliases import _get_restore_plan, _RestorePlan
from cadwyn_core.structure.versions._core_schema import (
    _CORE_SCHEMA_DEFINITIONS,
    _CORE_SCHEMA_ERRORS,
    _KEYS_OF_SCHEMAS,
    _TYPES_WITH_FIELDS,
    _has_core_schema_of_types,
    _is_validate_by_alias_ignored,
    _normalize_validation_alias,
    _register_core_schema_definitions,
)

_Schema: TypeAlias = dict[str, Any]

# Everything else is data that can look like a schema, or doesn't validate anything
_KEYS_OF_VALIDATING_SCHEMAS = _KEYS_OF_SCHEMAS - {"serialization"}
# Validators rarely change the type of a value
_WRAPPERS = frozenset(("nullable", "default", "function-after", "function-before", "function-wrap"))
# If the head decodes the values of these core schema types once more, it always fails, so they can't get lost silently
_TYPES_WITHOUT_OTHER_VALUES = _TYPES_WITH_FIELDS | {
    "bool",
    "date",
    "datetime",
    "decimal",
    "dict",
    "enum",
    "float",
    "frozenset",
    "int",
    "list",
    "none",
    "set",
    "tagged-union",
    "time",
    "timedelta",
    "tuple",
    "uuid",
}
_IS_ALREADY_DECODED = "it has a decoded `Json[...]` value, which Cadwyn can't encode again"
_IS_DECODED_TWICE = "Cadwyn decodes the strings in its `Json[...]` value twice, unless a migration encodes them again"
_HAS_PREBUILT_SETTING = "_use_prebuilt" in inspect.signature(SchemaValidator).parameters
_building_lock = threading.Lock()


class JsonEncoding(NamedTuple):
    """Whether Cadwyn encodes the values of `Json[...]` fields again, which the dump has decoded"""

    is_encoded: bool = False
    # Whether it only would with `decode_json_fields_once`
    needs_setting: bool = False
    # Whether the app has set `decode_json_fields_once`
    decodes_once: bool = False


_NO_JSON_ENCODING = JsonEncoding()


def get_json_encoding(
    can_encode: Callable[[bool], bool], core_schemas: Iterable[Any], *, decodes_once: bool
) -> JsonEncoding:
    """Return whether Cadwyn encodes the values, by whether it can without and with `decode_json_fields_once`"""
    is_encoded = can_encode(decodes_once)
    if is_encoded or decodes_once:
        return JsonEncoding(is_encoded, decodes_once=decodes_once)
    # With `defer_build`, Pydantic builds the core schemas when something reads them. Doing that only for the warning
    # would change requests without the setting, so we assume that it helps.
    is_deferred = any(not isinstance(schema, dict) for schema in core_schemas)
    return JsonEncoding(is_encoded, needs_setting=is_deferred or can_encode(not decodes_once))


class DumpValidation(NamedTuple):
    # None if the type finds all of its fields itself, or none of the lost ones can be found
    validator: Union[SchemaValidator, None] = None
    # What the head doesn't find, e.g. `Model.field`, and why
    lost_fields: tuple[tuple[str, str], ...] = ()
    # Whether the head would find some of it with `pass_on_fields_with_aliases`
    can_find_more: bool = False
    # Whether the head would get some of it with `decode_json_fields_once`
    can_encode_more: bool = False
    # The models that lose their extra keys unless they get what the client has sent
    models_with_extra_keys: tuple[type[BaseModel], ...] = ()
    # Cadwyn can't encode these fields if one of these models doesn't get what the client has sent
    encoded_json_fields: tuple[str, ...] = ()
    models_with_mixed_up_names: tuple[Any, ...] = ()

    def with_fields_lost_in_objects(self, models_with_client_data: frozenset[Any]) -> "DumpValidation":
        reason = "the head only gets the attributes of the models in a body that isn't a model itself"
        lost_extra_keys = [
            (f"The extra keys of {model.__name__}", reason)
            for model in self.models_with_extra_keys
            if model not in models_with_client_data
        ]
        lost_json_fields = [
            (name, _IS_DECODED_TWICE)
            for name in self.encoded_json_fields
            if not models_with_client_data.issuperset(self.models_with_mixed_up_names)
        ]
        return self._replace(lost_fields=(*self.lost_fields, *lost_extra_keys, *lost_json_fields))


def get_dump_validation(
    type_adapter: TypeAdapter[Any],
    # The type that has validated the body, if it's another one
    source: Union[TypeAdapter[Any], None] = None,
    *,
    # Without it, we only find out which fields get lost
    pass_on_fields_with_aliases: bool = True,
    # The models of the head that get what the client has sent, although the body isn't a model
    models_with_client_data: frozenset[Any] = frozenset(),
    json_encoding: JsonEncoding = _NO_JSON_ENCODING,
) -> DumpValidation:
    try:
        source_rewriter = (
            None if source is None else _Rewriter(cast("_Schema", source.core_schema), json_encoding=json_encoding)
        )
        rewriter = _Rewriter(
            cast("_Schema", type_adapter.core_schema),
            source_rewriter,
            models_with_client_data,
            json_encoding=json_encoding,
        )
        about_objects = DumpValidation(
            models_with_extra_keys=tuple(rewriter.models_with_extra_keys),
            encoded_json_fields=tuple(rewriter.encoded_json_fields),
            models_with_mixed_up_names=tuple(rewriter.models_with_mixed_up_names),
        )
        if not pass_on_fields_with_aliases:
            return about_objects._replace(
                lost_fields=tuple((rewriter.lost_fields | rewriter.moved_fields).items()),
                can_find_more=bool(rewriter.moved_fields) or rewriter.needs_keys_to_encode,
                can_encode_more=rewriter.can_encode_more or rewriter.can_encode_instead_of_adding_keys,
            )
        validator = _build_validator(rewriter.schema, rewriter.classes) if rewriter.has_changes else None
    except PydanticUserError:  # Pydantic can't resolve the names in the type, so every request fails
        return DumpValidation()
    except (SchemaError, *_CORE_SCHEMA_ERRORS) as exc:
        reason = f"Cadwyn can't process the core schema of the body ({type(exc).__name__}), so they can get lost"
        return DumpValidation(None, (("Fields with aliases", reason),))
    lost_fields = tuple((rewriter.lost_fields | rewriter.problems_of_added_keys).items())
    return about_objects._replace(
        validator=validator,
        lost_fields=lost_fields,
        can_encode_more=rewriter.can_encode_more,
    )


def describe_lost_fields(validations: Iterable[DumpValidation], body: str, function: str) -> Union[str, None]:
    """Return the warning about the fields that get lost, if any do"""
    validations = list(validations)
    lost_fields = {lost_field for validation in validations for lost_field in validation.lost_fields}
    if not lost_fields:
        return None
    lines = [f"Cadwyn can't pass these fields of {body} on to your latest models:"]
    lines += [f"- {name}, because {reason}" for name, reason in sorted(lost_fields)]
    if any(validation.can_find_more for validation in validations):
        lines.append(
            f"Pass `pass_on_fields_with_aliases=True` to `{function}`, which is the default in Cadwyn 10. Then your "
            "models also find the fields under the keys that they are passed on as."
        )
    if any(validation.can_encode_more for validation in validations):
        lines.append(
            f"Pass `decode_json_fields_once=True` to `{function}`. Then your models get the `Json[...]` values that "
            "the client has sent. Clients that encode strings twice to work around this have to encode them once."
        )
    return "\n".join(lines)


def _build_validator(schema: _Schema, classes: list[Any]) -> SchemaValidator:
    # Pydantic would reuse the validators of the models in the schema, which only know the models' own aliases
    if _HAS_PREBUILT_SETTING:
        # Only the constructor we checked at import time accepts this keyword. Pydantic 2.12's stubs don't.
        return cast("Callable[..., SchemaValidator]", SchemaValidator)(schema, _use_prebuilt=False)
    with _building_lock, _incomplete(classes):  # pragma: no cover # Pydantic < 2.13
        return SchemaValidator(cast("Any", schema))


@contextmanager
def _incomplete(classes: list[Any]) -> Generator[None]:  # pragma: no cover # Pydantic < 2.13
    """Pydantic 2.12 has no setting for it, but it only reuses the validators of the classes that are complete"""
    complete = [cls for cls in dict.fromkeys(classes) if cls.__dict__.get("__pydantic_complete__")]
    try:
        for cls in complete:
            type.__setattr__(cls, "__pydantic_complete__", False)
        yield
    finally:
        for cls in complete:
            type.__setattr__(cls, "__pydantic_complete__", True)


class _Owner(NamedTuple):
    """The model, dataclass, or typed dict whose fields we rewrite"""

    name: str = ""
    config: _Schema = {}  # noqa: RUF012 # We don't change it
    # Whether it validates its fields once more in its own `__init__`, with the validator of its class
    has_custom_init: bool = False
    cls: Any = None
    # Whether Pydantic can take the value for another type if it's invalid for this one
    is_in_union: bool = False
    # Whether Cadwyn restores the keys of the client if it can (`_rescue_body`), because the body fails without them
    is_restored: bool = False


class _Field:
    def __init__(self, name: str, schema: _Schema, config: _Schema) -> None:
        super().__init__()
        self.name = name
        self.schema = schema
        alias = schema.get("validation_alias") if config.get("validate_by_alias", True) else None
        self.original_paths = [[name]] if alias is None else cast("list[list[Any]]", _normalize_validation_alias(alias))
        self.paths = self.original_paths
        self.is_read_by_name = config.get("validate_by_name", False)
        self.dumped_key: str = schema.get("serialization_alias", name)

    @property
    def is_required(self) -> bool:
        # Typed dicts say it themselves
        return self.schema.get("required", self.schema["schema"]["type"] != "default")

    def reads(self, key: str) -> bool:
        return [key] in self.paths or (self.is_read_by_name and key == self.name)

    @property
    def original_keys(self) -> set[str]:
        return {path[0] for path in self.original_paths} | ({self.name} if self.is_read_by_name else set())

    @property
    def keys(self) -> set[str]:
        return {path[0] for path in self.paths} | ({self.name} if self.is_read_by_name else set())


class _Fields(NamedTuple):
    """The keys of the fields of a type"""

    owner: _Owner
    added_keys: set[str]
    keys: set[str]


class _Rewriter:
    """Copies the core schema of a body so that its fields are also read by the keys that they are passed on as"""

    def __init__(
        self,
        schema: _Schema,
        source: "Union[_Rewriter, None]" = None,
        models_with_client_data: frozenset[Any] = frozenset(),
        *,
        json_encoding: JsonEncoding = _NO_JSON_ENCODING,
    ) -> None:
        super().__init__()
        # Only fields of the type that has validated the body are passed on under other keys. All other keys, e.g. the
        # ones in a `dict`, are the client's own ones, so a field that doesn't read them for the client must not do it.
        self._source = source
        # The keys that the values can come from, by the types and the keys that they are passed on as
        self.passed_on_keys: dict[Any, dict[str, set[str]]] = {}
        self.roots = _get_roots(schema)
        self.has_changes = False
        self.classes: list[Any] = []
        self.models_with_extra_keys: list[type[BaseModel]] = []
        # The models that aren't dumped, and in which a field reads the name of another one
        self.models_with_mixed_up_names: list[Any] = []
        self.lost_fields: dict[str, str] = {}
        # The ones that only get lost without the additional keys
        self.moved_fields: dict[str, str] = {}
        # What gets lost even with them, or because of them
        self.problems_of_added_keys: dict[str, str] = {}
        self._models_with_client_data = models_with_client_data
        self._refs_in_unions = {
            choice["schema_ref"]
            for union in _iter_schemas(schema)
            if union["type"] == "union"
            for choice in _iter_schemas(union["choices"])
            if choice["type"] == "definition-ref"
        }
        self._fields_of_schemas: dict[int, _Fields] = {}
        self._unions: list[_Schema] = []
        self._definitions: dict[str, _Schema] = {}
        # A union can have both models, which are dumped, and e.g. lists of models, which stay objects
        are_dumped = {member["type"] == "model" for member in _iter_members(schema, {})}
        self._has_dumps = True in are_dumped
        self._has_objects = False in are_dumped
        self._decodes_once = json_encoding.decodes_once
        # Without `decode_json_fields_once`, Cadwyn only encodes the values in dumps
        self._encodes_json_values = json_encoding.is_encoded and (self._decodes_once or not self._has_objects)
        self._needs_setting_to_encode = json_encoding.needs_setting or (
            json_encoding.is_encoded and not self._encodes_json_values
        )
        # Whether the head gets more of the lost values with `decode_json_fields_once`
        self.can_encode_more = False
        # Whether it also needs the additional keys for that, or doesn't need them with the setting
        self.needs_keys_to_encode = False
        self.can_encode_instead_of_adding_keys = False
        # Without the additional keys, it only encodes them if every field is read from the key that it's dumped to
        self._has_unread_keys = False
        # Without both `decode_json_fields_once` and the additional keys, no model can have settings that Pydantic
        # ignores either
        self._has_ignored_settings = False
        self.encoded_json_fields: list[str] = []
        _register_core_schema_definitions(schema)  # So that `_has_json_values` finds them
        self.schema = self._rewrite(schema, _Owner())
        if self.encoded_json_fields and (self._has_unread_keys or self._has_ignored_settings):
            self.moved_fields = {**dict.fromkeys(self.encoded_json_fields, _IS_DECODED_TWICE), **self.moved_fields}
            self.can_encode_instead_of_adding_keys = not self._has_unread_keys
        self.needs_keys_to_encode = self.can_encode_more and self._has_unread_keys
        for union in self._unions:
            self._find_ambiguous_members(union)

    def _rewrite(self, schema: _Schema, owner: _Owner) -> _Schema:
        # Without encoding, the head gets the JSON string of the client, or fails
        if schema["type"] == "json" and not self._encodes_json_values:
            return schema
        config = schema.get("config") or {}
        if schema["type"] == "union" or schema.get("ref") in self._refs_in_unions:
            owner = owner._replace(is_in_union=True)
        if schema["type"] in _TYPES_WITH_FIELDS:
            if schema["type"] != "typed-dict":
                _ = schema["schema"]["type"]  # Fails if we can't read the schema, so that nothing gets lost silently
            cls: Any = schema.get("cls")
            self.classes.append(cls)
            owner = _Owner(
                getattr(cls, "__name__", ""),
                config or owner.config,
                schema.get("custom_init", False),
                cls,
                owner.is_in_union,
                owner.is_restored,
            )
        schema = {
            key: value
            if key not in _KEYS_OF_VALIDATING_SCHEMAS
            else self._rewrite_fields(value, owner)
            if key == "fields" and schema["type"] == "model-fields"
            else self._rewrite_children(value, owner)
            for key, value in schema.items()
        }
        if schema["type"] in ("model-fields", "typed-dict", "dataclass-args"):
            self._add_keys(schema, owner)
        elif schema["type"] == "union":
            self._unions.append(schema)
        if "ref" in schema:
            self._definitions[schema["ref"]] = schema
        if config.get("validate_by_alias") is False:
            schema["config"] = {**config, "validate_by_alias": True}
        return schema

    def _rewrite_fields(self, schemas: dict[str, _Schema], owner: _Owner) -> dict[str, _Schema]:
        fields = [_Field(name, schema, owner.config) for name, schema in schemas.items()]
        is_restored = owner.is_restored or any(
            field.is_required and not field.reads(field.dumped_key) for field in fields
        )
        plan = self._get_restore_plan(owner)
        restored_keys = {key for key, _ in plan.nested if is_restored}
        return {
            field.name: self._rewrite(field.schema, owner._replace(is_restored=field.dumped_key in restored_keys))
            for field in fields
        }

    def _get_restore_plan(self, owner: _Owner) -> _RestorePlan:
        # Cadwyn only restores the keys of dumps
        is_restorable = not self._has_objects and lenient_issubclass(owner.cls, BaseModel)
        return _get_restore_plan(owner.cls) if is_restorable else _RestorePlan()

    def _rewrite_children(self, value: Any, owner: _Owner) -> Any:
        if isinstance(value, dict):
            if isinstance(value.get("type"), str):
                return self._rewrite(value, owner)
            return {key: self._rewrite_children(child, owner) for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self._rewrite_children(child, owner) for child in value)
        return value

    def _add_keys(self, schema: _Schema, owner: _Owner) -> None:
        fields = [_Field(name, field, owner.config) for name, field in _iter_fields(schema)]
        if self._has_objects:
            self._pass_on(owner, [(field.name, field) for field in fields])
            if schema["type"] == "model-fields" and _get_extra_behavior(schema, owner) == "allow":
                self.models_with_extra_keys.append(owner.cls)
        if self._has_dumps:
            self._pass_on(owner, [(field.dumped_key, field) for field in fields])
            for field in fields:
                if field.schema.get("serialization_exclude"):
                    self._lose(owner, field, "it has `exclude=True`")
            fields = [field for field in fields if not field.schema.get("serialization_exclude")]
        others = {field.name: [other for other in fields if other is not field] for field in fields}
        added_keys: dict[str, list[str]] = {field.name: [] for field in fields}
        if self._has_objects:
            self._add_names(schema, owner, fields, others, added_keys)
        else:
            # Clients can't send anything under these keys, so no other field may take them for its own ones
            keys_of_dump = {
                field.dumped_key
                for field in fields
                if [field.dumped_key] not in field.paths and self._is_passed_on(field.dumped_key, field, owner)
            }
            for field in fields:
                field.paths = [
                    path for path in field.paths if len(path) > 1 or path[0] not in keys_of_dump - {field.dumped_key}
                ]
        if self._has_dumps:
            self._add_dumped_keys(owner, fields, others, added_keys)
        added_keys = {
            field.name: [key for key in added_keys[field.name] if self._is_passed_on(key, field, owner)]
            for field in fields
        }
        # The head also gets the keys of the client for models in e.g. lists if the version doesn't change their fields
        has_client_data = owner.cls in self._models_with_client_data and not self._has_dumps
        self._has_unread_keys |= any(added_keys.values()) and not has_client_data
        if self._encodes_json_values:
            self._has_ignored_settings |= (
                not self._decodes_once
                and lenient_issubclass(owner.cls, BaseModel)
                and _is_validate_by_alias_ignored(owner.cls)
            )
            self.encoded_json_fields += [
                f"{owner.name}.{field.name}" for field in fields if _has_json_that_can_become_other_value(field.schema)
            ]
        else:
            self._find_decoded_json_values(owner, fields, added_keys)
        self._find_moved_fields(schema, owner, fields, added_keys)
        for field in fields:
            keys = added_keys[field.name]
            if keys and owner.has_custom_init:
                self.problems_of_added_keys[f"{owner.name}.{field.name}"] = "its model has its own `__init__`"
                keys.clear()
            field.paths = [*field.paths, *([key] for key in keys)] or (
                # Pydantic reads its name anyway, but without an alias it would take the key of another field
                [[field.name]] if field.is_read_by_name else field.original_paths
            )
            if field.paths != field.original_paths:
                self.has_changes = True
            if field.paths != field.original_paths or not owner.config.get("validate_by_alias", True):
                field.schema["validation_alias"] = field.paths
        self._fields_of_schemas[id(schema)] = _Fields(
            owner,
            {key for keys in added_keys.values() for key in keys}
            # Pydantic reads these by themselves, but not for clients that send the aliases
            | {
                field.name
                for field in fields
                if [field.name] not in field.original_paths and field.dumped_key == field.name and field.is_read_by_name
            },
            {key for field in fields for key in field.keys},
        )

    def _pass_on(self, owner: _Owner, fields: Iterable[tuple[str, _Field]]) -> None:
        keys = self.passed_on_keys.setdefault(owner.cls, {})
        for key, field in fields:
            keys.setdefault(key, set()).update(field.original_keys)

    def _is_passed_on(self, key: str, field: _Field, owner: _Owner) -> bool:
        """Whether the key can have a value that the client has sent under one of the field's own keys"""
        if self._source is None:
            return True
        keys_of_types = self._source.passed_on_keys
        types: Iterable[Any] = keys_of_types.keys()  # It can be in the place of any of them
        if owner.cls in self.roots.types and not self.roots.can_be_nested:
            if self._source.roots.types and self._source.roots.container == self.roots.container:
                types = self._source.roots.types
        elif owner.cls in keys_of_types:
            types = {owner.cls}
        return any(not keys_of_types[type_].get(key, set()).isdisjoint(field.original_keys) for type_ in types)

    def _add_dumped_keys(
        self, owner: _Owner, fields: list[_Field], others: dict[str, list[_Field]], added_keys: dict[str, list[str]]
    ) -> None:
        for field in fields:
            key = field.dumped_key
            is_taken = any(
                other.dumped_key == key or (other.reads(key) and [key] not in field.paths)
                for other in others[field.name]
            )
            if not is_taken and not field.reads(key):
                added_keys[field.name].append(key)
            # E.g. the client has sent another alias of the field, but the head finds the value of the other field first
            paths_before_own_key = list(itertools.takewhile(lambda path, key=key: path != [key], field.paths))
            takes_other_field = len(field.keys) > 1 and any(
                [other.dumped_key] in paths_before_own_key for other in others[field.name]
            )
            if is_taken or takes_other_field:
                self._lose(owner, field, "another field has the same key")

    def _add_names(
        self,
        schema: _Schema,
        owner: _Owner,
        fields: list[_Field],
        others: dict[str, list[_Field]],
        added_keys: dict[str, list[str]],
    ) -> None:
        # Whether Cadwyn can pass on what the client has sent instead of the objects (`_to_head_input`)
        is_client_data = all(
            field.reads(field.dumped_key) and not any(other.reads(field.dumped_key) for other in others[field.name])
            for field in fields
        )
        if any(path != [field.name] and path[0] in others for field in fields for path in field.original_paths):
            self.models_with_mixed_up_names.append(owner.cls)
            if self._encodes_json_values:
                # Then the head finds decoded values, or defaults such as None for `Json[int]`, if it looks for them
                fields = [field for field in fields if not _has_json_values(field.schema)]
        if is_client_data and _get_extra_behavior(schema, owner) == "allow":
            return  # Clients can also send the name of a field as an extra key
        for field in fields:
            if any(other.reads(field.name) for other in others[field.name]):
                if not is_client_data:
                    self._lose(owner, field, "another field has the same key")
            elif not field.reads(field.name):
                added_keys[field.name].append(field.name)

    def _find_decoded_json_values(self, owner: _Owner, fields: list[_Field], added_keys: dict[str, list[str]]) -> None:
        """Find the fields whose values the head decodes once more, which fails, or silently gives it another value"""
        for field in fields:
            if added_keys[field.name] and _has_json_values(field.schema):
                self._lose(owner, field, _IS_ALREADY_DECODED)
                added_keys[field.name].clear()
            elif _has_json_that_can_become_other_value(field.schema):
                self._lose(owner, field, _IS_DECODED_TWICE)
            else:
                continue
            self.can_encode_more = self._needs_setting_to_encode

    def _find_moved_fields(
        self, schema: _Schema, owner: _Owner, fields: list[_Field], added_keys: dict[str, list[str]]
    ) -> None:
        """Find the fields that get lost without an error if the head only looks for their own keys"""
        if owner.cls in self._models_with_client_data and not self._has_dumps:
            return
        renamed_keys = self._get_restore_plan(owner).renamed_keys
        moved_fields = [field for field in fields if added_keys[field.name]]
        # Then the head rejects everything that has the type, unless Cadwyn restores its keys
        failing_fields = [field for field in moved_fields if field.is_required]
        forbids_other_keys = _get_extra_behavior(schema, owner) == "forbid" and not self._has_objects
        fails = forbids_other_keys or any(field.dumped_key not in renamed_keys for field in failing_fields)
        is_restored = owner.is_restored or bool(failing_fields)
        for field in fields:
            name = f"{owner.name}.{field.name}"
            if any(path not in field.paths for path in field.original_paths):
                self.moved_fields[name] = "it's read from the key of another field"
            elif field in moved_fields and (
                owner.is_in_union
                or not (fails or field.is_required or (is_restored and field.dumped_key in renamed_keys))
            ):
                key = field.dumped_key if self._has_dumps else field.name
                self.moved_fields[name] = f"it's passed on as {json.dumps(key)}, but not read from there"

    def _find_ambiguous_members(self, union: _Schema) -> None:
        """Find the members that Pydantic can take for other ones, because their keys aren't the client's ones"""
        members: list[_Fields] = []
        for choice in union["choices"]:
            member = _unwrap(choice[0] if isinstance(choice, tuple) else choice, self._definitions)
            if id(member) in self._fields_of_schemas:
                members.append(self._fields_of_schemas[id(member)])
        for member in members:
            for other in members:
                keys = member.added_keys & other.keys
                if other is not member and keys:
                    self.problems_of_added_keys[f"{member.owner.name} | {other.owner.name}"] = (
                        f"both types have the key {json.dumps(min(keys))}, so one of them can become the other one"
                    )

    def _lose(self, owner: _Owner, field: _Field, reason: str) -> None:
        self.lost_fields[f"{owner.name}.{field.name}"] = reason


def _has_json_values(schema: _Schema) -> bool:
    # It misses the values of fields with names like "type" (`allows_every_field_name`), whatever the settings. The
    # head finds these fields and usually fails, instead of silently losing them.
    return _has_core_schema_of_types(schema, frozenset(("json",)), skips_fields_named_type=True)


def _has_json_that_can_become_other_value(schema: _Schema) -> bool:
    """Whether a `Json[...]` value of a field, but not of the models in it, can silently become another value"""
    seen_refs: set[str] = set()
    to_visit: list[Any] = [schema]
    while to_visit:
        value = to_visit.pop()
        if isinstance(value, (list, tuple)):
            to_visit += value
        elif isinstance(value, dict):
            if value.get("type") == "json":
                if _can_become_other_value(value.get("schema", {"type": "any"})):
                    return True
            elif value.get("type") == "definition-ref":
                to_visit += [_CORE_SCHEMA_DEFINITIONS[ref] for ref in {value["schema_ref"]} - seen_refs]
                seen_refs.add(value["schema_ref"])
            elif value.get("type") not in _TYPES_WITH_FIELDS or value.get("root_model"):
                is_schema = isinstance(value.get("type"), str)
                to_visit += [
                    child for key, child in value.items() if not is_schema or key in _KEYS_OF_VALIDATING_SCHEMAS
                ]
    return False


def _can_become_other_value(schema: _Schema, visiting: frozenset[str] = frozenset()) -> bool:
    """Whether the decoded value can be a string that is another valid value once it's decoded again"""
    if schema["type"] == "definition-ref":
        ref = schema["schema_ref"]
        return ref not in visiting and _can_become_other_value(_CORE_SCHEMA_DEFINITIONS[ref], visiting | {ref})
    if schema["type"] in _WRAPPERS or schema.get("root_model"):
        return _can_become_other_value(schema["schema"], visiting)
    if schema["type"] == "union":
        choices = [choice[0] if isinstance(choice, tuple) else choice for choice in schema["choices"]]
        return any(_can_become_other_value(choice, visiting) for choice in choices)
    if schema["type"] == "literal":
        # A string can only become one of the other values, e.g. `1`
        return len({isinstance(value, str) for value in schema["expected"]}) > 1
    return schema["type"] not in _TYPES_WITHOUT_OTHER_VALUES


def _get_extra_behavior(schema: _Schema, owner: _Owner) -> Union[str, None]:
    return schema.get("extra_behavior") or owner.config.get("extra_fields_behavior")


def _iter_schemas(value: Any) -> Iterator[_Schema]:
    """Yield all schemas in a schema, and the schema itself"""
    if isinstance(value, dict):
        is_schema = isinstance(value.get("type"), str)
        if is_schema:
            yield value
        for key, child in value.items():
            if not is_schema or key in _KEYS_OF_VALIDATING_SCHEMAS:
                yield from _iter_schemas(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_schemas(child)


def _unwrap(schema: _Schema, definitions: dict[str, _Schema]) -> _Schema:
    """Return the schema with the fields of a type"""
    while schema["type"] == "definition-ref" or "schema" in schema:
        schema = definitions[schema["schema_ref"]] if schema["type"] == "definition-ref" else schema["schema"]
    return schema


def _iter_fields(schema: _Schema) -> Iterator[tuple[str, _Schema]]:
    fields = schema["fields"]
    if isinstance(fields, dict):
        yield from fields.items()
    else:
        yield from ((field["name"], field) for field in fields if field.get("init", True))


class _Roots(NamedTuple):
    """The models that the body is or that it's a list or a dict of, or none if it can be anything else"""

    container: Union[str, None]
    types: set[Any]
    # Whether they can also be deeper in the body, e.g. because they refer to themselves
    can_be_nested: bool


def _get_roots(schema: _Schema) -> _Roots:
    definitions = {
        definition["ref"]: definition
        for child in _iter_schemas(schema)
        if child["type"] == "definitions"
        for definition in child["definitions"]
    }
    members = list(_iter_members(schema, definitions))
    container: Union[str, None] = None
    if len(members) == 1 and (key := {"list": "items_schema", "dict": "values_schema"}.get(members[0]["type"])):
        container = members[0]["type"]
        members = list(_iter_members(members[0].get(key, {"type": "any"}), definitions))
    have_fields = all(member["type"] == "model" and not member.get("root_model") for member in members)
    types = {member["cls"] for member in members} if have_fields else set()
    # Pydantic only makes definitions of the types that the body has several times
    can_be_nested = any(child.get("cls") in types for child in _iter_schemas(list(definitions.values())))
    return _Roots(container, types, can_be_nested)


def _iter_members(schema: _Schema, definitions: dict[str, _Schema]) -> Iterator[_Schema]:
    """Yield the schemas of what the body can be"""
    if schema["type"] == "definitions":
        definitions = {definition["ref"]: definition for definition in schema["definitions"]}
    if schema["type"] == "definition-ref":
        yield from _iter_members(definitions[schema["schema_ref"]], definitions)
    elif schema["type"] in ("union", "tagged-union"):
        choices = schema["choices"].values() if schema["type"] == "tagged-union" else schema["choices"]
        for choice in choices:
            # Union choices can be `(schema, label)` tuples
            yield from _iter_members(choice[0] if isinstance(choice, tuple) else choice, definitions)
    elif schema["type"] == "chain":
        yield from _iter_members(schema["steps"][-1], definitions)
    elif schema["type"] in ("model", "dataclass") or "schema" not in schema:
        yield schema
    else:  # E.g. optional values, defaults, and validators
        yield from _iter_members(schema["schema"], definitions)
