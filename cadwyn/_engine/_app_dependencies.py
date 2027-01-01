"""The warning about dependencies of the app that can read other values from the body than the endpoints.

The dependencies of `Cadwyn(dependencies=[...])` run once. Unless `run_dependencies_only_once` is on, that's before the
request migrations, and they read what the client has sent with the types of the head, whatever its version is. The
endpoint gets the same body as the client's version reads it, after the migrations. So if a version reads a field from
another key, a client can pass a check in such a dependency with one value while the endpoint uses another one.
"""

import inspect
import warnings
from collections.abc import Iterable, Mapping, Sequence
from enum import Enum
from types import CodeType
from typing import Any, Literal, NamedTuple, Union, cast, get_args, get_origin

from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_validation_alias
from fastapi.routing import APIRoute
from pydantic import BaseModel, RootModel

from cadwyn_core._utils import UnionType, _callable_name, lenient_issubclass
from cadwyn_core.structure import VersionBundle
from cadwyn_core.structure.common import VersionType
from cadwyn_core.structure.versions import VersionChange
from cadwyn_core.structure.versions._core_schema import _get_dumped_key, _get_validation_paths

from ._body_types import _get_head_type, _get_members, _get_shape, _Keys, _resolve
from ._dependants import are_fields_embedded, iter_dependants
from ._dependency_bodies import BodyReader, _find_match, _get_body_readers
from ._routes import ComparisonWithHead, EngineSettings


class _Body(NamedTuple):
    """What a dependency of the app and a version of the route read from the same body"""

    readers: list[BodyReader]
    # E.g. `Order.account_id`
    changed_fields: list[str]
    # Everything that can stand for the fields that the dependency reads, e.g. their names and their keys
    keys: set[str]
    # The models and enums that the version of the route reads, whatever the dependency reads
    types: set[Any]
    # Whether the dependency gets it from the endpoint's param after the migrations, like all others that read it
    is_shared: bool


