"""If a client sends several keys of a field, every version works as if it had only sent the first one"""

import gc
import json
import time
import weakref
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Annotated, Any, Literal, Optional, Union

import pytest
from fastapi import Body, Depends, Form, Request, UploadFile
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    InstanceOf,
    RootModel,
    SecretStr,
    Tag,
    ValidationInfo,
    create_model,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.errors import PydanticUserError
from pydantic_core import PydanticUseDefault, core_schema
from typing_extensions import Self, TypedDict, override

from cadwyn import Cadwyn, VersionedAPIRouter
from cadwyn.structure import RequestInfo, VersionBundle, VersionChange, convert_request_to_next_version_for, schema
from tests.conftest import CreateVersionedClients, version_change, versions

if TYPE_CHECKING:
    from decimal import Decimal as MissingType


class Transfer(BaseModel):
    model_config = ConfigDict(extra="allow")

    account: int = 0


class TransferWithAliases(BaseModel):
    model_config = ConfigDict(extra="allow")

    account: int = Field(default=0, validation_alias=AliasChoices("accountId", "account"))


class TransferByName(BaseModel):
    model_config = ConfigDict(extra="allow", validate_by_name=True)

    account: int = Field(default=0, validation_alias="accountId", serialization_alias="id")


class TransferWithPath(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    account: int = Field(default=0, validation_alias=AliasChoices("accountId", AliasPath("from", "id"), "account"))


class TransferWithSerializer(TransferWithAliases):
    @field_serializer("account")
    def hide_account(self, _: int) -> str:
        return "***"


class TransferWithExcludedField(BaseModel):
    model_config = ConfigDict(extra="allow")

    account: int = Field(default=0, validation_alias=AliasChoices("accountId", "account"), exclude=True)


class TransferWithoutName(BaseModel):
    """Its dump has the account under the name, which no version reads"""

    model_config = ConfigDict(extra="allow")

    account: int = Field(default=0, validation_alias=AliasChoices("accountId", AliasPath("from", "id")))


class TransferWithValidator(TransferWithoutName):
    @model_validator(mode="before")
    @classmethod
    def add_source(cls, data: Any) -> Any:
        return {**data, "source": "api"}


def account_in_old_version() -> type[VersionChange]:
    return version_change(
        schema(Transfer).field("account").had(validation_alias="accountId"),
        schema(TransferWithAliases).field("account").had(validation_alias="account"),
    )


BodyModel = Union[
    type[Transfer],
    type[TransferWithAliases],
    type[TransferByName],
    type[TransferWithPath],
    type[TransferWithSerializer],
    type[TransferWithExcludedField],
    type[TransferWithoutName],
    type[TransferWithValidator],
]


def create_router(model: Any) -> VersionedAPIRouter:
    # Serialized values in a deque stay as they are
    model_in_queue: Any = TransferWithAliases if model is TransferWithSerializer else model

    class Nested(BaseModel):
        day: date = date(2000, 1, 1)
        transfer: model
        by_name: dict[str, model]
        queue: deque[model_in_queue]
        root: RootModel[list[model]]
        secret: SecretStr = SecretStr("")
        notes: dict[str, str] = {}

    @dataclass
    class NestedDataclass:
        transfer: model

    router = VersionedAPIRouter()

    @router.post("/model")
    async def post_model(body: model) -> Any:
        return [body.account]

    @router.post("/embedded")
    async def post_embedded(body: model, unused: Annotated[int, Body()] = 0) -> Any:
        return [body.account]

    @router.post("/form")
    async def post_form(body: Annotated[model, Form()]) -> Any:
        return [body.account]

    @router.post("/list")
    async def post_list(body: list[model]) -> Any:
        return [item.account for item in body]

    @router.post("/dataclass")
    async def post_dataclass(body: NestedDataclass) -> Any:
        return [body.transfer.account]

    @router.post("/nested")
    async def post_nested(body: Nested) -> Any:
        return [item.account for item in (body.transfer, *body.by_name.values(), *body.queue, *body.root.root)]

    return router


def get_requests(version: str, data: Any, *, has_path: bool) -> list[tuple[str, dict[str, Any]]]:
    nested_data = {"transfer": data, "by_name": {"a": data}, "queue": [data], "root": [data]}
    return [
        ("/model", {"json": data}),
        ("/embedded", {"json": {"body": data}}),
        ("/nested", {"json": nested_data}),
        # Forms have no nested values, and Cadwyn passes models in lists on by their attributes, not by their paths
        *([] if has_path else [("/form", {"data": data}), ("/list", {"json": [data]})]),
        # Models in dataclasses are the latest ones in every version
        *([("/dataclass", {"json": {"transfer": data}})] if version == "2001-01-01" else []),
    ]


@pytest.mark.parametrize(
    ("model", "version", "data", "extra_data"),
    [
        (TransferWithAliases, "2001-01-01", {"accountId": 1}, {"account": 2}),
        (TransferWithPath, "2001-01-01", {"accountId": 1}, {"from": {"id": 2}}),
        (TransferWithPath, "2001-01-01", {"from": {"id": 1}}, {"account": 2}),
        (TransferWithSerializer, "2001-01-01", {"accountId": 1}, {"account": 2}),
    ],
)
def test__request__when_extra_key_is_read_by_the_same_field__endpoint_should_get_the_value_that_fastapi_gives_it(
    create_versioned_clients: CreateVersionedClients, model: BodyModel, version: str, data: Any, extra_data: Any
):
    client = create_versioned_clients(account_in_old_version(), router=create_router(model))[version]

    for path, request in get_requests(version, {**data, **extra_data}, has_path=model is TransferWithPath):
        response = client.post(path, **request)
        assert response.status_code == 200, (path, response.json())
        assert set(response.json()) == {1}, path


@pytest.mark.parametrize(
    ("model", "extra_data"),
    [
        (TransferByName, {"account": 2}),
        (TransferWithExcludedField, {"account": 2}),
        (TransferWithoutName, {"from": {"id": 2}}),
        (TransferWithValidator, {"from": {"id": 2}}),
        # The dump has the field under this name, although it isn't one of its keys
        (TransferWithoutName, {"account": 2}),
        # Equal values don't count either, so that it never depends on the values what the endpoint gets
        (TransferByName, {"account": 1}),
        (TransferWithoutName, {"from": {"id": 1}}),
    ],
)
def test__request__when_no_key_is_the_one_in_the_dump__endpoint_should_get_the_same_as_for_only_the_first_key(
    create_versioned_clients: CreateVersionedClients, model: BodyModel, extra_data: Any
):
    client = create_versioned_clients(version_change(), router=create_router(model))["2000-01-01"]
    has_path = "from" in extra_data

    # Cadwyn only dumps these bodies. The other ones don't need the keys
    for path, request in get_requests("2000-01-01", {"accountId": 1, **extra_data}, has_path=has_path):
        if path in ("/model", "/nested", "/form"):
            # Cadwyn has never read the field if a client only sends its first key
            assert set(client.post(path, **request).json()) == {0}, path


@pytest.mark.parametrize(
    ("model", "data"),
    [(Transfer, {"accountId": 1, "account": 2}), (TransferWithAliases, {"accountId": 2, "account": 1})],
)
def test__request__when_versions_read_field_from_different_keys__endpoint_should_get_what_app_dependencies_have_checked(
    model: Any, data: Any
):
    async def check(request: Request) -> None:
        # Dependencies of the app are the same for all versions, so they read the body with the latest model
        assert model.model_validate(await request.json()).account == 2

    app = Cadwyn(versions=VersionBundle(*versions(account_in_old_version())), dependencies=[Depends(check)])
    app.generate_and_include_versioned_routers(create_router(model))

    with TestClient(app, headers={"x-api-version": "2000-01-01"}) as client:
        assert client.post("/model", json=data).json() == [2]


@pytest.mark.parametrize(
    ("old_account", "account", "expected"),
    [
        (AliasChoices("account", "accountId"), AliasChoices("accountId", "account"), 1),
        (AliasChoices("accountId", "account"), AliasChoices("accountId", "account"), 1),
        (AliasChoices("account", "accountId"), AliasChoices("account", "accountId"), 2),
        # The latest model doesn't read any of the keys from the client
        (AliasChoices("account", "accountId"), AliasChoices("id"), 2),
    ],
)
def test__request__when_version_has_another_model__endpoint_should_get_what_the_latest_model_reads(
    create_versioned_clients: CreateVersionedClients, old_account: Any, account: Any, expected: int
):
    class OldUser(BaseModel):
        model_config = ConfigDict(extra="allow")
        account: int = Field(default=0, validation_alias=old_account)

    class User(BaseModel):
        model_config = ConfigDict(extra="allow")
        number: int = Field(default=0, validation_alias=account)

    class Payment(BaseModel):
        user: User

    router = VersionedAPIRouter()

    @router.post("/payments")
    async def pay(body: Payment) -> Any:
        return [body.user.number, body.user.model_extra]

    clients = create_versioned_clients(version_change(schema(Payment).field("user").had(type=OldUser)), router=router)
    number, extra = clients["2000-01-01"].post("/payments", json={"user": {"accountId": 1, "account": 2}}).json()
    if account == AliasChoices("id"):
        # Migrations get the value that the version has read
        assert (number, extra) == (0, {"account": expected})
    else:
        assert number == expected


def test__request__when_client_sends_several_keys__only_dependencies_of_the_version_should_still_get_all_of_them(
    create_versioned_clients: CreateVersionedClients,
):
    extra_after_response: list[Any] = []

    class Account(BaseModel):
        model_config = ConfigDict(extra="allow", populate_by_name=True)

        account: int = Field(alias="accountId")

    async def watch(body: TransferWithAliases) -> AsyncIterator[None]:
        yield
        extra_after_response.append(body.model_extra)

    router = VersionedAPIRouter()

    @router.post("/alias")
    async def post_alias(body: Account) -> Any:
        return body.account, body.model_extra

    @router.post("/watched", dependencies=[Depends(watch)])
    async def post_watched(body: TransferWithAliases) -> Any:
        return body.account, body.model_extra

    client = create_versioned_clients(version_change(), router=router)["2000-01-01"]

    response = client.post("/alias", json={"accountId": 1, "account": 2, "note": "x"})
    assert response.json() == [1, {"note": "x"}]
    response = client.post("/watched", json={"accountId": 1, "account": 2, "note": "x"})
    assert response.json() == [1, {"note": "x"}]
    # The first one is the one of the client's version
    assert {"account": 2, "note": "x"} in extra_after_response


class Payload(BaseModel):
    model_config = ConfigDict(extra="allow")


class Renamed(Payload):
    account: int = Field(default=0, validation_alias=AliasChoices("accountId", "id", "account"))


class WithOneAlias(Payload):
    account: int = Field(default=0, validation_alias="accountId")


@pytest.mark.parametrize(
    ("model", "name_in_version", "name_after_migration"),
    [
        (Renamed, "acct", "account"),
        (TransferWithoutName, "account", "accountId"),
        (WithOneAlias, "account", "accountId"),
    ],
)
def test__request__when_migration_moves_the_dumped_field__endpoint_should_get_the_value_of_the_first_key(
    create_versioned_clients: CreateVersionedClients, model: Any, name_in_version: str, name_after_migration: str
):
    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: model) -> Any:
        return body.account

    @convert_request_to_next_version_for(model)
    def move(request: RequestInfo) -> None:
        request.body[name_after_migration] = request.body.pop(name_in_version)

    instructions = [schema(model).field("account").had(name=name_in_version)] if name_in_version == "acct" else []
    client = create_versioned_clients(version_change(*instructions, move=move), router=router)["2000-01-01"]

    for extra_data in ({}, {"id": 2}, {name_in_version: 2}, {name_in_version: 2, "id": 3}):
        # A field with one alias doesn't read the other key
        assert client.post("/transfers", json={"accountId": 1, **extra_data}).json() == 1, extra_data


