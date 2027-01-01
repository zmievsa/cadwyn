"""The setting `decode_json_fields_once`, alone and with each other setting"""

import contextlib
import copy
import json
import pickle
import warnings
from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional, TypeVar, Union

import pytest
from fastapi import Body, Depends, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import AfterValidator, AliasChoices, BaseModel, ConfigDict, Field, Json, RootModel, create_model
from pydantic_core import core_schema
from typing_extensions import override

from cadwyn import (
    Cadwyn,
    RequestInfo,
    VersionBundle,
    VersionChange,
    VersionedAPIRouter,
    convert_request_to_next_version_for,
    generate_versioned_routers,
    migrate_request,
    schema,
)
from cadwyn_core.exceptions import CadwynHeadRequestValidationError
from tests.conftest import CADWYN_10_BEHAVIOR, version_change, versions

_PATH = "/test"
_OLD, _NEW = "2000-01-01", "2001-01-01"
_ONCE = {"decode_json_fields_once": True}
_SETTING_LINE = "Pass `decode_json_fields_once=True` to "

_Migration = Callable[[Any], Any]

with_each_other_setting = pytest.mark.parametrize(
    "settings",
    [
        pytest.param(_ONCE, id="alone"),
        *(pytest.param({**_ONCE, name: True}, id=name) for name in CADWYN_10_BEHAVIOR if name not in _ONCE),
        pytest.param(CADWYN_10_BEHAVIOR, id="all"),
    ],
)


def _change(*instructions: Any, migrate: _Migration = lambda body: body) -> type[VersionChange]:
    """Return a version change that always migrates the body, so that FastAPI doesn't serve the older version itself"""

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def migrate_body(request: RequestInfo):
        request.body = migrate(request.body)

    return version_change(*instructions, migrate_body=migrate_body)


def _create_app(router: VersionedAPIRouter, change: type[VersionChange], settings: dict[str, Any]) -> Cadwyn:
    app = Cadwyn(versions=VersionBundle(*versions(change)), **settings)
    app.generate_and_include_versioned_routers(router)
    # Some settings only warn when the app starts
    with TestClient(app):
        pass
    return app


def _post(app: FastAPI, body: Any, version: str = _OLD) -> int:
    return TestClient(app, headers={"x-api-version": version}).post(_PATH, json=body).status_code


def _get_warnings(
    router: VersionedAPIRouter, settings: dict[str, Any], change: Union[type[VersionChange], None] = None
) -> str:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _create_app(router, change or _change(), settings)
    return "\n".join(str(warning.message) for warning in caught)


@pytest.fixture
def bodies() -> list[Any]:
    """Return the bodies that the endpoint has got"""
    return []


@pytest.fixture
def add_route(router: VersionedAPIRouter, bodies: list[Any]) -> Callable[[Any], FastAPI]:
    def add_route(type_: Any) -> FastAPI:
        """Add an endpoint with such a body, and return a FastAPI app that has it too"""

        async def endpoint(body: type_):
            bodies.append(body)

        router.post(_PATH)(endpoint)
        app = FastAPI()
        app.post(_PATH)(endpoint)
        return app

    return add_route


class _Data(BaseModel):
    data: Json[Any]


class _Node(BaseModel):
    data: Json[Any] = None
    children: list["_Node"] = []


class _Parent(BaseModel):
    data: Json[Any] = None
    child: Optional["_Child"] = None


class _Child(BaseModel):
    data: Json[Any] = None
    parent: Optional[_Parent] = None


class _Reused(BaseModel):
    first: Optional[_Data] = None
    children: list["_Reused"] = []


class _DataNextToUnion(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    data: Json[Any]
    tag: Union[int, str]


class _Deferred(BaseModel):
    model_config = ConfigDict(defer_build=True)

    data: Json[Any]
    nested: Optional["_DeferredNode"] = None


class _DeferredNode(BaseModel):
    model_config = ConfigDict(defer_build=True)

    data: Json[Any]
    child: Optional["_DeferredNode"] = None


class _WithIgnoredSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=False, validate_by_alias=False)

    data: Json[Any]


class _Containers(BaseModel):
    in_list: list[Json[Any]]
    in_dict: dict[str, Json[Any]]
    optional: Optional[Json[Any]] = None
    text: Json[str] = ""
    choice: Json[Literal[1, "1"]] = 1
    type: Json[dict[str, Decimal]] = {}


_T = TypeVar("_T")
_DictOfLists = dict[str, list[_T]]


class _RootModel(RootModel[list[_Data]]):
    pass


def _with_field_named(name: str) -> Any:
    fields: dict[str, Any] = {name: (Json[Any], ...), "other": (str, "")}
    return create_model("_WithFieldName", nested=(create_model("_Nested", **fields), ...), **fields)


