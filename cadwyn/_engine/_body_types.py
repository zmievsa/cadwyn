"""Whether one type of the request body keeps everything that another type reads from the same body.

If several params declare the same body as different types, Cadwyn validates it as one of them, and the others read what
is left. That's a dump of a model, or, for the models in a list or a dict, the objects themselves, which Pydantic reads
by the names of their attributes.
"""

import collections
import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from decimal import Decimal
from enum import Enum, auto
from itertools import permutations, starmap
from types import NoneType
from typing import Any, Literal, NamedTuple, TypeAlias, Union, get_args, get_origin

from pydantic import BaseModel, EmailStr, RootModel
from typing_extensions import get_type_hints, is_typeddict
from typing_inspection.introspection import AnnotationSource, inspect_annotation
from typing_inspection.typing_objects import is_newtype

from cadwyn_core._utils import UnionType, lenient_issubclass
from cadwyn_core.schema_generation._annotation_evaluation import _get_extra_fields_annotation
from cadwyn_core.structure.versions._core_schema import (
    _get_dumped_key,
    _get_validation_paths,
    _get_validation_settings,
)
from cadwyn_core.structure.versions._migration_targets import _resolve_type_aliases


class _Keys(Enum):
    """What a model does with the keys that none of its fields has"""

    IGNORED = auto()
    # Then the whole request is invalid, whatever the other params accept
    REJECTED = auto()


class _Unknown:
    """The type of the values that we know nothing about"""


class _Field(NamedTuple):
    name: str
    # The types of the values that the field takes, by their keys in the JSON. It can have several keys
    types: Mapping[str, object]
    # What the others find its value by, or None if they can't
    kept_key: Union[str, None]
    # What makes its default, or None if it's required
    default: Union[str, None] = None


class _Shape(NamedTuple):
    # Whether it's a JSON object, or a JSON array, or None if it can be both
    is_object: Union[bool, None]
    fields: Sequence[_Field]
    # The type of the values of all other keys, or of the items of an array
    others: object
    # Whether an array loses repeated items
    is_set: bool = False
    # The type of the keys of a dict
    keys: object = str


# The pairs of types that are being compared, each with whether it's about the objects of models
_Compared: TypeAlias = frozenset[tuple[object, object, Union[bool, None]]]


def keeps_everything_of(source: object, reader: object) -> Union[bool, None]:
    """Whether data validated as `source` has all that `reader` takes from the body, or None if we can't tell"""
    return _compare(source, reader, None, frozenset())


def find_lost_fields(source: object, reader: object) -> Union[AbstractSet[str], None]:
    """Return the fields of the model `reader` that `source` certainly doesn't keep, or None if they aren't models"""
    model, model_of_reader = _get_model(source), _get_model(reader)
    if model is None or model_of_reader is None:
        return None
    shape = _get_shape(model)
    return {
        field.name
        for field in _get_shape(model_of_reader).fields
        if _compare_field(shape, field, reads_objects=False, compared=frozenset()) is False
    }


def has_none_of(source: object, reader: object) -> bool:
    """Whether the types are models and certainly have no fields in common"""
    model = _get_model(reader)
    return (
        model is not None
        and model.model_config.get("extra") != "allow"
        and find_lost_fields(source, model) == model.model_fields.keys()
    )


def _get_model(type_: object) -> Union[type[BaseModel], None]:
    members = _get_members(_resolve(type_))
    if len(members) == 1 and lenient_issubclass(members[0], BaseModel) and not issubclass(members[0], RootModel):
        return members[0]
    return None


def _takes_values_of(reader: Any, source: Any) -> bool:
    """Whether the scalar type takes what Pydantic has made of a JSON value for the other one, e.g. a `UUID`"""
    if get_origin(source) is Literal or source is EmailStr:
        return True
    if lenient_issubclass(source, Enum):
        # Pydantic only takes the members of other enums for a few types, e.g. for `str`
        return issubclass(source, (str, int)) or (reader is not bool and lenient_issubclass(reader, (str, int)))
    if lenient_issubclass(source, (int, float, Decimal)):
        takes_strings = lenient_issubclass(reader, (str, bytes)) or any(
            isinstance(arg, str) for arg in get_args(reader)
        )
        return not takes_strings
    # E.g. a `datetime` and a `date`, or URLs
    return issubclass(source, (str, bytes)) or any(starmap(lenient_issubclass, permutations((source, reader))))