def make_account_id() -> int:
    return 0


@pytest.mark.parametrize(
    ("field", "data", "expected"),
    [
        (Field(default=0, validation_alias=AliasChoices("accountId", "account")), {"acct": 2}, 2),
        (Field(default=0, validation_alias=AliasChoices("accountId", "account")), {"accountId": 1, "acct": 2}, 1),
        # It's unclear whether the value is the default, so Cadwyn passes the client's key on as before
        (Field(default_factory=make_account_id, validation_alias=AliasChoices("accountId", "account")), {"acct": 2}, 2),
        # The client has to send the field
        (Field(validation_alias=AliasChoices("accountId", "account")), {"accountId": 0, "acct": 2}, 0),
    ],
)
def test__request__when_client_sends_the_old_name_of_a_field__endpoint_should_only_get_it_without_other_keys(
    create_versioned_clients: CreateVersionedClients, field: Any, data: Any, expected: int
):
    model: Any = create_model("TransferWithField", __base__=Payload, account=(int, field))
    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: model) -> Any:
        return body.account

    @convert_request_to_next_version_for(model)
    def rename(request: RequestInfo) -> None:
        request.body["account"] = request.body.pop("acct")

    change = version_change(schema(model).field("account").had(name="acct"), rename=rename)
    client = create_versioned_clients(change, router=router)["2000-01-01"]
    assert client.post("/transfers", json=data).json() == expected


