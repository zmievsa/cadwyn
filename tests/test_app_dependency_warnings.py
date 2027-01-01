"""The warning about dependencies of `Cadwyn(dependencies=[...])` that read another body than the endpoints"""

import warnings
from collections.abc import Callable, Sequence
from enum import Enum
from typing import Annotated, Any, Literal, Optional, Union

import pytest
from fastapi import Body, Depends, Form, Request
from fastapi.testclient import TestClient
from pydantic import AliasChoices, BaseModel, Field, JsonValue, RootModel
from typing_extensions import TypeAliasType, TypedDict

from cadwyn import (
    Cadwyn,
    HeadVersion,
    RequestInfo,
    Version,
    VersionBundle,
    VersionChange,
    VersionedAPIRouter,
    convert_request_to_next_version_for,
    convert_response_to_previous_version_for,
    endpoint,
    enum,
    schema,
)
from cadwyn.structure import ResponseInfo
from tests.conftest import version_change, versions

_OLD = "2000-01-01"
_NEW = "2001-01-01"
_FIRST_LINE = "The dependencies in `Cadwyn(dependencies=[...])` can read other values from the request body than your "
_SETTING = "`run_dependencies_only_once=True`"


class _Currency(Enum):
    EUR = "eur"


class _Details(BaseModel):
    reference: str = ""
    comment: str = ""


class _Transfer(BaseModel):
    account: str = "none"
    note: Optional[str] = None
    currency: Optional[_Currency] = None
    details: Optional[_Details] = None
    children: list["_Transfer"] = []


class _AccountOnly(BaseModel):
    account: str = "none"


class _DictWithAccount(TypedDict):
    account: str


class _CurrencyAsText(BaseModel):
    currency: str = ""


class _DetailsReference(BaseModel):
    reference: str = ""


class _ReferenceOnly(BaseModel):
    details: Optional[_DetailsReference] = None


@pytest.fixture
def router() -> VersionedAPIRouter:
    return VersionedAPIRouter()


def _create_dependency(type_: Any) -> Callable[..., Any]:
    async def check_account(body: type_): ...

    return check_account


def _add_route(router: VersionedAPIRouter, type_: Any = _Transfer, path: str = "/transfers", **kwargs: Any) -> None:
    @router.post(path, **kwargs)
    async def post(body: type_): ...


def _start(
    router: VersionedAPIRouter, change: type[VersionChange], *dependencies: Callable[..., Any], **settings: bool
) -> list[str]:
    return _start_with_versions(router, versions(change), *dependencies, **settings)


def _start_with_versions(
    router: VersionedAPIRouter,
    versions: Sequence[Union[HeadVersion, Version]],
    *dependencies: Callable[..., Any],
    **settings: bool,
) -> list[str]:
    """Return the lines of the warning about the app's dependencies, without the first and the last one"""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = Cadwyn(
            versions=VersionBundle(*versions),  # ty: ignore[invalid-argument-type]
            dependencies=[Depends(dependency) for dependency in dependencies],
            **settings,  # ty: ignore[invalid-argument-type]
        )
        app.generate_and_include_versioned_routers(router)
        with TestClient(app):
            pass
    return _get_lines([str(warning.message) for warning in caught])


def _get_lines(messages: list[str]) -> list[str]:
    messages = [message for message in messages if message.startswith("The dependencies in ")]
    if not messages:
        return []
    [message] = messages
    first_line, *lines, last_line = message.split("\n")
    assert first_line.startswith(_FIRST_LINE)
    assert last_line.startswith("If they check these values, clients of older versions can pass the check with one ")
    return [*lines, *([_SETTING] if _SETTING in last_line else [])]


def _rename_account() -> type[VersionChange]:
    return version_change(schema(_Transfer).field("account").had(name="account_id"))


def _by_path(function: Callable[[RequestInfo], Any], *instructions: Any) -> type[VersionChange]:
    return version_change(*instructions, migrate=convert_request_to_next_version_for("/transfers", ["POST"])(function))


