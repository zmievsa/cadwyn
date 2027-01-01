import contextlib
import dataclasses
import functools
import uuid
from collections.abc import (
    Callable,
    Iterator,
)
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import (
    TYPE_CHECKING,
    Any,
    NamedTuple,
    TypeAlias,
    Union,
    cast,
)

from pydantic import BaseModel, RootModel
from pydantic_core import (
    PydanticSerializationError,
    TzInfo,
    from_json,
    to_json,
)

from cadwyn_core._utils import is_same_value

from ._core_schema import (
    _CORE_SCHEMA_DEFINITIONS,
    _do_compiled_aliases_match,
    _get_dumped_key,
    _get_unchanging_model_core_schema,
    _get_validation_paths,
    _get_validation_settings,
    _has_core_schema_of_types,
    _is_core_schema,
    _is_custom_serialization,
    _is_validate_by_alias_ignored,
    _register_core_schema_definitions,
)
from ._migrations import _dump_request_body

if TYPE_CHECKING:
    from fastapi._compat import ModelField
    from fastapi.dependencies.models import Dependant
    from fastapi.routing import APIRoute
else:
    from cadwyn_core._stand_ins import (  # noqa: TC001 # For runtime annotation introspection
        APIRoute,
        Dependant,
        ModelField,
    )


def _get_route_json_values_plan(
    head_dependant: "Dependant",
    route: "APIRoute",
    *,
    embed_body_fields: bool,
    finds_dumped_keys: bool,
    decodes_once: bool,
) -> "Union[_JsonValuesPlans, None]":
    if embed_body_fields or len(head_dependant.body_params) != 1 or len(route.dependant.body_params) != 1:
        return None
    return _get_json_values_plan(
        head_dependant.body_params[0],
        route.dependant.body_params[0],
        finds_dumped_keys=finds_dumped_keys,
        decodes_once=decodes_once,
    )


@dataclasses.dataclass(slots=True)
class _ClientJsonStrings:
    """The strings that the client has sent in `Json[...]` fields, by their paths in the body.

    We put new copies of them into the body, which nothing else can have. Python shares some strings, though, e.g.
    the empty string, and some versions of pydantic decode strings of one character into the ones that Python
    shares, so we can't copy them. A migration might set the same string objects, so we only treat them as the
    client's if no migration has run, and then nothing can have changed them. With `decode_json_fields_once`, we put
    a `_MarkedJsonString` into the body instead of them, so there are none.
    """

    by_path: "dict[_JsonPath, str]" = dataclasses.field(default_factory=dict)
    shared_paths: "set[_JsonPath]" = dataclasses.field(default_factory=set)
    # With `decode_json_fields_once`, the paths by the ids of the strings, and the schemas of the fields by the paths.
    # So we also find a string that a migration has moved, e.g. because the version has another name for the field.
    paths_by_id: "dict[int, _JsonPath]" = dataclasses.field(default_factory=dict)
    schemas: "dict[_JsonPath, Union[tuple[Any, ...], None]]" = dataclasses.field(default_factory=dict)
    has_marked_strings: bool = False

    def forget_shared_strings(self) -> None:
        for path in self.shared_paths:
            del self.by_path[path]

    def find_path(
        self, value: Any, path: "_JsonPath", schema: Union[tuple[Any, ...], None]
    ) -> "Union[_JsonPath, None]":
        """Return where the client has sent the string that is at the path now, or None if it's something else.

        We only find the strings that another field with the same schema can have, which we can encode at the path.
        A default of a model that isn't dumped is the one of the version, which no migration has changed.
        """
        if _is_path_of_default(path):
            return path
        if _is_client_json_string(value, path, self.by_path):
            return path
        original_path = self.paths_by_id.get(id(value))
        is_found = original_path is not None and schema is not None and self.schemas[original_path] == schema
        return original_path if is_found else None

    def unmark(self, body: Any) -> Any:
        """Replace the marked strings that are still in the body, e.g. in a field that isn't `Json[...]`.

        The body has models if it isn't one itself, e.g. `list[Model]`. We don't look into other objects that a
        migration has made.
        """
        if not self.has_marked_strings:
            return body
        root = [body]
        stack: list[Any] = [root]
        seen: set[int] = set()
        while stack:
            container = stack.pop()
            if id(container) in seen:
                continue
            seen.add(id(container))
            if isinstance(container, BaseModel):
                container = container.__dict__
            for key, value in list(container.items() if type(container) is dict else enumerate(container)):
                if type(value) is _MarkedJsonString:
                    container[key] = str(value)
                elif type(value) in (dict, list) or isinstance(value, BaseModel):
                    stack.append(value)
        return root[0]


class _MarkedJsonString(str):
    """A string of the client that Python shares, e.g. `"5"`, so a copy of it would be the same object.

    With it, we can tell it from the strings that migrations set. Everything else can treat it as the string that it
    is, and only migrations get it.
    """

    __slots__ = ()

    def __copy__(self) -> "_MarkedJsonString":
        return self

    def __deepcopy__(self, _memo: object) -> "_MarkedJsonString":
        return self


def _copy_decoded_json_strings(plans: "Union[_JsonValuesPlans, None]", body: Any, strings: _ClientJsonStrings) -> Any:
    """Return the body of the request's version with new copies of the strings that it has decoded from JSON.

    The head would decode these strings once more, so we encode them, e.g. `"123"` as `'"123"'`. But a string that
    a migration sets might be JSON already (e.g. one that it has encoded to work around the 500s of `Json[...]`
    fields before 8.2.0), so we remember the copies that we put into the body by their paths in `strings`, and only
    encode a string if it is the very copy that we have put at its path, or, with `decode_json_fields_once`, that
    a migration has moved from there to another field with the same schema. Python and pydantic share other strings
    (e.g. `"5"`, or the strings that pydantic caches as it decodes JSON) with whatever code makes the same ones,
    and a migration can still get a copy, e.g. with `sys.intern()`, but not put it at its path by accident.
    It skips the containers that it doesn't expect, e.g. in a default that FastAPI gives without validating it.
    """
    if plans is None or plans.of_version is None:
        return body
    return _replace_planned_json_values(
        plans.of_version,
        body,
        functools.partial(_copy_decoded_json_string, strings=strings, decodes_once=plans.decodes_once),
        (),
        is_strict=False,
    )


def _copy_decoded_json_string(
    plan: "_JsonValuesPlan", value: Any, path: "_JsonPath", *, strings: _ClientJsonStrings, decodes_once: bool
) -> Any:
    if type(value) is not str:
        return value
    if len(value) > 1:
        copy = value[:1] + value[1:]
    elif value and ord(value) > 0xFF:
        copy = chr(ord(value))
    else:
        # Python shares the empty string and the strings of one character up to "\xff", but some versions of
        # pydantic decode them anew (e.g. "5"). We can't copy the shared ones.
        copy = from_json(to_json(value), cache_strings=False)
        if copy is value or (value and copy is chr(ord(value))):
            if decodes_once:
                copy = _MarkedJsonString(value)
                strings.has_marked_strings = True
            else:
                copy = value
                strings.shared_paths.add(path)
    strings.by_path[path] = copy
    if decodes_once:
        strings.paths_by_id[id(copy)] = path
        strings.schemas[path] = plan[2]
    return copy


