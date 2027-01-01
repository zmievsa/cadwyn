import socket
import struct
import sys
import threading
import uuid
from collections.abc import Sequence
from contextvars import ContextVar
from copy import deepcopy
from enum import Enum
from pathlib import Path
from typing import Any, Union

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pytest_fixture_classes import fixture_class
from typing_extensions import override

from cadwyn import Cadwyn, VersionBundle, VersionedAPIRouter
from cadwyn_core._utils import same_method_definition_as_in
from cadwyn_core.schema_generation import SchemaGenerator, generate_versioned_models
from cadwyn_core.schema_generation._annotation_evaluation import _get_model_annotations, _get_model_field_names
from cadwyn_core.schema_generation._annotation_transformer import _AnnotationTransformer, _ReferencedModelCollector
from cadwyn_core.schema_generation._common import _is_versionable_model, _unwrap_model
from cadwyn_core.schema_generation._fields import _extract_passed_field_attributes
from cadwyn_core.schema_generation._models import (
    _change_version_of_model_references,
    _get_head_model_references,
    _PydanticModelWrapper,
)
from cadwyn_core.schema_generation._references import _BareGenericCopier, _CycleCopier
from cadwyn_core.structure import Version, VersionChange
from cadwyn_core.structure.endpoints import AlterEndpointSubInstruction
from cadwyn_core.structure.enums import AlterEnumSubInstruction
from cadwyn_core.structure.schemas import AlterSchemaSubInstruction, SchemaHadInstruction
from cadwyn_core.structure.versions import HeadVersion

CURRENT_DIR = Path(__file__).parent
Undefined = object()