def _by_schema(function: Callable[[RequestInfo], Any], *instructions: Any, model: Any = _Transfer) -> Any:
    return version_change(*instructions, migrate=convert_request_to_next_version_for(model)(function))


def _changed(field: str) -> list[str]:
    return [f"- check_account reads {field}, which is different in {_OLD} (['POST'] /transfers)"]


def _migrated(name: str) -> list[str]:
    return [f"- check_account reads the body, which MyVersionChange.{name} can change (['POST'] /transfers)", _SETTING]


@pytest.mark.parametrize("mode", ["schema", "path"])
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"serve_unchanged_routes_natively": True},
        {"migrate_bodies_of_dependencies_by_schema": True},
        {"pass_on_fields_with_aliases": True},
        {"run_dependencies_only_once": True},
    ],
    ids=lambda settings: "+".join(settings) or "none",
)
def test__app_dependency_that_checks_a_renamed_field__should_warn_if_it_reads_another_value(
    router: VersionedAPIRouter, mode: str, settings: dict[str, bool]
):
    accounts: list[str] = []

    async def check_account(body: _Transfer):
        accounts.append(body.account)

    @router.post("/transfers")
    async def post(body: _Transfer):
        accounts.append(body.account)

    def migrate(request: RequestInfo):
        request.body["account"] = request.body.pop("account_id")

    change = (_by_schema if mode == "schema" else _by_path)(
        migrate, schema(_Transfer).field("account").had(name="account_id")
    )
    app = Cadwyn(versions=VersionBundle(*versions(change)), dependencies=[Depends(check_account)], **settings)  # ty: ignore[invalid-argument-type]
    app.generate_and_include_versioned_routers(router)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with TestClient(app, headers={"x-api-version": _OLD}) as client:
            assert client.post("/transfers", json={"account": "own", "account_id": "other"}).status_code == 200

    lines = _get_lines([str(warning.message) for warning in caught])
    if settings.get("run_dependencies_only_once"):
        assert accounts == ["other", "other"]
        assert lines == []
    else:
        assert accounts == ["own", "other"]
        assert lines == [*_changed("_Transfer.account"), _SETTING]


@pytest.mark.parametrize("wrap", [None, list, Optional], ids=["model", "list", "optional"])
@pytest.mark.parametrize(
    ("type_of_dependency", "instruction", "field"),
    [
        (_Transfer, lambda: schema(_Transfer).field("account").had(name="account_id"), "_Transfer.account"),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(name="account_id"), "_Transfer.account"),
        (_DictWithAccount, lambda: schema(_Transfer).field("account").had(name="account_id"), "_Transfer.account"),
        (dict[str, Any], lambda: schema(_Transfer).field("account").had(name="account_id"), "_Transfer.account"),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(alias="accountId"), "_Transfer.account"),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(type=int), "_Transfer.account"),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(type=list[str]), "_Transfer.account"),
        (_AccountOnly, lambda: schema(_Transfer).field("account").didnt_exist, "_Transfer.account"),
        (_ReferenceOnly, lambda: schema(_Details).field("reference").had(name="ref"), "_Details.reference"),
        (_ReferenceOnly, lambda: schema(_Transfer).field("details").had(type=str), "_Transfer.details"),
        (_CurrencyAsText, lambda: schema(_Transfer).field("currency").had(type=str), "_Transfer.currency"),
        (_CurrencyAsText, lambda: enum(_Currency).had(EUR="euro"), "_Transfer.currency"),
        # What the dependency doesn't read, or reads in the same way
        (_AccountOnly, lambda: schema(_Transfer).field("note").had(name="comment"), None),
        (_DictWithAccount, lambda: schema(_Transfer).field("note").had(name="comment"), None),
        (_ReferenceOnly, lambda: schema(_Details).field("comment").had(name="note"), None),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(description="The account"), None),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(min_length=1), None),
        (_AccountOnly, lambda: schema(_Transfer).field("account").had(type=Optional[str]), None),
        (_Transfer, lambda: enum(_Currency).had(EUR="euro"), None),
        (_Transfer, lambda: enum(_Currency).didnt_have("EUR"), None),
        (_Transfer, lambda: schema(_AccountOnly).field("account").had(name="account_id"), None),
    ],
)
def test__app_dependency__version_changes_schema_of_body__should_only_warn_about_what_the_dependency_reads(
    router: VersionedAPIRouter, type_of_dependency: Any, instruction: Any, field: Optional[str], wrap: Any
):
    type_ = _Transfer
    if wrap is not None:
        type_of_dependency, type_ = wrap[type_of_dependency], wrap[type_]
    _add_route(router, type_)

    lines = _start(router, version_change(instruction()), _create_dependency(type_of_dependency))
    assert [line for line in lines if line != _SETTING] == ([] if field is None else _changed(field))