def _encode_planned_json_values(
    plans: "_JsonValuesPlans",
    body: Any,
    client_json_strings: _ClientJsonStrings,
    has_other_body_readers: Callable[[], bool],
) -> Any:
    """Return a copy of the migrated body with the values of the plan encoded as JSON, or the body as it is.

    `_encode_json_values` describes when we encode them. `has_other_body_readers` tells whether anything besides
    the body param reads the body, which would get the encoded values too.
    """
    plan = plans.of_head
    # Whatever goes wrong, we leave the body as it is, because encoding must never break a request
    try:
        # Encoding copies containers and hashes their keys, and checking the dependencies builds the dependants of
        # the overrides, both of which run code of users (e.g. `__hash__` or schema hooks). So we only do them if
        # a read-only pass finds a value to encode, which makes the request fail or get a wrong value as it is.
        is_to_encode = functools.partial(
            _is_json_value_to_encode, strings=client_json_strings, decodes_once=plans.decodes_once
        )
        try:
            client_strings_check = None
            has_values_to_encode = _has_json_values_to_encode(plan, body, is_to_encode, ())
        # If we can't encode one of the values, e.g. a string that a migration has encoded already, a migration might
        # have encoded the others too, so we leave them as they are and only encode the strings that the client has
        # sent. Values that aren't strings fail in the head as they are, as before. But if a string that the client
        # has sent isn't at its place anymore (e.g. a migration has moved or removed it), or if we can't walk into
        # a part of the body (e.g. a tuple that a migration has put there), the head might decode a string that the
        # client has sent once more, so the whole body stays as it is. If we couldn't copy one of the strings that the
        # client has sent, we can't tell whether it is still at its place, so the whole body stays as it is too.
        except _UnsafeJsonValueError:
            if client_json_strings.shared_paths:
                raise
            client_strings_check = _ClientJsonStringsCheck(client_json_strings)
            has_values_to_encode = _has_json_values_to_encode(plan, body, client_strings_check, ())
            client_strings_check.check_that_all_are_in_place()
        if not has_values_to_encode or has_other_body_readers():
            return body
        if client_strings_check is not None:
            # Checking the dependencies might have changed the body, so we check it again as we encode it
            client_strings_check = _ClientJsonStringsCheck(client_json_strings)
            encoded = _replace_planned_json_values(
                plan,
                body,
                lambda json_plan, value, path: (
                    _encode_json_value(json_plan, value) if client_strings_check(json_plan, value, path) else value
                ),
                (),
                is_strict=True,
            )
            client_strings_check.check_that_all_are_in_place()
            return encoded
        return _replace_planned_json_values(
            plan,
            body,
            lambda json_plan, value, path: (
                _encode_json_value(json_plan, value) if is_to_encode(json_plan, value, path) else value
            ),
            (),
            is_strict=True,
        )
    except Exception:  # noqa: BLE001
        return body


class _UnsafeJsonValueError(Exception):
    """The head might not get what the client has sent if we encode the `Json[...]` values of the body"""


# How the head reads the dumped data of a core schema, or None if there's nothing to describe (e.g. a plain value):
# `("json", check, schema, is_in_object)` for a `Json[...]` value with its core schema for comparing it, which is None
# without `decode_json_fields_once`, and whether it's in a model that isn't dumped, `("nullable", description)`,
# `("items", description)`, and `("values", description)` for None, list or set items, and dict values,
# `("model", keys, ((key, description), ...), attributes)` for the data of a model with its dumped keys, and for the
# model itself if it isn't dumped (`_JsonModelAttributes`, or None).
# `("reference", [description])` is the description of a model or a definition that has itself in its data, so
# the walks over the data go as deep as the data.
# In `Json[...]` values, it says what the parsed value must look like for us to encode it. The plan of what to encode
# is the description without the parts that have no `Json[...]` values.
_JsonValuesPlan: TypeAlias = tuple[Any, ...]
# Where a value is in the body: the keys of models, the types and keys of other dicts, and the indexes of lists
_JsonPath: TypeAlias = tuple[Any, ...]
# In a path, says that the rest of it is in the default of a field that the client hasn't set
_DEFAULT_IN_JSON_PATH = object()
# The keys of the child schemas of the core schema types that hold other values, and the kinds of their descriptions
_JSON_CHILD_SCHEMA_KEYS = {
    "nullable": ("schema", "nullable"),
    "list": ("items_schema", "items"),
    "dict": ("values_schema", "values"),
}
# What the head validates the body with: the body field of a route, or the model of `migrate_request()`
_JsonPlanSource: TypeAlias = "Union[ModelField, type[BaseModel]]"


class _JsonValuesPlans(NamedTuple):
    """Where the request's version decodes `Json[...]` values, if it has any, and where the head expects them"""

    of_version: Union[_JsonValuesPlan, None]
    of_head: _JsonValuesPlan
    # Whether the app has set `decode_json_fields_once`
    decodes_once: bool
    # Whether we also encode the strings that are in models. A body that isn't a model itself isn't dumped
    encodes_strings_of_models: bool = True


class _JsonModelAttributes(NamedTuple):
    """How the head reads the `Json[...]` values of a model that isn't dumped, e.g. in the body `list[Model]`"""

    model: type[BaseModel]
    # The names of the fields by the keys that their values have in the description
    names: dict[str, str]
    # Whether the head reads no field from the attribute with the name of another field
    are_names_distinct: bool
    # The names of the fields that it only reads from their attributes with `pass_on_fields_with_aliases`
    additional_names: frozenset[str]
    finds_additional_names: bool
    # The names of the fields by the keys that they are dumped to but not read from. A migration can replace a model
    # with its dump
    lost_keys: dict[str, str]

    @property
    def loses_fields(self) -> bool:
        return bool(self.lost_keys or self.additional_names)

    def reads_by_name(self, name: str) -> bool:
        return self.are_names_distinct and (self.finds_additional_names or name not in self.additional_names)

    def takes_as_is(self, value: BaseModel) -> bool:
        """Whether the head takes the model as it is, so it doesn't decode its values"""
        revalidates = self.model.model_config.get("revalidate_instances", "never")
        return isinstance(value, self.model) and (
            revalidates == "never" or (revalidates == "subclass-instances" and type(value) is self.model)
        )

    def has_same_default(self, name: str, value: Any) -> bool:
        """Whether the value is the default that the head gives the field if it doesn't get a value"""
        field = self.model.model_fields.get(name)
        return (
            field is not None
            and not field.is_required()
            and is_same_value(field.get_default(call_default_factory=True), value)
        )

    def check(self, value: BaseModel) -> None:
        """Raise `_UnsafeJsonValueError` unless the head reads the attributes of the value, a version of the model"""
        original_model = getattr(type(value), "__cadwyn_original_model__", type(value))
        # If the head doesn't find some of the fields, a request that fails without encoding would silently lose them
        reads_all = self.are_names_distinct and (self.finds_additional_names or not self.additional_names)
        if not reads_all or original_model is not self.model:
            raise _UnsafeJsonValueError


# The descriptions of the body fields, and the plans for the pairs of a head body field and a body field of a version,
# each by whether the head finds every field under the key that it's dumped to, and by `decode_json_fields_once`
_BODY_FIELD_JSON_PLANS: dict[tuple[int, bool, bool], tuple[_JsonPlanSource, Union[_JsonValuesPlan, None]]] = {}
_NORMALIZED_CORE_SCHEMAS: dict[int, tuple[_JsonPlanSource, Any]] = {}
_JSON_VALUES_PLANS: dict[
    tuple[int, int, bool, bool], tuple[_JsonPlanSource, _JsonPlanSource, Union[_JsonValuesPlans, None]]
] = {}