_BODIES = [
    # The core schemas of Pydantic have keys with these names
    *(
        pytest.param(
            _with_field_named(name),
            {name: '"1"', "other": "123", "nested": {name: '{"a": "1"}'}},
            id=f"field named {name}",
        )
        for name in ("type", "metadata", "default", "expected")
    ),
    pytest.param(
        _Node,
        {"data": '"1"', "children": [{"data": '"[2]"', "children": [{"data": "[3]"}, {}, {"data": '"4"'}]}]},
        id="model that refers to itself",
    ),
    pytest.param(
        _Parent,
        {"data": '"1"', "child": {"data": '"[2]"', "parent": {"data": "[3]", "child": {"data": '"4"'}}}},
        id="model that refers to itself through another one",
    ),
    pytest.param(
        _Reused,
        {"first": {"data": '"1"'}, "children": [{"first": {"data": "[2]"}}, {"first": {"data": '"[3]"'}}]},
        id="same model in a model that refers to itself",
    ),
    pytest.param(_DataNextToUnion, {"data": '" 1"', "tag": " a "}, id="union in a model that strips strings"),
    pytest.param(_DataNextToUnion, {"data": "[1]", "tag": "5"}, id="number in a union"),
    pytest.param(
        _Deferred,
        {"data": '"1"', "nested": {"data": '"[2]"', "child": {"data": "[3]"}}},
        id="models that are built later",
    ),
    pytest.param(_WithIgnoredSettings, {"data": '"1"'}, id="settings that Pydantic ignores"),
    pytest.param(
        _Containers,
        {
            "in_list": ['"1"', "1", '""', "null", '"é"', '"日"', '"123"'],
            "in_dict": {"type": '"true"', "": "true"},
            "optional": '"null"',
            "text": '"\\"1\\""',
            "choice": '"1"',
            "type": '{"a": "1.50"}',
        },
        id="containers",
    ),
    pytest.param(_Containers, {"in_list": [], "in_dict": {}, "optional": None, "choice": "1"}, id="empty containers"),
    pytest.param(_RootModel, [{"data": '"1"'}, {"data": "[1]"}], id="root model"),
    pytest.param(_Data, {"data": "null"}, id="null"),
]


# FastAPI only prevents this warning if Pydantic builds the model right away
@pytest.mark.filterwarnings("ignore:The 'alias' attribute with value 'body':UserWarning")
@with_each_other_setting
@pytest.mark.parametrize(
    ("type_", "body"),
    [
        *_BODIES,
        # Migrations get the models in these
        *(
            pytest.param(container[type_], wrap(body), id=f"{name} of {param.id}")
            for param in _BODIES
            for type_, body in [param.values]
            if type_ is not _RootModel
            for name, container, wrap in [
                ("list", list, lambda body: [body, body]),
                ("dict of lists", _DictOfLists, lambda body: {"type": [body]}),
            ]
        ),
        pytest.param(Optional[list[_Data]], [{"data": '"1"'}], id="optional list"),
    ],
)
@pytest.mark.parametrize("migrate", [lambda body: body, copy.deepcopy], ids=["same", "copy"])
def test__json_fields__with_the_setting__should_be_the_same_as_in_fastapi(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    type_: Any,
    body: Any,
    migrate: _Migration,
    settings: dict[str, Any],
):
    fastapi_app = add_route(type_)
    app = _create_app(router, _change(migrate=migrate), settings)

    assert [_post(fastapi_app, body), _post(app, body), _post(app, body, _NEW)] == [200, 200, 200]

    expected, *actual = bodies
    assert list(map(repr, actual)) == [repr(expected)] * 2
    assert actual == [expected] * 2


def _read_from(*keys: str, dumped_to: Union[str, None] = None, default: Any = None) -> Any:
    return Field(default=default, validation_alias=AliasChoices(*keys), serialization_alias=dumped_to)


class _ModelInJson(BaseModel):
    amount: Optional[Decimal] = _read_from("a", dumped_to="b")
    text: Optional[str] = Field(default=None, validation_alias="t")


class _WithAliases(BaseModel):
    data: Json[Any] = Field(validation_alias="in")
    model: Json[_ModelInJson] = _read_from("m", dumped_to="n")
    nested: Optional["_WithAliases"] = _read_from("nested", "x", dumped_to="y")


class _WithSharedKey(BaseModel):
    first: Json[Any] = _read_from("a", dumped_to="b")
    second: Json[Any] = _read_from("b", dumped_to="c")
    third: Any = _read_from("d", "b")


class _WithSharedKeyAndName(BaseModel):
    """`second` is read by its name too, which nothing but the first field is dumped to"""

    model_config = ConfigDict(populate_by_name=True)

    first: Json[Any] = _read_from("a", dumped_to="b")
    second: Json[Any] = _read_from("b", dumped_to="second")