class _Order(BaseModel):
    transfer: Any = None


_AMBIGUOUS_ACCOUNT = AliasChoices("account", "account_id")


class _TransferWithAliases(BaseModel):
    account: str = Field("none", validation_alias=_AMBIGUOUS_ACCOUNT)


class _AccountWithAliases(BaseModel):
    account: str = Field("none", validation_alias=_AMBIGUOUS_ACCOUNT)


@pytest.mark.parametrize(
    ("type_of_dependency", "settings", "lines"),
    [
        (_TransferWithAliases, {}, [*_changed("_TransferWithAliases.account"), _SETTING]),
        (_TransferWithAliases, {"run_dependencies_only_once": True}, []),
        # It waits because the version changes the model of the endpoint
        (_AccountWithAliases, {}, [*_changed("_TransferWithAliases.account"), _SETTING]),
        (_AccountWithAliases, {"run_dependencies_only_once": True}, []),
    ],
)
def test__app_dependency__without_migrations__should_name_the_setting_that_helps(
    router: VersionedAPIRouter, type_of_dependency: Any, settings: dict[str, bool], lines: list[str]
):
    _add_route(router, _TransferWithAliases)
    change = version_change(schema(_TransferWithAliases).field("account").had(validation_alias="account_id"))
    assert _start(router, change, _create_dependency(type_of_dependency), **settings) == lines


# Cadwyn only looks at the names in the code of these, so nothing runs them
def _change_account(request: RequestInfo):
    raise NotImplementedError(request.body["account"])


def _change_note(request: RequestInfo):
    raise NotImplementedError(request.body["note"])


def _change_note_in_several_ways(request: RequestInfo):
    raise NotImplementedError([request.body[name] for name in ("note", "comment")], {"text"} & request.body.keys())


def _change_header(request: RequestInfo):
    raise NotImplementedError(request.headers["x-account"])


def _change_header_and_body(request: RequestInfo):
    raise NotImplementedError(request.headers["x-account"], request.body["account"])


def _rename_note() -> Any:
    return schema(_Transfer).field("note").had(name="comment")


@pytest.mark.parametrize("bind", [_by_path, _by_schema])
@pytest.mark.parametrize(
    ("migration", "instructions", "is_warned_about"),
    [
        (_change_account, [], True),
        (_change_note, [], True),
        (_change_header_and_body, [], True),
        (_change_header, [], False),
        # The version change is about another field
        (_change_note, [_rename_note], False),
        (_change_note_in_several_ways, [_rename_note], False),
        (_change_account, [_rename_note], True),
        (_change_note, [lambda: enum(_Currency).had(EUR="euro")], False),
        # The version change is about another model
        (_change_note, [lambda: schema(_Order).field("transfer").didnt_exist], True),
    ],
)
def test__app_dependency__migration_can_change_the_body__should_warn(
    router: VersionedAPIRouter, bind: Any, migration: Any, instructions: list[Any], *, is_warned_about: bool
):
    _add_route(router)
    change = bind(migration, *(create() for create in instructions))
    lines = _start(router, change, _create_dependency(_AccountOnly))
    assert lines == (_migrated(migration.__name__) if is_warned_about else [])