def use_default_for_null(value: Any) -> Any:
    if value is None:
        raise PydanticUseDefault
    return value


class Login(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    is_exact: bool = False
    name: Optional[str] = Field(default=None, alias="userName")
    role: Annotated[str, BeforeValidator(use_default_for_null)] = Field(
        default="admin", validation_alias=AliasChoices("roleName", "role")
    )
    sort: dict[str, str] = Field(default={}, validation_alias=AliasChoices("sortBy", "sort"))

    @field_validator("name")
    @classmethod
    def lower(cls, value: Optional[str], info: ValidationInfo) -> Optional[str]:
        return value if value is None or info.data["is_exact"] else value.lower()

    @model_serializer(mode="wrap")
    def leave_out_nulls(self, handler: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        # These values only look the same if their validator doesn't know the other fields
        ({"is_exact": True, "userName": "bob", "name": "BOB"}, ["bob", "viewer", []]),
        # The serializer leaves the field out of the dump
        ({"userName": None, "name": "bob"}, [None, "viewer", []]),
        # The versions have different defaults
        ({"roleName": "viewer", "role": None}, [None, "viewer", []]),
        ({"roleName": None, "role": "admin"}, [None, "viewer", []]),
        # Dicts can be equal without being the same
        ({"sortBy": {"a": "asc", "b": "asc"}, "sort": {"b": "asc", "a": "asc"}}, [None, "viewer", ["a", "b"]]),
    ],
)
def test__request__when_later_key_has_a_similar_value__endpoint_should_get_the_first_one(
    create_versioned_clients: CreateVersionedClients, data: Any, expected: Any
):
    router = VersionedAPIRouter()

    @router.post("/login")
    async def log_in(body: Login) -> Any:
        return body.name, body.role, list(body.sort)

    change = version_change(schema(Login).field("role").had(default="viewer"))
    client = create_versioned_clients(change, router=router)["2000-01-01"]
    assert client.post("/login", json={"roleName": "viewer", **data}).json() == expected


