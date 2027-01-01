"""Which body migrations get if a dependency of the route declares it too.

Migrations get the data of one param, and all params of HEAD read what they make of it. If the endpoint declares the
body, that's always its own param, so that nothing that a dependency declares can change what the endpoint gets.
Dependencies that declare other fields lose them, so we warn about it or refuse to start.

`migrate_bodies_of_dependencies_by_schema` also migrates the bodies that only dependencies declare, with the data of one
of them (`BodyTargets.body_reader`). Without it, migrations by path get them as the
client has sent them. With it, all migrations get what they would get if the endpoint declared the body, and the
migrations by schema run for it too. We find the latter for every version change separately, because
`endpoint(...).had(dependencies=[...])` can give the versions of a route different bodies.

Versions don't have their own copies of the outer dependencies, e.g. the ones of `Cadwyn(dependencies=[...])`. If only
they declare the body, clients of all versions send the head's one, so migrations by schema don't run for it.
"""

import dataclasses
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from types import NoneType
from typing import TYPE_CHECKING, Any, NamedTuple, Union, cast, get_args

from fastapi import Request, params
from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_parameterless_sub_dependant, get_validation_alias, request_body_to_args
from fastapi.routing import APIRoute
from pydantic import BaseModel

from cadwyn.exceptions import CadwynError, CadwynStructureError
from cadwyn.structure.versions._compat import _OMITTED_BODY
from cadwyn.structure.versions._forms import _body_is_in_kwargs
from cadwyn.structure.versions._request_body import _get_body, _get_strict_content_type
from cadwyn_core._utils import UnionType, _schema_name
from cadwyn_core.structure.data import RequestInfo
from cadwyn_core.structure.versions._migration_targets import (
    _get_schema_migration_target,
    _get_union_member_of_body,
    _resolve_type_aliases,
    _SchemaMigrationTarget,
)

from ._body_types import find_lost_fields, has_models, has_none_of, keeps_everything_of
from ._dependants import (
    are_fields_embedded,
    get_dependency_keys,
    get_parameterless_dependants,
    is_body_embedded,
    iter_dependants,
    merge_head_dependant,
)

if TYPE_CHECKING:
    from cadwyn_core.structure.versions import VersionChange


class BodyReader(NamedTuple):
    """A param that reads the body"""

    # With the types of the version
    field: ModelField
    # With the types of the head
    head_field: ModelField
    is_of_endpoint: bool
    # Whether a router that includes the route, e.g. the app, has added its dependency
    is_outer: bool = False
    # Whether the request's version has it. Otherwise, only a newer version that the request is migrated to has it
    is_of_version: bool = False

    @property
    def target(self) -> _SchemaMigrationTarget:
        return _get_schema_migration_target(self.head_field.field_info.annotation)

    @property
    def has_models(self) -> bool:
        return has_models(self.head_field.field_info.annotation)

    @property
    def type_without_none(self) -> object:
        type_ = _resolve_type_aliases(self.head_field.field_info.annotation)
        if not isinstance(type_, UnionType):
            return type_
        return Union[tuple(arg for arg in get_args(type_) if arg is not NoneType)]

    def decides_what_is_read_by(self, param: ModelField) -> bool:
        """Whether the param reads the same body, and fields of it that this one could have too"""
        # Otherwise, FastAPI has embedded both, because an outer dependency reads another body
        return param.name == self.field.name and not all(
            has_none_of(field.field_info.annotation, param.field_info.annotation)
            for field in (self.field, self.head_field)
        )

    def keeps_everything_of(self, other: "BodyReader") -> Union[bool, None]:
        """Whether the data of this param has everything that the other one reads, or None if we can't tell"""
        # The version can have other names of fields than an outer param, which has the types of the head
        types_of_head = self.head_field.field_info.annotation, other.head_field.field_info.annotation
        types = (
            types_of_head if other.is_outer else (self.field.field_info.annotation, other.field.field_info.annotation)
        )
        answer = keeps_everything_of(*types)
        if answer is not False:
            return answer
        # Migrations can make a field of what the version has instead, e.g. under its old name. So it's only certain
        # that a field gets lost if the head's types lose it too
        lost_fields, lost_fields_of_head = find_lost_fields(*types), find_lost_fields(*types_of_head)
        if lost_fields is None or lost_fields_of_head is None:
            return False if keeps_everything_of(*types_of_head) is False else None
        return None if lost_fields.isdisjoint(lost_fields_of_head) else False