def test__app_dependency__migration_without_code_that_cadwyn_can_read__should_warn(router: VersionedAPIRouter):
    class Migration:
        def __call__(self, request: RequestInfo): ...

    _add_route(router)
    change = _by_path(Migration(), _rename_note())
    assert _start(router, change, _create_dependency(_AccountOnly)) == _migrated("Migration")


def test__app_dependency__migration_of_response__should_not_warn(router: VersionedAPIRouter):
    _add_route(router)

    @convert_response_to_previous_version_for("/transfers", ["POST"])
    def migrate(response: ResponseInfo): ...

    assert _start(router, version_change(migrate=migrate), _create_dependency(_Transfer)) == []


def test__app_dependency__several_routes_and_dependencies__should_warn_once(router: VersionedAPIRouter):
    async def check_owner(body: _Transfer, account: Annotated[None, Depends(_create_dependency(_AccountOnly))]): ...

    _add_route(router)
    _add_route(router, path="/other")
    _add_route(router, path="/third")
    _add_route(router, _Order, path="/orders")

    @router.get("/transfers")
    async def get(): ...

    assert _start(router, _rename_account(), check_owner) == [
        f"- check_account reads _Transfer.account, which is different in {_OLD} (['POST'] /transfers and 2 more)",
        f"- check_owner reads _Transfer.account, which is different in {_OLD} (['POST'] /transfers and 2 more)",
        _SETTING,
    ]


def test__app_dependency__several_versions__should_name_the_newest_version_that_is_different(
    router: VersionedAPIRouter,
):
    @router.post("/transfers")
    async def post(body: _Transfer): ...

    @router.only_exists_in_older_versions
    @router.post("/old")
    async def post_old(body: _Transfer): ...

    versions_ = versions(
        version_change(schema(_Transfer).field("account_id").had(name="account_number")),
        version_change(schema(_Transfer).field("account").had(name="account_id")),
        version_change(schema(_Transfer).field("note").had(name="comment"), endpoint("/old", ["POST"]).existed),
    )
    assert _start_with_versions(router, versions_, _create_dependency(_Transfer)) == [
        "- check_account reads _Transfer.note, which is different in 2002-01-01 (['POST'] /transfers and 1 more)",
        "- check_account reads _Transfer.account, which is different in 2001-01-01 (['POST'] /transfers and 1 more)",
        _SETTING,
    ]


def test__app_dependency__head_version_has_changes__should_warn(router: VersionedAPIRouter):
    _add_route(router)
    versions_ = [HeadVersion(_rename_account()), *versions()]
    lines = _start_with_versions(router, versions_, _create_dependency(_Transfer))
    assert lines == [*_changed("_Transfer.account"), _SETTING]


class _Node(BaseModel):
    value: Union[int, list[str], "list[_Node]"] = 0
    kind: Literal["a", "b"] = "a"


class _Accounts(RootModel[list[_Transfer]]): ...


_Transfers = TypeAliasType("_Transfers", Union[_Transfer, list[_Transfer]])
_Nested = TypeAliasType("_Nested", "Union[_Transfer, list[_Nested]]")


class _Aliases(BaseModel):
    transfers: _Transfers


class _RecursiveAliases(BaseModel):
    nested: _Nested


class _Metadata(BaseModel):
    json_: JsonValue = Field(None, alias="json")
    tags: Annotated[Any, Field(json_schema_extra={"unhashable": []})] = None
    name: str = ""