@dataclasses.dataclass(slots=True)
class _JsonPlanMemo:
    """What we've described while we describe one body field"""

    finds_dumped_keys: bool
    decodes_once: bool
    # Whether the body has models that aren't dumped, and we have to find the values in them
    has_objects: bool = False
    # The descriptions of the models by `(is_in_json, model, depth)`, so that describing stays linear
    models: dict[tuple[bool, type[BaseModel], int], Any] = dataclasses.field(default_factory=dict)
    # The descriptions that "reference" descriptions refer to, by the models or the refs of the definitions
    references: dict[object, list[Any]] = dataclasses.field(default_factory=dict)


_UNSAFE_JSON_VALUE = object()
# The greatest number of nested models that we walk into, so that the first request of a deep body doesn't need
# a much deeper stack than the next ones
_MAX_JSON_PLAN_DEPTH = 8
# The core schema types without validators whose values the head reads as the client has sent them, both as they
# are and encoded as JSON, by the exact types of their values. Any other type that the walk doesn't know stops it.
_JSON_LEAF_VALUE_TYPES: dict[str, tuple[type, ...]] = {
    "none": (type(None),),
    "bool": (bool,),
    "int": (int,),
    "float": (float,),
    "decimal": (Decimal,),
    "str": (str,),
    "date": (date,),
    "time": (time,),
    "datetime": (datetime,),
    "timedelta": (timedelta,),
    "uuid": (uuid.UUID,),
}
_JSON_LEAF_SCHEMA_TYPES = frozenset((*_JSON_LEAF_VALUE_TYPES, "any", "literal", "enum"))
# The types of the values that JSON has
_JSON_NATIVE_TYPES = (str, int, float, bool, type(None))
# The core schema types whose values keep their JSON type when we encode them, so a union of them picks the same member
_PLAIN_JSON_SCHEMA_TYPES = frozenset(
    ("any", "none", "bool", "int", "float", "str", "literal", *_JSON_CHILD_SCHEMA_KEYS)
)
_PLAIN_LITERAL_TYPES = (str, int, bool, type(None))
# The keys of these core schemas that hold no constraints
_PLAIN_JSON_SCHEMA_KEYS = frozenset(
    ("type", "metadata", "expected", "schema", "items_schema", "keys_schema", "values_schema")
)
# The settings of models that change or constrain their strings, as the constraints of string schemas do
_STRING_CONFIG_KEYS = (
    *("str_to_lower", "str_to_upper", "str_strip_whitespace", "str_min_length", "str_max_length"),
    "coerce_numbers_to_str",
)
# Default factories that always give the same value
_DETERMINISTIC_DEFAULT_FACTORIES = (list, dict, set, frozenset, tuple)


def _get_json_values_plan(
    head_body_field: _JsonPlanSource, body_field: _JsonPlanSource, *, finds_dumped_keys: bool, decodes_once: bool
) -> Union[_JsonValuesPlans, None]:
    """Return what to encode in the dump of the body field of the request's version, which the head validates.

    The request's version dumps the body, so its models must dump the values to the same keys that they read them from.
    Otherwise, e.g. if an older version excludes a field from the dump or dumps another field to its key, the head
    wouldn't get what the client has sent, so we leave the body as it is. With `finds_dumped_keys`, the head also
    finds the fields that it doesn't read from the keys that they are dumped to (`pass_on_fields_with_aliases`).
    `decodes_once` is the setting `decode_json_fields_once`, with which we find such values in more bodies.
    """
    key = id(head_body_field), id(body_field), finds_dumped_keys, decodes_once
    cached = _JSON_VALUES_PLANS.get(key)
    if cached is not None and cached[0] is head_body_field and cached[1] is body_field:
        return cached[2]
    plans = None
    try:
        head_plan = _get_body_field_json_plan(head_body_field, finds_dumped_keys, decodes_once)
        if head_plan is not None and not decodes_once:
            # The models of the request's version are copies of the head's, so the core schemas are the same if the
            # version doesn't change the body, apart from the classes and the names of the definitions
            if body_field is head_body_field or (
                _get_normalized_core_schema(body_field) == _get_normalized_core_schema(head_body_field)
            ):
                plans = _JsonValuesPlans(head_plan, head_plan, decodes_once)
        elif head_plan is not None:
            version_plan = _get_body_field_json_plan(body_field, finds_dumped_keys, decodes_once)
            # The version may change the other fields, whose values are up to the migrations. But any difference in
            # a `Json[...]` value itself, even a constraint of a string, could make the head read another value than
            # the request's version has.
            if version_plan is None or _have_same_json_values(version_plan, head_plan, set()):
                plans = _JsonValuesPlans(version_plan, head_plan, decodes_once)
    # Planning must never break a request that works without it, so whatever goes wrong (e.g. a default whose
    # `__eq__` raises), we leave the body as it is
    except Exception:  # noqa: BLE001, S110
        pass
    if plans is None and decodes_once:
        # Without the setting, we don't notice that a version changes a field with the name "metadata". The head can
        # often read its value anyway, and no body that works without the setting may fail with it.
        plans = _get_json_values_plan(
            head_body_field, body_field, finds_dumped_keys=finds_dumped_keys, decodes_once=False
        )
        if plans is not None:
            plans = plans._replace(decodes_once=True, encodes_strings_of_models=_is_dumped(head_body_field))
    _JSON_VALUES_PLANS[key] = (head_body_field, body_field, plans)
    return plans


def _is_dumped(source: _JsonPlanSource) -> bool:
    """Whether the body is a model, which we dump, and not e.g. a list of models"""
    schema = _register_core_schema_definitions(cast("dict[str, Any]", _get_core_schema(source)))
    while schema["type"] in ("nullable", "default", "definition-ref"):
        is_reference = schema["type"] == "definition-ref"
        schema = _CORE_SCHEMA_DEFINITIONS[schema["schema_ref"]] if is_reference else schema["schema"]
    return schema["type"] == "model"


def _have_same_json_values(plan: _JsonValuesPlan, head_plan: _JsonValuesPlan, seen: set[tuple[int, int]]) -> bool:
    """Whether the places where both the request's version and the head have `Json[...]` values have the same ones"""
    plan, head_plan = _skip_nullable_and_references(plan), _skip_nullable_and_references(head_plan)
    if (id(plan), id(head_plan)) in seen:
        return True
    seen.add((id(plan), id(head_plan)))
    if plan[0] != head_plan[0]:
        return False
    if plan[0] == "json":
        return plan[2] == head_plan[2]
    if plan[0] == "model":
        children = dict(plan[2])
        return all(_have_same_json_values(children[key], child, seen) for key, child in head_plan[2] if key in children)
    return _have_same_json_values(plan[1], head_plan[1], seen)


def _skip_nullable_and_references(plan: _JsonValuesPlan) -> _JsonValuesPlan:
    while (plan := _follow_json_reference(plan))[0] == "nullable":
        plan = plan[1]
    return plan