class ValidBody(NamedTuple):
    """The body of a request, as a param validates it"""

    value: Any


async def validate_body(
    request: Request, route: APIRoute, field: ModelField, *, is_embedded: bool
) -> Union[ValidBody, None]:
    """Validate the body that FastAPI has already read once more, which gives us an object of our own"""
    body = await _get_body(request, route.body_field, strict_content_type=_get_strict_content_type(request))
    if body is None and not await request.body():  # JSON can be `null`
        body = _OMITTED_BODY
    values, errors = await request_body_to_args([field], body, embed_body_fields=is_embedded)
    return None if errors else ValidBody(values[field.name])


def _get_body_readers(
    version_dependant: Dependant, head_dependant: Dependant, alias: Union[str, None] = None
) -> list[BodyReader]:
    """Return the params of a version's route that read the body: the endpoint's first, then the dependencies' ones

    With an `alias`, the body is only what the request has under this key (see `get_alias_of_body`).
    """
    head_dependant = merge_head_dependant(version_dependant, head_dependant, has_head_only_dependencies=False)
    readers: list[BodyReader] = []
    for dependant, dependant_with_head_types in zip(
        (version_dependant, *iter_dependants(version_dependant)),
        (head_dependant, *iter_dependants(head_dependant)),
        strict=True,
    ):
        # FastAPI can't resolve some annotations that Cadwyn resolves for the version, e.g. strings in partials. Then
        # it doesn't know that the param reads the body, and the version's type has to do
        head_fields = {field.name: field for field in dependant_with_head_types.body_params}
        readers += [
            BodyReader(field, head_fields.get(field.name, field), dependant is version_dependant)
            for field in dependant.body_params
            if alias is None or get_validation_alias(field) == alias
        ]
    return readers


def _is_embedded(readers: Iterable[BodyReader]) -> bool:
    return are_fields_embedded([reader.head_field for reader in readers])


def _add_outer_dependencies(dependant: Dependant, outer_dependencies: Sequence[Dependant]) -> Dependant:
    return dataclasses.replace(dependant, dependencies=[*outer_dependencies, *dependant.dependencies])


def get_alias_of_body(
    dependant: Dependant, head_dependant: Dependant, outer_dependencies: Sequence[Dependant]
) -> Union[str, None]:
    """Return the key of the endpoint's body if only the outer dependencies make the client send it under a key.

    FastAPI looks all bodies up under their keys if the params have different names. If the route itself has several
    ones, migrations get all of them. The ones of the app or its routers aren't a part of the versioned route, so
    migrations get the endpoint's body as if it was the only one. But if the head's route has several ones itself,
    migrations have to be able to add them, so they get everything that the client has sent.
    """
    if len(dependant.body_params) != 1 or is_body_embedded(head_dependant):
        return None
    if _is_embedded(_get_body_readers(dependant, head_dependant)) or not _is_embedded(
        _get_body_readers(_add_outer_dependencies(dependant, outer_dependencies), head_dependant)
    ):
        return None
    return get_validation_alias(dependant.body_params[0])


def without_other_bodies(dependant: Dependant, alias: str) -> Dependant:
    """Return the tree without the params that read other bodies than the one under the key"""
    return dataclasses.replace(
        dependant,
        body_params=[field for field in dependant.body_params if get_validation_alias(field) == alias],
        dependencies=[without_other_bodies(sub_dependant, alias) for sub_dependant in dependant.dependencies],
    )


