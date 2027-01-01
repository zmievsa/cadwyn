"""If a client sends several keys of a field, every request works as if it had only sent the first one"""

from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Annotated, Any, Optional, Union

import pytest
from fastapi import Body, Depends, Form, Request
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    InstanceOf,
    PlainSerializer,
    RootModel,
    create_model,
    field_serializer,
    model_serializer,
    model_validator,
)
from typing_extensions import TypedDict

from cadwyn import Cadwyn, VersionBundle, VersionChange, VersionedAPIRouter, migrate_request
from cadwyn_core.structure import convert_request_to_next_version_for, schema
from cadwyn_core.structure.data import RequestInfo
from tests.conftest import CreateVersionedClients, version_change, versions

# These models have fields that only the settings of Cadwyn 9.3 pass on
pytestmark = pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields:UserWarning")


class Kind(Enum):
    bank = "bank"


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


class TransferWithoutNone(BaseModel):
    """Its dump doesn't have the account if it's None, so the latest model would look for the other keys"""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    account: Optional[int] = Field(default=0, alias="accountId")

    @model_serializer(mode="wrap")
    def leave_out_none(self, handler: Any) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


def account_in_old_version() -> type[VersionChange]:
    return version_change(
        schema(Transfer).field("account").had(validation_alias="accountId"),
        schema(TransferWithAliases).field("account").had(validation_alias=AliasChoices("account", "accountId")),
    )


BodyModel = Union[
    type[TransferWithAliases],
    type[TransferByName],
    type[TransferWithPath],
    type[TransferWithSerializer],
    type[TransferWithExcludedField],
    type[TransferWithoutName],
    type[TransferWithValidator],
    type[TransferWithoutNone],
]


def create_router(model: Any) -> VersionedAPIRouter:
    class Nested(BaseModel):
        day: date = date(2000, 1, 1)
        transfer: model
        by_name: dict[str, model]
        queue: deque[model]
        root: RootModel[list[model]]
        kind: Kind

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


def get_requests(data: Any) -> list[tuple[str, dict[str, Any]]]:
    nested_data = {"transfer": data, "by_name": {"a": data}, "queue": [data], "root": [data], "kind": "bank"}
    requests: list[tuple[str, dict[str, Any]]] = [("/model", {"json": data}), ("/nested", {"json": nested_data})]
    has_nested_values = any(isinstance(value, dict) for value in data.values())
    # A form can't have nested values
    return requests if has_nested_values else [*requests, ("/form", {"data": data})]


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (TransferWithAliases, {"accountId": 1, "account": 2}),
        (TransferWithPath, {"accountId": 1, "from": {"id": 2}}),
        (TransferWithPath, {"from": {"id": 1}, "account": 2}),
        (TransferWithSerializer, {"accountId": 1, "account": 2}),
    ],
)
def test__request__when_client_sends_several_keys_of_a_field__endpoint_should_get_the_value_that_fastapi_gives_it(
    create_versioned_clients: CreateVersionedClients, model: BodyModel, data: Any
):
    client = create_versioned_clients(version_change(), router=create_router(model))["2001-01-01"]

    other_requests: list[tuple[str, dict[str, Any]]] = [
        ("/embedded", {"json": {"body": data}}),
        # Models in dataclasses are the latest ones in every version
        ("/dataclass", {"json": {"transfer": data}}),
        # Cadwyn passes models in lists on by their attributes, not by their paths
        *([("/list", {"json": [data]})] if model is not TransferWithPath else []),
    ]
    for path, request in (*get_requests(data), *other_requests):
        response = client.post(path, **request)
        assert response.status_code == 200, (path, response.json())
        assert set(response.json()) == {1}, path


@pytest.mark.parametrize("second_value", [1, 2])
@pytest.mark.parametrize(
    ("model", "first", "second_key", "expected"),
    [
        (TransferWithAliases, {"accountId": 1}, "account", 1),
        # Cadwyn has never read the field if a client only sends the first key of these
        (TransferByName, {"accountId": 1}, "account", 0),
        (TransferWithExcludedField, {"accountId": 1}, "account", 0),
        (TransferWithoutName, {"accountId": 1}, "from", 0),
        (TransferWithValidator, {"accountId": 1}, "from", 0),
        (TransferWithoutNone, {"accountId": None}, "account", 0),
    ],
)
def test__request__when_client_sends_several_keys_of_a_field__endpoint_should_get_the_same_as_from_the_first_key(
    create_versioned_clients: CreateVersionedClients,
    model: BodyModel,
    first: dict[str, Any],
    second_key: str,
    expected: int,
    second_value: int,
):
    clients = create_versioned_clients(version_change(), router=create_router(model))
    second = {second_key: {"id": second_value} if second_key == "from" else second_value}

    for client in clients.values():
        for path, request in get_requests({**first, **second}):
            # Forms can't have None
            if path != "/form" or None not in first.values():
                assert set(client.post(path, **request).json()) == {expected}, path
        assert client.post("/model", json=first).json() == [expected]