def _get_core_schema(source: _JsonPlanSource) -> Any:
    if isinstance(source, type) and issubclass(source, BaseModel):
        return source.__pydantic_core_schema__
    return source._type_adapter.core_schema


def _get_body_field_json_plan(
    body_field: _JsonPlanSource, finds_dumped_keys: bool, decodes_once: bool
) -> Union[_JsonValuesPlan, None]:
    key = id(body_field), finds_dumped_keys, decodes_once
    cached = _BODY_FIELD_JSON_PLANS.get(key)
    if cached is not None and cached[0] is body_field:
        return cached[1]
    # With `defer_build`, `_is_dumped` makes Pydantic build the core schema. Without the setting, nothing does that here
    memo = _JsonPlanMemo(finds_dumped_keys, decodes_once, has_objects=decodes_once and not _is_dumped(body_field))
    schema = cast("dict[str, Any]", _get_core_schema(body_field))
    # Most bodies have no `Json[...]` fields, so they aren't walked at all
    description = (
        _walk_json_values(_register_core_schema_definitions(schema), frozenset(), memo, is_in_json=False)
        if _has_json_values(schema, memo)
        else None
    )
    pruned: dict[int, Union[_JsonValuesPlan, None]] = {}
    plan = _prune_json_values_description(description, pruned)
    for reference in memo.references.values():
        reference[:] = [_prune_json_values_description(target, pruned) for target in reference]
    _BODY_FIELD_JSON_PLANS[key] = (body_field, plan)
    return plan


def _has_json_values(schema: dict[str, Any], memo: _JsonPlanMemo) -> bool:
    return _has_core_schema_of_types(schema, frozenset(("json",)), allows_every_field_name=memo.decodes_once)


def _get_normalized_core_schema(body_field: _JsonPlanSource) -> Any:
    cached = _NORMALIZED_CORE_SCHEMAS.get(id(body_field))
    if cached is None or cached[0] is not body_field:
        cached = (body_field, _normalize_core_schema(_get_core_schema(body_field), {}, decodes_once=False))
        _NORMALIZED_CORE_SCHEMAS[id(body_field)] = cached
    return cached[1]


def _get_normalized_json_schema(schema: dict[str, Any]) -> tuple[Any, ...]:
    """Return the core schema of a `Json[...]` value, and the definitions that it refers to, for comparing it"""
    refs: dict[str, int] = {}
    normalized = [_normalize_core_schema(schema, refs, decodes_once=True)]
    # A definition can refer to other ones, which adds them to `refs`
    while len(normalized) <= len(refs):
        ref = list(refs)[len(normalized) - 1]
        normalized.append(_normalize_core_schema(_CORE_SCHEMA_DEFINITIONS[ref], refs, decodes_once=True))
    return tuple(normalized)