def get_body_schemas_of_dependencies(
    routes: "Iterable[tuple[APIRoute, APIRoute]]", app_dependencies: Sequence[params.Dependency]
) -> tuple[set[Any], set[Any]]:
    """Return what the migrations by schema of the routes, each of which has its head's route, can be looked up by.

    The second set has the schemas of the bodies that only the app's dependencies declare, so they have no migrations.
    """
    schemas: set[Any] = set()
    schemas_of_app: set[Any] = set()
    for route, head_route in routes:
        outer_dependencies = [
            get_parameterless_sub_dependant(depends=dependency, path=route.path_format)
            for dependency in app_dependencies
        ]
        alias = get_alias_of_body(route.dependant, head_route.dependant, outer_dependencies)
        readers = _get_body_readers(
            _add_outer_dependencies(route.dependant, outer_dependencies), head_route.dependant, alias
        )
        if not _is_embedded(readers):
            readers = _get_readers_with_migrations(readers)
            has_own_readers = bool(_get_body_readers(route.dependant, head_route.dependant))
            for reader in readers:
                (schemas if has_own_readers else schemas_of_app).update(reader.target.keys, reader.target.union_members)
    return schemas, schemas_of_app


def _get_readers_with_migrations(readers: list[BodyReader]) -> list[BodyReader]:
    """Return the params whose migrations by schema run: only the endpoint's one if it declares the body as a model.

    If it declares it e.g. as a `dict`, only the dependencies tell which model it is.
    """
    return [reader for reader in readers if reader.is_of_endpoint and reader.has_models] or readers


class _Match(NamedTuple):
    """The migrations by schema that a version change has for a param"""

    reader: BodyReader
    # Only the schemas that have migrations
    schemas: AbstractSet[object]
    migrations: AbstractSet[int]


def _find_match(reader: BodyReader, version_change: "type[VersionChange]") -> Union[_Match, None]:
    # The keys can also be unions and type aliases
    instructions = cast("Mapping[object, Sequence[object]]", version_change.alter_request_by_schema_instructions)
    target = reader.target
    # The migrations of the whole schema replace the ones of the union members
    schemas = [key for key in target.keys if key in instructions][:1] or [
        member for member in target.union_members if member in instructions
    ]
    if not schemas:
        return None
    return _Match(reader, set(schemas), {id(migration) for schema in schemas for migration in instructions[schema]})


def _find_reader_for_all(
    readers: Sequence[BodyReader], version_changes: "Sequence[type[VersionChange]]"
) -> Union[BodyReader, None]:
    """Return the param of a dependency whose data all of them can get, if the endpoint doesn't declare the body.

    There's none if they declare it as different models: the data of one model can lack fields of another one, or have
    other values for them.

    The outer dependencies, e.g. of the app, have the types of the head in every version, so they only count if there
    are no others. We prefer the params whose schema has migrations.
    """
    candidates = [reader for reader in readers if not reader.is_outer] or readers
    # A `dict` keeps everything, but converters have to get the values of a model if there's one
    candidates = [reader for reader in candidates if reader.has_models] or candidates
    reader = min(
        candidates,
        key=lambda reader: not any(_find_match(reader, version_change) for version_change in version_changes),
    )
    has_same_type = all(other.type_without_none == reader.type_without_none for other in candidates)
    return reader if has_same_type or not reader.has_models else None


def _describe_types(readers: Iterable[BodyReader]) -> str:
    return " and as ".join(sorted({_schema_name(reader.head_field.field_info.annotation) for reader in readers}))


