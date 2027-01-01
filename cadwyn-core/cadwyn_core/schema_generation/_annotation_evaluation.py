import ast
import collections.abc
import copy
import decimal
import re
import sys
import types
import typing
import uuid
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta
from typing import (
    Any,
    ForwardRef,
    NamedTuple,
    Union,
    get_args,
    get_origin,
)

import pydantic
from pydantic import BaseModel, SerializeAsAny
from pydantic._internal._config import ConfigWrapper
from pydantic._internal._fields import rebuild_model_fields
from pydantic._internal._generics import get_model_typevars_map
from pydantic._internal._model_construction import unpack_lenient_weakvaluedict
from pydantic._internal._namespace_utils import NamespacesTuple, NsResolver
from pydantic._internal._typing_extra import try_eval_type as pydantic_try_eval_type
from pydantic.fields import FieldInfo
from typing_extensions import (
    TypeVar,
    _AnnotatedAlias,
)

from cadwyn_core._asts import GenericAliasUnionArgs
from cadwyn_core._utils import (
    UnionType,
    _get_type_alias_value,
    lenient_issubclass,
)


def _rebuild_model(model: type[BaseModel]) -> None:
    # In case we have a forwardref within one of the fields
    # For example, when "from __future__ import annotations" is used in the file with the schema
    if model is not BaseModel:
        # An empty namespace makes sure that our local variables cannot be used to resolve the forward refs
        model.model_rebuild(raise_errors=False, _types_namespace={})


# Pydantic serializes the values of the fields typed by a TypeVar with a bound or by SerializeAsAny with the serializers
# of the values' classes. Before 2.14, it failed if it hadn't built such a class yet because of defer_build=True.
# Pydantic builds a class when something uses it directly, which users only do with the latest models, so Cadwyn has to
# build their copies. It builds only the ones in such fields: building all of them would defeat defer_build=True
_PYDANTIC_SERIALIZES_ONLY_BUILT_MODELS = tuple(map(int, pydantic.VERSION.split(".")[:2])) < (2, 14)


def _build_models_in_annotation(annotation: Any) -> None:  # pragma: no cover # Pydantic < 2.14
    for nested_annotation in _iter_nested_annotations(annotation):
        if lenient_issubclass(nested_annotation, BaseModel):
            _rebuild_model(nested_annotation)


def _build_models_serialized_as_any(model: type[BaseModel]) -> None:  # pragma: no cover # Pydantic < 2.14
    """Build the models in the SerializeAsAny fields of the model (see _PYDANTIC_SERIALIZES_ONLY_BUILT_MODELS)"""
    for field in model.__pydantic_fields__.values():
        for annotation in _iter_nested_annotations(_get_annotation_with_metadata(field)):
            metadata = getattr(annotation, "__metadata__", ())
            # It's a class at runtime, but an alias of Annotated for type checkers
            if any(isinstance(item, SerializeAsAny) for item in metadata):  # ty: ignore[invalid-argument-type]
                _build_models_in_annotation(annotation)


def _iter_nested_annotations(annotation: Any) -> Iterator[Any]:  # pragma: no cover # Pydantic < 2.14
    """Iterate over the annotation and everything in its args, following type aliases"""
    from typing_inspection.typing_objects import is_typealiastype

    pending = [annotation]
    visited_aliases: list[Any] = []
    while pending:
        annotation = pending.pop()
        yield annotation
        pending.extend(get_args(annotation))
        alias = annotation if is_typealiastype(annotation) else get_origin(annotation)
        # Type aliases can be recursive
        if is_typealiastype(alias) and not any(alias is visited_alias for visited_alias in visited_aliases):
            visited_aliases.append(alias)
            pending.append(_get_type_alias_value(alias))


def _get_annotations_without_evaluating(obj: Any) -> dict[str, Any]:
    """Return the annotations of a class or a function, keeping the ones that cannot be evaluated as forward refs"""
    if sys.version_info >= (3, 14):  # pragma: no cover
        from annotationlib import Format, get_annotations

        # Annotations are evaluated lazily since Python 3.14 so the names that are only imported for type checking
        # would raise a NameError
        return get_annotations(obj, format=Format.FORWARDREF)
    # E.g. `object` has none before Python 3.14, which annotationlib treats as no annotations
    return getattr(obj, "__annotations__", {})


_UNRESOLVED: Any = object()
_T_EVALUATED = TypeVar("_T_EVALUATED")