def _normalize_core_schema(value: Any, refs: dict[str, int], *, decodes_once: bool) -> Any:
    """Return the core schema with its classes by their names and its definitions by the order of their references.

    Every other value is tagged with its type, because values of different types can be equal in Python (e.g. `1`,
    `1.0`, and `True`) while pydantic tells them apart, e.g. in literals and defaults. Metadata (e.g. the functions
    that make JSON schemas) doesn't change how the schema validates, but a field can have the name "metadata" too,
    which we only compare with `decode_json_fields_once`.
    """
    normalize = functools.partial(_normalize_core_schema, refs=refs, decodes_once=decodes_once)
    if isinstance(value, dict):
        is_schema = not decodes_once or _is_core_schema(value)
        # With the setting, we normalize every definition where a schema refers to it, so its own ref says nothing
        ignored_keys = () if not is_schema else ("metadata", "ref") if decodes_once else ("metadata",)
        return {
            normalize(key): refs.setdefault(item, len(refs))
            if is_schema and key in ("ref", "schema_ref") and isinstance(item, str)
            else normalize(item)
            for key, item in value.items()
            if key not in ignored_keys
        }
    # Containers stay hashable, so that they can be the keys of dicts (e.g. of defaults), and keep their types
    if isinstance(value, (list, tuple)):
        return type(value).__name__, tuple(normalize(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return type(value).__name__, frozenset(normalize(item) for item in value)
    if isinstance(value, type):
        return "class", value.__module__, value.__qualname__
    return "value", type(value).__module__, type(value).__qualname__, value


def _prune_json_values_description(
    description: Union[_JsonValuesPlan, None], memo: dict[int, Union[_JsonValuesPlan, None]]
) -> Union[_JsonValuesPlan, None]:
    """Return the plan of what to encode: the parts of the description that lead to `Json[...]` values.

    The descriptions of models are shared by the places that have them, so we prune each of them once.
    """
    if description is None:
        return None
    if id(description) in memo:
        return memo[id(description)]
    # We only refer to the descriptions that have `Json[...]` values
    if description[0] in ("json", "reference"):
        plan = description
    elif description[0] == "model":
        fields = tuple(
            (key, child_plan)
            for key, child in description[2]
            if (child_plan := _prune_json_values_description(child, memo)) is not None
        )
        # We also have to find the models whose fields get lost, see `_JsonModelAttributes.check`
        loses_fields = description[3] is not None and description[3].loses_fields
        plan = ("model", description[1], fields, description[3]) if fields or loses_fields else None
    else:
        child = _prune_json_values_description(description[1], memo)
        plan = None if child is None else (description[0], child)
    memo[id(description)] = plan
    return plan


def _walk_json_values(
    schema: dict[str, Any], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Any:
    """Describe how the head reads the dumped data of the core schema, or raise `_UnsafeJsonValueError`.

    We only encode the `Json[...]` values of a body if the head gets what the client has sent everywhere in it,
    so we raise for anything that might change or drop a value: validators (the dump has already been validated,
    so the head would change it once more), serializers, defaults that swallow errors or that the head computes once
    more, and the data of models that we can't check. In `Json[...]` values, the head reads JSON that we encode,
    so we also raise for anything whose JSON might differ from what the client has sent, e.g. some unions.
    """
    if _is_custom_serialization(schema.get("serialization")) or schema.get("on_error", "raise") != "raise":
        raise _UnsafeJsonValueError
    schema_type = schema["type"]
    if schema_type in _JSON_LEAF_SCHEMA_TYPES:
        return _walk_json_leaf(schema, is_in_json=is_in_json)
    if schema_type == "default":
        # The head calls the default factories of the fields that the dump leaves out once more
        if "default_factory" in schema and schema["default_factory"] not in _DETERMINISTIC_DEFAULT_FACTORIES:
            raise _UnsafeJsonValueError
        return _walk_json_values(schema["schema"], visiting, memo, is_in_json=is_in_json)
    walk = _JSON_SCHEMA_WALKERS.get(schema_type)
    if walk is not None:
        return walk(schema, visiting, memo, is_in_json=is_in_json)
    # We only walk into the schema types that we know, e.g. not into generators, whose unions we wouldn't check
    if schema_type not in _JSON_CHILD_SCHEMA_KEYS:
        raise _UnsafeJsonValueError
    child_key, kind = _JSON_CHILD_SCHEMA_KEYS[schema_type]
    if not is_in_json:
        # We don't encode the keys of dicts, so they mustn't have `Json[...]` values
        if "keys_schema" in schema and _walk_json_values(schema["keys_schema"], visiting, memo, is_in_json=False):
            raise _UnsafeJsonValueError
        child = _walk_json_values(schema[child_key], visiting, memo, is_in_json=False) if child_key in schema else None
        return None if child is None else (kind, child)
    # In `Json[...]` values, we check that the values that the schema doesn't type are JSON
    child = _walk_json_values(schema[child_key], visiting, memo, is_in_json=True) if child_key in schema else ("any",)
    if schema_type != "dict":
        return kind, child
    keys_check = (
        _walk_json_values(schema["keys_schema"], visiting, memo, is_in_json=True)
        if "keys_schema" in schema
        else ("any",)
    )
    # The keys of JSON objects are strings, so keys of several types (e.g. `1` and `"1"`) could become the same key.
    # We only allow keys of a single type, and check at runtime that their JSON differs (e.g. for NaN).
    if keys_check[0] not in ("leaf", "enum", "any") or (keys_check[0] != "any" and len(keys_check[-1]) != 1):
        raise _UnsafeJsonValueError
    return kind, child, keys_check


def _walk_json_leaf(schema: dict[str, Any], *, is_in_json: bool) -> Union[_JsonValuesPlan, None]:
    """Describe the exact types of the values of a leaf in a `Json[...]` value, so that we can check them.

    A migration can set values of other types, which encoding might change, e.g. a decimal that becomes a string.
    Outside of `Json[...]` values, the head validates the dumped values themselves, as it does without `Json[...]`.
    """
    schema_type = schema["type"]
    if schema_type == "enum":
        values = [member.value for member in schema["members"]]
        # The head looks the members up by their values, which must stay what they are when we encode them (e.g.
        # a decimal becomes a string, which might be the value of another member), and a custom lookup could pick
        # another member. As dict keys, values of several types can still collide, which the dict checks.
        if "missing" in schema or any(type(value) not in _JSON_NATIVE_TYPES for value in values):
            raise _UnsafeJsonValueError
        return ("enum", schema["cls"], frozenset(map(type, values))) if is_in_json else None
    if not is_in_json:
        return None
    if schema_type == "any":
        return ("any",)
    if schema_type == "literal":
        expected = schema["expected"]
        # As for enums, the values must stay what they are when we encode them, and differ from each other in JSON,
        # where e.g. `1` and `1.0` might be the same value
        if any(type(value) not in _JSON_NATIVE_TYPES for value in expected) or len(set(expected)) != len(expected):
            raise _UnsafeJsonValueError
        return "leaf", frozenset(map(type, expected))
    return "leaf", frozenset(_JSON_LEAF_VALUE_TYPES[schema_type])


def _walk_json_reference(
    schema: dict[str, Any], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Any:
    ref = schema["schema_ref"]
    if ref in visiting:
        return _refer_to_json_description(ref, _CORE_SCHEMA_DEFINITIONS[ref], memo, is_in_json=is_in_json)
    description = _walk_json_values(_CORE_SCHEMA_DEFINITIONS[ref], visiting | {ref}, memo, is_in_json=is_in_json)
    if ref in memo.references:
        memo.references[ref][:] = [description]
    return description


def _refer_to_json_description(
    key: object, schema: dict[str, Any], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Union[_JsonValuesPlan, None]:
    """Refer to the description of the model or the definition that we're describing already, by its class or ref"""
    # In `Json[...]` values, we don't check the data of models that refer to themselves
    if is_in_json:
        raise _UnsafeJsonValueError
    if not _has_json_values(schema, memo):
        return None
    if not memo.decodes_once:
        raise _UnsafeJsonValueError
    return "reference", memo.references.setdefault(key, [])


def _walk_json_schema(
    schema: dict[str, Any], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Any:
    # A `Json[...]` value in a `Json[...]` value would need JSON in JSON. We don't leave the `Json[...]` values that we
    # can't encode as they are, because the head would decode their strings once more if we encoded the others.
    if is_in_json:
        raise _UnsafeJsonValueError
    value_schema = schema.get("schema", {"type": "any"})
    check = _walk_json_values(value_schema, frozenset(), memo, is_in_json=True)
    schema_to_compare = _get_normalized_json_schema(value_schema) if memo.decodes_once else None
    return "json", check, schema_to_compare, memo.has_objects


def _walk_json_union(
    schema: dict[str, Any], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Union[_JsonValuesPlan, None]:
    choices = schema["choices"].values() if isinstance(schema["choices"], dict) else schema["choices"]
    choices = [choice[0] if isinstance(choice, tuple) else choice for choice in choices]
    # The head might pick another member for the dump than the request's version has picked for what the client has
    # sent, e.g. for the dump of a model, a string that a constraint has changed, or a decimal or a date that we encode
    # as a string, so we only allow the members that keep their values and their JSON types
    if not all(_is_plain_json_schema(choice) for choice in choices):
        raise _UnsafeJsonValueError
    if not is_in_json:
        return None
    # In `Json[...]` values, we check the types of the values of the members that are plain values
    types: set[type] = set()
    for choice in choices:
        check = _walk_json_values(choice, visiting, memo, is_in_json=True)
        if check[0] == "any":
            return check
        if check[0] != "leaf":
            raise _UnsafeJsonValueError
        types.update(check[1])
    return "leaf", frozenset(types)


def _walk_json_tuple(
    schema: dict[str, Any], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> None:
    # We don't encode or check the values in tuples, so they mustn't have any
    if is_in_json or any(
        _walk_json_values(item, visiting, memo, is_in_json=False) is not None for item in schema["items_schema"]
    ):
        raise _UnsafeJsonValueError


_JSON_SCHEMA_WALKERS: dict[str, Callable[..., Any]] = {
    "definition-ref": _walk_json_reference,
    "json": _walk_json_schema,
    "union": _walk_json_union,
    "tagged-union": _walk_json_union,
    "tuple": _walk_json_tuple,
    "model": lambda schema, visiting, memo, *, is_in_json: _walk_json_model(
        schema["cls"], visiting, memo, is_in_json=is_in_json
    ),
}


def _is_plain_json_schema(schema: dict[str, Any]) -> bool:
    """Whether the core schema only has values that keep their JSON type when we encode them"""
    stack = [schema]
    while stack:
        node = stack.pop()
        # Constraints (e.g. `pattern`), transformations (e.g. `to_upper`), serializers, and strictness change what
        # the members accept
        if (
            node["type"] not in _PLAIN_JSON_SCHEMA_TYPES
            or not node.keys() <= _PLAIN_JSON_SCHEMA_KEYS
            or (
                node["type"] == "literal" and any(type(value) not in _PLAIN_LITERAL_TYPES for value in node["expected"])
            )
        ):
            return False
        stack.extend(node[key] for key in ("schema", "items_schema", "keys_schema", "values_schema") if key in node)
    return True


def _walk_json_model(
    model: type[BaseModel], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Any:
    # A model refers to itself without a reference in its core schema if it's in another model that it refers to
    if model in visiting and memo.decodes_once:
        schema = cast("dict[str, Any]", model.__pydantic_core_schema__)
        return _refer_to_json_description(model, schema, memo, is_in_json=is_in_json)
    depth = sum(isinstance(item, type) for item in visiting)
    # We can't check the dumps of the models that are deeper than that. Without `decode_json_fields_once`, we don't
    # describe the data that a model has deeper down in itself either
    if model in visiting or depth >= _MAX_JSON_PLAN_DEPTH:
        raise _UnsafeJsonValueError
    # A model can be in many places, so we only describe it once for each depth
    key = (is_in_json, model, depth)
    if key not in memo.models:
        try:
            memo.models[key] = _describe_json_model(model, visiting | {model}, memo, is_in_json=is_in_json)
        except _UnsafeJsonValueError:
            memo.models[key] = _UNSAFE_JSON_VALUE
    if memo.models[key] is _UNSAFE_JSON_VALUE:
        raise _UnsafeJsonValueError
    if model in memo.references:
        memo.references[model][:] = [memo.models[key]]
    return memo.models[key]


def _describe_json_model(
    model: type[BaseModel], visiting: frozenset[object], memo: _JsonPlanMemo, *, is_in_json: bool
) -> Any:
    """Describe the data of a model whose every field the head reads from the key that the field is dumped to.

    Otherwise, the head would give a field its default instead of the client's value, or the value of another field,
    so we raise `_UnsafeJsonValueError`.
    """
    inner_schema = _get_unchanging_model_core_schema(model)
    # Models that allow extra keys dump the keys that they don't read, which can overwrite the dumps of their fields,
    # and the dump computes the computed fields once more, which might give other values (e.g. of a counter)
    if (
        inner_schema is None
        # These settings also give endpoints the values that they didn't get before
        or (_is_validate_by_alias_ignored(model) and not memo.finds_dumped_keys and not memo.decodes_once)
        or _get_validation_settings(model)[2] == "allow"
        or model.model_computed_fields
    ):
        raise _UnsafeJsonValueError
    # The settings of the model apply to the members of its unions too. With `decode_json_fields_once`, we still encode:
    # the member that has changed a string takes the changed string too.
    if (
        not memo.decodes_once
        and any(model.model_config.get(key) for key in _STRING_CONFIG_KEYS)
        and _has_core_schema_of_types(inner_schema, frozenset(("union", "tagged-union")))
    ):
        raise _UnsafeJsonValueError
    if issubclass(model, RootModel):
        description = _walk_json_values(inner_schema, visiting, memo, is_in_json=is_in_json)
        # The head doesn't read the data of a root model from the model of a version
        if memo.has_objects and not is_in_json and description is not None:
            raise _UnsafeJsonValueError
        return description
    dumped_keys = [_get_dumped_key(name, field) for name, field in model.model_fields.items()]
    keys = frozenset(dumped_keys)
    if len(keys) != len(dumped_keys):
        raise _UnsafeJsonValueError
    children = []
    names: dict[str, str] = {}
    paths_of_fields = {name: _get_validation_paths(model, name, field) for name, field in model.model_fields.items()}
    # With `pass_on_fields_with_aliases`, no other field takes these keys as its aliases, because clients can't send
    # them. So the head finds both fields if one is read from the key that the other one is dumped to.
    keys_of_dump_only = {
        dumped_key
        for paths, dumped_key in zip(paths_of_fields.values(), dumped_keys, strict=True)
        if memo.decodes_once and memo.finds_dumped_keys and [dumped_key] not in paths
    }
    validates_by_name = _get_validation_settings(model)[1]
    for (name, field), dumped_key in zip(model.model_fields.items(), dumped_keys, strict=True):
        field_schema = inner_schema["fields"][name]
        paths = [
            path
            for path in paths_of_fields[name]
            if path == [dumped_key]
            or len(path) > 1
            or path[0] not in keys_of_dump_only
            # Pydantic reads the name of a field by itself
            or (validates_by_name and path == [name])
        ]
        # A model that isn't dumped reaches the head with its attributes, or with a key that the head reads instead of
        # the dumped one (`_to_head_input`)
        is_dumped = is_in_json or not memo.has_objects
        plain_keys = [path[0] for path in paths_of_fields[name] if len(path) == 1 and isinstance(path[0], str)]
        key = dumped_key if is_dumped or dumped_key in plain_keys or not plain_keys else plain_keys[0]
        # The head must read every field from its dumped key and not from a dumped key of anything else
        if (
            not _do_compiled_aliases_match(field, field_schema)
            or field_schema.get("serialization_exclude")
            or "serialization_exclude_if" in field_schema
            or (is_dumped and [dumped_key] not in paths and not memo.finds_dumped_keys)
            or any(path not in ([dumped_key], [key]) for path in paths if path[0] in keys)
            or key in names
        ):
            raise _UnsafeJsonValueError
        child = _walk_json_values(field_schema["schema"], visiting, memo, is_in_json=is_in_json)
        if child is not None:
            names[key] = name
            children.append((key, child))
    attributes = None
    if memo.has_objects:
        are_names_distinct = all(
            path == [name] or path[0] not in paths_of_fields
            for name, paths in paths_of_fields.items()
            for path in paths
        )
        additional_names = frozenset(name for name, paths in paths_of_fields.items() if [name] not in paths)
        read_keys = {path[0] for paths in paths_of_fields.values() for path in paths}
        lost_keys = {
            dumped_key: name
            for name, dumped_key in zip(paths_of_fields, dumped_keys, strict=True)
            if dumped_key not in read_keys and not (memo.finds_dumped_keys and dumped_key == name)
        }
        attributes = _JsonModelAttributes(
            model, names, are_names_distinct, additional_names, memo.finds_dumped_keys, lost_keys
        )
    return "model", keys, tuple(children), attributes


def _is_path_of_default(path: "_JsonPath") -> bool:
    return any(key is _DEFAULT_IN_JSON_PATH for key in path)


def _get_json_values_of_object(
    plan: _JsonValuesPlan, model: BaseModel, path: "_JsonPath"
) -> "list[tuple[str, _JsonValuesPlan, Any, _JsonPath]]":
    """Return the names, plans, values, and paths of the attributes of a model that isn't dumped"""
    _, _, children, attributes = plan
    values = []
    for key, child in children:
        name = attributes.names[key]
        if name in model.__dict__:
            # The head reads the defaults of the version too, as they are not in the data but in the attributes
            default_path = () if name in model.model_fields_set else (_DEFAULT_IN_JSON_PATH,)
            values.append((name, child, model.__dict__[name], (*path, *default_path, key)))
    return values


def _has_json_values_to_encode(
    plan: _JsonValuesPlan,
    data: Any,
    is_to_encode: Callable[[_JsonValuesPlan, Any, "_JsonPath"], bool],
    path: "_JsonPath",
) -> bool:
    """Whether the data has a value to encode, found without changing anything or running code of users.

    It doesn't copy, hash, or compare anything of users (e.g. keys). It walks all of the data, because `is_to_encode`
    raises `_UnsafeJsonValueError` for a value that we can't encode, and it raises for containers that we can't walk
    into too.
    """
    plan = _follow_json_reference(plan)
    kind = plan[0]
    if kind == "json":
        return is_to_encode(plan, data, path)
    if kind == "nullable":
        return data is not None and _has_json_values_to_encode(plan[1], data, is_to_encode, path)
    if kind == "model" and plan[3] is not None and isinstance(data, BaseModel):
        return _has_json_values_to_encode_in_object(plan, data, is_to_encode, path)
    _is_json_container(kind, data, is_strict=True)
    if kind == "items":
        children = [(plan[1], item, (*path, index)) for index, item in enumerate(data)]
    elif kind == "values":
        children = [(plan[1], item, (*path, _get_json_path_key(key))) for key, item in data.items()]
    else:
        if plan[3] is not None and any(
            key in data and not plan[3].has_same_default(name, data[key]) for key, name in plan[3].lost_keys.items()
        ):
            raise _UnsafeJsonValueError
        children = [(child, data[key], (*path, key)) for key, child in _iter_model_keys(plan) if key in data]
    # We check every child before `any()` stops at the first value to encode
    results = [_has_json_values_to_encode(child, item, is_to_encode, item_path) for child, item, item_path in children]
    return any(results)


def _raise_if_null_is_invalid(plan: _JsonValuesPlan, value: Any) -> None:
    if value is None and not (plan[0] == "nullable" or (plan[0] == "json" and _passes_json_value_check(plan[1], None))):
        raise _UnsafeJsonValueError


def _has_json_values_to_encode_in_object(
    plan: _JsonValuesPlan,
    model: BaseModel,
    is_to_encode: Callable[[_JsonValuesPlan, Any, "_JsonPath"], bool],
    path: "_JsonPath",
) -> bool:
    values = _get_json_values_of_object(plan, model, path)
    if not plan[3].takes_as_is(model):
        plan[3].check(model)
        results = []
        for name, child, value, value_path in values:
            try:
                _raise_if_null_is_invalid(child, value)
                results.append(_has_json_values_to_encode(child, value, is_to_encode, value_path))
            except _UnsafeJsonValueError:
                if name in model.model_fields_set and not plan[3].has_same_default(name, value):
                    raise
                results.append(True)
        return any(results)
    # Its values are fine whatever they are, but `_ClientJsonStringsCheck` has to see that its strings are in place
    for _, child, value, value_path in values:
        with contextlib.suppress(_UnsafeJsonValueError):
            _has_json_values_to_encode(child, value, is_to_encode, value_path)
    return False


def _replace_planned_json_values(
    plan: _JsonValuesPlan,
    data: Any,
    replace: Callable[[_JsonValuesPlan, Any, "_JsonPath"], Any],
    path: "_JsonPath",
    *,
    is_strict: bool,
) -> Any:
    """Replace the values of the plan in the data, copying only the containers in which something changes.

    Checking the dependencies runs code of users (e.g. schema hooks) after `_has_json_values_to_encode`, which might
    change the data, so if `is_strict`, we check the data again as we copy it, and raise `_UnsafeJsonValueError` like
    it does. Otherwise, we skip the containers that we can't walk into.
    """
    plan = _follow_json_reference(plan)
    kind = plan[0]
    if kind == "json":
        return replace(plan, data, path)
    if kind == "nullable":
        return data if data is None else _replace_planned_json_values(plan[1], data, replace, path, is_strict=is_strict)
    if kind == "model" and plan[3] is not None and isinstance(data, BaseModel):
        return _replace_planned_json_values_in_object(plan, data, replace, path, is_strict=is_strict)
    if not _is_json_container(kind, data, is_strict=is_strict):
        return data
    if kind == "items":
        items = [
            _replace_planned_json_values(plan[1], item, replace, (*path, index), is_strict=is_strict)
            for index, item in enumerate(data)
        ]
        return data if all(new is old for new, old in zip(items, data, strict=True)) else items
    if kind == "values":
        values = {
            key: _replace_planned_json_values(
                plan[1], value, replace, (*path, _get_json_path_key(key)), is_strict=is_strict
            )
            for key, value in data.items()
        }
        return data if all(values[key] is value for key, value in data.items()) else values
    replaced = data
    for key, field_plan in _iter_model_keys(plan):
        if (
            key in data
            and (
                value := _replace_planned_json_values(field_plan, data[key], replace, (*path, key), is_strict=is_strict)
            )
            is not data[key]
        ):
            if replaced is data:
                replaced = dict(data)
            replaced[key] = value
    return replaced


def _replace_planned_json_values_in_object(
    plan: _JsonValuesPlan,
    model: BaseModel,
    replace: Callable[[_JsonValuesPlan, Any, "_JsonPath"], Any],
    path: "_JsonPath",
    *,
    is_strict: bool,
) -> BaseModel:
    values = _get_json_values_of_object(plan, model, path)
    if not is_strict:
        # Pydantic has just made the model from what the client has sent, so nothing else has it, except for defaults
        for name, child, value, value_path in values:
            if not _is_path_of_default(value_path):
                model.__dict__[name] = _replace_planned_json_values(child, value, replace, value_path, is_strict=False)
        return model
    if plan[3].takes_as_is(model):
        # Only `_ClientJsonStringsCheck` has to see the strings
        _has_json_values_to_encode_in_object(plan, model, lambda *args: bool(replace(*args)), path)
        return model
    plan[3].check(model)
    attributes = dict(model.__dict__)
    # The head reads the defaults of the version from the attributes, and decodes and validates them, although nothing
    # else validates defaults. So it uses its own ones if they are the same.
    for name in model.__dict__.keys() - model.model_fields_set:
        if plan[3].has_same_default(name, model.__dict__[name]):
            del attributes[name]
    for name, child, value, value_path in values:
        if name not in attributes:
            continue
        try:
            _raise_if_null_is_invalid(child, value)
            attributes[name] = _replace_planned_json_values(child, value, replace, value_path, is_strict=True)
        except _UnsafeJsonValueError:
            has_same_default = plan[3].has_same_default(name, value)
            # `_has_json_values_to_encode` has raised for such a body already
            if name in model.model_fields_set and not has_same_default:  # pragma: no cover
                raise
            # We can't encode the default of the version, e.g. None for `Json[int]`, which a migration can also set. If
            # the head only reads it with `pass_on_fields_with_aliases`, it uses its own one without the setting.
            if has_same_default or name in plan[3].additional_names:
                del attributes[name]
    # The head only reads the attributes. We copy the model by ourselves, because it can have its own `__copy__`
    copy = type(model).__new__(type(model))
    object.__setattr__(copy, "__dict__", attributes)
    for name in ("__pydantic_extra__", "__pydantic_fields_set__", "__pydantic_private__"):
        object.__setattr__(copy, name, getattr(model, name))
    return copy


def _iter_model_keys(plan: _JsonValuesPlan) -> "Iterator[tuple[str, _JsonValuesPlan]]":
    """Yield the keys of the `Json[...]` values in the data of a model"""
    yield from plan[2]
    attributes = plan[3]
    # A migration can also replace a model with data that has the names of the fields
    if attributes is not None:
        for key, child in plan[2]:
            if attributes.names[key] != key and attributes.reads_by_name(attributes.names[key]):
                yield attributes.names[key], child


def _follow_json_reference(plan: _JsonValuesPlan) -> _JsonValuesPlan:
    while plan[0] == "reference":
        [plan] = plan[1]
    return plan


def _get_json_path_key(key: Any) -> tuple[type, Any]:
    # Keys of different types can be equal, e.g. `1` and `True`, but aren't the same key in JSON
    return type(key), key


def _is_json_value_to_encode(
    plan: _JsonValuesPlan, value: Any, path: "_JsonPath", *, strings: _ClientJsonStrings, decodes_once: bool
) -> bool:
    """Whether to encode the value of a `Json[...]` field, or raise `_UnsafeJsonValueError` if we can't encode it"""
    if plan[3]:
        value = _dump_models_in_json_value(value)
    # A body that is None stays as it is because FastAPI before 0.151.0 gives it its default. A field that isn't
    # nullable fails without encoding, because only its `Json[...]` value can be null.
    if value is None:
        return decodes_once and bool(path) and _passes_json_value_check(plan[1], value)
    # Any other string might be JSON that a migration has encoded already
    if type(value) in (str, _MarkedJsonString):
        if strings.find_path(value, path, plan[2]) is None:
            raise _UnsafeJsonValueError
        value = str(value)
    if not _passes_json_value_check(plan[1], value):
        raise _UnsafeJsonValueError
    return True


def _is_client_json_string(value: Any, path: "_JsonPath", strings: "dict[_JsonPath, str]") -> bool:
    """Whether the value is the copy of a string that the client has sent, which we have put at the path"""
    # Paths only have the keys of dicts that `_is_json_container` has checked, so hashing them runs no code of users
    return type(value) in (str, _MarkedJsonString) and strings.get(path) is value


class _ClientJsonStringsCheck:
    """Says whether a `Json[...]` value is a string that the client has sent, as `_ClientJsonStrings.find_path` does.

    It raises `_UnsafeJsonValueError` if a string that the client has sent is at a place where we can't encode it, and
    `check_that_all_are_in_place()` raises it if neither a string nor its place is in the body anymore, e.g. because
    a migration has removed it. A place that has another value, e.g. JSON that a migration has encoded, is
    fine. The check must see every `Json[...]` value of the body, so walk it strictly.
    """

    def __init__(self, strings: _ClientJsonStrings) -> None:
        self.strings = strings
        self.strings_by_id = {id(string): string for string in strings.by_path.values()}
        self.seen_paths: set[_JsonPath] = set()

    def __call__(self, plan: _JsonValuesPlan, value: Any, path: "_JsonPath") -> bool:
        original_path = self.strings.find_path(value, path, plan[2])
        if original_path is None and self.strings_by_id.get(id(value)) is value:
            raise _UnsafeJsonValueError
        if path in self.strings.by_path:
            self.seen_paths.add(path)
        # The path of a default isn't in there
        if original_path is not None and original_path in self.strings.by_path:
            self.seen_paths.add(original_path)
        return original_path is not None

    def check_that_all_are_in_place(self) -> None:
        if len(self.seen_paths) != len(self.strings.by_path):
            raise _UnsafeJsonValueError


def _is_json_container(kind: str, data: Any, *, is_strict: bool) -> bool:
    """Whether the data is the container of the kind, as dumps have them, or raise `_UnsafeJsonValueError` if strict.

    Dumps only have lists and dicts. We don't accept other containers, even subclasses (e.g. a tuple or a mapping that
    a migration has put in the data), whose `Json[...]` values we might not encode. Looking keys up and copying dicts
    hashes and compares the keys, which runs the code of users (e.g. the `__eq__` of a subclass of `str` that
    a migration has set, or the `__hash__` of an enum). So the keys of models must be exactly strings, and the keys of
    other dicts exactly the values that JSON has. Iterating over the keys runs nothing of users.
    """
    key_types = (str,) if kind == "model" else _JSON_NATIVE_TYPES
    if kind == "items":
        is_container = type(data) is list
    else:
        is_container = type(data) is dict and all(type(key) in key_types for key in data)
    if not is_container and is_strict:
        raise _UnsafeJsonValueError
    return is_container


def _dump_models_in_json_value(value: Any) -> Any:
    """Return the value of a `Json[...]` field with the data of its models, as it is in a body that we dump"""
    if isinstance(value, BaseModel):
        return _dump_request_body(value)
    if type(value) is list:
        return [_dump_models_in_json_value(item) for item in value]
    if type(value) is dict:
        return {key: _dump_models_in_json_value(item) for key, item in value.items()}
    return value


def _encode_json_value(plan: _JsonValuesPlan, value: Any) -> str:
    """Return the value encoded as JSON, or raise `_UnsafeJsonValueError` if we can't encode it"""
    if plan[3]:
        value = _dump_models_in_json_value(value)
    try:
        return to_json(value).decode()
    # E.g. a string with a lone surrogate, which a migration can set
    except PydanticSerializationError as e:
        raise _UnsafeJsonValueError from e


def _is_json_value(value: Any) -> bool:
    """Whether the value only has the values that JSON has, so that it stays what it is when we encode it.

    A container that we've seen already stops the walk, e.g. a list that a migration has put into itself.
    """
    stack = [value]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if type(item) in (dict, list):
            if id(item) in seen:
                return False
            seen.add(id(item))
        if type(item) is dict:
            if any(type(key) is not str for key in item):
                return False
            stack.extend(item.values())
        elif type(item) is list:
            stack.extend(item)
        elif type(item) not in _JSON_NATIVE_TYPES or _is_nan(item):
            return False
    return True


def _is_nan(value: Any) -> bool:
    # JSON has no sign for NaN, so a negative NaN would become a positive one
    return type(value) is float and value != value


def _is_json_temporal(value: Union[datetime, time]) -> bool:
    """Whether JSON has the datetime or time, e.g. its offset has no seconds, which JSON offsets don't have.

    JSON gives values the time zones of pydantic and no folds, so we don't encode other ones either.
    """
    if value.fold or (value.tzinfo is not None and type(value.tzinfo) is not TzInfo):
        return False
    offset = value.utcoffset()
    return offset is None or offset % timedelta(minutes=1) == timedelta(0)


def _are_json_keys(keys_check: _JsonValuesPlan, value: dict[Any, Any]) -> bool:
    """Whether the keys of the dict pass the check and stay different keys in JSON, whose keys are strings"""
    # Keys that the schema doesn't type must be strings, which stay the keys that they are
    if keys_check[0] == "any":
        return all(type(key) is str for key in value)
    if not all(_passes_json_value_check(keys_check, key) for key in value):
        return False
    try:
        return len({to_json(key) for key in value}) == len(value)
    except PydanticSerializationError:
        return False


def _passes_json_value_check(check: _JsonValuesPlan, value: Any) -> bool:
    """Whether the head reads all of the value, e.g. a migration hasn't left a key that the head doesn't read"""
    kind = check[0]
    if kind == "any":
        return _is_json_value(value)
    if kind == "leaf":
        return (
            type(value) in check[1]
            and not _is_nan(value)
            and (not isinstance(value, (datetime, time)) or _is_json_temporal(value))
        )
    if kind == "enum":
        # A member of another enum might have a value of a member of this one. Dumps have members, because the walk
        # stops at `use_enum_values`, so other values (e.g. that a migration sets) stop the body too.
        return type(value) is check[1] and not _is_nan(value.value)
    if kind == "nullable":
        return value is None or _passes_json_value_check(check[1], value)
    if kind == "items":
        return type(value) is list and all(_passes_json_value_check(check[1], item) for item in value)
    if kind == "values":
        _, values_check, keys_check = check
        return (
            type(value) is dict
            and _are_json_keys(keys_check, value)
            and all(_passes_json_value_check(values_check, item) for item in value.values())
        )
    _, keys, checks, _ = check
    # Comparing and looking keys up runs the `__eq__` and `__hash__` of subclasses of `str`, iterating doesn't
    return (
        type(value) is dict
        and all(type(key) is str for key in value)
        and value.keys() <= keys
        and all(key not in value or _passes_json_value_check(key_check, value[key]) for key, key_check in checks)
    )