class LostFields(NamedTuple):
    """The params that read what the data of another param's type keeps, which could be less than the client has sent"""

    source: BodyReader
    readers: list[BodyReader]

    @property
    def is_certain(self) -> bool:
        return any(self.source.keeps_everything_of(reader) is False for reader in self.readers)

    def only_of(self, is_affected: Callable[[BodyReader], bool]) -> Union["LostFields", None]:
        readers = list(filter(is_affected, self.readers))
        return LostFields(self.source, readers) if readers else None

    def validate(self) -> None:
        """Fail if dependencies that only run once would certainly lose fields"""
        if self.is_certain:
            lost_by = [reader for reader in self.readers if self.source.keeps_everything_of(reader) is False]
            source, others = _describe_types([self.source]), _describe_types(lost_by)
            raise CadwynStructureError(
                f"its dependencies declare the same body as {others}, which has fields that {source} of the endpoint "
                "doesn't have. The endpoint's type decides what request converters and dependencies get, so they would "
                f"lose these fields. Declare a type that has all of them in the endpoint too, e.g. {others}. If "
                f"request converters by schema migrate {source}, pass this type to them too, or instead of {source} if "
                "no other endpoint declares it."
            )

    def describe(self, route: str) -> str:
        verb, or_fails = ("loses", "") if self.is_certain else ("can lose", ", and can reject the values with a 500")
        return (
            f"Cadwyn {verb} fields of the request body of {route} without an error. Its params declare the body as "
            f"{_describe_types([self.source])} and as {_describe_types(self.readers)}, but the latter only get what "
            f"{_describe_types([self.source])} keeps of it{or_fails}. Declare the body as the same type in all of them."
        )


def warn_about_lost_fields(
    head_route: APIRoute,
    # A route has a handler in every version and in every router, but we only warn about it once
    warned_routes: set[int],
    lost_fields: Union[LostFields, None],
) -> None:
    if lost_fields is None or id(head_route) in warned_routes:
        return
    warned_routes.add(id(head_route))
    route = f"{sorted(head_route.methods or ())} {head_route.path}"
    warnings.warn(lost_fields.describe(route), UserWarning, stacklevel=1)


def is_body_dumped(dependant: Dependant, route: APIRoute, alias: Union[str, None]) -> bool:
    """Return whether the head gets the body as the endpoint's param validates it, not as the client sends it"""
    # `dependant` doesn't have what the routers that include the route give it
    if len(dependant.body_params) != 1 or route.body_field is None:
        return False
    return alias is not None or _body_is_in_kwargs(
        route, route.body_field.alias, embed_body_fields=route._embed_body_fields
    )


def find_fields_lost_in_second_run(
    dependant: Dependant,
    head_route: APIRoute,
    # The dependencies that the routers that include the route give it. The head's route doesn't have them
    outer_dependencies: Sequence[Dependant],
    alias: Union[str, None],
) -> Union[LostFields, None]:
    """Return what dependencies lose when they run for the version and then once more for the head.

    In the second run, they get what the body param of the endpoint keeps of the body.
    """
    # Most routes have no such dependencies, and what follows takes long
    if len(dependant.body_params) != 1 or not any(other.body_params for other in iter_dependants(dependant)):
        return None
    head_dependant = head_route.dependant
    if _is_embedded(_get_body_readers(_add_outer_dependencies(dependant, outer_dependencies), head_dependant, alias)):
        return None
    # The dependencies that only the version's route has don't have a second run
    head_keys = get_dependency_keys(get_parameterless_dependants(head_dependant))
    dependencies = [
        sub_dependant
        for sub_dependant in dependant.dependencies
        if sub_dependant.name is not None or get_dependency_keys([sub_dependant])[0] in head_keys
    ]
    source, *others = _get_body_readers(
        dataclasses.replace(dependant, dependencies=dependencies), head_dependant, alias
    )
    readers = [reader for reader in others if not source.keeps_everything_of(reader)]
    return LostFields(source, readers) if readers else None