def _evaluate_user_annotations(evaluate: Callable[[], _T_EVALUATED]) -> _T_EVALUATED:
    """Evaluate the annotations of the user's code for reference discovery, returning _UNRESOLVED if they fail.

    Discovery evaluates the annotations of models that main may never copy, e.g. the ones in untouched generic args.
    Any exception from evaluating them, such as a NameError for a name that is not defined yet, a TypeError for
    a generic that only exists in stubs (`pandas.Series[int]`, Django's `QuerySet[Model]`) or an AttributeError,
    means that discovery cannot know which models copying would request. The generic args that lead to them then
    keep their head models, which is exactly main's behavior, so catching every exception here is safe. Only the
    evaluation of the user's annotations goes through here so the bugs in Cadwyn's own logic still surface.
    """
    try:
        return evaluate()
    except RecursionError:
        # This is more likely a bug in Cadwyn than in the user's annotations
        raise
    except Exception:  # noqa: BLE001
        return _UNRESOLVED


def _has_undefined_names_in_lazy_annotations(obj: Any) -> bool:
    """Whether the annotations of a class or a function refer to names that are not defined yet.

    Since Python 3.14, annotations are evaluated lazily and _get_annotations_without_evaluating keeps such names
    as forward refs, which would resolve to other objects once the names get defined. Earlier versions evaluate
    annotations when they are defined unless they are strings, which stay strings.
    """
    if sys.version_info >= (3, 14):  # pragma: no cover
        from annotationlib import Format, get_annotations

        return _evaluate_user_annotations(lambda: get_annotations(obj, format=Format.VALUE)) is _UNRESOLVED
    return False


# The models whose copies do not redefine inherited fields (see _ReferenceCycles.get_redefined_fields)
_NO_REDEFINED_FIELDS: "collections.abc.Mapping[str, Any]" = types.MappingProxyType({})


def _get_model_annotations(
    model: type[BaseModel],
    fields: Union[dict[str, FieldInfo], None] = None,
    redefined_fields: "collections.abc.Mapping[str, Any]" = _NO_REDEFINED_FIELDS,
) -> dict[str, Any]:
    fields = model.model_fields if fields is None else fields

    def _rebuild_annotated(name: str, value: Any):
        if field_info := fields.get(name):
            return _get_annotation_with_metadata(field_info)
        return value  # pragma: no cover

    def _resolve(name: str, value: Any):
        # Pydantic has already resolved the annotations of the fields so we prefer them over unresolved annotations
        if _is_unresolved_annotation(value):
            return _rebuild_annotated(name, value)
        if name in fields and _contains_forward_refs(value):
            return _resolve_quoted_names(value, fields[name], model)
        return value

    annotations = {name: _resolve(name, value) for name, value in _get_annotations_without_evaluating(model).items()}
    # The inherited fields that the copy redefines (see _ReferenceCycles.get_redefined_fields)
    return annotations | dict(redefined_fields)


def _is_unresolved_annotation(annotation: Any) -> bool:
    """Whether the annotation is a string or a forward ref that annotationlib created for undefined names.

    We resolve the forward refs that the user wrote, e.g. `list["Model"]`, in _resolve_quoted_names.
    """
    if isinstance(annotation, str):
        return True
    return isinstance(annotation, ForwardRef) and getattr(annotation, "__owner__", None) is not None


def _get_ns_resolver(model: type[BaseModel]) -> NsResolver:
    return NsResolver(parent_namespace=unpack_lenient_weakvaluedict(model.__pydantic_parent_namespace__) or {})


def _get_namespaces(model: type[BaseModel]) -> NamespacesTuple:
    """Return the globals and locals where pydantic looks up the names in the annotations of the model.

    The name of the model itself comes first, then the body of its class, and the function around it comes last.
    """
    ns_resolver = _get_ns_resolver(model)
    with ns_resolver.push(model):
        return ns_resolver.types_namespace


