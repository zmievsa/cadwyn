"""The types in routes that Cadwyn doesn't version although they have models that a version changes"""

import dataclasses
import sys
from collections.abc import Iterable, Iterator
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, NamedTuple, get_args, get_origin

from fastapi.routing import APIRoute
from pydantic import BaseModel
from typing_extensions import is_typeddict
from typing_inspection.typing_objects import is_newtype, is_typealiastype

from cadwyn_core._utils import _get_type_alias_value, is_sqlalchemy_model, lenient_issubclass
from cadwyn_core.schema_generation._annotation_evaluation import (
    _get_annotations_without_evaluating,
    _try_eval_type_for_discovery,
)
from cadwyn_core.schema_generation._annotation_transformer import _ReferencedModelCollector

from ._dependants import iter_dependants

if TYPE_CHECKING:
    from cadwyn_core.schema_generation import SchemaGenerator


class UnversionedType(NamedTuple):
    """A type that has the latest version of models in it, although the version changes them"""

    type_: Any
    kind: str
    models: tuple[type[BaseModel | Enum], ...]
    route: APIRoute

    def describe(self, version: str) -> str:
        name, models = self.type_.__name__, " and ".join(model.__name__ for model in self.models)
        first_model = self.models[0].__name__
        if is_newtype(self.type_):
            way_out = f"Use {models} itself instead of {name}."
        elif self.kind == "NamedTuple":
            way_out = f"Use a tuple, e.g. tuple[{first_model}, int], or a Pydantic model instead of {name}."
        else:
            way_out = f"Make {name} a Pydantic model, or make it generic and use it as {name}[{first_model}]."
        return (
            f"{sorted(self.route.methods or ())} {self.route.path} uses the {self.kind} {name}, and version {version} "
            f"changes {models} in it. Cadwyn doesn't version the types in a {self.kind}, so the version uses the "
            f"latest {models} there. {way_out}"
        )


def find_unversioned_types(routes: Iterable[APIRoute], generator: "SchemaGenerator") -> Iterator[UnversionedType]:
    """Yield such types in what the routes of a version validate and serialize, each of them once"""
    if not generator._instructions_that_differ_from_head:
        return
    visited: set[Any] = set()
    for route in routes:
        annotations = [
            field.field_info.annotation
            for dependant in (route.dependant, *iter_dependants(route.dependant))
            for field in (
                *dependant.path_params,
                *dependant.query_params,
                *dependant.header_params,
                *dependant.cookie_params,
                *dependant.body_params,
            )
        ]
        for type_ in _iter_types([*annotations, route.response_model, route.stream_item_type], visited):
            kind = _get_kind(type_)
            if kind is None:
                continue
            collector = _ReferencedModelCollector(expands_type_aliases=True)
            collector.annotation_transformer.change_version_of_annotation(_get_types_in(type_))
            models = sorted(
                (
                    model
                    for model in collector.models | collector.arg_models
                    if generator.validates_models_that_differ_from_head([model])
                ),
                key=lambda model: model.__name__,
            )
            if models:
                yield UnversionedType(type_, kind, tuple(models), route)


def _iter_types(annotations: list[Any], visited: set[Any]) -> Iterator[Any]:
    """Yield the types within the annotations, and within the fields of these types, that we haven't visited yet"""
    while annotations:
        annotation = annotations.pop()
        try:
            if annotation in visited:
                continue
            visited.add(annotation)
        except TypeError:  # E.g. the metadata of `Annotated` can be unhashable
            pass
        yield annotation
        annotations += _get_types_in(annotation)


def _get_types_in(type_: Any) -> list[Any]:
    origin = get_origin(type_)
    if origin is Literal:
        return []
    if origin is Annotated:
        return [get_args(type_)[0]]
    if origin is not None:
        return [origin, *get_args(type_)]
    if is_typealiastype(type_):
        return [_get_type_alias_value(type_)]
    if is_newtype(type_):
        return [type_.__supertype__]
    if lenient_issubclass(type_, BaseModel):
        return [field.annotation for field in type_.model_fields.values()]
    if _get_kind(type_) is None:
        return []
    return [
        _try_eval_type_for_discovery(annotation, vars(sys.modules[cls.__module__]))
        for cls in type_.__mro__
        for annotation in _get_annotations_without_evaluating(cls).values()
        if get_origin(annotation) is not ClassVar
    ]


def _get_kind(type_: Any) -> str | None:
    """Return what kind of type it is if Cadwyn doesn't version it but Pydantic validates the types in it"""
    if is_newtype(type_):
        return "NewType"
    if is_typeddict(type_):
        return "TypedDict"
    if not isinstance(type_, type):
        return None
    is_named_tuple = issubclass(type_, tuple) and hasattr(type_, "_fields")
    if not is_named_tuple and (not dataclasses.is_dataclass(type_) or is_sqlalchemy_model(type_)):
        return None
    # A type with its own schema decides itself what's validated
    if hasattr(type_, "__get_pydantic_core_schema__"):
        return None
    return "NamedTuple" if is_named_tuple else "dataclass"