class Meal(BaseModel):
    model_config = ConfigDict(extra="allow")

    # Older versions of FastAPI only look for the `alias` in forms
    day: date = Field(alias="date", validation_alias=AliasChoices("date", "day"), serialization_alias="day")
    dishes: list[int] = Field(
        alias="dishes[]", validation_alias=AliasChoices("dishes[]", "dishes"), serialization_alias="dishes"
    )


MEAL = {"date": "2020-01-01", "day": "2020-01-01", "dishes[]": "1", "dishes": "2"}
MEAL_WITH_LISTS = {"date": ["x", "2020-01-01"], "day": ["y", "z"], "dishes[]": ["1", "2"], "dishes": "3"}


@pytest.mark.parametrize(("form", "dishes"), [(MEAL, [1]), (MEAL_WITH_LISTS, [1, 2]), ({**MEAL, "dishes": "1"}, [1])])
def test__form__when_client_sends_every_key_of_a_field__endpoint_should_get_the_value_of_the_first_one(
    create_versioned_clients: CreateVersionedClients, form: Any, dishes: list[int]
):
    router = VersionedAPIRouter()

    @router.post("/meals")
    async def order(body: Annotated[Meal, Form()]) -> Any:
        return body.day, body.dishes

    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/meals", data=form).json() == ["2020-01-01", dishes]


