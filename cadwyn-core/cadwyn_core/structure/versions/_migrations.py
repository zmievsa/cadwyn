"""The loops that run data migrations, which routes and standalone use share.

Routes, `migrate_request()`, `migrate_response()`, and `migrate_response_body()` run the same migrations by schema
through these, so the migrations give the same body either way. Only routes run migrations by path.
"""

from collections.abc import (
    Callable,  # Needed by runtime annotation introspection.
    Iterable,  # Needed by runtime annotation introspection.
)
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    TypeAlias,
    Union,
)

from pydantic import BaseModel

from cadwyn_core.structure.common import VersionType
from cadwyn_core.structure.data import (
    RequestInfo,
    ResponseInfo,
    _AlterRequestByPathInstruction,
    _AlterResponseByPathInstruction,
    _BaseAlterResponseInstruction,
)

from ._aliases import _get_restorer_spec, _is_dumped_from_models
from ._changes import VersionChange  # Needed by runtime annotation introspection.
from ._migration_targets import (
    _get_schema_migrations,
    _no_union_member,
    _SchemaMigrationTarget,
)

if TYPE_CHECKING:
    from fastapi.routing import APIRoute

    from ._bundle import VersionBundle
else:
    from cadwyn_core._stand_ins import APIRoute  # noqa: TC001 # For runtime annotation introspection


# The request method and all the methods the route serves in the client's version.
_RouteMethod: TypeAlias = tuple[str, set[str]]


@dataclass(slots=True)
class _PathMigrations:
    # The methods in the version where the migrations were declared, before any further renames.
    methods: set[str]
    requests: list[_AlterRequestByPathInstruction] = field(default_factory=list)
    responses: list[_AlterResponseByPathInstruction] = field(default_factory=list)

    def matches(self, route_method: _RouteMethod, instruction_methods: set[str]) -> bool:
        method, client_methods = route_method
        if method in self.methods:
            return method in instruction_methods
        # had(methods=...) may have renamed a method while keeping others on the same route.
        # If the older version only added methods, keep the previous route-wide behavior for them.
        replaced = self.methods - client_methods
        return not replaced or not replaced.isdisjoint(instruction_methods)


def _path_migrations(route: "Union[APIRoute, None]") -> dict[type[VersionChange], _PathMigrations]:
    # Each generation owns its HEAD routes. Storing their ids on VersionChange would outlive the routes.
    return getattr(route, "_cadwyn_path_migrations", {})


# Version changes with the positions of their versions in `VersionBundle.versions`
_VersionedChanges: TypeAlias = tuple[tuple[int, type[VersionChange], Union[_PathMigrations, None]], ...]


def _get_changes_that_can_migrate_request(
    versions: "VersionBundle", body_target: "_SchemaMigrationTarget", head_route: "Union[APIRoute, None]"
) -> _VersionedChanges:
    """Return the version changes whose request migrations can run for the target or the route, the oldest first.

    Most version changes have none, so requests only go through these ones. Whether a migration of a union member runs
    depends on the request, so we keep the changes that have one for any member.
    """
    schemas = (*body_target.keys, *body_target.union_members)
    paths = _path_migrations(head_route)
    return tuple(
        (index, version_change, paths.get(version_change))
        for index, version in reversed(tuple(enumerate(versions.versions)))
        for version_change in version.changes
        if not version_change.alter_request_by_schema_instructions.keys().isdisjoint(schemas)
        or (version_change in paths and paths[version_change].requests)
    )


def _get_changes_that_can_migrate_response(
    versions: "VersionBundle", response_target: "_SchemaMigrationTarget", head_route: "Union[APIRoute, None]"
) -> _VersionedChanges:
    """Do what `_get_changes_that_can_migrate_request` does for response migrations, but the newest change is first"""
    schemas = (*response_target.keys, *response_target.union_members)
    paths = _path_migrations(head_route)
    return tuple(
        (index, version_change, paths.get(version_change))
        for index, version in enumerate(versions.versions)
        for version_change in version.changes
        if not version_change.alter_response_by_schema_instructions.keys().isdisjoint(schemas)
        or (version_change in paths and paths[version_change].responses)
    )


class _Uploads(Protocol):
    """The uploads that routes close after the response, which the migrations of forms can add"""

    def add(self, form: "Iterable[tuple[str, Any]]") -> None: ...


def _dump_request_body(body: BaseModel) -> dict[str, Any]:
    """Return the data that the client has sent for a model body, without the values of its computed fields.

    The head would take them as input: as extra keys, as a 500 for models that forbid extra keys, or as the values of
    the fields that they share a key with. Like FastAPI, the head computes them itself. We can't tell whether an
    override of `model_dump()` takes `exclude_computed_fields` (e.g. the one of SQLModel before 0.0.26 doesn't), so we
    dump such models as before.
    """
    if type(body).model_dump is BaseModel.model_dump:
        return body.model_dump(by_alias=True, exclude_unset=True, exclude_computed_fields=True)
    return body.model_dump(by_alias=True, exclude_unset=True)