class BodyTargets:
    """What the migrations by schema of the requests to a route are looked up by, for each version change"""

    def __init__(
        self,
        # It has everything that the routers that include it give it
        route: APIRoute,
        head_route: APIRoute,
        # The dependencies that these routers give it. They come first
        outer_dependencies: Sequence[Dependant],
        # The newer version changes, and the route in the version that each of them migrates requests from
        migrated_routes: "Iterable[tuple[type[VersionChange], APIRoute]]",
        # See `get_alias_of_body`
        alias: Union[str, None],
        *,
        embeds_head_body_fields: bool,
        migrates_bodies_of_dependencies: bool,
    ) -> None:
        super().__init__()
        self._head_route = head_route
        self._alias = alias
        ids_of_outer_fields = {
            id(field)
            for outer_dependency in outer_dependencies
            for dependant in (outer_dependency, *iter_dependants(outer_dependency))
            for field in dependant.body_params
        }
        self._readers = [
            reader._replace(is_of_version=True, is_outer=id(reader.field) in ids_of_outer_fields)
            for reader in _get_body_readers(route.dependant, head_route.dependant, alias)
        ]
        self._migrates_bodies_of_dependencies = migrates_bodies_of_dependencies
        migrated_routes = list(migrated_routes)
        # The dependency's param that decides what migrations get as the body. There's none if the endpoint's one does,
        # if FastAPI embeds the body, or if the params have different models
        self.body_reader: Union[BodyReader, None] = None
        # What the params lose, or could lose because we can't compare their types
        self.lost_fields: Union[LostFields, None] = None
        self._has_different_models = False
        # The params whose schema each version change has migrations for
        self._matched_readers: dict[type[VersionChange], BodyReader] = {}

        # If only outer dependencies read the body, the client has sent the head's one, even if the dependencies of a
        # newer version read it too
        is_body_of_head = bool(self._readers) and all(reader.is_outer for reader in self._readers)
        readers_of_routes: dict[int, list[BodyReader]] = {}
        for version_change, migrated_route in migrated_routes:
            if is_body_of_head or not version_change.alter_request_by_schema_instructions:
                continue
            readers = readers_of_routes.get(id(migrated_route))
            if readers is None:
                # The dependencies of the request's own version read the body too, even if newer versions lack them
                readers = readers_of_routes[id(migrated_route)] = [
                    *self._readers,
                    *_get_body_readers(
                        _add_outer_dependencies(migrated_route.dependant, outer_dependencies),
                        head_route.dependant,
                        alias,
                    ),
                ]
            # HEAD gets the body like the request's version reads it: whole, or embedded
            if not _is_embedded(self._readers or readers):
                self._add_target(version_change, readers)

        # If the head reads other bodies next to the outer ones, migrations have to make the whole body of the request
        has_other_bodies_in_head = is_body_of_head and embeds_head_body_fields
        if self._readers and not has_other_bodies_in_head and not _is_embedded(self._readers):
            self._find_body_reader([version_change for version_change, _ in migrated_routes])

    def _find_body_reader(self, version_changes: "Sequence[type[VersionChange]]") -> None:
        first_reader = self._readers[0]
        source: Union[BodyReader, None] = first_reader
        if not first_reader.is_of_endpoint:
            if not self._migrates_bodies_of_dependencies:
                return  # Converters by path get what the client has sent
            source = self.body_reader = _find_reader_for_all(self._readers, version_changes)
            self._has_different_models = source is None
        if source is not None:
            readers = [reader for reader in self._readers if not source.keeps_everything_of(reader)]
            self.lost_fields = LostFields(source, readers) if readers else None

    def _add_target(self, version_change: "type[VersionChange]", readers: list[BodyReader]) -> None:
        matches = [
            match
            for reader in _get_readers_with_migrations(readers)
            if (self._migrates_bodies_of_dependencies or reader.is_of_endpoint)
            and (match := _find_match(reader, version_change)) is not None
        ]
        if matches:
            self._validate_match(version_change, matches[0], matches)
            self._matched_readers[version_change] = matches[0].reader

    def _validate_match(self, version_change: "type[VersionChange]", match: _Match, matches: list[_Match]) -> None:
        name = _get_schema_names(match.schemas)
        if any(other.migrations != match.migrations for other in matches):
            names = sorted({_get_schema_names(other.schemas) for other in matches})
            raise CadwynStructureError(
                f"its params declare the same body as {' and as '.join(names)}, and {version_change.__name__} "
                "has different request converters by schema for them, so Cadwyn can't tell which ones to run. Declare "
                "the body as the same model everywhere."
            )
        if match.reader.is_of_endpoint:
            return
        if id(self._head_route) in version_change._route_to_request_migration_mapping:
            raise CadwynStructureError(
                f"{version_change.__name__} migrates the request twice: by path, and by the schema {name}, which "
                "a dependency declares. With `migrate_bodies_of_dependencies_by_schema=True`, the converter by "
                "schema also runs for the bodies that only dependencies declare. Remove the converter by path if it "
                "does the same. If it does something else, move it to a version change of its own."
            )

    @property
    def sources(self) -> list[BodyReader]:
        """The params that decide what all others read after the migrations"""
        if self.body_reader is not None:
            return [self.body_reader]
        if _is_embedded(self._readers):
            return []  # All of them get what the client has sent
        return [reader for reader in self._readers if reader.is_of_endpoint]

    @property
    def has_converters_of_dependencies(self) -> bool:
        """Whether any migrations run because of the bodies that dependencies declare"""
        return any(not reader.is_of_endpoint for reader in self._matched_readers.values())

    def validate_models(self) -> None:
        """Fail if converters by schema would get the body of dependencies that declare it as different models"""
        if self._has_different_models and self.has_converters_of_dependencies:
            raise CadwynStructureError(
                f"its dependencies declare the same body as {_describe_types(self._readers)}. Request converters by "
                "schema get the data of one of them, so the others could lose fields or get other values. Declare the "
                "body as the same model in all of them, or in the endpoint."
            )

    async def of_request(self, request: Request, route: APIRoute, body: Union[ValidBody, None]) -> "_TargetsOfRequest":
        """Return the targets for the request, whose body `body_reader` validates to `body`, or to None if it can't"""
        bodies: dict[int, Union[ValidBody, None]] = {}
        for reader in self._matched_readers.values():
            if reader.is_of_version and id(reader) not in bodies:
                bodies[id(reader)] = (
                    body
                    if reader is self.body_reader
                    else await validate_body(request, route, reader.field, is_embedded=self._alias is not None)
                )
        return _TargetsOfRequest(self._matched_readers, bodies)