def has_models(type_: object) -> bool:
    """Whether the type is a model or has models as its arguments, e.g. `list[Order]`"""
    type_ = _resolve(type_)
    return lenient_issubclass(type_, BaseModel) or any(map(has_models, get_args(type_)))


def _compare(
    source: object,
    reader: object,
    # Whether we read the objects of models instead of their dumps, which the outermost type decides
    reads_objects: Union[bool, None],
    compared: _Compared,
) -> Union[bool, None]:
    source, reader = _resolve(source), _resolve(reader)
    if source is _Unknown:
        return None
    if _get_head_type(source) == _get_head_type(reader) or (source, reader, reads_objects) in compared:
        return True
    if source is Any:
        return True
    if isinstance(source, UnionType) or isinstance(reader, UnionType):
        return _compare_unions(source, reader, reads_objects, compared | {(source, reader, reads_objects)})
    if is_scalar(source) and is_scalar(reader):
        return _takes_values_of(reader, source) or None
    if is_scalar(source) or is_scalar(reader):
        return True
    if reader is _Unknown:
        return None
    compared |= {(source, reader, reads_objects)}
    if reads_objects is None:
        reads_objects = not lenient_issubclass(source, BaseModel)
    if lenient_issubclass(source, RootModel):
        root = _Unknown if reads_objects else source.model_fields["root"].annotation
        return _compare(root, reader, reads_objects, compared)
    if lenient_issubclass(reader, RootModel):
        return _compare(source, reader.model_fields["root"].annotation, reads_objects, compared)
    shape_of_reader = _get_shape(reader)
    if (
        reads_objects
        and lenient_issubclass(source, BaseModel)
        and (not isinstance(shape_of_reader.others, _Keys) or is_typeddict(reader))
    ):
        # Pydantic doesn't look for attributes that it doesn't have fields for, e.g. for extra keys, and it can't make
        # a dict or a dataclass of an object
        return None
    return _compare_shapes(_get_shape(source, is_dumped=not reads_objects), shape_of_reader, reads_objects, compared)


def _compare_unions(
    source: object, reader: object, reads_objects: Union[bool, None], compared: _Compared
) -> Union[bool, None]:
    members, members_of_reader = _get_members(source), _get_members(reader)
    scalars_of_reader = list(filter(is_scalar, members_of_reader))
    answers: set[Union[bool, None]] = set()
    for member in members:
        if is_scalar(member) and scalars_of_reader:
            # Pydantic tries all of them
            takes_values = any(_compare(member, scalar, reads_objects, compared) for scalar in scalars_of_reader)
            answers.add(takes_values or None)
        else:
            answers |= {_compare(member, other, reads_objects, compared) for other in members_of_reader}
    # We can't tell which member the body becomes
    return answers.pop() if len(answers) == 1 else None


def _compare_shapes(
    shape: _Shape,
    shape_of_reader: _Shape,
    reads_objects: bool,
    compared: _Compared,
) -> Union[bool, None]:
    if None not in (shape.is_object, shape_of_reader.is_object) and shape.is_object != shape_of_reader.is_object:
        return True  # No body is valid for both
    answers = [_compare_field(shape, field, reads_objects, compared) for field in shape_of_reader.fields]
    if not isinstance(shape_of_reader.others, _Keys):
        keys_of_reader = {key for field in shape_of_reader.fields for key in field.types}
        for field in shape.fields:
            answers += [
                # The reader has the value too, but under another key
                None if key != field.kept_key else _compare(type_, shape_of_reader.others, reads_objects, compared)
                for key, type_ in field.types.items()
                if key not in keys_of_reader
            ]
        answers.append(_compare_other_keys(shape, shape_of_reader.others, reads_objects, compared))
        answers.append(_compare(shape.keys, shape_of_reader.keys, reads_objects, compared))
        if shape.is_set and not shape_of_reader.is_set:
            # Like in `_compare_field`, that's only a loss if the client has sent such a body
            answers.append(None)
    if False in answers:
        return False
    return None if None in answers else True