if sys.platform == "win32":  # pragma: no cover
    # Every request of a `TestClient` creates an event loop. On Windows, its socket pair takes a TCP port, which stays
    # reserved for a while after the loop closes. The tests send so many requests that they would run out of ports, and
    # `socket.socketpair()` then waits forever. Without lingering, the port is free again right away.
    _original_socketpair = socket.socketpair

    def _socketpair_that_frees_its_port(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        pair = _original_socketpair(*args, **kwargs)
        for end in pair:
            end.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        return pair

    vars(socket)["socketpair"] = _socketpair_that_frees_its_port

# The settings of `Cadwyn()` and `generate_versioned_routers()` that give the behavior of Cadwyn 9 and of Cadwyn 10
CADWYN_9_BEHAVIOR: dict[str, Any] = {}
CADWYN_10_BEHAVIOR: dict[str, Any] = {
    "serve_unchanged_routes_natively": True,
    "run_dependencies_only_once": True,
    "migrate_bodies_of_dependencies_by_schema": True,
    "run_background_tasks_of_latest_version_dependencies": True,
    "pass_on_fields_with_aliases": True,
    "decode_json_fields_once": True,
}
# Tests that use `behavior_settings`, directly or through the app fixtures, run with the behavior of Cadwyn 9. This is
# for the ones that describe what must be true with both behaviors.
in_both_behaviors = pytest.mark.parametrize(
    "behavior_settings",
    [pytest.param(CADWYN_9_BEHAVIOR, id="cadwyn_9"), pytest.param(CADWYN_10_BEHAVIOR, id="cadwyn_10")],
)


# The models whose copies are being generated on this thread, with what reference discovery found in them
_copying_state = threading.local()


def _get_models_being_copied() -> list[tuple[Any, list[Any]]]:
    if not hasattr(_copying_state, "models_being_copied"):
        _copying_state.models_being_copied = []
    return _copying_state.models_being_copied


@pytest.fixture(autouse=True)
def _check_that_reference_discovery_finds_every_model_that_copying_requests(monkeypatch: pytest.MonkeyPatch):
    """Check that copying a model only requests the models that reference discovery finds in it.

    Generic args are only versioned when reference discovery shows that copying them cannot recurse forever,
    which is only true if discovery finds a superset of the models that copying requests. So for every model
    copied in the test suite, we check every model that copying requests against what discovery found:
    the references that the generator cached and the references that discovery finds in the model right now.
    We check it on every request so that a missed reference fails the test before it can lead to infinite recursion.

    The models in reference cycles that do not need versioning are not copied at all, so we also check that
    copying them would only request the models that discovery found in them. Otherwise, they could refer to
    the head versions of the models that have instructions.
    """
    original_getitem = SchemaGenerator.__getitem__
    original_generate_model_copy = _PydanticModelWrapper.generate_model_copy

    def getitem(self: SchemaGenerator, model: Any, /) -> Any:
        models_being_copied = _get_models_being_copied()
        routes_being_versioned = getattr(_copying_state, "routes_being_versioned", [])
        if not models_being_copied and routes_being_versioned and _is_versionable_model(model):
            route, recorded_models = routes_being_versioned[-1]
            assert _unwrap_model(model) in recorded_models, f"Recording the route {route} missed {model}"
        if models_being_copied and _is_versionable_model(model):
            model_being_copied, discovered_references = models_being_copied[-1]
            for references in discovered_references:
                assert _unwrap_model(model) in references.models | references.arg_models | references.base_models, (
                    f"Reference discovery missed {model} in {model_being_copied}"
                )
        versioned_model = original_getitem(self, model)
        if versioned_model is model and _is_versionable_model(model) and issubclass(model, BaseModel):
            check_that_discovery_finds_every_model_that_copying_would_request(self, model)
        return versioned_model

    def generate_model_copy(
        self: _PydanticModelWrapper, generator: Union[SchemaGenerator, _CycleCopier, _BareGenericCopier]
    ) -> Any:
        schema_generator = generator.schema_generator
        discovered_references = [
            # The models with instructions are always discovered through their wrappers, the others are
            # discovered in place
            self.get_references(schema_generator.model_bundle.schemas)
            if self.cls in schema_generator._changed_models
            else _get_head_model_references(
                self.cls, schema_generator._reference_cycles.get_redefined_fields(self.cls)
            ),
            # The references that the generator caches for its decisions
            schema_generator._get_references(self.cls),
        ]
        if isinstance(generator, _BareGenericCopier):
            # The copies of generics used without type args resolve their quoted annotations, so discovery must too
            collector = _ReferencedModelCollector()
            versioned_parameters = generator.annotation_transformer.versioned_parameters
            collector.annotation_transformer.versioned_parameters = versioned_parameters
            self._change_version_of_references(collector, schema_generator.model_bundle.schemas)
            discovered_references = [collector.get_references()]
        # Discovery does not know the references of a model whose annotations refer to names that are not
        # defined yet so the generic args that lead to it are never versioned
        complete_references = [references for references in discovered_references if references.is_complete]
        _get_models_being_copied().append((self.cls, complete_references))
        try:
            return original_generate_model_copy(self, generator)
        finally:
            _get_models_being_copied().pop()

    monkeypatch.setattr(SchemaGenerator, "__getitem__", getitem)
    monkeypatch.setattr(_PydanticModelWrapper, "generate_model_copy", generate_model_copy)


@pytest.fixture(autouse=True)
def _check_that_recording_routes_finds_every_model_that_versioning_them_requests(monkeypatch: pytest.MonkeyPatch):
    """Route generation registers the models of the routes before versioning them (SchemaGenerator.add_route_models).

    The decisions about the models that refer to each other rely on these models so we check that versioning
    a route only requests the models that recording it found.
    """
    original_migrate_route_to_version = _AnnotationTransformer.migrate_route_to_version

    def migrate_route_to_version(self: _AnnotationTransformer, route: Any, **kwargs: Any) -> None:
        collector = _ReferencedModelCollector()
        collector.annotation_transformer.record_route(route)
        if not hasattr(_copying_state, "routes_being_versioned"):
            _copying_state.routes_being_versioned = []
        _copying_state.routes_being_versioned.append((route, collector.models))
        try:
            original_migrate_route_to_version(self, route, **kwargs)
        finally:
            _copying_state.routes_being_versioned.pop()

    monkeypatch.setattr(_AnnotationTransformer, "migrate_route_to_version", migrate_route_to_version)


@pytest.fixture(autouse=True)
def _check_that_copying_reference_cycles_follows_reference_discovery(monkeypatch: pytest.MonkeyPatch):
    """Check what copying the models in a reference cycle that needs versioning relies on.

    They are copied together, in an order that relies on discovery finding the models of the cycle that copying
    needs as classes rather than as forward refs, so we check every request of them against what discovery found.
    We also check that no forward ref to them is left once they are copied.
    """
    original_getitem = _CycleCopier.__getitem__
    original_change_version_of_base = _CycleCopier.change_version_of_base
    original_copy = _CycleCopier.copy

    def check_request(copier: _CycleCopier, model: Any, *, is_base: bool) -> None:
        if not (_is_versionable_model(model) and _unwrap_model(model) in copier._forward_refs):
            return
        model_being_copied, discovered_references = _get_models_being_copied()[-1]
        is_needed_as_class = is_base or copier.annotation_transformer.is_in_hard_position
        for references in discovered_references:
            if is_base:
                allowed_models = references.base_models
            elif is_needed_as_class:
                allowed_models = references.hard_models
            else:
                allowed_models = references.models
            assert _unwrap_model(model) in allowed_models, (
                f"Reference discovery missed {model} in {model_being_copied} (needed as a class: {is_needed_as_class})"
            )

    def getitem(self: _CycleCopier, model: Any, /) -> Any:
        check_request(self, model, is_base=False)
        return original_getitem(self, model)

    def change_version_of_base(self: _CycleCopier, base: Any) -> Any:
        check_request(self, base, is_base=True)
        return original_change_version_of_base(self, base)

    def copy(self: _CycleCopier, creation_order: list[Any]) -> Any:
        copies = original_copy(self, creation_order)
        names = {forward_ref.__forward_arg__ for forward_ref in self._forward_refs.values()}
        for model_copy in copies.values():
            assert model_copy.__pydantic_complete__
            check_that_no_forward_refs_are_left(model_copy.__annotations__, names)
            for field in model_copy.model_fields.values():
                check_that_no_forward_refs_are_left(
                    [field.annotation, field.default, field.default_factory, field.metadata], names
                )
        return copies

    monkeypatch.setattr(_CycleCopier, "__getitem__", getitem)
    monkeypatch.setattr(_CycleCopier, "change_version_of_base", change_version_of_base)
    monkeypatch.setattr(_CycleCopier, "copy", copy)


def check_that_no_forward_refs_are_left(value: Any, names: set[str]) -> None:
    """Check that the forward refs to the copies of a reference cycle are not left anywhere in the value"""
    representation = repr(value)
    assert not [name for name in names if name in representation], f"A forward ref to a copy was left in {value}"


def check_that_discovery_finds_every_model_that_copying_would_request(
    generator: SchemaGenerator, model: type[BaseModel]
) -> None:
    references = generator._get_references(model)
    # A collector that requests the models the same way as copying does instead of only recording them
    collector = _ReferencedModelCollector()
    collector.annotation_transformer = _AnnotationTransformer(collector)
    fields = model.model_fields
    redefined_fields = generator._reference_cycles.get_redefined_fields(model)
    _change_version_of_model_references(
        collector,
        model,
        {
            name: _extract_passed_field_attributes(fields[name])
            for name in _get_model_field_names(model, fields, redefined_fields)
        },
        _get_model_annotations(model, fields, redefined_fields),
    )
    requested_models = collector.models | collector.arg_models | collector.base_models
    discovered_models = references.models | references.arg_models | references.base_models
    assert requested_models <= discovered_models, (
        f"Reference discovery missed {requested_models - discovered_models} in {model}"
    )


@pytest.fixture
def api_version_var():
    api_version_var = ContextVar("api_version_var")
    api_version_var.set(None)
    return api_version_var


@pytest.fixture
def random_uuid():
    return uuid.uuid4()


class CadwynTestClient(TestClient):
    @same_method_definition_as_in(TestClient.__init__)
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.app: Cadwyn


class TestClientWithHardcodedAPIVersion(CadwynTestClient):
    def __init__(
        self,
        *args,
        api_version_var: Union[ContextVar, None] = None,
        api_version: Union[str, object, None] = Undefined,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.api_version_var = api_version_var
        self.api_version = api_version

    @override
    def request(self, *args, **kwargs):
        if self.api_version is not Undefined and self.api_version_var:
            self.api_version_var.set(self.api_version)
        return super().request(*args, **kwargs)


def client(
    router: APIRouter,
    api_version: Any = Undefined,
    api_version_var: Union[ContextVar[Union[str, None]], None] = None,
):
    app = FastAPI()
    app.include_router(router)

    return TestClientWithHardcodedAPIVersion(app, api_version=api_version, api_version_var=api_version_var)


@pytest.fixture
def router() -> VersionedAPIRouter:
    return VersionedAPIRouter()


@fixture_class(name="create_runtime_schemas")
class CreateRuntimeSchemas:
    def __call__(self, *version_changes: type[VersionChange]) -> dict[str, SchemaGenerator]:
        return generate_versioned_models(VersionBundle(*versions(*version_changes)))


@pytest.fixture
def behavior_settings() -> dict[str, Any]:
    """Return the arguments of `Cadwyn()` that choose the behavior"""
    return CADWYN_9_BEHAVIOR


@fixture_class(name="create_versioned_app")
class CreateVersionedApp:
    behavior_settings: dict[str, Any]
    api_version_var: ContextVar[Union[str, None]]
    router: VersionedAPIRouter

    def __call__(
        self,
        *version_changes: type[VersionChange],
        head_version_changes: Sequence[type[VersionChange]] = (),
        router: Union[VersionedAPIRouter, None] = None,
    ) -> Cadwyn:
        router = router or self.router
        app = Cadwyn(
            versions=VersionBundle(
                HeadVersion(*head_version_changes),
                *versions(*version_changes),
                api_version_var=self.api_version_var,
            ),
            **self.behavior_settings,
        )
        app.generate_and_include_versioned_routers(router)
        app._cadwyn_initialize()
        return app


def versions(*version_changes: type[VersionChange]) -> list[Version]:
    versions = [Version("2000-01-01")]
    for i, change in enumerate(version_changes):
        versions.append(Version(f"{2001 + i}-01-01", change))
    return list(reversed(versions))


@fixture_class(name="create_versioned_clients")
class CreateVersionedClients:
    create_versioned_app: CreateVersionedApp
    api_version_var: ContextVar[Union[str, None]]

    def __call__(
        self,
        *version_changes: type[VersionChange],
        head_version_changes: Sequence[type[VersionChange]] = (),
        router: Union[VersionedAPIRouter, None] = None,
    ) -> dict[str, CadwynTestClient]:
        app = self.create_versioned_app(*version_changes, head_version_changes=head_version_changes, router=router)
        return {
            version: CadwynTestClient(app, headers={app.router.api_version_parameter_name: version})
            for version in reversed(app.router.versioned_routers)
        }


def version_change(
    *instructions: Union[
        SchemaHadInstruction, AlterSchemaSubInstruction, AlterEndpointSubInstruction, AlterEnumSubInstruction
    ],
    **body_items: Any,
) -> type[VersionChange]:
    return type(VersionChange)(
        "MyVersionChange",
        (VersionChange,),
        {
            "description": "",
            "instructions_to_migrate_to_previous_version": instructions,
            **body_items,
        },
    )


def serialize_enum(enum: type[Enum]) -> dict[str, Any]:
    return {member.name: member.value for member in enum}


def assert_models_are_equal(model1: type[BaseModel], model2: type[BaseModel]):
    model1_schema = serialize_schema(model1.__pydantic_core_schema__)
    model2_schema = serialize_schema(model2.__pydantic_core_schema__)
    assert model1_schema == model2_schema


def serialize_schema(schema: Any):
    schema = deepcopy(schema)
    if "cls" in schema:
        schema_to_modify = schema
    else:
        schema_to_modify = schema["schema"]
    del schema_to_modify["cls"]
    if "model_name" in schema_to_modify["schema"]:
        del schema_to_modify["schema"]["model_name"]
    if "schema" in schema_to_modify["schema"]:
        del schema_to_modify["schema"]["schema"]["model_name"]
    del schema_to_modify["config"]["title"]
    return serialize_object(schema)


def serialize_object(obj: Any):
    if isinstance(obj, dict):
        obj.pop("schema_ref", None)
        obj.pop("ref", None)
        return {k: v.__name__ if callable(v) else serialize_object(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        modified_list = []
        for v in obj:
            if callable(v):
                v = v.__name__
            modified_list.append(serialize_object(v))
        return modified_list
    else:
        return obj