def _resolve_quoted_names(annotation: Any, field: FieldInfo, model: type[BaseModel]) -> Any:
    """Replace the names quoted inside the annotation of the field, e.g. in `list["Item"]`, with what they refer to.

    Pydantic would resolve them in the module of the model, so its copy would silently use the head models.

    The quoted names that refer to the model itself stay quoted, because pydantic resolves the name of a class to the
    class that it is building, i.e. to the copy. So such models, e.g. `children: list["Node"]` in `Node`, do not
    become reference cycles, which Cadwyn cannot always copy (see _CycleCopier). It also applies to the type args
    of generics, e.g. `Optional["Page[Node]"]` in `Node`, which otherwise keep the head models.
    """
    globalns, localns = _get_namespaces(model)
    model_name_pattern = re.compile(rf"\b{re.escape(model.__name__)}\b")
    are_all_resolved = True

    def evaluate(value: Any) -> Any:
        return _evaluate_user_annotations(lambda: pydantic_try_eval_type(value, globalns, localns)[0])

    def quote_model(value: Any) -> Any:
        return ForwardRef(model.__name__) if value is model else value

    def resolve(value: Any) -> Any:
        nonlocal are_all_resolved
        if not isinstance(value, str | ForwardRef):
            return value
        resolved_value = evaluate(value)
        if resolved_value is _UNRESOLVED or _contains_forward_refs(resolved_value):
            are_all_resolved = False
            return value
        if resolved_value is model:
            # Not e.g. `Node[T]`, so that renaming the model only has to replace its name
            return value if value == model.__name__ else ForwardRef(model.__name__)
        source = value if isinstance(value, str) else value.__forward_arg__
        resolved_value = _replace_in_evaluated_positions(resolved_value, quote_model)
        # Pydantic only finds the copy by the name of the model, not by e.g. `NodePage = Page[Node]`
        if not model_name_pattern.search(source) or not _contains_model(resolved_value, model):
            return resolved_value
        # Only the generics with the model in their args stay quoted: pydantic would resolve the other names in the
        # string, e.g. `Item` in `Union[Item, Page[Node]]`, to the head models
        quoted_generics = [
            (generic, ForwardRef(subscript))
            for subscript in _get_subscripts(source, model_name_pattern)
            # Not e.g. the whole `Union[Item, Page[Node]]`, which typing caches before Python 3.14
            if lenient_issubclass(generic := evaluate(subscript), BaseModel)
        ]

        def quote_generic(value: Any) -> Any:
            return next((quoted for generic, quoted in quoted_generics if generic is value), value)

        # A generic from an alias, e.g. `NodePage` in `Union[Item, NodePage, Node]`, isn't in the string, so it stays
        return _replace_in_evaluated_positions(resolved_value, quote_generic)

    resolved_annotation = _replace_in_evaluated_positions(annotation, resolve)
    if are_all_resolved:
        return resolved_annotation
    # E.g. the user rebuilt the model with `_types_namespace`, so only pydantic knew what the names refer to
    resolved_annotation = _get_annotation_with_metadata(field)
    if _contains_forward_refs(resolved_annotation):
        # The names are not defined yet
        return annotation
    return _replace_in_evaluated_positions(resolved_annotation, quote_model)


def _get_subscripts(annotation: str, name_pattern: re.Pattern[str]) -> list[str]:
    """Return the subscripts that have the name, e.g. `Union[Item, Page[Node]]` and `Page[Node]` for the former.

    Strings inside the annotation can be quoted annotations too, e.g. in `Union[Item, 'Page[Node]']`.
    """
    if not name_pattern.search(annotation):
        return []
    subscripts: list[str] = []
    try:
        # Within a tuple, because `*tuple[Item, ...]` is an annotation but not an expression
        tree = ast.parse(f"({annotation}\n,)", mode="eval")
    except (SyntaxError, ValueError):
        # E.g. the text of a `Literal`
        return []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and name_pattern.search(subscript := ast.unparse(node)):
            subscripts.append(subscript)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            subscripts.extend(_get_subscripts(node.value, name_pattern))
    return subscripts


def _contains_model(annotation: Any, model: type[BaseModel]) -> bool:
    """Whether the annotation refers to the model, including in the type args of generic models"""
    if annotation is model:
        return True
    if lenient_issubclass(annotation, BaseModel):
        generic_metadata = annotation.__pydantic_generic_metadata__
        args = (generic_metadata["origin"], *generic_metadata["args"])
    else:
        # E.g. the list of args in Callable[[Item], None]
        args = annotation if isinstance(annotation, list) else get_args(annotation)
    return any(_contains_model(arg, model) for arg in args)


