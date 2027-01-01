"""The body params of the head that also find the fields under the keys that Cadwyn passes them on as"""

import copy
import dataclasses
import functools
import warnings
from collections.abc import Set as AbstractSet
from typing import Any, Union

from fastapi._compat import ModelField
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_validation_alias
from fastapi.routing import APIRoute

from cadwyn.structure.versions._body_inputs import get_models_with_client_data
from cadwyn.structure.versions._dependencies import _has_same_type
from cadwyn_core._dump_validation import (
    DumpValidation,
    JsonEncoding,
    describe_lost_fields,
    get_dump_validation,
    get_json_encoding,
)
from cadwyn_core.structure.versions._json import _get_route_json_values_plan

from ._dependants import iter_dependants


class FieldsOfDumps:
    """The body params of an app's head, for bodies that Cadwyn has dumped. All versions share them"""

    def __init__(self, *, pass_on_fields_with_aliases: bool, decode_json_fields_once: bool) -> None:
        super().__init__()
        self._decode_json_fields_once = decode_json_fields_once
        self._pass_on_fields_with_aliases = pass_on_fields_with_aliases
        # By the ids of the original param and of the one that has validated the dumped body. We keep both, so that no
        # other param gets their ids
        self._fields: dict[
            tuple[int, int, frozenset[Any], JsonEncoding], tuple[ModelField, DumpValidation, ModelField, ModelField]
        ] = {}
        # A route has a handler in every version and in every router, but we only warn about it once
        self._warned_routes: set[int] = set()

    def _get(
        self,
        field: ModelField,
        source: ModelField,
        models_with_client_data: frozenset[Any] = frozenset(),
        *,
        json_encoding: JsonEncoding,
    ) -> tuple[ModelField, DumpValidation]:
        key = id(field), id(source), models_with_client_data, json_encoding
        if key not in self._fields:
            is_same_type = source.field_info.annotation == field.field_info.annotation
            validation = get_dump_validation(
                field._type_adapter,
                None if is_same_type else source._type_adapter,
                pass_on_fields_with_aliases=self._pass_on_fields_with_aliases,
                models_with_client_data=models_with_client_data,
                json_encoding=json_encoding,
            )
            field_of_dump = field
            if validation.validator is not None:
                field_of_dump = copy.copy(field)
                field_of_dump._type_adapter = copy.copy(field._type_adapter)
                field_of_dump._type_adapter.validator = validation.validator
            self._fields[key] = field_of_dump, validation, field, source
        return self._fields[key][:2]

    def get_json_encoding(
        self,
        route: APIRoute,
        head_dependant: Dependant,
        *,
        embed_body_fields: bool,
        # See `_has_other_body_readers`
        readers_of_client_json: AbstractSet[int] = frozenset(),
    ) -> JsonEncoding:
        """Return whether Cadwyn encodes the `Json[...]` values of the dump for the head, which decodes them itself"""
        return get_json_encoding(
            functools.partial(
                _can_encode_json_values, route, head_dependant, embed_body_fields, readers_of_client_json
            ),
            [field._type_adapter.core_schema for field in (*head_dependant.body_params, *route.dependant.body_params)],
            decodes_once=self._decode_json_fields_once,
        )

    def warn_about_lost_fields(
        self,
        head_route: APIRoute,
        dependant: Dependant,
        # The param that has validated the dumped body, with the types of the head and of the version
        source: ModelField,
        source_of_version: ModelField,
        *,
        json_encoding: JsonEncoding,
    ) -> None:
        """Warn about the fields that the params in the tree can't get"""
        if id(head_route) in self._warned_routes:
            return
        fields = [
            field for sub_dependant in (dependant, *iter_dependants(dependant)) for field in sub_dependant.body_params
        ]
        models_with_client_data = get_models_with_client_data(
            source_of_version, fields, finds_dumped_keys=self._pass_on_fields_with_aliases
        )
        # With the setting, it makes no difference to the validators
        models_of_key = frozenset() if self._pass_on_fields_with_aliases else models_with_client_data
        warning = describe_lost_fields(
            [
                self._get(field, source, models_of_key, json_encoding=json_encoding)[1].with_fields_lost_in_objects(
                    models_with_client_data
                )
                for field in fields
            ],
            f"the request body of {sorted(head_route.methods or ())} {head_route.path}",
            "Cadwyn",
        )
        if warning is not None:
            self._warned_routes.add(id(head_route))
            warnings.warn(warning, UserWarning, stacklevel=1)

    def replace_in(
        self, dependant: Dependant, alias: Union[str, None], source: ModelField, *, json_encoding: JsonEncoding
    ) -> Dependant:
        """Return the tree whose params read the dump. With an alias, only the ones for the body under it do"""
        return dataclasses.replace(
            dependant,
            body_params=[
                self._get(field, source, json_encoding=json_encoding)[0]
                if alias is None or get_validation_alias(field) == alias
                else field
                for field in dependant.body_params
            ],
            dependencies=[
                self.replace_in(sub_dependant, alias, source, json_encoding=json_encoding)
                for sub_dependant in dependant.dependencies
            ],
        )


def _can_encode_json_values(
    route: APIRoute,
    head_dependant: Dependant,
    embed_body_fields: bool,
    readers_of_client_json: AbstractSet[int],
    decodes_once: bool,
) -> bool:
    plans = _get_route_json_values_plan(
        head_dependant,
        route,
        embed_body_fields=embed_body_fields,
        # If it needs the keys of the dump, the warning recommends `pass_on_fields_with_aliases`
        finds_dumped_keys=True,
        decodes_once=decodes_once,
    )
    return (
        plans is not None
        and plans.encodes_strings_of_models
        and (
            decodes_once
            or all(
                id(field.field_info) in readers_of_client_json or _has_same_type(field, head_dependant.body_params[0])
                for dependant in iter_dependants(head_dependant)
                for field in dependant.body_params
            )
        )
    )
