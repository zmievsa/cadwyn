"""Clients can't set the fields that `didnt_exist` hides in their version, whatever the shape of the body is"""

import copy
import sys
from typing import TYPE_CHECKING, Annotated, Any, Generic, Literal, Union

import pytest
from fastapi import Body, Depends, File, Form, UploadFile
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    Json,
    RootModel,
    model_validator,
)
from typing_extensions import TypeVar

from cadwyn import VersionedAPIRouter
from cadwyn_core.structure import convert_request_to_next_version_for, schema
from cadwyn_core.structure.data import RequestInfo
from tests.conftest import CreateVersionedClients, version_change

if TYPE_CHECKING:
    from decimal import Decimal as MissingType

T = TypeVar("T")


class User(BaseModel):
    name: str = "guest"
    is_admin: bool = False


class UserWithAliases(BaseModel):
    model_config = ConfigDict(validate_by_name=True)

    name: str = Field(default="guest", validation_alias="userName")
    is_admin: bool = Field(default=False, validation_alias=AliasChoices("isAdmin", "admin"))


class RecursiveUser(User):
    friends: list["RecursiveUser"] = []


class Team(BaseModel):
    lead: User
    deputy: Union[User, None] = None
    guest: Union[User, str, None] = None
    members: list[User] = []
    by_role: dict[str, list[User]] = {}


class Page(BaseModel, Generic[T]):
    items: list[T]
    is_admin: bool = False


class Account(BaseModel):
    kind: Literal["account"] = "account"
    is_admin: bool = False


class UserOrItself(RootModel[Union["UserOrItself", None]]):
    pass


class UserWithPath(BaseModel):
    name: str = Field(default="guest", validation_alias=AliasPath("profile", "name"))
    is_admin: bool = Field(default=False, validation_alias=AliasPath("profile", "is_admin"))


class UserWithExtraKeys(User):
    model_config = ConfigDict(extra="allow")


class OldSettings(BaseModel):
    theme: str = "light"


class Settings(BaseModel):
    theme: str = "light"
    is_admin: bool = False


class UserWithSettings(BaseModel):
    settings: Settings


HIDDEN: list[Any] = [
    schema(model).field("is_admin").didnt_exist for model in (User, UserWithAliases, Page, UserWithPath)
]
HIDDEN.append(schema(UserWithSettings).field("settings").had(type=OldSettings))
ADMIN = {"name": "Eve", "is_admin": True}
EVE = {"name": "Eve"}


@pytest.fixture(params=["older version", "HeadVersion"])
def create_client(request: pytest.FixtureRequest, create_versioned_clients: CreateVersionedClients):
    """Return a client of a version that hides the fields, which either an older version or all versions do"""

    def create_client(router: VersionedAPIRouter, **migrations: Any) -> TestClient:
        change = version_change(*HIDDEN)
        if request.param == "HeadVersion":
            clients = create_versioned_clients(
                version_change(**migrations), head_version_changes=[change], router=router
            )
        else:
            clients = create_versioned_clients(version_change(*HIDDEN, **migrations), router=router)
        return clients["2000-01-01"]

    return create_client


SHAPES: list[Any] = [
    (User, ADMIN, EVE),
    (Union[User, None], ADMIN, EVE),
    (Annotated[User, AfterValidator(lambda user: user)], ADMIN, EVE),
    (UserWithAliases, {"userName": "Eve", "isAdmin": True, "admin": True, "is_admin": True}, {"userName": "Eve"}),
    (list[User], [ADMIN, {"name": "Bob"}], [EVE, {"name": "Bob"}]),
    # The keys of dicts can be the same as the ones of fields
    (dict[str, User], {"is_admin": ADMIN}, {"is_admin": EVE}),
    (RootModel[list[User]], [ADMIN], [EVE]),
    (Page[User], {"items": [ADMIN], "is_admin": True}, {"items": [EVE]}),
    (
        RecursiveUser,
        {**ADMIN, "friends": [{**ADMIN, "friends": [ADMIN]}]},
        {**EVE, "friends": [{**EVE, "friends": [EVE]}]},
    ),
    (
        Team,
        {"lead": ADMIN, "deputy": ADMIN, "guest": ADMIN, "members": [ADMIN], "by_role": {"qa": [ADMIN]}},
        {"lead": EVE, "deputy": EVE, "guest": EVE, "members": [EVE], "by_role": {"qa": [EVE]}},
    ),
    (Team, {"lead": ADMIN, "deputy": None, "guest": "Bob"}, {"lead": EVE, "deputy": None, "guest": "Bob"}),
    # Nothing is hidden in these
    (Account, {"is_admin": True}, {"is_admin": True}),
    (list[UserOrItself], [None], [None]),
    (dict[str, Any], ADMIN, ADMIN),
]