@pytest.mark.parametrize(
    ("type_", "type_of_dependency", "instruction", "fields"),
    [
        (_Node, _Node, lambda: schema(_Node).field("kind").had(name="type"), ["_Node.kind"]),
        (_Node, _Node, lambda: schema(_Node).field("kind").had(type=Literal["a"]), ["_Node.kind"]),
        (_Node, _Node, lambda: schema(_Node).field("value").had(type=Union[int, list[str]]), ["_Node.value"]),
        (
            _Node,
            _Node,
            lambda: schema(_Node).field("value").had(type=Union[int, set[str], list[_Node]]),
            ["_Node.value"],
        ),
        (_Metadata, _Metadata, lambda: schema(_Metadata).field("name").didnt_exist, ["_Metadata.name"]),
        (_Metadata, dict[str, JsonValue], lambda: schema(_Metadata).field("name").didnt_exist, ["_Metadata.name"]),
        (_Aliases, _Aliases, _rename_note, ["_Transfer.note"]),
        # All versions have the latest models in such an alias
        (_RecursiveAliases, _RecursiveAliases, _rename_note, []),
        (_Accounts, _Accounts, _rename_note, ["_Transfer.note"]),
        (_Accounts, list[_Transfer], _rename_note, ["_Transfer.note"]),
        (_Accounts, list[_AccountOnly], _rename_note, []),
        (_Accounts, RootModel[list[_AccountOnly]], _rename_note, []),
        (_Accounts, RootModel[list[_AccountOnly]], lambda: _rename_account_of_transfer(), ["_Transfer.account"]),
        (Union[_Order, _Transfer], _AccountOnly, lambda: _rename_account_of_transfer(), ["_Transfer.account"]),
        (_Order, _Transfer, lambda: schema(_Order).field("transfer").had(type=_Details), []),
        (_Order, _Order, lambda: schema(_Order).field("transfer").had(type=_Details), ["_Order.transfer"]),
    ],
)
def test__app_dependency__other_types_of_bodies__should_warn_about_what_the_dependency_reads(
    router: VersionedAPIRouter, type_: Any, type_of_dependency: Any, instruction: Any, fields: list[str]
):
    _add_route(router, type_)
    lines = _start(router, version_change(instruction()), _create_dependency(type_of_dependency))
    assert [line for line in lines if line != _SETTING] == [line for field in fields for line in _changed(field)]


class _Refund(BaseModel):
    account_id: str = Field("none", alias="account")


@pytest.mark.parametrize(("type_", "is_warned_about"), [(_Refund, False), (list[_Refund], True)])
def test__app_dependency__version_has_another_name_with_the_same_key__should_only_warn_if_the_value_gets_lost(
    router: VersionedAPIRouter, type_: Any, *, is_warned_about: bool
):
    _add_route(router, type_)
    change = version_change(schema(_Refund).field("account_id").had(name="account_number"))
    lines = _start(router, change, _create_dependency(type_))
    assert lines == ([*_changed("_Refund.account_id"), _SETTING] if is_warned_about else [])


def _rename_account_of_transfer() -> Any:
    return schema(_Transfer).field("account").had(name="account_id")


def test__app_dependency__changed_type_that_is_not_in_a_model__should_warn_about_the_body(router: VersionedAPIRouter):
    _add_route(router, dict[str, _Currency])
    lines = _start(router, version_change(enum(_Currency).had(EUR="euro")), _create_dependency(dict[str, str]))
    assert lines == [*_changed("the body"), _SETTING]


@pytest.mark.parametrize(
    ("name_of_param", "is_warned_about"), [("body", True), ("other", False)], ids=["same key", "other key"]
)
@pytest.mark.parametrize("migrates", [False, True])
def test__app_dependency__embedded_bodies__should_only_warn_about_the_same_key(
    router: VersionedAPIRouter, name_of_param: str, *, is_warned_about: bool, migrates: bool
):
    if name_of_param == "body":

        async def check_account(body: _Transfer): ...

    else:

        async def check_account(other: _Transfer): ...

    @router.post("/transfers")
    async def post(body: _Transfer, second: Annotated[str, Body()]): ...

    change = _by_path(_change_account) if migrates else _rename_account()
    lines = _start(router, change, check_account)
    if is_warned_about:
        assert lines == (_migrated("_change_account") if migrates else [*_changed("_Transfer.account"), _SETTING])
    else:
        assert lines == []