def _rename_quoted_name(annotation: Any, name: str, new_name: str) -> Any:
    """Rename the quoted name of the model itself, which _resolve_quoted_names keeps, in the annotation"""
    return _replace_in_evaluated_positions(
        annotation,
        lambda value: ForwardRef(new_name) if value == name or value == ForwardRef(name) else value,
    )


def _get_model_field_names(
    model: type[BaseModel],
    fields: Union[dict[str, FieldInfo], None] = None,
    redefined_field_names: "collections.abc.Iterable[str]" = (),
) -> list[str]:
    fields = model.model_fields if fields is None else fields
    names = [name for name in _get_annotations_without_evaluating(model) if name in fields]
    return names + [name for name in redefined_field_names if name not in names]


def _get_rebuilt_model_fields(model: type[BaseModel]) -> Union[dict[str, FieldInfo], None]:
    """Return the fields that _rebuild_model would give the model without rebuilding it, if they can be resolved.

    model_rebuild first resolves the fields with the same pydantic function and namespaces. Unlike model_rebuild,
    it does not change the model, build its schema, or call its hooks.
    """
    if model.__pydantic_fields_complete__:
        return model.model_fields
    ns_resolver = _get_ns_resolver(model)
    typevars_map = get_model_typevars_map(model)
    config_wrapper = ConfigWrapper(model.model_config, check=False)
    # Pydantic evaluates the annotations of the fields in there
    rebuilt_fields = _evaluate_user_annotations(
        lambda: rebuild_model_fields(
            model, config_wrapper=config_wrapper, ns_resolver=ns_resolver, typevars_map=typevars_map
        )
    )
    if rebuilt_fields is _UNRESOLVED:
        # E.g. some names in the annotations are not defined yet
        return None
    # Pydantic >= 2.13 also returns the info about the extra fields
    return rebuilt_fields[0] if isinstance(rebuilt_fields, tuple) else rebuilt_fields


# The modules of the generics whose args are types that pydantic resolves, such as list, dict, Optional, or Callable
_TYPE_POSITION_GENERIC_MODULES = frozenset(
    {"builtins", "collections", "collections.abc", "types", "typing", "typing_extensions"}
)


def _is_type_position_in_generic(origin: Any, index: int) -> bool:
    """Whether the arg of the generic at the index is a type that pydantic resolves if it is a forward ref.

    Other generics, such as the ones with a custom __class_getitem__, may need the classes themselves.
    The args of Literal are values and the metadata of Annotated can be anything.
    """
    from typing_inspection.typing_objects import is_annotated, is_literal

    if is_annotated(origin):
        return index == 0
    if is_literal(origin):
        return False
    return getattr(origin, "__module__", None) in _TYPE_POSITION_GENERIC_MODULES


def _is_evaluated_position_in_generic(origin: Any, index: int) -> bool:
    """Whether typing evaluates the arg of the generic at the index if it is a string or a forward ref"""
    from typing_inspection.typing_objects import is_annotated, is_literal

    return not is_literal(origin) and (index == 0 or not is_annotated(origin))


def _rebuild_generic_alias(annotation: Any, new_args: tuple[Any, ...]) -> Any:
    """Rebuild a generic alias such as list[Item] or Optional[Item] with new args"""
    origin = get_origin(annotation)
    # A bare `typing.Callable` has nothing to version and cannot be rebuilt as `Callable[()]`
    if origin is collections.abc.Callable and not new_args:
        return annotation
    # The special forms that take a single arg (e.g. ClassVar, Final, TypeGuard, and Unpack) reject a tuple of it.
    # A single arg is also what the user's code passed to any other generic, e.g. `list[Item]`
    if len(new_args) == 1:
        return origin[new_args[0]]
    return origin[new_args]


def _copy_field_info(field_info: FieldInfo) -> FieldInfo:
    # The same as pydantic's FieldInfo._copy() (which does not exist in older versions of pydantic):
    # the mutable attributes must not be shared with the original either
    field_info_copy = copy.copy(field_info)
    for attr_name in ("metadata", "_attributes_set", "_qualifiers"):
        setattr(field_info_copy, attr_name, copy.copy(getattr(field_info, attr_name)))
    return field_info_copy


def _replace_forward_refs(annotation: Any, models_by_name: dict[str, type[BaseModel]]) -> Any:
    """Replace the forward refs to the models in the type positions of the annotation (see _CycleCopier)"""
    return _replace_in_type_positions(
        annotation,
        lambda value: models_by_name.get(value.__forward_arg__, value) if isinstance(value, ForwardRef) else value,
    )


