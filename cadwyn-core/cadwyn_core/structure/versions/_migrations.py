"""The loops that run data migrations, which routes and standalone use share.

Routes, `migrate_request()`, `migrate_response()`, and `migrate_response_body()` run the same migrations by schema
through these, so the migrations give the same body either way. Only routes run migrations by path.
"""

import dataclasses
from collections.abc import (
    Callable,  # Needed by runtime annotation introspection.
    Iterable,  # Needed by runtime annotation introspection.
    Iterator,  # Needed by runtime annotation introspection.
    Mapping,  # Needed by runtime annotation introspection.
)
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    Union,
)

from pydantic import BaseModel

from cadwyn_core.structure.common import VersionType
from cadwyn_core.structure.data import (
    RequestInfo,
    ResponseInfo,
    _BaseAlterResponseInstruction,
)

from ._aliases import _get_restorer_spec, _is_dumped_from_models
from ._changes import VersionChange  # noqa: TC001 # Needed by runtime annotation introspection.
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


class _Uploads(Protocol):
    """The uploads that routes close after the response, which the migrations of forms can add"""

    def add(self, form: "Iterable[tuple[str, Any]]") -> None: ...


class _RequestTarget(Protocol):
    """What the schema migrations of a request are looked up by, which can differ between version changes."""

    @property
    def union_members(self) -> tuple[type[BaseModel], ...]: ...

    def can_have_migrations(
        self, version_change: "type[VersionChange]", instructions: "Mapping[Any, Any]", /
    ) -> bool: ...

    def of_change(
        self, version_change: "type[VersionChange]", request_info: "RequestInfo", /
    ) -> _SchemaMigrationTarget: ...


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
        if uploads is not None:
            uploads.add(_iter_form_items(request_info))


def _iter_form_items(request_info: RequestInfo) -> Iterator[tuple[str, Any]]:
    """Yield the items of the form, or the ones of the form model's dump, which migrations get as the body.

    Migrations can put uploads at any depth of the dump, e.g. into the data of a nested model or into its instance.
    """
    if request_info._form is not None:
        yield from request_info._form
    elif isinstance(request_info.body, dict | BaseModel):
        to_visit = list(dict(request_info.body).items())
        # The body can contain itself
        visited: set[int] = set()
        while to_visit:
            key, value = to_visit.pop()
            if isinstance(value, dict | BaseModel):
                nested = list(dict(value).values())
            elif isinstance(value, list | tuple | set | frozenset):
                nested = list(value)
            elif dataclasses.is_dataclass(value) and not isinstance(value, type):
                nested = [getattr(value, field.name, None) for field in dataclasses.fields(value)]
            else:
                yield key, value
                continue
            if id(value) not in visited:
                visited.add(id(value))
                to_visit.extend((key, item) for item in nested)


def _run_request_migrations(
    versions: "VersionBundle",
    request_info: RequestInfo,
    current_version: VersionType,
    body_target: "_RequestTarget",
    get_body_union_member: "Callable[[], Union[type[BaseModel], None]]",
    head_route: "Union[APIRoute, None]",
    uploads: "Union[_Uploads, None]",
    to_version: Union[VersionType, None] = None,
) -> bool:
    """Run the request migrations from the request's version up to to_version or head, and return whether any has run.

    Routes and `migrate_request()` both migrate requests with it. Without a route, only migrations by schema run.
    """
    start = versions.reversed_version_values.index(current_version)
    end = None if to_version is None else versions.reversed_version_values.index(to_version) + 1
    has_run_migrations = False
    for v in versions.reversed_versions[start + 1 : end]:
        for version_change in v.changes:
            for instruction in _get_schema_migrations(
                version_change.alter_request_by_schema_instructions,
                body_target.of_change(version_change, request_info),
                get_body_union_member,
            ):
                _run_request_migration(instruction, request_info, uploads)
                has_run_migrations = True
            if head_route is not None and id(head_route) in version_change._route_to_request_migration_mapping:
                for instruction in version_change._route_to_request_migration_mapping[id(head_route)]:
                    _run_request_migration(instruction, request_info, uploads)
                    has_run_migrations = True
    return has_run_migrations


def _has_newer_migrations(
    versions: "VersionBundle",
    version: VersionType,
    target: _RequestTarget,
    head_route: "Union[APIRoute, None]",
    kind: Literal["request", "response"],
) -> bool:
    """Whether newer versions than this one have migrations for the body, or for a member of its union"""
    return any(
        target.can_have_migrations(version_change, instructions) or id(head_route) in mapping
        for newer_version in versions.versions[: versions.version_values.index(version)]
        for version_change in newer_version.changes
        for instructions, mapping in [
            (version_change.alter_request_by_schema_instructions, version_change._route_to_request_migration_mapping)
            if kind == "request"
            else (
                version_change.alter_response_by_schema_instructions,
                version_change._route_to_response_migration_mapping,
            )
        ]
    )


def _may_migrate_http_exception(
    versions: "VersionBundle",
    status_code: int,
    current_version: VersionType,
    head_route: "APIRoute",
    response_target: "_SchemaMigrationTarget",
) -> bool:
    """Whether `_migrate_response` can run migrations for an `HTTPException` with this status code"""
    newer_versions = versions.versions[: versions.version_values.index(current_version)]
    if status_code < 300:
        return bool(newer_versions)
    return any(
        migration.migrate_http_errors
        for version in newer_versions
        for version_change in version.changes
        for migration in (
            *_get_schema_migrations(
                version_change.alter_response_by_schema_instructions,
                response_target._replace(union_members=()),
                _no_union_member,
            ),
            *version_change._route_to_response_migration_mapping.get(id(head_route), ()),
        )
    )


def _migrate_response(
    versions: "VersionBundle",
    response_info: ResponseInfo,
    current_version: VersionType,
    head_route: "Union[APIRoute, None]",
    response_target: "_SchemaMigrationTarget",
    get_response_union_member: "Union[Callable[[], Union[type[BaseModel], None]], None]" = None,
    from_version: Union[VersionType, None] = None,
) -> ResponseInfo:
    """Run the response migrations from from_version or head down to the response's version"""
    if get_response_union_member is None:
        get_response_union_member = _no_union_member
    head_route_id = id(head_route)
    start = 0 if from_version is None else versions.version_values.index(from_version)
    end = versions.version_values.index(current_version)
    for v in versions.versions[start:end]:
        for version_change in v.changes:
            migrations_to_apply: list[_BaseAlterResponseInstruction] = list(
                _get_schema_migrations(
                    version_change.alter_response_by_schema_instructions,
                    # Route generation makes sure that the migrations of the members don't migrate HTTP errors
                    response_target if response_info.status_code < 300 else response_target._replace(union_members=()),
                    get_response_union_member,
                )
            )

            if head_route_id in version_change._route_to_response_migration_mapping:
                migrations_to_apply.extend(version_change._route_to_response_migration_mapping[head_route_id])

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
        return [
            _prepare_response_content(
                item,
                exclude_unset=exclude_unset,
                exclude_defaults=exclude_defaults,
                exclude_none=exclude_none,
            )
            for item in res
        ]
    elif isinstance(res, dict):
        return {
            k: _prepare_response_content(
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