@pytest.mark.parametrize(
    "form",
    [
        {"accountId": "1", "id": "2"},
        {"accountId": "1", "id": "1"},
        {"accountId": "1", "id": ["1", "2"]},
        {"accountId": "1"},
    ],
)
def test__form__when_no_key_is_the_one_in_the_dump__endpoint_should_get_the_same_as_for_only_the_first_key(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, form: Any
):
    class TransferWithAliases(BaseModel):
        model_config = ConfigDict(extra="allow")

        # Older versions of FastAPI only look for the `alias` in forms
        account: int = Field(
            alias="accountId",
            validation_alias=AliasChoices("accountId", "id"),
            serialization_alias="Account",
            default=0,
        )

    @router.post("/transfers")
    async def transfer(body: Annotated[TransferWithAliases, Form()]) -> int:
        return body.account

    client = create_versioned_clients(version_change())["2000-01-01"]

    assert client.post("/transfers", data=form).json() == 0


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ({"accountId": "1", "account": "2"}, 1),
        ({"accountId": "1", "account": "1"}, 1),
        ({"accountId": "1"}, 1),
        # Older versions of FastAPI give pydantic the default for the first key
        ({"account": "2"}, 2),
        ({}, 0),
    ],
)
def test__form__when_field_has_its_own_name_as_a_key__endpoint_should_get_the_first_value_of_the_client(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, form: Any, expected: int
):
    class TransferWithAliases(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(
            alias="accountId",
            validation_alias=AliasChoices("accountId", "account"),
            serialization_alias="account",
            default=0,
        )
        note: str = ""

    @router.post("/transfers")
    async def transfer(body: Annotated[TransferWithAliases, Form()]) -> int:
        return body.account

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/transfers", data={**form, "note": "x"}).json() == expected


def test__form__when_client_sends_files_with_several_keys__later_one_should_have_no_effect(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Upload(BaseModel):
        model_config = ConfigDict(extra="allow")

        document: Optional[UploadFile] = Field(
            alias="file", validation_alias=AliasChoices("file", "image"), serialization_alias="File", default=None
        )

    @router.post("/uploads")
    async def upload(body: Annotated[Upload, Form()]) -> Any:
        return body.document and body.document.filename

    client = create_versioned_clients(version_change())["2000-01-01"]

    files = {"file": ("a.txt", b"a"), "image": ("b.txt", b"b")}
    assert client.post("/uploads", files=files).json() is None


class Page(BaseModel):
    model_config = ConfigDict(extra="allow")

    title: str
    parent: Optional["Page"] = Field(default=None, validation_alias=AliasChoices("in", "under"))
    comments: list["Page"] = Field(default=[], validation_alias=AliasChoices("comments", "replies"))


def test__request__when_nested_models_get_every_key_of_a_field_with_the_model_itself__dump_should_not_grow_with_depth(
    create_versioned_clients: CreateVersionedClients,
):
    router = VersionedAPIRouter()
    sizes: list[int] = []

    @router.post("/pages")
    async def create_page(body: Page) -> Any:
        return body.title

    @convert_request_to_next_version_for("/pages", ["POST"])
    def measure(request: RequestInfo) -> None:
        sizes.append(json.dumps(request.body).count("title"))

    client = create_versioned_clients(version_change(measure=measure), router=router)["2000-01-01"]
    pages: dict[str, Any] = {"title": "0", "comments": [{"title": str(index)} for index in range(5000)]}
    for index in range(1, 81):
        pages = {"title": str(index), "comments": [pages, {"title": "a"}], "replies": []}
    parents: dict[str, Any] = {"title": "0"}
    for index in range(1, 17):
        parents = {"title": str(index), "in": parents, "under": None}

    started = time.perf_counter()
    assert client.post("/pages", json=pages).json() == "80"
    assert client.post("/pages", json={"title": "root", "comments": [parents]}).json() == "root"
    # This takes milliseconds, so it only fails if we look at the same data at every level
    assert time.perf_counter() - started < 5
    assert sizes == [5000 + 1 + 2 * 80, 1 + 17]


class TransferWithOldKey(TransferWithAliases):
    @model_validator(mode="before")
    @classmethod
    def rename_old_key(cls, data: dict[str, Any]) -> dict[str, Any]:
        return {("account" if key == "acct" else key): value for key, value in data.items()}


class TransferPair(TypedDict):
    source: TransferWithAliases
    target: TransferWithAliases


def sort_transfers(transfers: list[Any]) -> list[TransferWithAliases]:
    return sorted(map(TransferWithAliases.model_validate, transfers), key=lambda transfer: -transfer.account)


@pytest.mark.parametrize(
    ("transfers_type", "transfers", "accounts"),
    [
        (TransferPair, {"target": {"accountId": 2}, "source": {"accountId": 1, "account": 2}}, [1, 2]),
        (
            Annotated[InstanceOf[list], BeforeValidator(sort_transfers)],
            [{"accountId": 1, "account": 1}, {"accountId": 2, "account": 1}],
            [2, 1],
        ),
        (list[TransferWithOldKey], [{"accountId": 1, "acct": 2}], [1]),
    ],
)
def test__request__when_validation_moves_models_or_renames_keys__endpoint_should_get_the_value_of_the_first_key(
    create_versioned_clients: CreateVersionedClients, transfers_type: Any, transfers: Any, accounts: list[int]
):
    class Transfers(BaseModel):
        first: Optional[TransferWithAliases] = None
        transfers: transfers_type

    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: Transfers) -> Any:
        transfers: Any = body.transfers
        return [transfer.account for transfer in (transfers.values() if isinstance(transfers, dict) else transfers)]

    client = create_versioned_clients(version_change(), router=router)["2000-01-01"]
    assert client.post("/transfers", json={"transfers": transfers}).json() == accounts


@dataclass
class TransferHolder:
    transfer: TransferWithAliases


class TransfersByKey(BaseModel):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, TransferWithAliases] = Field(init=False)  # pyright: ignore[reportIncompatibleVariableOverride]

    title: str = Field(default="", validation_alias=AliasChoices("name", "title"))