@pytest.mark.parametrize(
    "settings", [{**_ONCE, "pass_on_fields_with_aliases": True}, CADWYN_10_BEHAVIOR], ids=["one_other", "all"]
)
@pytest.mark.parametrize(
    ("type_", "body"),
    [
        pytest.param(
            _WithAliases,
            {"in": '"1"', "m": '{"a": "5", "t": "6"}', "x": {"in": '"2"', "m": '{"a": 7}'}},
            id="aliases",
        ),
        pytest.param(_WithSharedKey, {"a": '"1"', "b": '"2"'}, id="shared key"),
        pytest.param(_WithSharedKey, {"a": '"1"', "d": "5"}, id="shared key that the client leaves out"),
        pytest.param(_WithSharedKey, {"b": "[1]"}, id="only the shared key"),
        pytest.param(_WithSharedKeyAndName, {"a": '"1"', "second": '"2"'}, id="shared key and name"),
    ],
)
def test__json_fields_with_aliases__with_both_settings__should_be_the_same_as_in_fastapi(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    type_: Any,
    body: Any,
    settings: dict[str, Any],
):
    fastapi_app = add_route(type_)
    app = _create_app(router, _change(), settings)

    assert [_post(fastapi_app, body), _post(app, body), _post(app, body, _NEW)] == [200, 200, 200]
    expected, *actual = bodies
    assert actual == [expected] * 2


##############
# Migrations
##############


class _Fields(BaseModel):
    data: Json[Any]
    other: Json[Any] = None
    text: Json[str] = ""
    plain: Any = None


def _rename_old_to(name: str) -> _Migration:
    return lambda body: {(name if key == "old" else key): value for key, value in body.items()}


def _swap(body: Any) -> Any:
    return {**body, "data": body["other"], "other": body["data"]}


def _put_data_everywhere(body: Any) -> Any:
    data = body["data"]
    values = [data, copy.copy(data)]
    return {**body, "data": copy.copy(data), "plain": [values, values, {"a": data}]}


def _encode(*keys: str) -> _Migration:
    return lambda body: {**body, **{key: json.dumps(body[key]) for key in keys}}


def _set(**values: Any) -> _Migration:
    return lambda body: {**body, **values}


@with_each_other_setting
@pytest.mark.parametrize(
    ("instructions", "migrate", "body", "expected"),
    [
        pytest.param(
            [schema(_Fields).field("plain").had(name="old")],
            _rename_old_to("plain"),
            {"data": '"1"', "old": [1]},
            {"data": "1", "plain": [1]},
            id="another renamed field",
        ),
        pytest.param(
            [schema(_Fields).field("data").had(name="old")],
            _rename_old_to("data"),
            {"old": '"1"', "other": '"123"'},
            {"data": "1", "other": "123"},
            id="renamed field",
        ),
        pytest.param(
            [schema(_Fields).field("data").had(name="old")],
            _rename_old_to("data"),
            {"old": '"123"', "other": "[1]"},
            {"data": "123", "other": [1]},
            id="renamed field with a longer string",
        ),
        pytest.param([], _swap, {"data": '"1"', "other": '"123"'}, {"data": "123", "other": "1"}, id="swapped fields"),
        # A migration that encodes the values can't stop working
        pytest.param(
            [], _encode("data", "other"), {"data": '"1"', "other": "[1]"}, {"data": "1", "other": [1]}, id="encodes all"
        ),
        pytest.param(
            [], _encode("other"), {"data": '"1"', "other": '"2"'}, {"data": "1", "other": "2"}, id="encodes one"
        ),
        # An endpoint must get exact strings, wherever a migration puts them
        # Python always shares the empty string, so nothing can copy it
        *(
            pytest.param(
                [],
                _put_data_everywhere,
                {"data": json.dumps(value)},
                {"data": value, "plain": [[value, value], [value, value], {"a": value}]},
                id=f"{value!r} in another field too",
            )
            for value in ("", "1")
        ),
        pytest.param([], _set(data=None, other=[1]), {"data": '"1"'}, {"data": None, "other": [1]}, id="sets values"),
        pytest.param([], _set(data='"5"'), {"data": "1", "text": '"1"'}, {"data": "5", "text": "1"}, id="sets JSON"),
        # Cadwyn can't tell it from JSON
        pytest.param([], _set(data="5"), {"data": '"1"', "text": '"1"'}, {"data": 5, "text": "1"}, id="sets string"),
    ],
)
def test__json_fields__with_migration__should_get_what_the_client_has_sent(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    instructions: list[Any],
    migrate: _Migration,
    body: Any,
    expected: Any,
    settings: dict[str, Any],
):
    add_route(_Fields)
    app = _create_app(router, _change(*instructions, migrate=migrate), settings)

    assert _post(app, body) == 200
    [actual] = bodies
    dump = actual.model_dump(exclude_unset=True)
    assert dump == expected
    # Cadwyn marks the strings that it can't copy, but only for the migrations. `pickle` keeps the types of the strings
    assert b"_MarkedJsonString" not in pickle.dumps(dump)