class AppDependencies:
    """Collects what the dependencies of the app can read differently than the endpoints, for a single warning"""

    def __init__(
        self,
        dependencies: Iterable[Dependant],
        versions: VersionBundle,
        comparisons: Mapping[VersionType, ComparisonWithHead],
        settings: EngineSettings,
    ) -> None:
        super().__init__()
        self._readers = [
            (_callable_name(cast("Any", dependant.call)), field)
            for dependency in dependencies
            for dependant in (*iter_dependants(dependency), dependency)
            for field in dependant.body_params
        ]
        self._versions = versions
        self._comparisons = comparisons
        self._settings = settings
        # The routes with each difference
        self._differences: dict[str, list[str]] = {}
        self._does_running_once_help = not settings.run_dependencies_only_once

    def compare_with_route(self, head_route: APIRoute, routes: Mapping[VersionType, APIRoute]) -> None:
        """Compare what they read with the route in every version that has it"""
        if not self._readers:
            return
        readers = {
            version: _get_body_readers(route.dependant, head_route.dependant) for version, route in routes.items()
        }
        route = f"{sorted(head_route.methods or ())} {head_route.path}"
        for name, field in self._readers:
            for difference in self._find_differences(field, head_route, readers):
                self._differences.setdefault(f"{name} reads {difference}", []).append(route)

    def warn(self) -> None:
        if not self._differences:
            return
        lines = [
            f"- {difference} ({route}{f' and {len(others)} more' if others else ''})"
            for difference, (route, *others) in self._differences.items()
        ]
        way_out = "Check the body in the endpoint or in `VersionedAPIRouter(dependencies=[...])` instead"
        if self._does_running_once_help:
            way_out += (
                ", or pass `run_dependencies_only_once=True` to `Cadwyn`, which is the default in Cadwyn 10, so that "
                "these dependencies get the migrated body too"
            )
        message = (
            "The dependencies in `Cadwyn(dependencies=[...])` can read other values from the request body than your "
            "endpoints, because they read it before the request migrations, with your latest models in every version:\n"
            + "\n".join(lines)
            + "\nIf they check these values, clients of older versions can pass the check with one value while the "
            f"endpoint uses another one. {way_out}. See "
            "https://docs.cadwyn.dev/concepts/version_changes/#dependencies-of-the-app"
        )
        warnings.warn(message, UserWarning, stacklevel=1)

    def _find_differences(
        self,
        field: ModelField,
        head_route: APIRoute,
        readers_of_versions: Mapping[VersionType, Sequence[BodyReader]],
    ) -> list[str]:
        # The newest version that has the difference
        versions_of_changed_fields: dict[str, VersionType] = {}
        changes_by_migrations: dict[str, None] = {}
        newer_changes: list[type[VersionChange]] = []
        for version in self._versions:
            body = self._compare_body(field, readers_of_versions.get(version.value, ()))
            migrations = [
                (change, migration)
                for change in newer_changes
                for migration in self._get_migrations(change, head_route, body.readers)
            ]
            newer_changes += version.changes
            # With `run_dependencies_only_once`, it waits for them then
            is_different = self._comparisons[version.value].is_param_different
            can_wait = (
                bool(migrations)
                or is_different(field.field_info.annotation)
                or (
                    body.is_shared
                    and any(
                        reader.is_of_endpoint and is_different(reader.field.field_info.annotation)
                        for reader in body.readers
                    )
                )
            )
            if can_wait and self._settings.run_dependencies_only_once:
                continue
            if body.changed_fields and not can_wait:
                self._does_running_once_help = False
            for name in body.changed_fields:
                versions_of_changed_fields.setdefault(name, version.value)
            for change, migration in migrations:
                if _can_change(migration, change, body):
                    name = f"{change.__name__}.{_callable_name(migration)}"
                    changes_by_migrations[f"the body, which {name} can change"] = None
        # The migrations are most likely about the changed fields
        return [
            f"{name}, which is different in {version}" for name, version in versions_of_changed_fields.items()
        ] or list(changes_by_migrations)

    def _compare_body(self, field: ModelField, readers: Sequence[BodyReader]) -> _Body:
        alias = get_validation_alias(field)
        fields_of_route = [reader.head_field for reader in readers]
        fields = [*(other for _, other in self._readers), *fields_of_route]
        # Then every param reads the value of its own key
        is_embedded = are_fields_embedded(fields)
        # FastAPI also embeds different form models, each of which reads what the client has sent
        is_shared = not is_embedded or not (
            are_fields_embedded(fields_of_route)
            or are_fields_embedded([other for other in fields if get_validation_alias(other) == alias])
        )
        body = _Body([], [], set(), set(), is_shared)
        for reader in readers:
            types = [param.field_info.annotation for param in (reader.head_field, reader.field)]
            body.types.update(_Comparison(*types, Any).types)
            if is_embedded and get_validation_alias(reader.field) != alias:
                continue
            comparison = _Comparison(*types, field.field_info.annotation)
            body.readers.append(reader)
            body.changed_fields.extend(comparison.changed_fields)
            body.keys.update(comparison.keys, [alias] if is_embedded else ())
        return body

    def _get_migrations(
        self, version_change: type[VersionChange], head_route: APIRoute, readers: Iterable[BodyReader]
    ) -> list[Any]:
        """Return the functions of the version change that migrate the requests with the body that the params read"""
        readers = list(readers)
        if not readers:
            return []
        instructions: list[Any] = list(version_change._route_to_request_migration_mapping.get(id(head_route), ()))
        by_schema = cast("Mapping[object, Any]", version_change.alter_request_by_schema_instructions)
        for reader in readers:
            if reader.is_of_endpoint or self._settings.migrate_bodies_of_dependencies_by_schema:
                match = _find_match(reader, version_change)
                instructions += [
                    instruction for schema in (match.schemas if match else ()) for instruction in by_schema[schema]
                ]
        return [instruction.transformer for instruction in instructions]


def _can_change(migration: Any, version_change: type[VersionChange], body: _Body) -> bool:
    """Whether the migration can change what the dependency reads, judging by the names and strings in its code"""
    words = _get_words(migration)
    if words is None:
        return True
    if words & {"headers", "cookies", "query_params"} and not words & {"body", "form", "_request"}:
        return False
    changed_types = {
        *(instruction.schema for instruction in version_change.alter_schema_instructions),
        *(instruction.enum for instruction in version_change.alter_enum_instructions),
    }
    # If the version change changes the schema of the body too, the migration is most likely only about that
    return not changed_types & body.types or bool(words & body.keys)


def _get_words(function: Any) -> Union[set[str], None]:
    code = getattr(inspect.unwrap(function), "__code__", None)
    if code is None:
        return None
    words: set[str] = set()
    to_visit: list[Any] = [code]
    while to_visit:
        value = to_visit.pop()
        if isinstance(value, CodeType):
            words.update(value.co_names)
            to_visit += value.co_consts
        elif isinstance(value, (tuple, frozenset)):
            to_visit += value
        elif isinstance(value, str):
            words.add(value)
    return words