def test__request__when_model_is_in_dataclass_or_extra_key__endpoint_should_get_the_value_of_the_first_key(
    create_versioned_clients: CreateVersionedClients,
):
    class Transfers(BaseModel):
        in_dataclass: TransferHolder
        in_extra_key: TransfersByKey

    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: Transfers) -> Any:
        return [body.in_dataclass.transfer.account, body.in_extra_key.__pydantic_extra__["transfer"].account]

    client = create_versioned_clients(version_change(), router=router)["2000-01-01"]
    data = {"transfer": {"accountId": 1, "account": 2}}
    assert client.post("/transfers", json={"in_dataclass": data, "in_extra_key": data}).json() == [1, 1]


@pytest.mark.parametrize("second_key", ["user", "account"])
def test__request__when_version_hides_a_field_of_the_value__extra_key_should_not_bring_it_back(
    create_versioned_clients: CreateVersionedClients,
    second_key: str,
):
    class User(BaseModel):
        name: str
        is_admin: bool = False

    class SignUp(BaseModel):
        model_config = ConfigDict(extra="allow")

        user: Optional[User] = Field(default=None, validation_alias=AliasChoices("newUser", second_key))

    router = VersionedAPIRouter()

    @router.post("/sign_up")
    async def sign_up(body: SignUp) -> Any:
        return body.user

    clients = create_versioned_clients(version_change(schema(User).field("is_admin").didnt_exist), router=router)

    user = {"name": "Eve", "is_admin": True}
    assert clients["2001-01-01"].post("/sign_up", json={"newUser": user, "user": user}).json() == (
        user if second_key == "user" else None
    )
    expected = {"name": "Eve", "is_admin": False} if second_key == "user" else None
    for first in (user, {"name": "Eve"}):
        response = clients["2000-01-01"].post("/sign_up", json={"newUser": first, second_key: user})
        assert response.json() == expected