###################################################
# Lists and dicts of models, which stay objects
###################################################


class _Item(BaseModel):
    """The older version has another name for `plain`, so Cadwyn can't pass on what the client has sent instead"""

    plain: Any = None
    data: Json[Any] = None
    text: Json[str] = "5"
    # Defaults aren't validated
    number: Json[int] = None  # ty: ignore[invalid-assignment]
    tags: Json[list[str]] = []
    model: Json["_ItemInJson"] = None  # ty: ignore[invalid-assignment]
    models: Json[dict[str, list["_ItemInJson"]]] = None  # ty: ignore[invalid-assignment]
    child: Optional["_Item"] = None

    @override
    def __copy__(self) -> Any:
        raise NotImplementedError


class _ItemInJson(BaseModel):
    amount: Decimal = Decimal(1)


_PLAIN_ITEM = {"old": "123", "data": '"123"', "tags": '["1"]', "model": '{"amount": "1.50"}', "child": {"data": '"1"'}}
_OTHER_ITEM = {"data": "[1]", "text": '"[1]"', "models": '{"a": [{"amount": 2}, {}]}'}


def _to_item(item: Any) -> Any:
    """Do what the setting must do: give the endpoint the item that the client has sent, with the new name of a field"""
    return _Item.model_validate(_rename_old_to("plain")(item))


def _rename_attribute(items: list[Any]) -> list[Any]:
    # A migration can't set `plain` on the older model
    return [{"plain": item.old, **_dump_item(item)} for item in items]


def _dump_item(item: Any) -> dict[str, Any]:
    return item.model_dump(by_alias=True, exclude_unset=True, exclude={"old"})


def _set_attribute(name: str, value: Any) -> _Migration:
    def set_attribute(items: list[Any]) -> list[Any]:
        for item in items:
            setattr(item, name, value)
        return items

    return set_attribute


def _delete_data(items: list[Any]) -> list[Any]:
    for item in items:
        del item.data
    return items


@with_each_other_setting
@pytest.mark.parametrize(
    ("body", "migrate", "expected"),
    [
        pytest.param(
            [_PLAIN_ITEM, _OTHER_ITEM, {}],
            lambda items: items,
            [{**_PLAIN_ITEM, "old": None}, _OTHER_ITEM, {}],
            id="no changes",
        ),
        pytest.param([_PLAIN_ITEM, {}], _rename_attribute, [_PLAIN_ITEM, {}], id="replaces models with data"),
        pytest.param(
            [{"data": "null"}, {"data": '"1"'}],
            _set_attribute("data", "2"),
            [{"data": "2"}, {"data": "2"}],
            id="sets a string that could be JSON",
        ),
        pytest.param(
            [{"text": '"1"', "data": '"2"'}],
            _set_attribute("data", "[1]"),
            [{"text": '"1"', "data": "[1]"}],
            id="sets JSON next to strings",
        ),
        pytest.param([{"data": '"1"'}], _set_attribute("data", [1]), [{"data": "[1]"}], id="sets value"),
        pytest.param([{"number": "1"}], _set_attribute("number", None), [{}], id="sets invalid default"),
        pytest.param([{"data": '"1"', "text": '"2"'}], _delete_data, [{"text": '"2"'}], id="deletes attribute"),
        # The endpoint gets the models of the latest version as they are
        pytest.param(
            [{"data": '"123"'}, {"data": '"1"'}],
            lambda items: [_Item(data='"123"', child=_Item(text='"1"')), items[1]],
            [{"data": '"123"', "child": {"text": '"1"'}}, {"data": '"1"'}],
            id="uses models of the latest version",
        ),
        pytest.param([{"data": '"1"'}], lambda items: [items[0]] * 2, [{"data": '"1"'}] * 2, id="repeats a model"),
    ],
)
def test__json_fields_in_list_of_models__version_changes_other_field__should_get_what_the_client_has_sent(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    body: Any,
    migrate: _Migration,
    expected: Any,
    settings: dict[str, Any],
):
    add_route(list[_Item])
    app = _create_app(router, _change(schema(_Item).field("plain").had(name="old"), migrate=migrate), settings)

    assert _post(app, body) == 200
    [actual] = bodies
    assert actual == [_to_item(item) for item in expected]
    assert b"_MarkedJsonString" not in pickle.dumps(actual)