@pytest.mark.parametrize(("body_type", "body", "visible_body"), SHAPES)
def test__request_with_several_body_params__client_sends_hidden_fields__migrations_and_endpoint_should_get_the_rest(
    create_client: Any, router: VersionedAPIRouter, body_type: Any, body: Any, visible_body: Any
):
    bodies = []

    @router.post("/users", response_model=None)
    async def create_user(user: Annotated[body_type, Body()], reason: Annotated[int, Body()]) -> Any:
        return repr(user)

    @router.post("/embedded", response_model=None)
    async def create_embedded_user(user: Annotated[body_type, Body(embed=True)]) -> Any:
        return repr(user)

    def migrate(request: RequestInfo) -> None:
        bodies.append(copy.deepcopy(request.body))

    client = create_client(
        router,
        migrate=convert_request_to_next_version_for("/users", ["POST"])(migrate),
        migrate_embedded=convert_request_to_next_version_for("/embedded", ["POST"])(migrate),
    )
    # The version doesn't read these keys, but it doesn't hide them either
    unknown = {"unknown": ADMIN, "is_admin": 1}

    for path, other_params in [("/users", {"reason": "1", **unknown}), ("/embedded", unknown)]:
        response = client.post(path, json={"user": body, **other_params})
        expected = client.post(path, json={"user": visible_body, **other_params})

        assert response.status_code == expected.status_code == 200, response.json()
        assert response.json() == expected.json()
        assert "is_admin=True" not in response.json() or body == visible_body
    assert bodies == [
        *([{"user": visible_body, "reason": "1", **unknown}] * 2),
        *([{"user": visible_body, **unknown}] * 2),
    ]


@pytest.mark.parametrize(("body_type", "body", "visible_body"), SHAPES)
def test__request_body_of_dependency__client_sends_hidden_fields__dependency_should_get_the_rest(
    create_client: Any, router: VersionedAPIRouter, body_type: Any, body: Any, visible_body: Any
):
    async def get_user(user: Annotated[body_type, Body()]) -> Any:
        return user

    # Several dependencies can read the same body
    async def get_same_user(user: Annotated[body_type, Body()]) -> Any:
        return user

    @router.post("/users", response_model=None)
    async def create_user(user: Annotated[Any, Depends(get_user)], same: Annotated[Any, Depends(get_same_user)]) -> Any:
        return [repr(user), repr(same)]

    client = create_client(router)
    response = client.post("/users", json=body)

    assert response.status_code == 200, response.json()
    assert response.json() == client.post("/users", json=visible_body).json()
    assert "is_admin=True" not in response.text or body == visible_body