@pytest.mark.parametrize("settings", [{}, {"run_dependencies_only_once": True}])
def test__app_dependency__embedded_bodies_with_different_models__should_not_name_the_setting(
    router: VersionedAPIRouter, settings: dict[str, bool]
):
    async def check_account(body: _AccountWithAliases): ...

    @router.post("/transfers")
    async def post(body: _TransferWithAliases, second: Annotated[str, Body()]): ...

    change = version_change(schema(_TransferWithAliases).field("account").had(validation_alias="account_id"))
    # Every param of an embedded body gets what the client has sent, so nothing makes the dependency wait
    assert _start(router, change, check_account, **settings) == _changed("_TransferWithAliases.account")


@pytest.mark.parametrize("settings", [{}, {"run_dependencies_only_once": True}])
@pytest.mark.parametrize(
    ("type_of_endpoint", "type_of_dependency", "name_of_param"),
    [
        pytest.param(
            Annotated[_TransferWithAliases, Form()], Annotated[_AccountWithAliases, Form()], "body", id="forms"
        ),
        pytest.param(_TransferWithAliases, Annotated[_AccountWithAliases, Body(alias="body")], "other", id="same key"),
    ],
)
def test__app_dependency__makes_fastapi_embed_bodies__should_not_name_the_setting(
    router: VersionedAPIRouter,
    settings: dict[str, bool],
    type_of_endpoint: Any,
    type_of_dependency: Any,
    name_of_param: str,
):
    """The dependency also gets what the client has sent if it runs only once, so a client could pass the check in it"""
    if name_of_param == "body":

        async def check_account(body: type_of_dependency): ...

    else:

        async def check_account(other: type_of_dependency): ...

    _add_route(router, type_of_endpoint)
    change = version_change(schema(_TransferWithAliases).field("account").had(validation_alias="account_id"))
    assert _start(router, change, check_account, **settings) == _changed("_TransferWithAliases.account")


def test__app_dependency__form_param__should_warn_if_a_migration_can_change_it(router: VersionedAPIRouter):
    async def check_account(account: Annotated[str, Form()]): ...

    @router.post("/transfers")
    async def post(account: Annotated[str, Form()]): ...

    def migrate(request: RequestInfo): ...

    assert _start(router, _by_path(migrate), check_account) == _migrated("migrate")


def test__app_dependency__body_that_only_a_dependency_of_the_router_declares__should_warn(router: VersionedAPIRouter):
    _add_route(router)

    @router.post("/other", dependencies=[Depends(_create_dependency(_Transfer))])
    async def post(): ...

    change = _by_schema(_change_account)
    dependency = _create_dependency(_AccountOnly)
    assert _start(router, change, dependency) == _migrated("_change_account")


def test__app_dependency__body_of_dependency_that_is_migrated_by_schema__should_warn(router: VersionedAPIRouter):
    @router.post("/transfers", dependencies=[Depends(_create_dependency(_Transfer))])
    async def post(): ...

    lines = _start(
        router,
        _by_schema(_change_account),
        _create_dependency(_AccountOnly),
        migrate_bodies_of_dependencies_by_schema=True,
    )
    assert lines == _migrated("_change_account")


def test__app_dependency__nothing_else_reads_the_body__should_not_warn(router: VersionedAPIRouter):
    """A dependency that takes the `Request` can read the body too, but Cadwyn can't see it"""

    async def check_request(request: Request): ...

    @router.post("/transfers")
    async def post(): ...

    _add_route(router, path="/other")
    assert _start(router, _rename_account(), check_request) == []
    router = VersionedAPIRouter()
    router.post("/transfers")(post)
    assert _start(router, version_change(), _create_dependency(_Transfer)) == []