@with_each_other_setting
def test__json_fields_in_list_of_models__version_has_other_defaults__should_get_defaults_of_version(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], bodies: list[Any], settings: dict[str, Any]
):
    add_route(list[_Item])
    change = _change(
        schema(_Item).field("text").had(default="123"),
        schema(_Item).field("tags").had(default=["old"]),
        schema(_Item).field("child").had(default=_Item(data='"1"')),
    )
    app = _create_app(router, change, settings)

    assert _post(app, [{"data": '"1"'}, {"text": '"1"', "child": {}}]) == 200
    [[first, second]] = bodies
    assert [first.data, first.text, first.tags, first.child.data] == ["1", "123", ["old"], "1"]
    assert [second.text, second.tags, second.child.text] == ["1", ["old"], "123"]


@with_each_other_setting
def test__json_field_in_list_of_models__version_has_default_that_is_no_json__should_fail(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], settings: dict[str, Any]
):
    """The head would get another default than the version has"""
    add_route(list[_Item])
    app = _create_app(router, _change(schema(_Item).field("tags").had(default=None)), settings)

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        _post(app, [{"data": "[1]"}])
    assert [error["loc"] for error in exc_info.value.errors] == [("body", 0, "tags")]


@with_each_other_setting
def test__json_field_in_list_of_models__migration_sets_invalid_value__should_fail(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], settings: dict[str, Any]
):
    add_route(list[_Item])
    change = _change(schema(_Item).field("plain").had(name="old"), migrate=_set_attribute("tags", None))
    app = _create_app(router, change, settings)

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        _post(app, [{"tags": '["1"]'}])
    assert ("body", 0, "tags") in [error["loc"] for error in exc_info.value.errors]


def test__json_field_in_list_of_models__dependency_override_makes_value_invalid__should_fail(
    router: VersionedAPIRouter,
):
    """Cadwyn builds the overrides after it has checked the body, so their schema hooks can still change it"""
    migrated_bodies: list[Any] = []

    class IntThatChangesTheBody(int):
        @classmethod
        def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> core_schema.CoreSchema:
            for body in migrated_bodies:
                body[0].tags = None
            return core_schema.int_schema()

    def limit() -> None:
        raise NotImplementedError("The override replaces it")

    def limit_override(value: IntThatChangesTheBody = IntThatChangesTheBody(0)) -> None:
        pass

    def remember_body(items: list[Any]) -> list[Any]:
        migrated_bodies.append(items)
        return items

    @router.post(_PATH, dependencies=[Depends(limit)])
    async def endpoint(body: list[_Item]):
        raise NotImplementedError("The body is invalid")

    change = _change(schema(_Item).field("plain").had(name="old"), migrate=remember_body)
    app = _create_app(router, change, _ONCE)
    app.dependency_overrides[limit] = limit_override

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        _post(app, [{"tags": '["1"]'}])
    assert ("body", 0, "tags") in [error["loc"] for error in exc_info.value.errors]


class _ItemWithAliases(BaseModel):
    data: Json[Any] = Field(validation_alias="in")
    other: Json[int] = Field(default=None, alias="o")  # ty: ignore[invalid-assignment]
    plain: Any = None


class _ItemWithDumpedKey(BaseModel):
    data: Json[Any] = Field(validation_alias="in")
    other: Json[int] = Field(default=None, validation_alias="o", serialization_alias="p")  # ty: ignore[invalid-assignment]


_KEYS_SETTINGS = [
    pytest.param(_ONCE, id="alone"),
    pytest.param({**_ONCE, "pass_on_fields_with_aliases": True}, id="one_other"),
    pytest.param(CADWYN_10_BEHAVIOR, id="all"),
]


@pytest.mark.parametrize("settings", _KEYS_SETTINGS)
@pytest.mark.parametrize("changes_fields", [False, True])
def test__json_fields_with_aliases_in_list_of_models__should_be_the_same_as_in_fastapi_or_fail(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    settings: dict[str, Any],
    *,
    changes_fields: bool,
):
    fastapi_app = add_route(list[_ItemWithAliases])
    change = _change(*([schema(_ItemWithAliases).field("plain").had(name="old")] if changes_fields else []))
    can_pass_on = "pass_on_fields_with_aliases" in settings or not changes_fields
    body = [{"in": '"123"'}, {"in": "[1]"}]
    with contextlib.nullcontext() if can_pass_on else pytest.warns(UserWarning, match="_ItemWithAliases.data"):
        app = _create_app(router, change, settings)

    assert _post(fastapi_app, body) == 200
    if can_pass_on:
        assert _post(app, body) == 200
        assert bodies[0] == bodies[1]
    else:
        with pytest.raises(CadwynHeadRequestValidationError):
            _post(app, body)