def _run_request_migration(
    migration: Callable[[RequestInfo], None], request_info: RequestInfo, uploads: "Union[_Uploads, None]"
) -> None:
    try:
        migration(request_info)
    finally:
        # A later migration can replace or remove the uploads that this one has put into the form
        if uploads is not None and request_info._form is not None:
            uploads.add(request_info._form)


def _run_request_migrations(
    versions: "VersionBundle",
    request_info: RequestInfo,
    current_version: VersionType,
    body_target: "_SchemaMigrationTarget",
    get_body_union_member: "Callable[[], Union[type[BaseModel], None]]",
    route_method: Union[_RouteMethod, None],
    uploads: "Union[_Uploads, None]",
    changes: _VersionedChanges,
    to_version: Union[VersionType, None] = None,
) -> bool:
    """Run the request migrations from the request's version up to to_version or head, and return whether any has run.

    Routes and `migrate_request()` both migrate requests with it. Without a route, only migrations by schema run.
    The changes are those of `_get_changes_that_can_migrate_request` for the same target and route.
    """
    start = 0 if to_version is None else versions.version_values.index(to_version)
    end = versions.version_values.index(current_version)
    if start == end:
        return False
    has_run_migrations = False
    for index, version_change, paths in changes:
        if not start <= index < end:
            continue
        for instruction in _get_schema_migrations(
            version_change.alter_request_by_schema_instructions, body_target, get_body_union_member
        ):
            _run_request_migration(instruction, request_info, uploads)
            has_run_migrations = True
        if paths is not None and route_method is not None:
            for instruction in paths.requests:
                if paths.matches(route_method, instruction.methods):
                    _run_request_migration(instruction, request_info, uploads)
                    has_run_migrations = True
    return has_run_migrations


def _migrate_response(
    versions: "VersionBundle",
    response_info: ResponseInfo,
    current_version: VersionType,
    route_method: Union[_RouteMethod, None],
    response_target: "_SchemaMigrationTarget",
    changes: _VersionedChanges,
    get_response_union_member: "Union[Callable[[], Union[type[BaseModel], None]], None]" = None,
    from_version: Union[VersionType, None] = None,
) -> ResponseInfo:
    """Run the response migrations from from_version or head down to the response's version.

    The changes are those of `_get_changes_that_can_migrate_response` for the same target and route.
    """
    if get_response_union_member is None:
        get_response_union_member = _no_union_member
    start = 0 if from_version is None else versions.version_values.index(from_version)
    end = versions.version_values.index(current_version)
    if start == end:
        return response_info
    for index, version_change, paths in changes:
        if not start <= index < end:
            continue
        migrations_to_apply: list[_BaseAlterResponseInstruction] = list(
            _get_schema_migrations(
                version_change.alter_response_by_schema_instructions,
                # Route generation makes sure that the migrations of the members don't migrate HTTP errors
                response_target if response_info.status_code < 300 else response_target._replace(union_members=()),
                get_response_union_member,
            )
        )

        if paths is not None and route_method is not None:
            migrations_to_apply.extend(
                migration for migration in paths.responses if paths.matches(route_method, migration.methods)
            )

        for migration in migrations_to_apply:
            # Once a migration turns the response into an error, the older migrations that are written for its
            # successful body must not run on the error body, unless they migrate HTTP errors
            if response_info.status_code < 300 or migration.migrate_http_errors:
                migration(response_info)
    return response_info


def _prepare_response_content(
    res: Any,
    *,
    exclude_unset: bool,
    exclude_defaults: bool = False,
    exclude_none: bool = False,
) -> Any:
    """Serialize Pydantic models to dicts for response processing.

    It is much easier to alter dicts and lists than Pydantic models in request/response migrations
    """
    if isinstance(res, BaseModel):
        return res.model_dump(
            by_alias=True,
            exclude_unset=exclude_unset,
            exclude_defaults=exclude_defaults,
            exclude_none=exclude_none,
        )
    elif isinstance(res, list):
        # Skipping the call for plain values makes this much faster for large responses. We compare types with `is`
        # because classes of users can have metaclasses that break `==` and `hash()`
        return [
            item
            if item is None or (t := type(item)) is str or t is int or t is float or t is bool
            else _prepare_response_content(
                item,
                exclude_unset=exclude_unset,
                exclude_defaults=exclude_defaults,
                exclude_none=exclude_none,
            )
            for item in res
        ]
    elif isinstance(res, dict):
        return {
            k: v
            if v is None or (t := type(v)) is str or t is int or t is float or t is bool
            else _prepare_response_content(
                v,
                exclude_unset=exclude_unset,
                exclude_defaults=exclude_defaults,
                exclude_none=exclude_none,
            )
            for k, v in res.items()
        }
    return res


def _keep_restored_dumps_of_head_models(restored: Any, data: Any, head_response_model: object, content: Any) -> Any:
    """Return the migrated response data with its validation aliases restored, if it's the dump of head models.

    We only restore the dumps of the models of the head response model that the endpoint returned. FastAPI validates
    the dicts that the endpoint returns as they are, and the dump of another model can have the dumped keys of
    a response model with values that it doesn't accept.
    """
    if restored is data:
        return data
    head_spec = _get_restorer_spec(head_response_model)
    if head_spec is None or not _is_dumped_from_models(content, head_spec):
        return data
    return restored
