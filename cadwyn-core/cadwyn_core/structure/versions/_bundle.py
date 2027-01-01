import functools
import itertools
from collections.abc import (
    Callable,  # Needed by runtime annotation introspection.
    Iterator,
)
from contextvars import ContextVar
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Union,
)

from pydantic import BaseModel  # noqa: TC002 # Needed by runtime annotation introspection.
from pydantic.plugin._schema_validator import (
    PluggableSchemaValidator,  # noqa: TC002 # Needed by runtime annotation introspection.
)
from pydantic_core import SchemaValidator  # noqa: TC002 # Needed by runtime annotation introspection.

from cadwyn_core._utils import is_enum_looked_up_by_value
from cadwyn_core.exceptions import (
    CadwynError,
    CadwynStructureError,
)
from cadwyn_core.structure.common import VersionedModel, VersionType
from cadwyn_core.structure.data import ResponseInfo

from ._changes import HeadVersion, IdentifierPythonPath, Version, VersionChange, get_cls_pythonpath
from ._migration_targets import (
    _get_models_of_schema,
    _SchemaMigrationTarget,  # Needed by runtime annotation introspection.
)
from ._migrations import _migrate_response

if TYPE_CHECKING:
    from fastapi.routing import APIRoute

    from cadwyn_core._dump_validation import JsonEncoding
else:
    from cadwyn_core._stand_ins import APIRoute  # noqa: TC001 # For runtime annotation introspection


class VersionBundle:
    def __init__(
        self,
        latest_version_or_head_version: Union[Version, HeadVersion],
        /,
        *other_versions: Version,
        api_version_var: Union[ContextVar[Union[VersionType, None]], None] = None,
    ) -> None:
        super().__init__()

        if isinstance(latest_version_or_head_version, HeadVersion):
            self.head_version = latest_version_or_head_version
            self.versions = other_versions
        else:
            self.head_version = HeadVersion()
            self.versions = (latest_version_or_head_version, *other_versions)
        self.reversed_versions = tuple(reversed(self.versions))

        if api_version_var is None:
            api_version_var = ContextVar("cadwyn_api_version")

        self.version_values = tuple(version.value for version in self.versions)
        self.reversed_version_values = tuple(reversed(self.version_values))
        self.api_version_var = api_version_var
        self._all_versions = (self.head_version, *self.versions)
        self._version_changes_to_version_mapping = {
            version_change: version.value for version in self.versions for version_change in version.changes
        }
        self._version_values_set: set[str] = set()
        # The validators with which `migrate_request()` validates the dumps of models
        self._validators_of_dumps: dict[
            tuple[type[BaseModel], bool, JsonEncoding], Union[SchemaValidator, PluggableSchemaValidator]
        ] = {}
        version_changes: set[type[VersionChange]] = set()
        for version in self.versions:
            if version.value not in self._version_values_set:
                self._version_values_set.add(version.value)
            else:
                raise CadwynStructureError(
                    f"You tried to define two versions with the same value in the same "
                    f"{VersionBundle.__name__}: '{version.value}'.",
                )
            for version_change in version.changes:
                if version_change._bound_version_bundle is not None or version_change in version_changes:
                    raise CadwynStructureError(
                        f"You tried to bind version change '{version_change.__name__}' to two different versions. "
                        "It is prohibited.",
                    )
                version_changes.add(version_change)
        if not self.versions:
            raise CadwynStructureError("You must define at least one non-head version in a VersionBundle.")

        if self.versions[-1].changes:
            raise CadwynStructureError(
                f'The first version "{self.versions[-1].value}" cannot have any version changes. '
                "Version changes are defined to migrate to/from a previous version so you "
                "cannot define one for the very first version.",
            )
        # Only a valid bundle can bind its changes. Otherwise, no other bundle could use them after an error
        for version_change in version_changes:
            version_change._bound_version_bundle = self

    def __iter__(self) -> Iterator[Version]:
        yield from self.versions

    @functools.cached_property
    def versioned_schemas(self) -> dict[IdentifierPythonPath, type[VersionedModel]]:
        altered_schemas = {
            get_cls_pythonpath(instruction.schema): instruction.schema
            for version in self._all_versions
            for version_change in version.changes
            for instruction in list(version_change.alter_schema_instructions)
        }

        # Migrations for a union (e.g. `Union[A, B]`) are migrations for its members
        migrated_schemas = {
            get_cls_pythonpath(model): model
            for version in self._all_versions
            for version_change in version.changes
            for schema in list(version_change.alter_request_by_schema_instructions.keys())
            for model in _get_models_of_schema(schema)
        }

        return altered_schemas | migrated_schemas

    @functools.cached_property
    def _all_changes(self) -> tuple[type["VersionChange"], ...]:
        return tuple(version_change for version in self.versions for version_change in version.changes)

    @functools.cached_property
    def versioned_enums(self) -> dict[IdentifierPythonPath, type[Enum]]:
        return {
            get_cls_pythonpath(instruction.enum): instruction.enum
            for version in self._all_versions
            for version_change in version.changes
            for instruction in version_change.alter_enum_instructions
        }

    @functools.cached_property
    def _has_versioned_plain_enums(self) -> bool:
        """Whether a plain enum or flag has enum instructions, so that the head rejects the members of its copies.

        Pydantic looks up the members of `str`, `int`, and `float` enums by their values, so the head accepts
        the members of their copies.
        """
        return any(not is_enum_looked_up_by_value(enum) for enum in self.versioned_enums.values())

    def _is_version_applied(self, version: VersionType, api_version: VersionType) -> bool:
        """Whether a request with this api_version gets the behavior that the version of the bundle has introduced"""
        if api_version in self._version_values_set:
            return self.version_values.index(version) >= self.version_values.index(api_version)
        # E.g. a middleware can run before Cadwyn picks the closest older version. Only if the versions are sorted, as
        # dates are, a comparison can tell where a version that the bundle doesn't have belongs among them
        if any(newer < older for newer, older in itertools.pairwise(self.version_values)):
            raise CadwynError(
                f"Version '{api_version}' is not in the {VersionBundle.__name__}, and Cadwyn can't tell which versions "
                "are older than it, because the versions in the bundle are not sorted as strings."
            )
        return version <= api_version

    def _get_closest_lesser_version(self, version: VersionType):
        for defined_version in self.version_values:
            if defined_version <= version:
                return defined_version
        raise CadwynError("You tried to migrate to version that is earlier than the first version which is prohibited.")

    def _migrate_response(
        self,
        response_info: ResponseInfo,
        current_version: VersionType,
        head_route: "Union[APIRoute, None]",
        response_target: "_SchemaMigrationTarget",
        get_response_union_member: "Union[Callable[[], Union[type[BaseModel], None]], None]" = None,
    ) -> ResponseInfo:
        return _migrate_response(
            self,
            response_info,
            current_version,
            head_route,
            response_target,
            get_response_union_member,
        )