def _replace_in_type_positions(annotation: Any, replace: Callable[[Any], Any]) -> Any:
    """Replace the values in the type positions of the annotation, keeping the annotation if nothing changes"""
    return _replace_in_positions(annotation, replace, _is_type_position_in_generic)


def _replace_in_evaluated_positions(annotation: Any, replace: Callable[[Any], Any]) -> Any:
    """Like _replace_in_type_positions but wherever typing evaluates strings and forward refs, in any generic"""
    return _replace_in_positions(annotation, replace, _is_evaluated_position_in_generic)


def _replace_in_positions(
    annotation: Any, replace: Callable[[Any], Any], is_replaced_position: Callable[[Any, int], bool]
) -> Any:
    replaced = replace(annotation)
    if replaced is not annotation:
        return replaced
    if isinstance(annotation, list):
        # E.g. the args of Callable[[Item], None]
        return [_replace_in_positions(arg, replace, is_replaced_position) for arg in annotation]
    if not isinstance(annotation, (*GenericAliasUnionArgs, UnionType)):
        return annotation
    origin = get_origin(annotation)
    args = get_args(annotation)
    new_args = tuple(
        _replace_in_positions(arg, replace, is_replaced_position) if is_replaced_position(origin, index) else arg
        for index, arg in enumerate(args)
    )
    if all(new_arg is arg for new_arg, arg in zip(new_args, args, strict=True)):
        return annotation
    if isinstance(annotation, UnionType):
        return typing.Union[new_args]
    return _rebuild_generic_alias(annotation, new_args)


def _get_typevar_fallbacks(param: typing.TypeVar) -> tuple[str, tuple[Any, ...]]:
    """Return what pydantic validates a TypeVar without an arg as: its default, constraints, or bound, if any"""
    default = getattr(param, "__default__", None)
    # typing.TypeVar has no defaults before Python 3.13
    if getattr(param, "has_default", lambda: default is not None)():
        return "default", (default,)
    if param.__constraints__:
        return "constraints", param.__constraints__
    return "bound", () if param.__bound__ is None else (param.__bound__,)


def _get_extra_fields_annotation(model: type[BaseModel]) -> Any:
    """Return the annotation of `__pydantic_extra__` that types the extra fields of the model, if any"""
    for cls in model.__mro__:
        if not lenient_issubclass(cls, BaseModel):
            continue
        annotation = _get_annotations_without_evaluating(cls).get("__pydantic_extra__")
        if annotation is not None:
            return _try_eval_type_for_discovery(annotation, _get_module_globals(cls))
    return None


def _get_module_globals(cls: type) -> dict[str, Any]:
    module = sys.modules.get(cls.__module__)
    return {} if module is None else vars(module)


_BUILTIN_TYPES_OF_RECURSIVE_TYPE_ALIASES: "tuple[Any, ...]" = (
    *(str, int, float, bool, bytes, None, type(None), Ellipsis),
    *(decimal.Decimal, datetime, date, time, timedelta, uuid.UUID),
)
_BUILTIN_GENERICS_OF_RECURSIVE_TYPE_ALIASES: "tuple[Any, ...]" = (
    *(list, dict, set, frozenset, tuple, typing.Union, types.UnionType),
)


def _contains_only_builtin_types(annotation: Any, *, visited_aliases: "set[int]", alias_name: str = "") -> bool:
    """Whether the annotation only contains builtin types and type aliases whose values only contain them too.

    This is an allow-list: everything else (e.g. classes, Annotated metadata, or forward refs to anything but the
    type alias that contains them) could refer to models or enums that the versions change.
    """
    from typing_inspection.typing_objects import is_any, is_literal, is_typealiastype

    if is_typealiastype(annotation):
        if id(annotation) in visited_aliases:
            return True
        visited_aliases.add(id(annotation))
        value = _evaluate_user_annotations(lambda: _get_type_alias_value(annotation))
        return value is not _UNRESOLVED and _contains_only_builtin_types(
            value, visited_aliases=visited_aliases, alias_name=annotation.__name__
        )
    if isinstance(annotation, (str, ForwardRef)):
        # Pydantic resolves the name of a type alias within its value to the type alias itself
        return (annotation if isinstance(annotation, str) else annotation.__forward_arg__) == alias_name
    if is_any(annotation) or _is_one_of(annotation, _BUILTIN_TYPES_OF_RECURSIVE_TYPE_ALIASES):
        return True
    origin = get_origin(annotation)
    args = get_args(annotation)
    if is_literal(origin):
        return all(type(arg) in (str, int, bool, bytes, type(None)) for arg in args)
    return _is_one_of(origin, _BUILTIN_GENERICS_OF_RECURSIVE_TYPE_ALIASES) and all(
        _contains_only_builtin_types(arg, visited_aliases=visited_aliases, alias_name=alias_name) for arg in args
    )