def _compare_field(
    shape: _Shape,
    field_of_reader: _Field,
    reads_objects: bool,
    compared: _Compared,
) -> Union[bool, None]:
    """Compare what the reader gets for its field if the client has sent it under any of its keys"""
    answers: list[Union[bool, None]] = []
    for key, type_of_reader in field_of_reader.types.items():
        fields = _find_readers(shape, key)
        if not fields:
            if any(
                # The value of another key takes its place. Pydantic also takes a field as set, and so dumps its
                # default, if the body has another key with its name
                field.kept_key == key or (field.name == key and field.kept_key in field_of_reader.types)
                for field in shape.fields
            ):
                answers.append(None)
            elif isinstance(shape.others, _Keys):
                answers.append(shape.others is _Keys.REJECTED)
            else:
                answers.append(_compare(shape.others, type_of_reader, reads_objects, compared))
            continue
        answers += [
            _compare(field.types[key], type_of_reader, reads_objects, compared)
            if field.kept_key in field_of_reader.types
            else None
            for field in fields
        ]
    if all(answer is False for answer in answers):
        return False
    return True if all(answers) and _finds_what_was_sent(shape, field_of_reader, reads_objects) else None


def _finds_what_was_sent(shape: _Shape, field_of_reader: _Field, reads_objects: bool) -> bool:
    """Whether the reader's field takes the value that it would take from the JSON, even if it could take another one.

    A field takes the first of its keys that the body has. But the source could have taken another one of them, or keep
    another value under one of them. If that can happen, it can with only two keys in the body, or with none, because
    objects have all attributes.
    """
    keys_of_reader = field_of_reader.types
    defaults = _keep_values(shape, frozenset(), reads_objects)
    default = next((defaults[key] for key in keys_of_reader if key in defaults), None)
    if None not in (default, field_of_reader.default) and default != field_of_reader.default:
        return False
    keys_of_source = {key for field in shape.fields for key in (field.name, *field.types)}
    for sent_key in keys_of_reader:
        for other_key in (*keys_of_reader, *keys_of_source):
            body = frozenset((sent_key, other_key))
            if shape.others is _Keys.REJECTED and not body <= {_find_key(field, body) for field in shape.fields}:
                continue
            kept_values = _keep_values(shape, body, reads_objects)
            key = next(key for key in keys_of_reader if key in body)
            kept_key = next((key for key in keys_of_reader if key in kept_values), None)
            if (
                kept_key is None
                or kept_values[kept_key] != (key,)
                # The reader takes only a part of the value under one of the keys
                or (kept_key != key and _Unknown in (keys_of_reader[kept_key], keys_of_reader[key]))
            ):
                return False
    return True


def _keep_values(shape: _Shape, body: AbstractSet[str], reads_objects: bool) -> dict[str, object]:
    """Return what the others find in place of a body with these keys: `(key,)` for its values, and the defaults"""
    kept_values: dict[str, object] = {}
    allows_extra_keys = not isinstance(shape.others, _Keys)
    for field in shape.fields:
        # Excluded fields are attributes too
        kept_key = field.name if reads_objects else field.kept_key
        key = _find_key(field, body)
        # Pydantic also takes a field as set, and so dumps its default, if there's an extra key with its name
        if kept_key is not None and (key or reads_objects or (allows_extra_keys and field.name in body)):
            kept_values[kept_key] = field.default if key is None else (key,)
    if allows_extra_keys:
        kept_values |= {key: (key,) for key in body if not _find_readers(shape, key)}
    return kept_values


def _find_key(field: _Field, body: AbstractSet[str]) -> Union[str, None]:
    return next((key for key in field.types if key in body), None)


def _find_readers(shape: _Shape, key: str) -> list[_Field]:
    return [field for field in shape.fields if key in field.types]


def _compare_other_keys(
    shape: _Shape, type_of_reader: object, reads_objects: bool, compared: _Compared
) -> Union[bool, None]:
    if isinstance(shape.others, _Keys):
        # The client could have sent keys that the reader takes and the source doesn't have
        return True if shape.others is _Keys.REJECTED else None
    return _compare(shape.others, type_of_reader, reads_objects, compared)


def _get_shape(type_: object, *, is_dumped: bool = True) -> _Shape:
    """Return the shape of the data that a param reads, and of what is left of it for the others if it's the source"""
    if lenient_issubclass(type_, BaseModel):
        return _get_shape_of_model(type_, is_dumped=is_dumped)
    if is_typeddict(type_):
        return _get_shape_of_typed_dict(type_)
    origin, args = get_origin(type_) or type_, [arg for arg in get_args(type_) if arg is not Ellipsis]
    if _is_dict(origin):
        if lenient_issubclass(origin, collections.Counter):
            return _Shape(is_object=True, fields=(), others=int)
        return _Shape(is_object=True, fields=(), others=args[1] if args else Any, keys=args[0] if args else Any)
    if is_array(origin):
        return _Shape(
            is_object=False,
            fields=(),
            others=Union[tuple(args)] if args else Any,
            is_set=lenient_issubclass(origin, AbstractSet),
        )
    # E.g. a dataclass, or `Any`
    return _Shape(is_object=None, fields=(), others=Any if type_ is Any else _Unknown)