@pytest.mark.parametrize("settings", _KEYS_SETTINGS)
@pytest.mark.parametrize(
    ("migrate", "is_found"),
    [
        pytest.param(lambda items: [{"in": item.data, "o": item.other} for item in items], True, id="keys of client"),
        pytest.param(lambda items: [{"in": item.data, "p": item.other} for item in items], False, id="dumped key"),
        pytest.param(lambda items: [{"in": item.data, "p": None} for item in items], None, id="default"),
        pytest.param(lambda items: [{"data": item.data, "other": item.other} for item in items], True, id="names"),
    ],
)
def test__json_fields_with_aliases_in_list_of_models__migration_makes_data__should_not_lose_fields_silently(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    migrate: _Migration,
    settings: dict[str, Any],
    *,
    is_found: Union[bool, None],
    request: pytest.FixtureRequest,
):
    add_route(list[_ItemWithDumpedKey])
    app = _create_app_without_warnings(router, _change(migrate=migrate), settings)
    if "names" in request.node.callspec.id:
        is_found = "pass_on_fields_with_aliases" in settings

    if is_found is False:
        with pytest.raises(CadwynHeadRequestValidationError):
            _post(app, [{"in": "[1]", "o": "5"}])
    else:
        assert _post(app, [{"in": '"1"', "o": "5"}]) == 200
        assert [(item.data, item.other) for [item] in bodies] == [("1", 5 if is_found else None)]


class _ItemWithSwappedNames(BaseModel):
    first: Json[Any] = Field(validation_alias="second")
    second: Json[Any] = Field(validation_alias="first")
    plain: Any = None


@pytest.mark.parametrize("settings", _KEYS_SETTINGS)
@pytest.mark.parametrize("changes_fields", [False, True])
def test__json_field_that_is_read_from_the_name_of_another_one__in_list_of_models__should_warn_if_it_gets_lost(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    settings: dict[str, Any],
    *,
    changes_fields: bool,
):
    fastapi_app = add_route(list[_ItemWithSwappedNames])
    change = _change(*([schema(_ItemWithSwappedNames).field("plain").had(name="old")] if changes_fields else []))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = _create_app(router, change, settings)
    warning = "\n".join(str(warning.message) for warning in caught)
    assert ("_ItemWithSwappedNames.first, because Cadwyn decodes the strings" in warning) is changes_fields
    body = [{"first": '"1"', "second": '"2"'}]
    assert _post(fastapi_app, body) == _post(app, body) == 200
    assert (bodies[0] == bodies[1]) is not changes_fields


def _create_app_without_warnings(
    router: VersionedAPIRouter, change: type[VersionChange], settings: dict[str, Any]
) -> Cadwyn:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _create_app(router, change, settings)


class _RevalidatedItem(BaseModel):
    model_config = ConfigDict(revalidate_instances="always")

    data: Json[Any]
    plain: Any = None


class _RevalidatedSubclass(BaseModel):
    model_config = ConfigDict(revalidate_instances="subclass-instances")

    data: Json[Any]
    plain: Any = None


# Python shares the empty string, so Cadwyn marks it until the migrations have run
@pytest.mark.parametrize("sent", ['"123"', '"1"', '""'])
@pytest.mark.parametrize("type_", [_Item, _RevalidatedItem, _RevalidatedSubclass])
@with_each_other_setting
def test__json_fields_in_list_of_models__migration_adds_latest_model__should_be_the_same_as_in_fastapi(
    router: VersionedAPIRouter,
    add_route: Callable[[Any], FastAPI],
    bodies: list[Any],
    type_: Any,
    sent: str,
    settings: dict[str, Any],
):
    """The head decodes the values of such a model once more only if it revalidates it"""
    fastapi_app = add_route(list[type_])
    body = [{"data": sent}]

    def use_latest_model(items: list[Any]) -> list[Any]:
        latest = type_(data="0")
        latest.data = items[0].data
        return [latest]

    app = _create_app(router, _change(schema(type_).field("plain").had(name="old"), migrate=use_latest_model), settings)
    assert _post(fastapi_app, body) == _post(app, body) == 200
    assert bodies[0] == bodies[1]
    assert b"_MarkedJsonString" not in pickle.dumps(bodies[1])


class _NestedRootModel(RootModel[list[_Data]]):
    pass


class _ItemWithRootModel(BaseModel):
    root: _NestedRootModel
    plain: Any = None