class _TargetsOfRequest:
    # We find the members ourselves
    union_members: tuple[type[BaseModel], ...] = ()

    def __init__(
        self,
        matched_readers: "Mapping[type[VersionChange], BodyReader]",
        # What the params of the request's version have validated, by the ids of their readers
        validated_bodies: Mapping[int, Union[ValidBody, None]],
    ) -> None:
        super().__init__()
        self._matched_readers = matched_readers
        self._validated_bodies = validated_bodies

    def can_have_migrations(self, version_change: "type[VersionChange]", _instructions: object) -> bool:
        return version_change in self._matched_readers

    def of_change(self, version_change: "type[VersionChange]", request_info: RequestInfo) -> _SchemaMigrationTarget:
        reader = self._matched_readers.get(version_change)
        if reader is None:
            return _SchemaMigrationTarget()
        target = reader.target
        validated_body: Any = None
        if reader.is_of_version:
            body = self._validated_bodies[id(reader)]
            if body is None:
                # An override of the dependency has accepted a body that the dependency doesn't
                return _SchemaMigrationTarget()
            validated_body = body.value
        elif request_info.body is None:
            # The version has no such param, and no converter has made the body for the ones that do
            return _SchemaMigrationTarget()
        if any(key in version_change.alter_request_by_schema_instructions for key in target.keys):
            return target
        if not reader.is_of_version:
            validated_body = self._validate_body_of_converter(reader.field, request_info.body)
        member = _get_union_member_of_body(
            validated_body, target.union_members, reader.head_field.field_info.annotation
        )
        return _SchemaMigrationTarget() if member is None else _SchemaMigrationTarget((member,))

    @staticmethod
    def _validate_body_of_converter(field: ModelField, body: Any) -> Any:
        """Validate the body for a param that the request's version doesn't have, so converters must have made it"""
        value, errors = field.validate(body, loc=("body",))
        if errors:
            raise CadwynError(
                f"Cadwyn can't tell which member of {field.field_info.annotation!r} the body is that request "
                f"converters have made for a dependency that the request's version doesn't have: {errors}"
            )
        return value


def _get_schema_names(schemas: AbstractSet[object]) -> str:
    return " | ".join(sorted(map(_schema_name, schemas)))