def _get_shape_of_model(model: type[BaseModel], *, is_dumped: bool) -> _Shape:
    fields: list[_Field] = []
    for name, field in model.model_fields.items():
        paths = _get_validation_paths(model, name, field)
        kept_key = _get_dumped_key(name, field) if is_dumped else name
        types: dict[str, object] = {}
        for path in paths:
            # With several keys, the first one that the body has counts, whatever else it has
            types.setdefault(str(path[0]), field.annotation if len(path) == 1 else _Unknown)
        default = None if field.is_required() else repr((field.default, field.default_factory))
        fields.append(_Field(name, types, None if field.exclude else kept_key, default))
    counts = collections.Counter(field.kept_key for field in fields)
    # Fields that are dumped to the same key replace each other
    fields = [field if counts[field.kept_key] == 1 else field._replace(kept_key=None) for field in fields]
    extra = _get_validation_settings(model)[2]
    others: object = _Keys.REJECTED if extra == "forbid" else _Keys.IGNORED
    if extra == "allow":
        others = _get_type_of_extra_keys(model) if is_dumped else _Unknown
    return _Shape(is_object=True, fields=fields, others=others)


def _get_type_of_extra_keys(model: type[BaseModel]) -> object:
    annotation = _get_extra_fields_annotation(model)
    if annotation is None:
        return Any
    # It's `dict[str, X]`, or `None` for models that don't allow extra keys
    types = [member for member in _get_members(_resolve(annotation)) if _is_dict(get_origin(member))]
    return get_args(types[0])[1] if types else _Unknown


def _get_shape_of_typed_dict(type_: Any) -> _Shape:
    unknown_shape = _Shape(is_object=True, fields=(), others=_Unknown)
    # Other values of `extra` are rare, and `Field()` and the config can give the keys aliases
    config = getattr(type_, "__pydantic_config__", {})
    if config.get("extra", "ignore") != "ignore" or "alias_generator" in config:
        return unknown_shape
    try:
        hints = get_type_hints(type_, include_extras=True)
    except NameError:
        return unknown_shape
    fields = {
        key: inspect_annotation(hint, annotation_source=AnnotationSource.TYPED_DICT) for key, hint in hints.items()
    }
    if any(field.metadata for field in fields.values()):
        return unknown_shape
    return _Shape(
        is_object=True,
        fields=[_Field(key, {key: field.type}, key) for key, field in fields.items()],
        others=_Keys.IGNORED,
    )


def _resolve(type_: object) -> object:
    type_ = _resolve_type_aliases(type_)
    while is_newtype(type_):
        type_ = _resolve_type_aliases(type_.__supertype__)
    return Any if type_ is object else type_


def _get_head_type(type_: object) -> object:
    """Return the type to compare, because a version can use its copy of a model next to the same model of the head"""
    if isinstance(type_, UnionType):
        return frozenset(map(_get_head_type, _get_members(type_)))
    return getattr(type_, "__cadwyn_original_model__", type_) if isinstance(type_, type) else type_


def _get_members(type_: object) -> list[object]:
    if not isinstance(type_, UnionType):
        return [type_]
    return [member for arg in get_args(type_) if (member := _resolve(arg)) is not NoneType]


def _is_dict(type_: object) -> bool:
    return lenient_issubclass(get_origin(type_) or type_, Mapping)


def is_array(type_: object) -> bool:
    return lenient_issubclass(type_, Iterable) and not (
        lenient_issubclass(type_, (str, bytes, Mapping, BaseModel, Enum)) or hasattr(type_, "_fields")
    )


def is_scalar(type_: object) -> bool:
    """Whether the type is known to have no other types in it, e.g. `int`"""
    if get_origin(type_) is Literal or type_ is None:
        return True
    return isinstance(type_, type) and not (
        type_ in (Any, _Unknown)
        or lenient_issubclass(type_, (BaseModel, Mapping))
        or is_array(type_)
        or dataclasses.is_dataclass(type_)
        or is_typeddict(type_)
        # Named tuples
        or hasattr(type_, "_fields")
    )