@with_each_other_setting
def test__json_fields_in_root_model_in_list__should_warn(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], bodies: list[Any], settings: dict[str, Any]
):
    """The head reads the root model of the version as it is"""
    add_route(list[_ItemWithRootModel])
    with pytest.warns(UserWarning, match="_Data.data, because Cadwyn decodes the strings in its"):
        app = _create_app(router, _change(), settings)
    with pytest.raises(CadwynHeadRequestValidationError):
        _post(app, [{"root": [{"data": "[1]"}]}])


class _Inner(BaseModel):
    text: str = ""


class _Other(BaseModel):
    values: Json[list[int]] = []


class _WithModelInJson(BaseModel):
    data: Json[_Inner]
    metadata: Json[_Inner] = _Inner()
    other: Json[Any] = None
    nested: _Other = _Other()


@with_each_other_setting
@pytest.mark.parametrize(
    "instruction",
    [
        pytest.param(schema(_Inner).field("text").had(default="old"), id="field of the value"),
        pytest.param(schema(_WithModelInJson).field("other").had(type=Json[str]), id="type of the value"),
        pytest.param(schema(_Other).field("values").had(type=list[Json[int]]), id="place of the value"),
    ],
)
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields:UserWarning")
def test__json_field__version_changes_what_is_inside__should_fail_with_json_type_error(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], settings: dict[str, Any], instruction: Any
):
    add_route(_WithModelInJson)
    app = _create_app(router, _change(instruction), settings)

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        _post(app, {"data": "{}"})
    assert [(error["type"], error["loc"]) for error in exc_info.value.errors] == [("json_type", ("body", "data"))]


class _WithModelInJsonNamedMetadata(BaseModel):
    metadata: Json[_Inner]
    other: Json[Any] = None


@pytest.mark.parametrize("settings", [{}, _ONCE, CADWYN_10_BEHAVIOR], ids=["off", "alone", "all"])
def test__json_field_named_metadata__version_changes_what_is_inside__should_work_as_without_the_setting(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], bodies: list[Any], settings: dict[str, Any]
):
    add_route(_WithModelInJsonNamedMetadata)
    app = _create_app(router, _change(schema(_Inner).field("text").had(type=Optional[str])), settings)

    assert _post(app, {"metadata": '{"text": "1"}', "other": '"123"'}) == 200
    assert bodies == [_WithModelInJsonNamedMetadata(metadata='{"text": "1"}', other='"123"')]  # ty: ignore[invalid-argument-type]


class _WithExcludedField(BaseModel):
    other: Any = Field(default=None, exclude=True)
    data: Json[Any]


class _WithValidator(BaseModel):
    other: Annotated[int, AfterValidator(lambda value: value + 1)] = 0
    data: Json[Any]


class _WithAlias(BaseModel):
    data: Json[Any] = Field(validation_alias="in")


_CANT_ENCODE = [
    pytest.param(_WithExcludedField, {"data": "[1]"}, id="excluded field"),
    pytest.param(_WithValidator, {"data": "[1]", "other": 1}, id="validator"),
    pytest.param(list[_WithExcludedField], [{"data": "[1]"}, {"data": '"123"'}], id="excluded field in list"),
    pytest.param(tuple[_Data, int], [{"data": "[1]"}, 1], id="tuple of models"),
    pytest.param(Union[_Data, _Node], {"data": "[1]"}, id="union of models"),
    pytest.param(create_model("_Tuple", data=(tuple[Json[Any], int], ...)), {"data": ["[1]", 1]}, id="tuple"),
]


@with_each_other_setting
@pytest.mark.parametrize(("type_", "body"), _CANT_ENCODE)
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields:UserWarning")
def test__json_field__that_cadwyn_cant_encode__should_fail_with_json_type_error(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], type_: Any, body: Any, settings: dict[str, Any]
):
    add_route(type_)
    app = _create_app(router, _change(), settings)

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        _post(app, body)
    assert "json_type" in {error["type"] for error in exc_info.value.errors}


def test__json_field__with_dependency_that_reads_the_body_as_a_dict__should_fail_with_json_type_error(
    router: VersionedAPIRouter,
):
    async def read_body(body: Annotated[dict[str, Any], Body()]) -> None: ...

    @router.post(_PATH, dependencies=[Depends(read_body)])
    async def endpoint(body: _Data):
        raise NotImplementedError

    with pytest.warns(UserWarning, match="Cadwyn can"):
        app = _create_app(router, _change(), _ONCE)
    with pytest.raises(CadwynHeadRequestValidationError):
        _post(app, {"data": "[1]"})


############
# Warnings
############

_KEYS_LINE = "Pass `pass_on_fields_with_aliases=True` to "


class _FieldNamedType(BaseModel):
    data: Json[Any]
    type: str = ""


class _FieldNamedTypeWithAlias(BaseModel):
    data: Json[Any]
    type: str = Field(default="", validation_alias="kind")


