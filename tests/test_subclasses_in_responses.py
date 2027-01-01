"""Clients don't get the fields that only a subclass of the response model has"""

import collections
import dataclasses
from typing import Annotated, Any, Generic, Literal, Optional, Union

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, SerializeAsAny, computed_field
from typing_extensions import TypeVar

from cadwyn import VersionedAPIRouter, migrate_response
from cadwyn_core.structure import (
    HeadVersion,
    Version,
    VersionBundle,
    convert_response_to_previous_version_for,
    schema,
)
from cadwyn_core.structure.data import ResponseInfo
from tests.conftest import CreateVersionedClients, version_change

T = TypeVar("T")


class User(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = "Eve"
    full_name: str = Field(default="Eve E", alias="fullName")

    @computed_field
    @property
    def initial(self) -> str:
        return self.name[0]


class UserInDB(User):
    hashed_password: str = "secret"
    aliased: str = Field(default="secret", alias="otherName")

    @computed_field
    @property
    def password_hint(self) -> str:
        return "secret"


class UserOfOtherModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = "Eve"
    fullName: str = "Eve E"  # noqa: N815 # It is the alias in the response model
    initial: str = "E"
    hashed_password: str = "secret"


@dataclasses.dataclass
class UserDataclass:
    name: str = "Eve"
    fullName: str = "Eve E"  # noqa: N815 # It is the alias in the response model
    hashed_password: str = "secret"


class StrictUser(BaseModel):
    name: str = "Eve"


class StrictUserInDB(StrictUser):
    hashed_password: str = "secret"


class Error(BaseModel):
    detail: str


class Team(BaseModel):
    owner: User
    members: list[User] = []
    by_name: dict[str, User] = {}
    pair: tuple[User, int]
    queue: collections.deque[User]


class TeamInDB(Team):
    owner: UserInDB  # ty: ignore[incompatible-mutable-override]
    members: list[UserInDB] = []  # ty: ignore[incompatible-attribute-override]
    by_name: dict[str, UserInDB] = {}  # ty: ignore[incompatible-attribute-override]
    pair: tuple[UserInDB, int]  # ty: ignore[incompatible-mutable-override]
    queue: collections.deque[UserInDB]  # ty: ignore[incompatible-attribute-override]


class Holder(BaseModel):
    data: Any


class UserHolder(BaseModel):
    data: User


class UserAsMetadata(BaseModel):
    """The schemas of pydantic have a key with the name of its field, too"""

    metadata: User


class UsersWithCount(BaseModel):
    model_config = ConfigDict(extra="allow")

    users: Annotated[Any, PlainSerializer(lambda users: {"count": len(users)})]


class SerializedAsAny(BaseModel):
    user: SerializeAsAny[User]


class Page(BaseModel, Generic[T]):
    model_config = ConfigDict(extra="allow")

    items: list[T]


class AllOf(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["all"] = "all"
    filters: "list[Annotated[Union[AllOf, AnyOf], Field(discriminator='kind')]]" = []


class AnyOf(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["any"] = "any"
    filters: "list[Annotated[Union[AllOf, AnyOf], Field(discriminator='kind')]]" = []


class AllOfInDB(AllOf):
    hashed_password: str = "secret"
    filters: "list[Annotated[Union[AllOfInDB, AnyOfInDB], Field(discriminator='kind')]]" = []  # ty: ignore[incompatible-attribute-override]


class AnyOfInDB(AnyOf):
    hashed_password: str = "secret"
    filters: "list[Annotated[Union[AllOfInDB, AnyOfInDB], Field(discriminator='kind')]]" = []  # ty: ignore[incompatible-attribute-override]


def make_deep_filter() -> Union[AllOf, AnyOf]:
    """Return models of a union that refer to each other, deep enough to take minutes if each level doubles the work"""
    deep_filter: Union[AllOf, AnyOf] = AllOfInDB()
    for level in range(24):
        deep_filter = (AnyOfInDB, AllOfInDB)[level % 2](filters=[deep_filter])
    return deep_filter


def user_in_db() -> UserInDB:
    return UserInDB(extra="extra")


@pytest.mark.parametrize(
    ("content", "response_model"),
    [
        (user_in_db(), User),
        (user_in_db(), Optional[User]),
        (user_in_db(), Union[User, Error]),
        (user_in_db(), Union[Error, dict[str, Any], User]),
        (StrictUserInDB(), Union[dict[str, Any], StrictUser]),
        ([user_in_db()], list[User]),
        ({"a": user_in_db()}, dict[str, User]),
        (UserOfOtherModel(extra="secret"), User),
        (UserDataclass(), User),
        (Holder(data=UserDataclass()), UserHolder),
        (Holder(data=user_in_db()), UserHolder),
        (UserAsMetadata(metadata=user_in_db()), UserAsMetadata),
        (
            TeamInDB(
                owner=user_in_db(),
                members=[user_in_db()],
                by_name={"a": user_in_db()},
                pair=(user_in_db(), 1),
                queue=collections.deque([user_in_db()]),
            ),
            Team,
        ),
        (UsersWithCount(users=[UserInDB()]), UsersWithCount),
        (Page[UserInDB](items=[user_in_db()], total=1), Page[User]),
        (make_deep_filter(), AllOf),
    ],
)
def test__response_model_with_extra_keys__endpoint_returns_other_class__should_leave_out_its_fields_as_fastapi_does(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, content: Any, response_model: Any
):
    app = FastAPI()
    for app_or_router in (app, router):
        app_or_router.add_api_route("/user", lambda: content, response_model=response_model)
    expected = TestClient(app).get("/user").json()
    assert "secret" not in str(expected)

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/user").json() == expected


@pytest.mark.parametrize(
    ("content", "response_model"),
    [
        (user_in_db(), SerializeAsAny[User]),
        (SerializedAsAny(user=user_in_db()), SerializedAsAny),
        (Holder(data=user_in_db()), Holder),
        (StrictUserInDB(), Union[Error, Any]),
        (user_in_db().model_dump(), User),
        ({**user_in_db().model_dump(), "initial": "E"}, Union[Error, User]),
    ],
)
def test__response_model_with_extra_keys__fastapi_sends_fields_of_subclass__should_send_them_too(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, content: Any, response_model: Any
):
    app = FastAPI()
    for app_or_router in (app, router):
        app_or_router.add_api_route("/user", lambda: content, response_model=response_model)
    expected = TestClient(app).get("/user").json()
    assert "secret" in str(expected)

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/user").json() == expected


class Account(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = "Eve"
    email: str = "eve@example.com"
    internal_note: str = "secret"


class AccountInDB(Account):
    street: str = "Main Street"
    city: str = "Springfield"
    hashed_password: str = "secret"
    token: Annotated[str, PlainSerializer(lambda _: "***", when_used="json")] = "secret"


def test__response_model_with_extra_keys__migration_uses_fields_of_subclass__client_should_only_get_what_it_adds(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/accounts", response_model=list[Account])
    async def get_accounts() -> Any:
        return [AccountInDB(extra="extra"), AccountInDB(name="Bob")]

    @convert_response_to_previous_version_for("/accounts", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        for account in response.body:
            assert account["hashed_password"] == "secret"
            account["address"] = f"{account['street']}, {account['city']}"
            account["street_name"] = account["street"]
            account["token_copy"] = account["token"]
            account["city"] = account["city"].upper()
        response.body.reverse()

    clients = create_versioned_clients(
        version_change(
            schema(Account).field("address").existed_as(type=str),
            schema(Account).field("email").didnt_exist,
            migrate=migrate,
        ),
        head_version_changes=[version_change(schema(Account).field("internal_note").didnt_exist)],
    )

    assert clients["2001-01-01"].get("/accounts").json() == [
        {"name": "Eve", "email": "eve@example.com", "extra": "extra"},
        {"name": "Bob", "email": "eve@example.com"},
    ]
    added_keys = {
        "address": "Main Street, Springfield",
        "street_name": "Main Street",
        "token_copy": "***",
        "city": "SPRINGFIELD",
    }
    assert clients["2000-01-01"].get("/accounts").json() == [
        # A newer version documents the email, so it's an extra key like those that clients of this version always got
        {"name": "Bob", "email": "eve@example.com", **added_keys},
        {"name": "Eve", "email": "eve@example.com", "extra": "extra", **added_keys},
    ]


class Settings(BaseModel):
    theme: str = "dark"
    tags: list[str] = ["a"]


class AccountWithSettings(Account):
    changed: Settings = Settings()
    changed_tags: Settings = Settings()
    replaced: Settings = Settings()
    unchanged: Settings = Settings()
    number: int = 1

    @computed_field
    @property
    def computed(self) -> list[dict[str, str]]:
        return [{"key": "secret"}]


def test__response_model_with_extra_keys__migration_changes_nested_values_of_subclass__should_only_send_these_fields(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/account", response_model=Account)
    async def get_account() -> Any:
        return AccountWithSettings()

    @convert_response_to_previous_version_for("/account", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body["changed"]["theme"] = "light"
        response.body["changed_tags"]["tags"].append("b")
        response.body["replaced"] = "dark"
        response.body["unchanged"]["theme"] = "DARK".lower()
        response.body["number"] = "1"

    clients = create_versioned_clients(version_change(migrate=migrate))

    account = Account().model_dump()
    assert clients["2001-01-01"].get("/account").json() == account
    assert clients["2000-01-01"].get("/account").json() == {
        **account,
        "changed": {"theme": "light", "tags": ["a"]},
        "changed_tags": {"theme": "dark", "tags": ["a", "b"]},
        "replaced": "dark",
        "number": "1",
    }


def test__response_model_with_extra_keys__version_has_field_of_subclass__should_send_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/account", response_model=Account)
    async def get_account() -> Any:
        return AccountInDB()

    clients = create_versioned_clients(version_change(schema(Account).field("street").existed_as(type=str)))

    assert "street" not in clients["2001-01-01"].get("/account").json()
    assert clients["2000-01-01"].get("/account").json() == {
        "name": "Eve",
        "email": "eve@example.com",
        "internal_note": "secret",
        "street": "Main Street",
    }


def test__migrate_response__body_is_of_subclass__should_leave_out_its_fields():
    versions = VersionBundle(HeadVersion(), Version("2001-01-01", version_change()), Version("2000-01-01"))

    for version in ("2001-01-01", "2000-01-01"):
        response = migrate_response(versions, Account, body=AccountInDB(), version=version)
        assert response.body.model_dump() == Account().model_dump()