class _Comparison:
    """Compares how the head and a version read the parts of the body that a dependency reads"""

    def __init__(self, head_type: object, version_type: object, type_of_dependency: object) -> None:
        super().__init__()
        self.changed_fields: dict[str, None] = {}
        self.keys: set[str] = set()
        # With the parents of the models, whose changes are changes of the models too
        self.types: set[Any] = set()
        # Cadwyn passes the models of a body that isn't a model itself on as objects, instead of their dumps
        self._reads_objects = not lenient_issubclass(_without_none(head_type), BaseModel)
        self._compared_models: set[tuple[object, object, object]] = set()
        # The other types around the current one. They can also refer to themselves, e.g. in type aliases
        self._outer_types: list[tuple[object, object, object]] = []
        if self._is_changed(head_type, version_type, type_of_dependency):
            self.changed_fields["the body"] = None

    def _is_changed(self, head_type: object, version_type: object, type_of_dependency: object) -> bool:
        """Return whether the types are different themselves. The fields in them are in `changed_fields`."""
        head_type, version_type, type_of_dependency = map(_without_none, (head_type, version_type, type_of_dependency))
        if lenient_issubclass(head_type, BaseModel):
            if _get_head_type(head_type) is not _get_head_type(version_type):
                return True
            self._compare_models(head_type, cast("type[BaseModel]", version_type), type_of_dependency)
            return False
        if lenient_issubclass(head_type, Enum):
            self.types.add(head_type)
            if _get_head_type(head_type) is not _get_head_type(version_type):
                return True
            # The dependency's own enum rejects the values that only the version knows
            return not lenient_issubclass(type_of_dependency, Enum) and _get_values(head_type) != _get_values(
                version_type
            )
        members, members_of_version, members_of_dependency = map(
            _get_types_in, (head_type, version_type, type_of_dependency)
        )
        if (
            not members
            or len(members) != len(members_of_version)
            or (get_origin(head_type) != get_origin(version_type) and not isinstance(head_type, UnionType))
        ):
            return _get_head_type(head_type) != _get_head_type(version_type)
        if len(members) != len(members_of_dependency):
            members_of_dependency = [Any] * len(members)
        types = (head_type, version_type, type_of_dependency)
        if types in self._outer_types:
            return False
        self._outer_types.append(types)
        changes = [
            self._is_changed(*inner_types)
            for inner_types in zip(members, members_of_version, members_of_dependency, strict=True)
        ]
        self._outer_types.pop()
        return any(changes)

    def _compare_models(
        self, head_model: type[BaseModel], version_model: type[BaseModel], type_of_dependency: object
    ) -> None:
        self.types.update(head_model.__mro__)
        # Other types, e.g. `dict[str, X]`, can't be a part of a loop on their own
        model_of_dependency = type_of_dependency if lenient_issubclass(type_of_dependency, BaseModel) else None
        if (head_model, version_model, model_of_dependency) in self._compared_models:
            return
        self._compared_models.add((head_model, version_model, model_of_dependency))
        if issubclass(head_model, RootModel) and lenient_issubclass(type_of_dependency, RootModel):
            type_of_dependency = type_of_dependency.model_fields["root"].annotation
        shape_of_dependency = _get_shape(type_of_dependency)
        for name, field in head_model.model_fields.items():
            paths = _get_validation_paths(head_model, name, field)
            keys = {str(path[0]) for path in paths}
            if issubclass(head_model, RootModel):
                types_of_dependency = [type_of_dependency]
            else:
                types_of_dependency = [
                    type_ for other in shape_of_dependency.fields for key, type_ in other.types.items() if key in keys
                ]
                if not types_of_dependency and not isinstance(shape_of_dependency.others, _Keys):
                    types_of_dependency = [shape_of_dependency.others]
            if not types_of_dependency:
                continue
            self.keys |= {*keys, name, _get_dumped_key(name, field)}
            same_fields = [
                other.annotation
                for other_name, other in version_model.model_fields.items()
                # The keys count in a dump, and the names in an object
                if (other_name == name or not self._reads_objects)
                and paths == _get_validation_paths(version_model, other_name, other)
                and _get_dumped_key(name, field) == _get_dumped_key(other_name, other)
            ]
            changes = [
                self._is_changed(field.annotation, same_field, type_)
                for same_field in same_fields[:1]
                for type_ in types_of_dependency
            ]
            if not changes or any(changes):
                self.changed_fields[f"{head_model.__name__}.{name}"] = None


def _without_none(type_: object) -> object:
    """Return `X` for `Optional[X]`, because a missing value is the same for all types"""
    type_ = _resolve(type_)
    members = _get_members(type_)
    return members[0] if len(members) == 1 else type_


def _get_types_in(type_: object) -> list[object]:
    """Return the members of a union, or the types of the items of a container"""
    if isinstance(type_, UnionType):
        return _get_members(type_)
    return [] if get_origin(type_) is Literal else list(get_args(type_))


def _get_values(enum: Any) -> dict[str, object]:
    return {name: member.value for name, member in enum.__members__.items()}