def _is_one_of(value: Any, members: "tuple[Any, ...]") -> bool:
    # By identity because the annotations can be anything, e.g. unhashable or with an __eq__ that raises
    return any(value is member for member in members)


class _TypeAliasRefersToItselfError(Exception):
    """Raised within the copy of a type alias that refers to itself, up to where we started copying it"""

    def __init__(self, alias: Any) -> None:
        super().__init__(alias)
        self.alias = alias


class _TypeAliasValue(NamedTuple):
    alias: Any
    args: tuple[Any, ...]
    value: Any


def _are_same_args(args: tuple[Any, ...], other_args: tuple[Any, ...]) -> bool:
    try:
        return bool(args == other_args)
    except Exception:  # noqa: BLE001  # pragma: no cover # E.g. Annotated metadata whose __eq__ raises
        return False


def _get_value_of_type_alias_with_args(annotation: Any) -> "Union[_TypeAliasValue, Any]":
    """Return the type alias and its value with the args of the annotation, or _UNRESOLVED if we cannot.

    E.g. `list[int]` for `Ints[int]` with `type Ints[T] = list[T]`, or for `Ints` with `type Ints = list[int]`.
    """
    from typing_inspection.typing_objects import is_typealiastype

    if is_typealiastype(annotation):
        alias, args = annotation, ()
    elif isinstance(annotation, GenericAliasUnionArgs) and is_typealiastype(get_origin(annotation)):
        alias, args = get_origin(annotation), get_args(annotation)
    else:
        return _UNRESOLVED
    try:
        args_by_param = dict(zip(alias.__type_params__, args, strict=True))
        value = _get_type_alias_value(alias)
        if isinstance(value, TypeVar):
            value = args_by_param[value]
        elif getattr(value, "__parameters__", ()):
            value = value[tuple(args_by_param[param] for param in value.__parameters__)]
    except (NameError, KeyError, TypeError, ValueError):
        # E.g. its value uses names that are not defined yet, or it has a TypeVarTuple that takes several args
        return _UNRESOLVED
    return _TypeAliasValue(alias, args, value)


def _get_annotation_with_metadata(field: FieldInfo) -> Any:
    return _AnnotatedAlias(field.annotation, tuple(field.metadata)) if field.metadata else field.annotation


def _eval_forward_refs(annotation: Any, model: type[BaseModel]) -> Any:
    """Resolve the forward refs in the annotation of a model the way pydantic does, keeping the unresolvable ones"""
    if not _contains_forward_refs(annotation):
        return annotation
    globalns, localns = _get_namespaces(model)
    evaluated_annotation = _evaluate_user_annotations(lambda: pydantic_try_eval_type(annotation, globalns, localns)[0])
    # The forward refs that are left make discovery keep the head args, like main
    return annotation if evaluated_annotation is _UNRESOLVED else evaluated_annotation


def _contains_forward_refs(annotation: Any) -> bool:
    """Whether the annotation has strings or forward refs where typing evaluates them as types.

    So the strings in the args of Literal and in the metadata of Annotated do not count.
    """
    if isinstance(annotation, str | ForwardRef):
        return True
    origin = get_origin(annotation)
    return any(
        _contains_forward_refs(arg)
        for index, arg in enumerate(get_args(annotation))
        if _is_evaluated_position_in_generic(origin, index)
    )


def _try_eval_type_for_discovery(value: Any, globals: dict[str, Any]) -> Any:
    """Like _try_eval_type but keeps the string if evaluating it fails in any way"""
    evaluated_value = _evaluate_user_annotations(lambda: _try_eval_type(value, globals))
    return value if evaluated_value is _UNRESOLVED else evaluated_value


def _try_eval_type(value: Any, globals: dict[str, Any]) -> Any:
    new_value, success = pydantic_try_eval_type(value, globals)
    if success:
        return new_value
    else:
        return value