@pytest.mark.filterwarnings("ignore:.*uses the dataclass NestedDataclass:FutureWarning")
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


def test__request__when_version_has_field_under_another_name__endpoint_should_get_the_value_of_the_first_key(
    create_versioned_clients: CreateVersionedClients,
):
    class Payment(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(default=0, validation_alias=AliasChoices("accountId", "id", "account"))

    router = VersionedAPIRouter()

    @router.post("/payments")
    async def pay(body: Payment) -> Any:
        return body.account

    @convert_request_to_next_version_for(Payment)
    def rename(request: RequestInfo) -> None:
        request.body["account"] = request.body.pop("acct")

    change = version_change(schema(Payment).field("account").had(name="acct"), rename=rename)
    for client in create_versioned_clients(change, router=router).values():
        assert client.post("/payments", json={"accountId": 1, "id": 2}).json() == 1


def test__request__when_client_sends_the_key_that_the_dump_has_the_field_under__migration_should_get_the_field(
    create_versioned_clients: CreateVersionedClients,
):
    """Migrations move the field from there, so the endpoint would get the extra key, which no version reads"""

    class Renamed(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(default=0, validation_alias=AliasChoices("accountId", "account"))

    class Moved(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(default=0, validation_alias="accountId")

    router = VersionedAPIRouter()

    @router.post("/renamed")
    async def post_renamed(body: Renamed) -> Any:
        return body.account

    @router.post("/moved")
    async def post_moved(body: Moved) -> Any:
        return body.account

    @convert_request_to_next_version_for(Renamed)
    def rename(request: RequestInfo) -> None:
        request.body["account"] = request.body.pop("acct")

    @convert_request_to_next_version_for(Moved)
    def move(request: RequestInfo) -> None:
        request.body["accountId"] = request.body.pop("account")

    change = version_change(schema(Renamed).field("account").had(name="acct"), rename=rename, move=move)
    client = create_versioned_clients(change, router=router)["2000-01-01"]

    assert client.post("/renamed", json={"accountId": 1, "acct": 9}).json() == 1
    assert client.post("/moved", json={"accountId": 1, "account": 9}).json() == 1


@pytest.mark.parametrize(
    ("field", "data", "expected"),
    [
        (Field(default=0, validation_alias="accountId"), {"account": 9}, 9),
        (Field(default=0, validation_alias=AliasChoices("accountId", "id")), {"account": 9}, 9),
        (
            Field(default=0, validation_alias=AliasChoices("accountId", "id")),
            {"accountId": 0, "id": 5, "account": 9},
            0,
        ),
        (Field(validation_alias="accountId"), {"accountId": 1, "account": 9}, 1),
        (Field(default=0, validation_alias="accountId", serialization_alias="account"), {"account": 9}, 9),
        # Cadwyn can't tell whether the client has also sent the field. Checks get the default in both cases.
        (Field(default=0, validation_alias="accountId"), {"accountId": 0, "account": 9}, 9),
        (Field(default_factory=int, validation_alias="accountId"), {"account": 9}, 9),
        (Field(default_factory=int, validation_alias="accountId"), {"accountId": 1, "account": 9}, 9),
        # The field looks like the client has sent it, because its value isn't the default
        (Field(default="0", validate_default=True, validation_alias="accountId"), {"account": 9}, 0),
    ],
)
def test__request__when_client_sends_the_name_of_a_field_that_no_version_reads_it_from__migration_should_get_the_key_unless_the_field_is_sent(  # noqa: E501
    create_versioned_clients: CreateVersionedClients, field: Any, data: dict[str, Any], expected: int
):
    """Pydantic says that a field is set if there's an extra key with its name"""
    model: Any = create_model("Model", __config__=ConfigDict(extra="allow"), account=(int, field))

    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: model) -> Any:
        return body.account

    @convert_request_to_next_version_for(model)
    def move(request: RequestInfo) -> None:
        request.body["accountId"] = request.body.pop("account")

    client = create_versioned_clients(version_change(move=move), router=router)["2000-01-01"]
    assert client.post("/transfers", json=data).json() == expected


def test__request__when_client_only_sends_the_name_of_a_field_that_isnt_its_key__endpoint_should_get_the_key(
    create_versioned_clients: CreateVersionedClients,
):
    class Payment(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(default=0, validation_alias="accountId")

    router = VersionedAPIRouter()

    @router.post("/payments")
    async def pay(body: Payment) -> Any:
        return body.account, body.model_extra

    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/payments", json={"account": 9}).json() == [0, {"account": 9}]


def test__request__when_the_key_that_the_dump_has_the_field_under_is_of_another_field__endpoint_should_get_both_fields(
    create_versioned_clients: CreateVersionedClients,
):
    class Swapped(BaseModel):
        model_config = ConfigDict(extra="allow")

        account: int = Field(default=0, validation_alias=AliasChoices("accountId", "id"), serialization_alias="id")
        owner: int = Field(default=0, validation_alias=AliasPath("account", "owner"), serialization_alias="owner")
        other: int = Field(default=0, validation_alias="x", serialization_alias="account")

    router = VersionedAPIRouter()

    @router.post("/swapped")
    async def post_swapped(body: Swapped) -> Any:
        return body.account, body.model_extra

    for client in create_versioned_clients(version_change(), router=router).values():
        data = {"accountId": 1, "id": 2, "x": 3, "account": {"name": "y"}}
        assert client.post("/swapped", json=data).json() == [1, {"account": {"name": "y"}}]


def test__request__when_validator_adds_another_key_of_the_field__endpoint_should_get_the_same_as_from_the_first_key(
    create_versioned_clients: CreateVersionedClients,
):
    """Cadwyn can't tell such a key from one that the client has sent"""

    class Copied(TransferWithoutName):
        @model_validator(mode="before")
        @classmethod
        def add_key(cls, data: dict[str, Any]) -> dict[str, Any]:
            return {**data, "from": {"id": data["accountId"]}} if "accountId" in data else data

    class CopiedWithName(TransferWithAliases):
        @model_validator(mode="before")
        @classmethod
        def add_key(cls, data: dict[str, Any]) -> dict[str, Any]:
            return {**data, "account": data["accountId"]} if "accountId" in data else data

    router = VersionedAPIRouter()

    @router.post("/copied")
    async def post_copied(body: Copied) -> Any:
        return body.account

    @router.post("/copied_with_name")
    async def post_copied_with_name(body: CopiedWithName) -> Any:
        return body.account

    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/copied", json={"accountId": 1}).json() == 0
        assert client.post("/copied_with_name", json={"accountId": 1}).json() == 1


def test__request__when_version_has_another_model_in_the_field__second_key_should_not_bring_hidden_fields_back(
    create_versioned_clients: CreateVersionedClients,
):
    class Profile(BaseModel):
        name: str
        is_admin: bool = False

    class SignUp(BaseModel):
        model_config = ConfigDict(extra="allow")

        profile: Profile = Field(validation_alias=AliasChoices("userProfile", "profile"))

    router = VersionedAPIRouter()

    @router.post("/sign_up")
    async def sign_up(body: SignUp) -> Any:
        return body.profile.is_admin

    clients = create_versioned_clients(version_change(schema(Profile).field("is_admin").didnt_exist), router=router)

    user = {"name": "Eve", "is_admin": True}
    for first in (user, {"name": "Eve"}):
        data = {"userProfile": first, "profile": user}
        assert clients["2000-01-01"].post("/sign_up", json=data).json() is False
        assert clients["2001-01-01"].post("/sign_up", json=data).json() is first.get("is_admin", False)


@pytest.mark.parametrize(
    ("old_keys", "expected"),
    [
        (("roleName", "role"), "viewer"),
        # The latest model reads these from other keys or in another order, so it gets all of them
        (("role", "roleName"), "viewer"),
        (("roleName", "role", "old_role"), "admin"),
    ],
)
def test__request__when_version_has_a_model_that_the_latest_body_lacks__it_should_only_lose_keys_read_in_the_same_order(
    create_versioned_clients: CreateVersionedClients, old_keys: tuple[str, ...], expected: str
):
    class User(BaseModel):
        model_config = ConfigDict(extra="allow")

        role: str = Field(default="guest", validation_alias=AliasChoices("roleName", "role"))

    class OldUser(BaseModel):
        model_config = ConfigDict(extra="allow")

        role: str = Field(default="guest", validation_alias=AliasChoices(*old_keys))

    class SignUp(BaseModel):
        user: User

    router = VersionedAPIRouter()

    @router.post("/sign_up")
    async def sign_up(body: SignUp) -> Any:
        return body.user.role

    clients = create_versioned_clients(version_change(schema(SignUp).field("user").had(type=OldUser)), router=router)

    data = {"user": {"roleName": "viewer", "role": "admin"}}
    assert clients["2000-01-01"].post("/sign_up", json=data).json() == expected
    assert clients["2001-01-01"].post("/sign_up", json=data).json() == "viewer"


def test__request__when_client_sends_several_keys_of_a_field__migrations_and_endpoint_should_get_all_other_keys(
    create_versioned_clients: CreateVersionedClients,
):
    extra_after_response: list[Any] = []

    async def watch(body: TransferWithAliases) -> AsyncIterator[None]:
        yield
        extra_after_response.append(body.model_extra)

    router = VersionedAPIRouter()

    @router.post("/watched", dependencies=[Depends(watch)])
    async def post_watched(body: TransferWithAliases) -> Any:
        return body.account, body.model_extra

    @convert_request_to_next_version_for(TransferWithAliases)
    def migrate(request: RequestInfo) -> None:
        assert request.body == {"account": 1, "note": "x"}

    client = create_versioned_clients(version_change(migrate=migrate), router=router)["2000-01-01"]

    # Also if the second key has the same value
    for second_value in (1, 2):
        response = client.post("/watched", json={"accountId": 1, "account": second_value, "note": "x"})
        assert response.json() == [1, {"note": "x"}]
        # The first one is the one of the client's version
        assert {"account": second_value, "note": "x"} in extra_after_response


class Source(BaseModel):
    account: int


class TransferWithPaths(BaseModel):
    model_config = ConfigDict(extra="allow")

    account: int = Field(
        default=0,
        validation_alias=AliasChoices(
            "accountId",
            AliasPath("user", "account"),
            AliasPath("accounts", 0),
            AliasPath("users", -1, "account"),
            AliasPath("users", -1, "accounts", 0),
            "account",
        ),
    )


class TransferWithPathsAndTypedExtraKeys(TransferWithPaths):
    __pydantic_extra__: dict[str, Union[Source, list[Source], str]] = Field(init=False)  # ty: ignore[incompatible-mutable-override]


@pytest.mark.parametrize(
    ("model", "extra", "expected_extra"),
    [
        (TransferWithPaths, {"user": {"account": 2, "name": "x"}}, {"user": {"name": "x"}}),
        (TransferWithPaths, {"user": {"name": "x"}}, {"user": {"name": "x"}}),
        (TransferWithPaths, {"user": "x", "users": "x", "accounts": {"0": 2}}, None),
        (TransferWithPaths, {"user": [{"account": 2}], "users": [], "accounts": []}, None),
        # Without the item, the next one would be at its index
        (TransferWithPaths, {"accounts": [2, 3], "note": "x"}, {"note": "x"}),
        (
            TransferWithPaths,
            {"users": [{"account": 2}, {"account": 3, "accounts": [4, 5], "name": "x"}]},
            {"users": [{"account": 2}, {"name": "x"}]},
        ),
        # Cadwyn can't copy an object without one of its attributes
        (TransferWithPathsAndTypedExtraKeys, {"user": {"account": 2}, "note": "x"}, {"note": "x"}),
        (TransferWithPathsAndTypedExtraKeys, {"users": [{"account": 2}], "note": "x"}, {"note": "x"}),
    ],
)
def test__request__when_field_can_be_a_part_of_another_value__endpoint_should_get_the_rest_of_it(
    create_versioned_clients: CreateVersionedClients, model: Any, extra: Any, expected_extra: Any
):
    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: model) -> Any:
        return body.account, body.model_extra

    for client in create_versioned_clients(version_change(), router=router).values():
        response = client.post("/transfers", json={"accountId": 1, **extra})
        assert response.json() == [1, extra if expected_extra is None else expected_extra]


class Booking(BaseModel):
    model_config = ConfigDict(extra="allow")

    day: date = Field(validation_alias=AliasChoices("date", "day"))
    dishes: list[int] = Field(validation_alias=AliasChoices("dishes[]", "dishes"))


class Cancellation(BaseModel):
    booking_id: int


BOOKING = {"date": "2020-01-01", "day": "2020-01-01", "dishes[]": "1", "dishes": "2"}
BOOKING_WITH_LISTS = {"date": ["x", "2020-01-01"], "day": ["y", "z"], "dishes[]": ["1", "2"], "dishes": "3"}


@pytest.mark.parametrize(
    ("form_type", "form", "dishes"),
    [
        (Booking, BOOKING, [1]),
        (Booking, {**BOOKING, "dishes": "1"}, [1]),
        (Booking, BOOKING_WITH_LISTS, [1, 2]),
        (Union[Booking, Cancellation], BOOKING_WITH_LISTS, [1, 2]),
    ],
)
def test__form__when_client_sends_several_keys_of_a_field__endpoint_should_get_the_value_of_the_first_one(
    create_versioned_clients: CreateVersionedClients, form_type: Any, form: Any, dishes: list[int]
):
    router = VersionedAPIRouter()

    @router.post("/bookings")
    async def book(body: Annotated[form_type, Form()]) -> Any:
        return body.day, body.dishes

    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/bookings", data=form).json() == ["2020-01-01", dishes]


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
        sizes.append(str(request.body).count("title"))

    client = create_versioned_clients(version_change(measure=measure), router=router)["2000-01-01"]
    page: dict[str, Any] = {"title": "0"}
    for index in range(1, 17):
        page = {"title": str(index), "in": page, "under": page, "comments": [{"title": "a"}], "replies": []}

    assert client.post("/pages", json=page).json() == "16"
    assert sizes == [1 + 2 * 16]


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
        (
            Annotated[list[TransferWithAliases], AfterValidator(lambda transfers: transfers[::-1])],
            [{"accountId": 1, "account": 2}, {"accountId": 2, "account": 1}],
            # Both the version and the latest model have turned the list around
            [1, 2],
        ),
        # The same object is at both places
        (
            Annotated[list[TransferWithAliases], AfterValidator(lambda transfers: [transfers[0], transfers[0]])],
            [{"accountId": 1, "account": 2}],
            [1, 1],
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
    __pydantic_extra__: dict[str, TransferWithAliases] = Field(init=False)  # ty: ignore[incompatible-mutable-override]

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


@pytest.mark.parametrize("set_type", [set, frozenset])
def test__request__when_serializer_makes_a_list_of_a_set_of_models__migration_should_get_the_value_of_the_first_key(
    create_versioned_clients: CreateVersionedClients, set_type: Any
):
    """Python can't put the dicts of the dump into a set, so these requests fail without the serializer"""

    class Transfers(BaseModel):
        transfers: Annotated[set_type[TransferWithPath], PlainSerializer(lambda transfers: list(transfers))]

    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: Transfers) -> Any:
        return [transfer.account for transfer in body.transfers]

    @convert_request_to_next_version_for(Transfers)
    def add_fee(request: RequestInfo) -> None:
        request.body["transfers"] = [{"account": transfer["account"] + 100} for transfer in request.body["transfers"]]

    clients = create_versioned_clients(version_change(add_fee=add_fee), router=router)
    data = {"transfers": [{"accountId": 1, "account": 2}]}
    assert clients["2000-01-01"].post("/transfers", json=data).json() == [101]


def test__request__when_only_a_field_with_the_name_of_a_schema_key_has_extra_keys__endpoint_should_get_the_first_one(
    create_versioned_clients: CreateVersionedClients,
):
    class TransferRequest(BaseModel):
        # The schemas of pydantic have a key with this name, too
        metadata: TransferWithAliases

    router = VersionedAPIRouter()

    @router.post("/transfers")
    async def transfer(body: TransferRequest) -> Any:
        return body.metadata.account

    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/transfers", json={"metadata": {"accountId": 1, "account": 2}}).json() == 1


def test__migrate_request__when_body_has_several_keys_of_a_field__should_return_the_value_of_the_first_one():
    body = {"accountId": 1, "account": 2, "note": "x"}
    migrated = migrate_request(
        VersionBundle(*versions(version_change())), TransferWithAliases, body=body, version="2000-01-01"
    )

    assert migrated.body.account == 1
    assert migrated.body.model_extra == {"note": "x"}
    assert body == {"accountId": 1, "account": 2, "note": "x"}