@pytest.mark.parametrize("engine_setting", [{}, {"run_dependencies_only_once": True}], ids=["old", "new"])
@pytest.mark.parametrize(
    ("type_", "keys_setting", "names_setting", "names_keys_setting", "warns_with_setting"),
    [
        pytest.param(_FieldNamedType, False, True, False, False, id="field named type"),
        pytest.param(_Deferred, False, True, False, False, id="models that are built later"),
        pytest.param(_FieldNamedTypeWithAlias, False, True, True, True, id="both settings help together"),
        pytest.param(_FieldNamedTypeWithAlias, True, True, False, False, id="with the other setting"),
        pytest.param(_Data, False, False, False, False, id="nothing gets lost"),
        pytest.param(list[_Data], False, True, False, False, id="list of models"),
        pytest.param(dict[str, _Data], True, True, False, False, id="dict of models with the other setting"),
        pytest.param(tuple[_Data, int], False, False, False, True, id="tuple of models"),
        pytest.param(_WithValidator, False, False, False, True, id="setting does not help"),
        pytest.param(_WithExcludedField, True, False, False, True, id="setting does not help with keys"),
    ],
)
@pytest.mark.filterwarnings("ignore:The 'alias' attribute with value 'body':UserWarning")
def test__warning_about_json_fields__setting_helps__should_name_it(
    add_route: Callable[[Any], FastAPI],
    router: VersionedAPIRouter,
    engine_setting: dict[str, Any],
    type_: Any,
    *,
    keys_setting: bool,
    names_setting: bool,
    names_keys_setting: bool,
    warns_with_setting: bool,
):
    add_route(type_)
    settings = {**engine_setting, "pass_on_fields_with_aliases": keys_setting}

    warning = _get_warnings(router, settings)
    assert (f"{_SETTING_LINE}`Cadwyn`" in warning) is names_setting
    assert (f"{_KEYS_LINE}`Cadwyn`" in warning) is names_keys_setting

    warning = _get_warnings(router, {**settings, **_ONCE})
    assert _SETTING_LINE not in warning
    assert ("`Json[...]` value" in warning) is warns_with_setting


######################
# Without `Cadwyn()`
######################


def test__generate_versioned_routers__with_the_setting__should_decode_json_fields_once(
    router: VersionedAPIRouter, add_route: Callable[[Any], FastAPI], bodies: list[Any]
):
    add_route(_FieldNamedType)
    bundle = VersionBundle(*versions(_change()))
    with pytest.warns(UserWarning, match="Cadwyn decodes the strings in its"):
        without_setting = generate_versioned_routers(router, bundle)
    with_setting = generate_versioned_routers(router, bundle, decode_json_fields_once=True)

    async def set_version(request: Request, call_next: Any) -> Any:
        bundle.api_version_var.set(_OLD)
        return await call_next(request)

    for routers in (without_setting, with_setting):
        app = FastAPI()
        app.include_router(routers.endpoints[_OLD])
        app.middleware("http")(set_version)
        assert _post(app, {"data": '"123"', "type": "a"}) == 200
    assert [body.data for body in bodies] == [123, "123"]


def _create_versions_with_schema_migration(type_: Any) -> VersionBundle:
    @convert_request_to_next_version_for(type_)
    def migrate_body(request: RequestInfo): ...

    return VersionBundle(*versions(version_change(migrate_body=migrate_body)))


@pytest.mark.parametrize("to_version", [None, _NEW])
@pytest.mark.parametrize("value", ["1", "123", "", [1], None])
def test__migrate_request__with_the_setting__should_decode_json_fields_once(value: Any, to_version: Union[str, None]):
    migrated = migrate_request(
        _create_versions_with_schema_migration(_FieldNamedType),
        _FieldNamedType,
        body={"data": json.dumps(value), "type": "a"},
        version=_OLD,
        to_version=to_version,
        decode_json_fields_once=True,
    )
    assert migrated.body.model_dump() == {"data": value, "type": "a"}


@pytest.mark.parametrize(
    ("type_", "names_keys_setting"), [(_FieldNamedType, False), (_FieldNamedTypeWithAlias, True)], ids=["one", "both"]
)
def test__migrate_request__setting_helps__should_name_it_in_the_warning(type_: Any, *, names_keys_setting: bool):
    bundle = _create_versions_with_schema_migration(type_)

    with pytest.warns(UserWarning, match="Cadwyn can't pass these fields of requests with ") as caught:
        migrated = migrate_request(bundle, type_, body={"data": '"123"'}, version=_OLD)
    assert migrated.body.data == 123
    assert f"{_SETTING_LINE}`migrate_request`" in str(caught[0].message)
    assert (f"{_KEYS_LINE}`migrate_request`" in str(caught[0].message)) is names_keys_setting