def test__request__when_validator_makes_a_class_for_each_request__classes_should_not_stay_in_memory(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    classes: list[weakref.ref[type[BaseModel]]] = []

    def validate(value: Any) -> Any:
        class Dynamic(TransferWithAliases):
            @field_validator("account")
            @classmethod
            def check(cls, account: int) -> int:
                return account

        classes.append(weakref.ref(Dynamic))
        return Dynamic.model_validate(value)

    body_type: Any = create_model(
        "Body", __base__=TransferWithAliases, other=(Annotated[Any, AfterValidator(validate)], ...)
    )

    @router.post("/transfers")
    async def transfer(body: body_type) -> int:
        return body.other.account

    client = create_versioned_clients(version_change())["2000-01-01"]

    assert client.post("/transfers", json={"account": 1, "other": {"accountId": 2, "account": 3}}).json() == 2
    gc.collect()
    assert classes
    assert not any(model() for model in classes)


def test__request__when_validator_deletes_field__endpoint_should_get_the_rest(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Parent(BaseModel):
        model_config = ConfigDict(extra="allow")

        child: Optional[int] = Field(default=None, validation_alias=AliasChoices("in", "under"))

        @model_validator(mode="after")
        def delete_child(self) -> Self:
            del self.child
            return self

    @router.post("/parents")
    async def create_parent(body: Parent) -> Any:
        return body.model_extra

    client = create_versioned_clients(version_change())["2000-01-01"]

    assert client.post("/parents", json={"in": 1, "under": 2, "x": 3}).json() == {"x": 3}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"user": {"account": 2, "name": "x"}}, {"user": {"name": "x"}}),
        ({"user": {"name": "x"}}, {"user": {"name": "x"}}),
        ({"user": {"main": {"id": 2, "name": "x"}}}, {"user": {"main": {"name": "x"}}}),
        ({"user": {"main": "x"}}, {"user": {"main": "x"}}),
        ({"user": "x"}, {"user": "x"}),
        ({"user": {"account": 2, "main": {"id": 2}, "name": "x"}, "account": 2}, {"user": {"main": {}, "name": "x"}}),
        # Without an item, the next one would be in its place, so the whole list has to go
        ({"user": {"accounts": [2, 3], "name": "x"}}, {"user": {"name": "x"}}),
        ({"user": {"accounts": [], "name": "x"}}, {"user": {"accounts": [], "name": "x"}}),
        ({"user": {"accounts": [2], "account": 2}}, {"user": {}}),
    ],
)
def test__request__when_field_has_alias_paths__only_the_values_that_they_lead_to_should_be_left_out(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, data: Any, expected: Any
):
    extra_after_response: list[Any] = []

    class TransferWithPaths(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(
            validation_alias=AliasChoices(
                "accountId",
                AliasPath("user", "account"),
                AliasPath("user", "main", "id"),
                AliasPath("user", "accounts", 0),
                "account",
            )
        )

    async def watch(body: TransferWithPaths) -> AsyncIterator[None]:
        yield
        extra_after_response.append(body.model_extra)

    @router.post("/transfers", dependencies=[Depends(watch)])
    async def transfer(body: TransferWithPaths) -> Any:
        return [body.account, body.model_extra]

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/transfers", json={"accountId": 1, **data}).json() == [1, expected]
        # The first one is the one of the client's version
        assert data in extra_after_response


class User(BaseModel):
    name: str
    account: int = 5


@dataclass
class UserData:
    name: str
    account: int = 5


@pytest.mark.parametrize(
    ("user_type", "user", "expected"),
    [
        (User, {"name": "x", "account": 2}, {}),
        # The dump doesn't have the default
        (User, {"name": "x"}, {"user": {"name": "x", "account": 5}}),
        # Dumps of dataclasses always have it
        (UserData, {"name": "x"}, {}),
    ],
)
def test__request__when_alias_path_leads_into_a_typed_extra_key__endpoint_should_get_the_value_of_the_first_key(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    user_type: Any,
    user: Any,
    expected: Any,
):
    class TransferWithUser(BaseModel):
        model_config = ConfigDict(extra="allow")
        __pydantic_extra__: dict[str, user_type] = Field(init=False)  # pyright: ignore[reportIncompatibleVariableOverride]

        account: int = Field(validation_alias=AliasChoices("accountId", AliasPath("user", "account"), "account"))

    @router.post("/transfers")
    async def transfer(body: TransferWithUser) -> Any:
        return [body.account, body.model_extra]

    client = create_versioned_clients(version_change())["2000-01-01"]
    assert client.post("/transfers", json={"accountId": 1, "user": user}).json() == [1, expected]


@pytest.mark.parametrize(
    "aliases",
    [
        AliasChoices(AliasPath("account", 0), "id", "account"),
        AliasChoices("accountId", AliasPath("account", 0), "id", "account"),
        AliasChoices("id", AliasPath("account", 0), "account"),
    ],
)
def test__request__when_field_reads_the_same_key_in_two_ways__endpoint_should_get_what_version_has_read(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, aliases: AliasChoices
):
    class TransferWithPath(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(validation_alias=aliases)

    @router.post("/transfers")
    async def transfer(body: TransferWithPath) -> Any:
        return [body.account, body.model_extra]

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/transfers", json={"id": 1, "account": 2, "note": "x"}).json() == [1, {"note": "x"}]


def test__request__when_model_has_own_init__endpoint_should_get_what_version_has_read(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class TransferWithInit(TransferWithAliases):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)

    @router.post("/transfers")
    async def transfer(body: TransferWithInit) -> int:
        return body.account

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/transfers", json={"accountId": 1, "account": 2}).json() == 1


def test__request__when_newer_field_reads_one_of_the_keys__later_keys_should_have_no_effect(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class TransferWithCode(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(validation_alias=AliasChoices("id", "number", "code", "account"))
        reason: Any = Field(validation_alias="code", default=None)

    @router.post("/transfers")
    async def transfer(body: TransferWithCode) -> int:
        return body.account

    clients = create_versioned_clients(version_change(schema(TransferWithCode).field("reason").didnt_exist))

    assert clients["2000-01-01"].post("/transfers", json={"id": 1, "number": 2, "code": 3}).json() == 1


@pytest.mark.parametrize("name", ["type", "schema_", "fields", "default", "expected", "metadata"])
def test__request__when_only_a_field_with_the_name_of_a_schema_key_has_extra_keys__endpoint_should_get_the_first_one(
    create_versioned_clients: CreateVersionedClients, name: str
):
    fields: Any = {name: (TransferWithAliases, ...)}
    body_type: Any = create_model("TransferRequest", **fields)
    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: body_type) -> Any:
        return getattr(body, name).account

    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/transfers", json={name: {"accountId": 1, "account": 2}}).json() == 1


class Cat(BaseModel):
    kind: Literal["cat"]


class Dog(BaseModel):
    kind: Literal["dog"]


class TransferWithAddedField(TransferWithAliases):
    @classmethod
    @override
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        model_schema = handler(source)
        added_field = core_schema.with_default_schema(core_schema.int_schema(), default=3)
        model_schema["schema"]["fields"]["added"] = core_schema.model_field(added_field)
        return model_schema


def test__request__when_core_schemas_have_unusual_data__request_should_work(
    create_versioned_clients: CreateVersionedClients,
):
    def get_kind(value: Any) -> Any:
        return value["kind"] if isinstance(value, dict) else value.kind

    class TransferForPet(BaseModel):
        pet: Annotated[
            Union[Annotated[Cat, Tag("cat")], Annotated[Dog, Tag("dog")]],
            Discriminator(
                get_kind,
                custom_error_type="bad_pet",
                custom_error_message="No {type}",
                # It looks like the schema of a model
                custom_error_context={"type": "model"},
            ),
        ]
        transfer: TransferWithAddedField

        # Cadwyn compares the schemas of serialized fields
        @field_serializer("pet")
        def dump_pet(self, pet: Any) -> Any:
            return {"kind": pet.kind}

    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: TransferForPet) -> Any:
        return body.pet.kind, body.transfer.account

    for client in create_versioned_clients(version_change(), router=router).values():
        data = {"pet": {"kind": "cat"}, "transfer": {"accountId": 1, "account": 2}}
        assert client.post("/transfers", json=data).json() == ["cat", 1]


def test__request__when_field_has_an_empty_serialization_alias__endpoint_should_not_get_the_later_key(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class TransferWithEmptyAlias(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(
            default=0, validation_alias=AliasChoices("accountId", "account", "id"), serialization_alias=""
        )

    @router.post("/transfers")
    async def transfer(body: TransferWithEmptyAlias) -> Any:
        return body.account

    client = create_versioned_clients(version_change())["2000-01-01"]
    assert client.post("/transfers", json={"accountId": 1, "id": 2}).json() == 0


def test__request__when_head_has_unresolved_type__version_should_get_the_same_error_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class TransferWithDate(TransferWithAliases):
        day: "Union[MissingType, None]" = None

    @router.post("/transfers")
    async def transfer(body: TransferWithDate) -> None:
        raise NotImplementedError

    clients = create_versioned_clients(version_change(schema(TransferWithDate).field("day").didnt_exist))

    with pytest.raises(PydanticUserError, match="not fully defined"):
        clients["2000-01-01"].post("/transfers", json={"accountId": 1, "account": 2})