def test__request_with_several_body_params__client_of_version_with_fields_sends_them__endpoint_should_get_them(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/users", response_model=None)
    async def create_user(user: User, team: Team) -> Any:
        return [user.is_admin, team.lead.is_admin]

    clients = create_versioned_clients(version_change(*HIDDEN))
    body = {"user": ADMIN, "team": {"lead": ADMIN}}

    assert clients["2001-01-01"].post("/users", json=body).json() == [True, True]
    assert clients["2000-01-01"].post("/users", json=body).json() == [False, False]


def test__request_with_several_body_params__fields_are_nested_as_deep_as_pydantic_allows__endpoint_should_get_none(
    create_client: Any, router: VersionedAPIRouter
):
    @router.post("/users")
    async def create_user(user: RecursiveUser, unknown: Any = Body(None)) -> list[bool]:
        flags = [user.is_admin]
        while user.friends:
            user = user.friends[0]
            flags.append(user.is_admin)
        return flags

    user: dict[str, Any] = ADMIN
    # Pydantic rejects data on Windows that is fine on other systems
    depth = 45 if sys.platform == "win32" else 100
    for _ in range(depth):
        user = {**ADMIN, "friends": [user]}
    unknown: list[Any] = []
    for _ in range(500):
        unknown = [unknown]

    response = create_client(router).post("/users", json={"user": user, "unknown": unknown})

    assert response.json() == [False] * (depth + 1)


@pytest.mark.parametrize("has_other_params", [False, True])
def test__form__client_sends_hidden_field__endpoint_should_get_the_rest(
    create_client: Any, router: VersionedAPIRouter, has_other_params: bool
):
    async def get_user(user: Annotated[UserWithAliases, Form()]) -> UserWithAliases:
        return user

    if has_other_params:

        @router.post("/users")
        async def create_user_with_file(
            user: Annotated[UserWithAliases, Form()],
            reasons: Annotated[list[str], Form()],
            # A param can have the key that a model hides
            admin: Annotated[str, Form()],
            file: Annotated[UploadFile, File()],
        ) -> list[Any]:
            return [user.name, user.is_admin, reasons, admin, (await file.read()).decode()]

    else:

        @router.post("/users")
        async def create_user(user: Annotated[UserWithAliases, Depends(get_user)]) -> list[Any]:
            return [user.name, user.is_admin]

    client = create_client(router)
    form = {"userName": "Eve", "isAdmin": "true", "reasons": ["a", "b"], "admin": "no"}
    files = {"file": b"text"} if has_other_params else None
    expected = ["Eve", False, *([["a", "b"], "no", "text"] if has_other_params else [])]

    assert client.post("/users", data=form, files=files).json() == expected
    del form["isAdmin"]
    assert client.post("/users", data=form, files=files).json() == expected


def test__dependency_override__client_sends_hidden_field__endpoint_should_get_it_only_if_override_shows_it(
    create_client: Any, router: VersionedAPIRouter
):
    async def get_name(user: Annotated[Any, Body(embed=True)]) -> Any:
        raise NotImplementedError

    async def get_name_from_shown_data(user: Annotated[Account, Body(embed=True)]) -> str:
        return user.kind

    @router.post("/users")
    async def create_user(
        user: Annotated[User, Body(embed=True)], name: Annotated[str, Depends(get_name)]
    ) -> list[Any]:
        return [user.is_admin, name]

    client = create_client(router)
    client.app.dependency_overrides[get_name] = get_name_from_shown_data
    assert client.post("/users", json={"user": ADMIN}).json() == [True, "account"]

    client.app.dependency_overrides[get_name] = lambda: "Eve"
    assert client.post("/users", json={"user": ADMIN}).json() == [False, "Eve"]


class UserWithUnresolvedType(User):
    """Its type is only imported for type checkers"""

    joined: "Union[MissingType, None]" = None


# FastAPI's type adapters warn about the alias of a param if pydantic builds them later
@pytest.mark.filterwarnings("ignore:The 'alias' attribute")
@pytest.mark.parametrize(
    "instructions",
    [
        [],
        # The version itself has no unresolved types, only the newer ones do
        [schema(UserWithUnresolvedType).field("joined").didnt_exist],
    ],
)
@pytest.mark.parametrize("is_in_dependency", [False, True])
def test__model_with_unresolved_type__client_doesnt_send_its_param__request_should_succeed_without_hidden_fields(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    monkeypatch: pytest.MonkeyPatch,
    instructions: list[Any],
    is_in_dependency: bool,
):
    async def get_other(other: Annotated[Union[UserWithUnresolvedType, None], Body()] = None) -> Any:
        return other

    @router.post("/users")
    async def create_user(user: Annotated[User, Body()], other: Annotated[Any, Depends(get_other)]) -> list[Any]:
        return [user.is_admin, other and other.is_admin]

    @router.post("/users/direct")
    async def create_user_directly(user: User, other: Union[UserWithUnresolvedType, None] = None) -> list[Any]:
        return [user.is_admin, other and other.is_admin]

    path = "/users" if is_in_dependency else "/users/direct"
    clients = create_versioned_clients(version_change(*HIDDEN, *instructions))
    for _ in range(2):
        assert clients["2000-01-01"].post(path, json={"user": ADMIN}).json() == [False, None]
        assert clients["2001-01-01"].post(path, json={"user": ADMIN}).json() == [True, None]

    # E.g. the endpoint has imported the module of the type
    monkeypatch.setitem(globals(), "MissingType", int)
    assert clients["2000-01-01"].post(path, json={"user": ADMIN, "other": ADMIN}).json() == [False, False]


class UserWithBeforeValidator(User):
    @model_validator(mode="before")
    @classmethod
    def validate_before(cls, data: Any) -> Any:
        return data


FORBIDDING = {
    model: schema(model).had(config=ConfigDict(extra="forbid"))
    for model in (User, UserWithBeforeValidator, UserWithExtraKeys, OldSettings)
}


class UserWithNestedPath(BaseModel):
    user: User = Field(validation_alias=AliasPath("data", "user"))


# The changelog and the docs name these, and say for which of them `extra="forbid"` helps
@pytest.mark.parametrize(
    ("body_type", "body", "forbidding_model"),
    [
        (UserWithBeforeValidator, ADMIN, UserWithBeforeValidator),
        (Annotated[User, BeforeValidator(lambda user: user)], ADMIN, User),
        (Union[User, list[User]], ADMIN, User),
        (Union[User, Literal["me"]], ADMIN, User),
        (UserWithNestedPath, {"data": {"user": ADMIN}}, User),
        (tuple[User, ...], [ADMIN], User),
        (Json[User], '{"is_admin": true}', User),
        (UserWithSettings, {"settings": {"is_admin": True}}, OldSettings),
        (UserWithExtraKeys, ADMIN, UserWithExtraKeys),
        (Union[User, dict[str, Any]], ADMIN, None),
        (UserWithPath, {"profile": {"is_admin": True}}, None),
    ],
)
def test__request_with_several_body_params__cadwyn_cant_tell_what_is_hidden__endpoint_should_get_it_unless_forbidden(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    body_type: Any,
    body: Any,
    forbidding_model: Any,
):
    @router.post("/users", response_model=None)
    async def create_user(user: Annotated[body_type, Body()], reason: Annotated[str, Body()]) -> Any:
        return repr(user)

    request = {"user": body, "reason": "why"}
    client = create_versioned_clients(version_change(*HIDDEN), router=router)["2000-01-01"]
    assert "is_admin=True" in client.post("/users", json=request).json()

    if forbidding_model is not None:
        change = version_change(*HIDDEN, FORBIDDING[forbidding_model])
        client = create_versioned_clients(change, router=router)["2000-01-01"]
        assert client.post("/users", json=request).status_code == 422


def test__request_with_several_body_params__another_param_shows_hidden_field_of_same_data__endpoint_should_get_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    async def get_account(user: Annotated[Account, Body(embed=True)]) -> Account:
        return user

    @router.post("/users")
    async def create_user(
        user: Annotated[User, Body(embed=True)], account: Annotated[Account, Depends(get_account)]
    ) -> list[bool]:
        return [user.is_admin, account.is_admin]

    client = create_versioned_clients(version_change(*HIDDEN))["2000-01-01"]

    assert client.post("/users", json={"user": ADMIN}).json() == [True, True]
