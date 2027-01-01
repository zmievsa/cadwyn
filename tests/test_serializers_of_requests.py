"""Endpoints get the values that clients have sent, whatever the serializers of the request models make of them"""

import copy
import itertools
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from functools import partial
from types import SimpleNamespace
from typing import Annotated, Any, Literal, Optional, Union

import pytest
from fastapi import Body, Depends, FastAPI, Form, Request
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    AnyUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    Json,
    PlainSerializer,
    RootModel,
    SecretStr,
    StringConstraints,
    ValidationInfo,
    create_model,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError, PydanticUseDefault
from typing_extensions import Self, TypeAliasType, override

from cadwyn import VersionedAPIRouter
from cadwyn.exceptions import CadwynHeadRequestValidationError
from cadwyn.structure import _client_values, convert_request_to_next_version_for, enum, schema
from cadwyn.structure.data import RequestInfo
from tests.conftest import CreateVersionedClients, version_change

Masked = Annotated[str, PlainSerializer(lambda _: "***")]
TagsAlias = TypeAliasType("TagsAlias", Annotated[tuple[str, ...], PlainSerializer(list)])


def make_prefix_validator(prefix: str) -> Callable[[str], str]:
    def remove_prefix(value: str) -> str:
        return value.removeprefix(prefix)

    return remove_prefix


class Prefix:
    def __init__(self, prefix: str) -> None:
        super().__init__()
        self.prefix = prefix

    def remove(self, value: str) -> str:
        return make_prefix_validator(self.prefix)(value)


class Vector:
    """Its values can't tell whether they are equal"""

    def __init__(self, value: Any) -> None:
        super().__init__()
        self.items = value.items if isinstance(value, Vector) else value

    @override
    def __eq__(self, other: object) -> Any:
        raise TypeError

    __hash__ = None  # pyright: ignore[reportAssignmentType]

    @override
    def __repr__(self) -> str:
        return f"Vector({self.items})"


def mask(value: str) -> str:
    return "***"


# Not a module of pydantic
mask.__module__ = "pydantic_models"


class Role(str, Enum):
    user = "user"
    admin = "admin"


class LoginWithRole(BaseModel):
    role: Annotated[Role, PlainSerializer(lambda _: Role.admin)]
    password: Annotated[str, PlainSerializer(mask)]


class FormWithMasks(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    pin: Annotated[int, PlainSerializer(lambda _: 0)]
    password: Masked
    codes: list[Masked] = []
    pins: list[Annotated[int, PlainSerializer(lambda _: 0)]] = []
    note: Masked = "nothing"


class Login(BaseModel):
    name: str = ""
    password: str

    @field_serializer("password")
    def mask_password(self, value: str) -> str:
        return "***"


class LoginWithMaskedFields(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    password: Annotated[Masked, Field(validation_alias=AliasChoices("userPassword", "pass"))] = ""
    passwords: list[Masked] = []
    by_name: dict[str, Masked] = {}
    pair: Annotated[tuple[str, int], PlainSerializer(lambda _: ("***", 0))] = ("", 0)
    nothing: Annotated[Optional[str], PlainSerializer(lambda _: None)] = None
    number: Annotated[int, PlainSerializer(lambda _: 0)] = 1
    secret: SecretStr = SecretStr("")
    list_as_text: Annotated[list[str], PlainSerializer(lambda value: f"{len(value)} items")] = []
    webhook: Annotated[Optional[HttpUrl], PlainSerializer(lambda _: "https://example.com/***")] = None
    webhooks: list[Annotated[AnyUrl, PlainSerializer(lambda _: "***")]] = []
    vector: Annotated[Any, BeforeValidator(lambda value: Vector(value)), PlainSerializer(Vector, return_type=Any)] = (
        None
    )
    token: Annotated[
        Optional[str], AfterValidator(make_prefix_validator("token-")), PlainSerializer(lambda _: "***")
    ] = None
    email: str = ""

    @field_validator("email")
    @classmethod
    def check_email(cls, value: str) -> str:
        assert "@" in value
        return value

    @field_serializer("email")
    def mask_email(self, value: str) -> str:
        return "***@example.com"


class LoginAsText(BaseModel):
    password: str
    scopes: dict[str, list[str]] = {}

    @model_serializer
    def to_text(self) -> str:
        return "login"


class LoginWithMaskingModelSerializer(BaseModel):
    name: str = ""
    password: str
    backup: Optional[Login] = None
    tags: list[str] = []

    @model_serializer(mode="wrap")
    def mask(self, handler: Callable[[Any], Any]) -> Any:
        return {**handler(self), "password": "***", "tags": ["***"]}


class LoginWithOverriddenDump(BaseModel):
    password: str

    @override
    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        return {**BaseModel.model_dump(self, **kwargs), "password": "***"}


class LoginThatChecksPassword(Login):
    @model_validator(mode="after")
    def check_password(self) -> Self:
        assert self.password != self.name
        return self


class LoginWithConvertedName(Login):
    """The order of its items isn't the one of the client"""

    items: list[Login] = []

    @model_validator(mode="after")
    def sort(self) -> Self:
        self.items.sort(key=lambda login: login.name)
        return self


class Logins(RootModel[Any]):
    root: list[Login]


class Nested(BaseModel):
    login: Optional[Login] = None
    logins: list[Login] = []
    by_name: dict[int, Login] = {}
    root: Optional[Logins] = None
    as_text: Optional[LoginAsText] = None
    checked: Optional[LoginThatChecksPassword] = None
    friends: list["Nested"] = []
    # Pydantic puts this serializer on a reference to the model
    reference: Annotated[Optional[Login], PlainSerializer(lambda _: None)] = None


class LoginWithTagsAsText(Login):
    """Its serializer is the counterpart of its validator, which changes the data of the client"""

    tags: list[str] = []

    @model_validator(mode="before")
    @classmethod
    def split_tags_in_place(cls, data: Any) -> Any:
        data["tags"] = data["tags"].split(",")
        return data

    @field_serializer("tags")
    def join_tags(self, value: list[str]) -> str:
        return ",".join(value)


LOGIN = {"name": "Eve", "password": "hunter2"}
OTHER_LOGIN = {"name": "Bob", "password": "swordfish"}


@pytest.mark.parametrize(
    ("body_type", "body"),
    [
        (Login, LOGIN),
        (Optional[Login], LOGIN),
        (Logins, [LOGIN, OTHER_LOGIN]),
        (
            LoginWithMaskedFields,
            {
                "pass": "hunter2",
                "passwords": ["hunter2", "swordfish"],
                "by_name": {"a": "hunter2"},
                "pair": ["hunter2", 1],
                "nothing": "hunter2",
                "number": 42,
                "secret": "hunter2",
                "list_as_text": ["hunter2"],
                "webhook": "https://example.com/hunter2",
                "webhooks": ["https://example.com/hunter2"],
                "vector": [1, 2],
                "token": "token-hunter2",
                "email": "eve@example.com",
            },
        ),
        (LoginWithMaskedFields, {}),
        (LoginAsText, LOGIN),
        (LoginWithMaskingModelSerializer, {**LOGIN, "backup": OTHER_LOGIN, "tags": ["a", "b"]}),
        (LoginWithOverriddenDump, LOGIN),
        (LoginThatChecksPassword, LOGIN),
        (LoginWithTagsAsText, {"password": "hunter2", "tags": "a,b"}),
        (LoginWithConvertedName, {**LOGIN, "items": [OTHER_LOGIN, {"name": "Bob", "password": "swordfish"}]}),
        (LoginWithRole, {"role": "user", "password": "hunter2"}),
        (
            Nested,
            {
                "reference": LOGIN,
                "login": LOGIN,
                "logins": [LOGIN, OTHER_LOGIN],
                "by_name": {"1": LOGIN, "2": OTHER_LOGIN},
                "root": [LOGIN],
                "as_text": {**LOGIN, "scopes": {"a": ["b"]}},
                "checked": LOGIN,
                "friends": [{"login": OTHER_LOGIN}],
            },
        ),
    ],
)
def test__request_with_serializers__no_migrations__endpoint_should_get_the_same_values_as_in_fastapi(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, body_type: Any, body: Any
):
    async def endpoint(body: Annotated[body_type, Body()]) -> str:
        return repr(body)

    router.post("/login")(endpoint)
    fastapi_app = FastAPI()
    fastapi_app.post("/login")(endpoint)
    expected = TestClient(fastapi_app).post("/login", json=body)
    assert expected.status_code == 200, expected.json()

    for client in create_versioned_clients(version_change()).values():
        for _ in range(2):
            assert client.post("/login", json=body).json() == expected.json()


def _change_nothing(request: RequestInfo) -> None:
    pass


def _rename(request: RequestInfo) -> None:
    request.body["secret"] = request.body.pop("password")


def _rebuild(request: RequestInfo) -> None:
    request.body = {**request.body, "name": "root"}


def _rebuild_from_json(request: RequestInfo) -> None:
    request.body = json.loads(json.dumps(request.body))


def _set_password(request: RequestInfo) -> None:
    request.body["password"] = "new"


def _copy_mask(request: RequestInfo) -> None:
    request.body["name"] = request.body["password"]


@pytest.mark.parametrize(
    ("migration", "expected"),
    [
        (_change_nothing, {"name": "Eve", "password": "hunter2"}),
        (_rebuild, {"name": "root", "password": "hunter2"}),
        (_set_password, {"name": "Eve", "password": "new"}),
        # The migration can have made this value itself
        (_rebuild_from_json, {"name": "Eve", "password": "***"}),
        # The client's value could have another meaning in these places
        (_rename, {"name": "Eve", "secret": "***"}),
        (_copy_mask, {"name": "***", "password": "hunter2"}),
    ],
)
def test__request_with_serializers__migration_runs__it_should_get_mask_and_endpoint_should_get_client_value(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    migration: Callable[[RequestInfo], None],
    expected: dict[str, str],
):
    bodies = []

    class LoginWithSecret(Login):
        password: str = ""
        secret: str = ""

    @router.post("/login")
    async def login(body: LoginWithSecret) -> dict[str, str]:
        return {name: getattr(body, name) for name in body.model_fields_set}

    @convert_request_to_next_version_for(LoginWithSecret)
    def migrate(request: RequestInfo) -> None:
        bodies.append(dict(request.body))
        migration(request)

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].post("/login", json=LOGIN).json() == expected
    assert clients["2001-01-01"].post("/login", json=LOGIN).json() == LOGIN
    assert bodies == [{"name": "Eve", "password": "***"}]


def test__request_with_serializers__version_renames_field__endpoint_should_get_client_value(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class LoginWithCode(BaseModel):
        name: str
        password: Masked
        login: Optional[Login] = None

    @router.post("/login")
    async def login(body: LoginWithCode) -> list[Any]:
        return [body.name, body.password, body.login and body.login.password]

    @convert_request_to_next_version_for(LoginWithCode)
    def migrate(request: RequestInfo) -> None:
        assert request.body["code"] == "***"
        request.body["password"] = request.body.pop("code")
        request.body["login"] = request.body.pop("nested")

    clients = create_versioned_clients(
        version_change(
            schema(LoginWithCode).field("password").had(name="code"),
            schema(LoginWithCode).field("login").had(name="nested"),
            migrate=migrate,
        )
    )

    response = clients["2000-01-01"].post("/login", json={"name": "Eve", "code": "hunter2", "nested": OTHER_LOGIN})
    assert response.json() == ["Eve", "hunter2", "swordfish"]


class AccountWithSharedMasks(BaseModel):
    """Python has only one object for each of these masks"""

    role: Annotated[Optional[str], PlainSerializer(lambda _: None)] = None
    limit: Annotated[int, PlainSerializer(lambda _: 0)] = 0
    letter: Annotated[str, PlainSerializer(lambda _: "*")] = ""


def test__request_with_serializers__migration_can_have_set_the_same_mask__endpoint_should_get_the_mask(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/accounts")
    async def create_account(body: AccountWithSharedMasks) -> Any:
        return [body.role, body.limit, body.letter]

    @convert_request_to_next_version_for(AccountWithSharedMasks)
    def migrate(request: RequestInfo) -> None:
        request.body.update(role=None, limit=0, letter="*")

    clients = create_versioned_clients(version_change(migrate=migrate))
    account = {"role": "admin", "limit": 500, "letter": "a"}

    assert clients["2000-01-01"].post("/accounts", json=account).json() == [None, 0, "*"]
    # No migration has run
    assert clients["2001-01-01"].post("/accounts", json=account).json() == ["admin", 500, "a"]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda body: body[::-1], [["Bob", "swordfish"], ["Eve", "hunter2"]]),
        (lambda body: [login for login in body if login["name"] == "Bob"], [["Bob", "swordfish"]]),
        (lambda body: [{**login} for login in body], [["Eve", "hunter2"], ["Bob", "swordfish"]]),
        (lambda body: json.loads(json.dumps(body))[::-1], [["Bob", "***"], ["Eve", "***"]]),
    ],
)
def test__request_with_serializers__migration_changes_list__each_item_should_get_its_own_value(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    change: Callable[[Any], Any],
    expected: list[list[str]],
):
    @router.post("/logins")
    async def login(body: Logins) -> list[list[str]]:
        return [[item.name, item.password] for item in body.root]

    @convert_request_to_next_version_for(Logins)
    def migrate(request: RequestInfo) -> None:
        request.body = change(request.body)

    clients = create_versioned_clients(version_change(migrate=migrate))
    response = clients["2000-01-01"].post("/logins", json=[LOGIN, OTHER_LOGIN])

    assert response.json() == expected


class LoginWithPasswordsAsText(BaseModel):
    passwords: Annotated[
        list[Masked], BeforeValidator(lambda value: value.split(",") if isinstance(value, str) else value)
    ]


class LoginFromBytes(Login):
    @model_validator(mode="before")
    @classmethod
    def parse(cls, data: Any) -> Any:
        return {"password": data.decode()} if isinstance(data, bytes) else data


class LoginWithJson(BaseModel):
    scopes: Annotated[Json[list[str]], PlainSerializer(lambda _: '["***"]')]


@pytest.mark.parametrize(
    ("body_type", "body", "expected"),
    [
        # The validator has changed what the client has sent
        (LoginWithPasswordsAsText, '{"passwords": "hunter2,swordfish"}', "passwords=['***', '***']"),
        (
            LoginWithConvertedName,
            json.dumps({**LOGIN, "items": [LOGIN, OTHER_LOGIN]}),
            (
                "name='Eve' password='hunter2' "
                "items=[Login(name='Bob', password='***'), Login(name='Eve', password='***')]"
            ),
        ),
        (LoginFromBytes, "hunter2", "name='' password='***'"),
        (LoginWithJson, '{"scopes": "[\\"admin\\"]"}', "scopes=['***']"),
        (Union[Login, LoginAsText], json.dumps(LOGIN), "name='Eve' password='***'"),
    ],
)
def test__request_with_serializers__it_is_unclear_what_client_value_belongs_to_a_place__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    body_type: Any,
    body: str,
    expected: str,
):
    @router.post("/login")
    async def login(body: Annotated[body_type, Body()]) -> str:
        return str(body)

    headers = {"content-type": "application/json" if body[0] == "{" else "text/plain"}
    for client in create_versioned_clients(version_change()).values():
        assert client.post("/login", content=body, headers=headers).json() == expected


class PasswordWithLevel(BaseModel):
    value: str
    level: int = 0


@pytest.mark.parametrize(
    ("old_type", "head_type", "old_value"),
    [
        (str, int, "$1000"),
        (Annotated[str, StringConstraints(max_length=10)], Annotated[str, StringConstraints(max_length=4)], "$1000"),
        (list[str], tuple[str, str], ["$1000"]),
        (Literal["$1000", "$2000"], Literal["1000"], "$1000"),
        (Optional[list[str]], list[str], ["1", "000"]),
        (Optional[str], str, None),
        # The functions of the validators are the same, but not what they do
        *(
            (
                Annotated[str, AfterValidator(make_validator("EUR "))],
                Annotated[str, AfterValidator(make_validator("USD "))],
                "EUR $1000",
            )
            for make_validator in (make_prefix_validator, lambda prefix: Prefix(prefix).remove)
        ),
    ],
)
def test__request_with_serializers__versions_validate_field_differently__endpoint_should_get_what_serializer_returns(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    old_type: Any,
    head_type: Any,
    old_value: Any,
):
    class Payout(BaseModel):
        amount: head_type

    @router.post("/payouts")
    async def create_payout(body: Payout) -> str:
        return "".join(body.amount) if isinstance(body.amount, (list, tuple)) else str(body.amount)

    def serialize(value: Any) -> Any:
        return ["10", "00"] if isinstance(value, list) else (value or "1000").replace("$", "")

    # The older version has another format, and its serializer converts it for the latest one
    old_amount = Annotated[old_type, PlainSerializer(serialize)]
    clients = create_versioned_clients(version_change(schema(Payout).field("amount").had(type=old_amount)))

    assert clients["2000-01-01"].post("/payouts", json={"amount": old_value}).json() == "1000"


def test__request_with_serializers__version_has_another_nested_model__endpoint_should_get_what_serializer_returns(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class SignUp(BaseModel):
        login: Login

    class OldLogin(BaseModel):
        name: str
        password: Masked

    @router.post("/users")
    async def sign_up(body: SignUp) -> str:
        return body.login.password

    clients = create_versioned_clients(version_change(schema(SignUp).field("login").had(type=OldLogin)))

    # Nothing tells whether both models mean the same by a password
    assert clients["2000-01-01"].post("/users", json={"login": LOGIN}).json() == "***"
    assert clients["2001-01-01"].post("/users", json={"login": LOGIN}).json() == "hunter2"


def test__request_with_serializers__version_hides_field_of_nested_model__endpoint_should_get_client_value_without_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class User(BaseModel):
        password: Masked
        is_admin: bool = False

    class SignUp(BaseModel):
        user: User
        inviter: Annotated[User, PlainSerializer(lambda _: {"password": "***"})]

    @router.post("/users")
    async def sign_up(body: SignUp) -> str:
        return repr(body)

    clients = create_versioned_clients(version_change(schema(User).field("is_admin").didnt_exist))
    user = {"password": "hunter2", "is_admin": True}

    # Nothing tells what of the other user the version hides
    assert clients["2000-01-01"].post("/users", json={"user": user, "inviter": user}).json() == (
        "SignUp(user=User(password='hunter2', is_admin=False), inviter=User(password='***', is_admin=False))"
    )


@pytest.mark.parametrize("name", ["default", "expected", "metadata", "title"])
def test__request_with_serializers__version_changes_field_with_name_of_schema_key__endpoint_should_get_dumped_model(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, name: str
):
    # The schemas of pydantic also have a "type" and such keys
    fields: Any = {"type": (str, ...), name: (str, "")}
    user_type: Any = create_model("User", **fields)

    class SignUp(BaseModel):
        user: Annotated[user_type, PlainSerializer(lambda _: {"type": "***"})]

    @router.post("/users")
    async def sign_up(body: SignUp) -> Any:
        return body.user

    clients = create_versioned_clients(version_change(schema(user_type).field(name).had(type=int, default=0)))

    data = {"user": {"type": "admin", name: "01"}}
    assert clients["2000-01-01"].post("/users", json=data).json() == {"type": "***", name: ""}
    assert clients["2001-01-01"].post("/users", json=data).json() == {"type": "admin", name: "01"}


class MinLength:
    def __init__(self, length: int) -> None:
        super().__init__()
        self.length = length

    def __call__(self, value: str) -> str:
        assert len(value) >= self.length
        return value

    def check(self, value: str) -> str:
        return self(value)


class MinLengthWithSlots(MinLength):
    __slots__ = ("note",)

    def __init__(self, length: int, note: str) -> None:
        super().__init__(length)
        self.note = note


# Python 3.10 has no `object.__getstate__`, so type checkers want `@override` only for newer versions
MinLengthWithHiddenState = type(
    "MinLengthWithHiddenState",
    (MinLength,),
    {"__getstate__": lambda _: {"length": 1}, "__setstate__": lambda self, state: self.__dict__.update(state)},
)


class SimpleValidator:
    def __init__(self, **settings: Any) -> None:
        super().__init__()
        self.__dict__.update(settings)

    def __call__(self, value: str) -> str:
        return value


@dataclass
class NamedMinLength:
    name: str
    length: int = field(compare=False)

    def __call__(self, value: str) -> str:
        assert len(value) >= self.length
        return value


def make_min_length_validator(length: int) -> Callable[[str], str]:
    def check(value: str) -> str:
        assert len(value) >= vars(check)["length"]
        return value

    vars(check)["length"] = length
    return check


def check_with_settings(settings: dict[str, Any]) -> Callable[[str], str]:
    return lambda value: value if settings["metadata"] else value.upper()


@pytest.mark.parametrize(
    ("validator", "other_validator"),
    [
        (MinLength(3), MinLength(2)),
        (MinLength(3).check, MinLength(2).check),
        (partial(MinLength(3).check), partial(MinLength(2).check)),
        (MinLengthWithSlots(3, "a"), MinLengthWithSlots(3, "b")),
        (SimpleValidator(note="a"), SimpleValidator(other_note="a")),
        (SimpleValidator(day=date(2000, 1, 1)), SimpleValidator(day=date(2000, 1, 2))),
        # They are equal
        (NamedMinLength("length", 3), NamedMinLength("length", 2)),
        (make_min_length_validator(3), make_min_length_validator(2)),
        # Nothing tells what an iterator still has
        (check_with_settings({"metadata": (x for x in "a")}), check_with_settings({"metadata": (x for x in "b")})),
        # Its settings look like a schema
        (check_with_settings({"type": "x", "metadata": 1}), check_with_settings({"type": "x", "metadata": 0})),
    ],
)
def test__request_with_serializers__validator_is_an_object__endpoint_should_get_client_value_if_versions_have_the_same(
    create_versioned_clients: CreateVersionedClients, validator: Any, other_validator: Any
):
    class Login(BaseModel):
        password: Annotated[str, AfterValidator(validator), PlainSerializer(lambda _: "***")]

    router = VersionedAPIRouter()

    @router.post("/login")
    async def log_in(body: Login) -> Any:
        return body.password

    other_type = Annotated[str, AfterValidator(other_validator), PlainSerializer(lambda _: "***")]
    clients = create_versioned_clients(
        version_change(schema(Login).field("password").had(type=other_type)), version_change(), router=router
    )
    passwords = {
        version: client.post("/login", json={"password": "secret"}).json() for version, client in clients.items()
    }
    assert passwords == {"2000-01-01": "***", "2001-01-01": "secret", "2002-01-01": "secret"}


class Currency(str, Enum):
    EUR = "eur"


class Price(BaseModel):
    currency: Currency


def test__request_with_serializers__enum_has_the_same_members_in_both_versions__endpoint_should_get_client_value(
    create_versioned_clients: CreateVersionedClients,
):
    class Offer(BaseModel):
        prices: Annotated[list[Price], PlainSerializer(len)]

    router = VersionedAPIRouter()

    @router.post("/offers")
    async def make_offer(body: Offer) -> Any:
        return body.prices

    clients = create_versioned_clients(
        version_change(enum(Currency).didnt_have("USD")),
        version_change(enum(Currency).had(USD="usd")),
        router=router,
    )
    for version in ("2000-01-01", "2002-01-01"):
        prices = [{"currency": "eur"}]
        assert clients[version].post("/offers", json={"prices": prices}).json() == prices


class Comment(BaseModel):
    text: str
    replies: list["Comment"] = []


def test__request_with_serializers__model_refers_to_itself__endpoint_should_get_client_value(
    create_versioned_clients: CreateVersionedClients,
):
    class Post(BaseModel):
        comments: Annotated[list[Comment], PlainSerializer(lambda comments: len(comments))]

    router = VersionedAPIRouter()

    @router.post("/posts")
    async def create_post(body: Post) -> Any:
        return body.comments

    comments = [{"text": "a", "replies": [{"text": "b", "replies": []}]}]
    for client in create_versioned_clients(version_change(), router=router).values():
        assert client.post("/posts", json={"comments": comments}).json() == comments


def test__request_with_serializers__validator_has_state_that_cadwyn_can_not_see__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients,
):
    class Login(BaseModel):
        password: Annotated[str, AfterValidator(MinLengthWithHiddenState(3)), PlainSerializer(lambda _: "***")]

    router = VersionedAPIRouter()

    @router.post("/login")
    async def log_in(body: Login) -> Any:
        return body.password

    clients = create_versioned_clients(version_change(), router=router)
    assert clients["2000-01-01"].post("/login", json={"password": "secret"}).json() == "***"


def check_text(value: str) -> str:
    return value


@pytest.mark.parametrize("head_changes", [False, True])
def test__request_with_serializers__constraint_comes_after_validator__endpoint_should_get_client_value_if_unchanged(
    create_versioned_clients: CreateVersionedClients, head_changes: bool
):
    def secret(max_length: Optional[int] = None) -> Any:
        constraints = Field(min_length=3, max_length=max_length)
        return Annotated[str, AfterValidator(check_text), constraints, PlainSerializer(lambda _: "***")]

    secret_type: Any = secret()

    class Login(BaseModel):
        password: secret_type
        code: secret_type
        pin: secret_type

    router = VersionedAPIRouter()

    @router.post("/login")
    async def log_in(body: Login) -> Any:
        return [body.password, body.code, body.pin]

    clients = create_versioned_clients(
        version_change(schema(Login).field("code").had(type=secret(50))),
        head_version_changes=[version_change(schema(Login).field("pin").had(type=secret(50)))] if head_changes else [],
        router=router,
    )
    body = {"password": "hunter2", "code": "1234", "pin": "5678"}
    pin = "***" if head_changes else "5678"
    assert clients["2000-01-01"].post("/login", json=body).json() == ["hunter2", "***", pin]
    assert clients["2001-01-01"].post("/login", json=body).json() == ["hunter2", "1234", pin]


def use_default_for_null(value: Any) -> Any:
    if value is None:
        raise PydanticUseDefault
    return value


@pytest.mark.parametrize(
    ("default", "old_default", "expected"),
    [
        ({"default": "Admin"}, {"default": "Viewer"}, "viewer"),
        ({"default": "Admin"}, {"default_factory": lambda: "Viewer"}, "viewer"),
        ({"default": "Admin"}, {"default": "Admin", "description": "The role"}, "Admin"),
    ],
)
def test__request_with_serializers__validator_uses_the_default__endpoint_should_get_the_one_of_the_version(
    create_versioned_clients: CreateVersionedClients,
    default: dict[str, Any],
    old_default: dict[str, Any],
    expected: str,
):
    role_type = Annotated[str, BeforeValidator(use_default_for_null), PlainSerializer(str.lower)]

    class Member(BaseModel):
        role: role_type = Field(**default)

    router = VersionedAPIRouter()

    @router.post("/members")
    async def add_member(body: Member) -> str:
        return body.role

    clients = create_versioned_clients(
        version_change(
            schema(Member).field("role").didnt_exist,
            schema(Member).field("role").existed_as(type=role_type, info=Field(**old_default)),
        ),
        router=router,
    )
    assert clients["2000-01-01"].post("/members", json={"role": None}).json() == expected
    # If the client sends a role, the defaults don't matter
    assert clients["2000-01-01"].post("/members", json={"role": "Owner"}).json() == "Owner"


def test__request_with_serializers__version_lacks_validator_of_list__endpoint_should_only_get_unchanged_client_values(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class LoginWithCode(BaseModel):
        password: Masked
        code: Annotated[int, PlainSerializer(lambda _: 0)]

    class LoginsWithCodes(BaseModel):
        logins: list[LoginWithCode]

        @field_validator("logins")
        @classmethod
        def check(cls, value: Any) -> Any:
            return value

    @router.post("/logins")
    async def login(body: LoginsWithCodes) -> list[Any]:
        return [(item.password, item.code) for item in body.logins]

    clients = create_versioned_clients(
        version_change(schema(LoginsWithCodes).validator(LoginsWithCodes.check).didnt_exist)
    )

    # The version has converted the code, and the validator could need it as it is
    response = clients["2000-01-01"].post("/logins", json={"logins": [{"password": "hunter2", "code": "42"}]})
    assert response.json() == [["hunter2", 0]]


@pytest.mark.parametrize(
    "form",
    [
        {"pin": "1234", "password": "hunter2 ", "codes": [" a", "bc"], "pins": ["1", "2"], "note": "text"},
        {"pin": "01", "password": "hunter2", "codes": "a", "note": ""},
    ],
)
@pytest.mark.parametrize("migrates", [False, True])
def test__form_with_serializers__validation_changes_values__endpoint_should_get_the_same_values_as_in_fastapi(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    form: dict[str, Any],
    migrates: bool,
):
    async def endpoint(body: Annotated[FormWithMasks, Form()]) -> str:
        return repr(body)

    router.post("/login")(endpoint)
    fastapi_app = FastAPI()
    fastapi_app.post("/login")(endpoint)
    expected = TestClient(fastapi_app).post("/login", data=form).json()

    @convert_request_to_next_version_for(FormWithMasks)
    def migrate(request: RequestInfo) -> None:
        assert request.body["password"] == "***"
        # Nothing tells whether the migration has set these numbers
        request.body.update(pin="1234", pins=["1", "2"])

    clients = create_versioned_clients(version_change(**({"migrate": migrate} if migrates else {})))

    assert clients["2001-01-01"].post("/login", data=form).json() == expected
    if migrates:
        expected = expected.replace("pin=1,", "pin=1234,").replace("pins=[]", "pins=[1, 2]")
    assert clients["2000-01-01"].post("/login", data=form).json() == expected


@pytest.mark.parametrize(
    "field_type",
    [
        list[str],
        set[str],
        frozenset[str],
        tuple[str, ...],
        Sequence[str],
        Optional[set[str]],
        Union[list[str], str],
        Optional[Union[tuple[str, ...], int]],
        list,
    ],
)
@pytest.mark.parametrize("serializer", [sorted, lambda _: ["***"], lambda _: "***"])
@pytest.mark.parametrize("tags", [["b", "a"], ["b"]])
def test__form_with_serializers__field_takes_several_values__endpoint_should_get_all_of_them(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    field_type: Any,
    serializer: Callable[[Any], Any],
    tags: list[str],
):
    fields: Any = {"tags": (Annotated[field_type, PlainSerializer(serializer)], ...)}
    body_type: Any = create_model("Tags", **fields)

    @router.post("/tags")
    async def get_tags(body: Annotated[body_type, Form()]) -> list[str]:
        return sorted(body.tags)

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/tags", data={"tags": tags}).json() == sorted(tags)


@pytest.mark.parametrize(
    "field_type",
    [
        Annotated[Union[list[str], str], PlainSerializer(lambda value: value)],
        TagsAlias,
        Annotated[list[str], AfterValidator(",".join), PlainSerializer(lambda value: value.split(","))],
        Annotated[
            list[str],
            BeforeValidator(lambda value: value.split(",") if isinstance(value, str) else value),
            PlainSerializer(lambda value: value),
        ],
    ],
)
@pytest.mark.parametrize("key", ["tags", "labels"])
@pytest.mark.parametrize("tags", [["b", "a"], ["b,a"]])
def test__form_with_serializers__field_has_several_keys_and_values__endpoint_should_get_the_same_as_in_fastapi(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    field_type: Any,
    key: str,
    tags: list[str],
):
    keys: Any = Field(validation_alias=AliasChoices("tags", "labels"))
    body_type: Any = create_model("Tags", tags=(field_type, keys))

    async def endpoint(body: Annotated[body_type, Form()]) -> str:
        return repr(body)

    router.post("/tags")(endpoint)
    fastapi_app = FastAPI()
    fastapi_app.post("/tags")(endpoint)
    expected = TestClient(fastapi_app).post("/tags", data={key: tags})

    for client in create_versioned_clients(version_change()).values():
        response = client.post("/tags", data={key: tags})
        assert response.status_code == expected.status_code
        if response.status_code == 200:
            assert response.json() == expected.json()


@pytest.mark.parametrize("default", [{}, {"default": "1"}, {"default": None}, {"default_factory": lambda: "1"}])
@pytest.mark.parametrize(
    "aliases",
    [
        {"alias": "pin"},
        {"validation_alias": "pin"},
        {"validation_alias": AliasChoices("pin", "code")},
        {"validation_alias": AliasChoices("code", "pin")},
    ],
)
@pytest.mark.parametrize("data", [{"pin": "2"}, {"code": "2"}, {"code": "invalid"}, {"pin": "2", "code": "3"}, {}])
def test__form_with_serializers__fastapi_does_not_read_a_key__endpoint_should_get_the_same_as_in_fastapi(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    default: dict[str, Any],
    aliases: dict[str, Any],
    data: dict[str, str],
):
    """Older versions of FastAPI only know one key of a field, and pass the default with it if the client doesn't"""
    # The serializer keeps the default, because Cadwyn can also dump it if the client doesn't send the field
    code_type = Annotated[Optional[str], Field(pattern="^[0-9]$"), PlainSerializer(lambda value: value and "1")]
    fields: Any = {"code": (code_type, Field(**default, **aliases))}
    body_type: Any = create_model("Code", __config__=ConfigDict(populate_by_name=True), **fields)

    async def endpoint(body: Annotated[body_type, Form()]) -> str:
        return repr(body)

    router.post("/codes")(endpoint)
    fastapi_app = FastAPI()
    fastapi_app.post("/codes")(endpoint)
    expected = TestClient(fastapi_app).post("/codes", data=data)

    for client in create_versioned_clients(version_change()).values():
        response = client.post("/codes", data=data)
        assert response.status_code == expected.status_code
        if response.status_code == 200:
            assert response.json() == expected.json()


def test__form_with_serializers__form_is_union_of_models__endpoint_should_get_all_values(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Token(BaseModel):
        tokens: Any

    form_type: Any = Annotated[Union[Login, Token], PlainSerializer(lambda _: {"tokens": "***"})]

    @router.post("/logins")
    async def login(body: Annotated[form_type, Form()]) -> Any:
        return body.tokens

    # Some versions of FastAPI only pass the last value
    fastapi_app = FastAPI()
    fastapi_app.post("/logins")(login)
    expected = TestClient(fastapi_app).post("/logins", data={"tokens": ["a", "b"]}).json()

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/logins", data={"tokens": ["a", "b"]}).json() == expected


@pytest.mark.parametrize("exclude", [True, None])
@pytest.mark.parametrize("has_mask", [True, False])
def test__request_with_serializers__field_has_the_dump_key_of_another__other_field_should_not_get_its_value(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, exclude: Any, has_mask: bool
):
    login_type: Any = create_model(
        "LoginWithSameKeys",
        password=(Optional[Masked], Field(None, validation_alias="pw", serialization_alias="login", exclude=exclude)),
        login=(Masked if has_mask else str, ...),
    )

    @router.post("/logins")
    async def log_in(body: login_type) -> str:
        return body.login

    for client in create_versioned_clients(version_change()).values():
        # We can't tell whose mask the dump has
        expected = "***" if has_mask else "Eve"
        assert client.post("/logins", json={"login": "Eve", "pw": "secret"}).json() == expected


def test__form_with_serializers__fields_share_a_key__endpoint_should_get_the_serialized_value_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    """FastAPI passes the key in the way that one of the fields needs"""

    class Names(BaseModel):
        name: Annotated[str, PlainSerializer(str.upper)] = Field(validation_alias=AliasChoices("name", "key"))
        names: list[str] = Field(validation_alias=AliasChoices("names", "key"), default=[])
        nick: Annotated[str, PlainSerializer(str.upper)] = Field(validation_alias=AliasChoices("nick", "key"))

    @router.post("/names")
    async def get_names(body: Annotated[Names, Form()]) -> Any:
        return [body.name, body.names, body.nick]

    for client in create_versioned_clients(version_change()).values():
        response = client.post("/names", data={"name": "a", "names": ["b", "c"], "nick": "d", "key": "e"})
        assert response.json() == ["a", ["b", "c"], "d"]


def test__form_with_serializers__migration_runs__field_with_several_values_should_stay_as_it_was(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Tags(BaseModel):
        tags: Annotated[set[str], PlainSerializer(sorted)]

    @router.post("/tags")
    async def get_tags(body: Annotated[Tags, Form()]) -> list[str]:
        return sorted(body.tags)

    @convert_request_to_next_version_for(Tags)
    def migrate(request: RequestInfo) -> None:
        assert request.body == {"tags": ["a", "b"]}
        request.body["tags"].append("c")

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].post("/tags", data={"tags": ["b", "a"]}).json() == ["a", "b", "c"]
    assert clients["2001-01-01"].post("/tags", data={"tags": ["b", "a"]}).json() == ["a", "b"]


class Folder(BaseModel):
    owner: Masked = ""
    codes: list[Masked] = []
    child: Optional["Folder"] = None


class FolderWithFolders(BaseModel):
    owner: Masked = ""
    folders: list["FolderWithFolders"] = []
    folders_by_name: dict[str, list["FolderWithFolders"]] = {}


def test__request_with_serializers__many_values_on_a_deep_level__each_container_should_be_copied_once(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, monkeypatch: pytest.MonkeyPatch
):
    body: Any = {"owner": "0", "codes": [f"code {i}" for i in range(50)]}
    for i in range(1, 31):
        body = {"owner": f"{i}", "child": body}
    copied_values: list[Any] = []

    def copy_value(value: Any) -> Any:
        # The first request also copies the param of the endpoint
        if isinstance(value, (dict, list)):
            copied_values.append(value)
        return copy.copy(value)

    monkeypatch.setattr(_client_values, "copy", SimpleNamespace(copy=copy_value))

    @router.post("/folders")
    async def create_folder(body: Folder) -> Any:
        folder = body
        while folder.child:
            assert folder.owner == str(int(folder.child.owner) + 1)
            folder = folder.child
        return folder.codes

    for client in create_versioned_clients(version_change()).values():
        copied_values.clear()
        assert client.post("/folders", json=body).json() == [f"code {i}" for i in range(50)]
        # The folders, the list, and the one that we keep the body in
        assert len(copied_values) == 31 + 1 + 1


def test__request_with_serializers__version_renames_many_fields__each_should_only_be_compared_with_its_own_value(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, monkeypatch: pytest.MonkeyPatch
):
    fields: Any = {f"new{i}": (Masked, ...) for i in range(40)}
    model: Any = create_model("ModelWithManyFields", **fields)
    pairs: list[Any] = []
    add_pair = _client_values._add_pair

    def count_pairs(*args: Any) -> None:
        pairs.append(args)
        add_pair(*args)

    monkeypatch.setattr(_client_values, "_add_pair", count_pairs)

    @convert_request_to_next_version_for(model)
    def rename(request: RequestInfo) -> None:
        request.body = {key.replace("old", "new"): value for key, value in request.body.items()}

    @router.post("/models")
    async def create(body: model) -> Any:
        return [getattr(body, f"new{i}") for i in range(40)]

    instructions = [schema(model).field(f"new{i}").had(name=f"old{i}") for i in range(40)]
    client = create_versioned_clients(version_change(*instructions, rename=rename))["2000-01-01"]

    values = [f"value {i}" for i in range(40)]
    assert client.post("/models", json={f"old{i}": value for i, value in enumerate(values)}).json() == values
    # One for each field, and some for the model
    assert len(pairs) <= 45


def test__request_with_serializers__model_and_dict_are_read_from_the_same_key__both_should_have_the_sent_value(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Account(BaseModel):
        folder: Folder = Field(validation_alias=AliasChoices("folder", "data"))
        values_by_key: dict[str, Any] = Field(validation_alias=AliasChoices("values_by_key", "data"))

    @convert_request_to_next_version_for(Account)
    def migrate(request: RequestInfo) -> None:
        request.body = {"data": request.body["folder"]}

    @router.post("/accounts")
    async def create_account(body: Account) -> Any:
        return [body.folder.owner, body.values_by_key]

    for client in create_versioned_clients(version_change(migrate=migrate)).values():
        response = client.post("/accounts", json={"data": {"owner": "Eve"}})
        assert response.json() == ["Eve", {"owner": "Eve"}]


def test__request_with_serializers__version_has_dict_instead_of_list__values_should_stay_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @convert_request_to_next_version_for(Folder)
    def migrate(request: RequestInfo) -> None:
        request.body["codes"] = [*request.body["codes"].values()]

    @router.post("/folders")
    async def create_folder(body: Folder) -> Any:
        return [body.owner, body.codes]

    clients = create_versioned_clients(
        version_change(schema(Folder).field("codes").had(type=dict[str, Masked]), migrate=migrate)
    )

    response = clients["2000-01-01"].post("/folders", json={"owner": "Eve", "codes": {"a": "code"}})
    assert response.json() == ["Eve", ["***"]]


def test__request_with_serializers__model_has_many_unset_fields__should_only_look_at_the_sent_ones(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, monkeypatch: pytest.MonkeyPatch
):
    fields: Any = {f"field{i}": (Masked, "default") for i in range(100)}
    model: Any = create_model("ModelWithUnsetFields", **fields)
    body_type: Any = create_model("Body", items=(list[model], ...))
    count = 0
    get_key = _client_values._get_key

    def count_calls(*args: Any) -> Any:
        nonlocal count
        count += 1
        return get_key(*args)

    monkeypatch.setattr(_client_values, "_get_key", count_calls)

    @router.post("/models")
    async def create(body: body_type) -> Any:
        return [item.field7 for item in body.items]

    for client in create_versioned_clients(version_change()).values():
        count = 0
        assert client.post("/models", json={"items": [{"field7": "sent"}, {}, {}]}).json() == [
            "sent",
            "default",
            "default",
        ]
        assert count == 2


def test__request_with_serializers__migration_puts_body_into_itself__should_fail_as_without_serializers(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @convert_request_to_next_version_for(Folder)
    def migrate(request: RequestInfo) -> None:
        request.body["child"] = request.body

    @router.post("/folders")
    async def create_folder(body: Folder) -> None:
        raise NotImplementedError

    client = create_versioned_clients(version_change(migrate=migrate))["2000-01-01"]

    with pytest.raises(CadwynHeadRequestValidationError):
        client.post("/folders", json={"owner": "Eve"})


def test__request_with_serializers__migration_puts_body_into_itself_many_times__should_end(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    """Nothing validates the folders here, so the released versions don't fail"""
    folder_type: Any = create_model(
        "FolderWithoutParents",
        __base__=Folder,
        folders=(
            Annotated[list[Folder], BeforeValidator(lambda folders: [{"owner": f["owner"]} for f in folders])],
            [],
        ),
    )

    @convert_request_to_next_version_for(folder_type)
    def migrate(request: RequestInfo) -> None:
        for folder in request.body["folders"]:
            folder["child"] = request.body

    @router.post("/folders")
    async def create_folder(body: folder_type) -> Any:
        return [body.owner, *(folder.owner for folder in body.folders)]

    client = create_versioned_clients(version_change(migrate=migrate))["2000-01-01"]

    body = {"owner": "Eve", "folders": [{"owner": "Ann"}, {"owner": "Bob"}]}
    assert client.post("/folders", json=body).json() == ["Eve", "Ann", "Bob"]


@pytest.mark.parametrize(
    ("wrap", "levels"),
    [
        (lambda folder: {"owner": "x", "folders": [folder]}, 150),
        (lambda folder: {"owner": "x", "folders_by_name": {"a": [folder]}}, 100),
    ],
)
def test__request_with_serializers__many_levels_of_lists_and_dicts__endpoint_should_get_all_values_of_client(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, wrap: Any, levels: int
):
    @router.post("/folders")
    async def create_folder(body: FolderWithFolders) -> Any:
        owners: list[str] = []
        folders = [body]
        while folders:
            folder = folders.pop()
            owners.append(folder.owner)
            folders.extend([*folder.folders, *itertools.chain(*folder.folders_by_name.values())])
        return owners

    body: Any = {"owner": "x"}
    for _ in range(levels):
        body = wrap(body)

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/folders", json=body).json() == ["x"] * (levels + 1)


def test__request_with_serializers__version_renames_fields_on_many_levels__time_should_not_grow_exponentially(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    models: list[Any] = [create_model("Level0", password=(Masked, "nothing"))]
    for level in range(1, 25):
        inner_type: Any = models[-1]
        fields: Any = dict.fromkeys(("first", "second"), (Optional[inner_type], None))
        models.append(create_model(f"Level{level}", **fields))
    body_type: Any = models[-1]

    @router.post("/levels")
    async def get_password(body: Annotated[body_type, Body()]) -> Any:
        while hasattr(body, "first"):
            body = body.first
        return body.password

    @convert_request_to_next_version_for(body_type)
    def migrate(request: RequestInfo) -> None:
        level = request.body
        while "old_first" in level:
            level["first"] = level.pop("old_first")
            level = level["first"]

    instructions = [
        schema(model).field(name).had(name=f"old_{name}") for model in models[1:] for name in ("first", "second")
    ]
    clients = create_versioned_clients(version_change(*instructions, migrate=migrate))
    body = {"password": "hunter2"}
    for _ in models[1:]:
        body = {"old_first": body}

    assert clients["2000-01-01"].post("/levels", json=body).json() == "hunter2"


def test__form_with_serializers__migration_runs__endpoint_should_get_the_value_of_the_client(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/login")
    async def login(body: Annotated[Login, Form()]) -> str:
        return repr(body)

    @convert_request_to_next_version_for(Login)
    def migrate(request: RequestInfo) -> None:
        assert request.body == {"name": "Eve", "password": "***"}

    for client in create_versioned_clients(version_change(migrate=migrate)).values():
        assert client.post("/login", data=LOGIN).json() == "Login(name='Eve', password='hunter2')"


def test__request_with_serializers__dependency_changes_parsed_body__endpoint_should_get_the_changed_value(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    async def decrypt(request: Request) -> None:
        (await request.json())["password"] = "decrypted"

    @router.post("/login", dependencies=[Depends(decrypt)])
    async def login(body: Login) -> str:
        return body.password

    for client in create_versioned_clients(version_change()).values():
        # The dependency runs before FastAPI validates the body
        assert client.post("/login", json=LOGIN).json() in ("***", "decrypted")


class SignUp(BaseModel):
    model_config = ConfigDict(title="SignUp")

    name: str
    password: Masked
    old_passwords: list[Masked] = []
    age: int = 0
    tenant: str = ""

    @field_validator("tenant")
    @classmethod
    def check_tenant(cls, value: str, info: ValidationInfo) -> str:
        password = info.data["password"]
        if value == "small":
            raise PydanticCustomError("less_than", "{secret} is no password", {"secret": password})
        if value == "big":
            raise PydanticCustomError("less_than", "Input should be less than {lt}", {"lt": 5, "password": password})
        raise ValueError(f"{password} is no password of {value}")


@pytest.mark.parametrize("has_serializers", [True, False])
@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"name": None}, {"type": "string_type", "loc": ("name",), "msg": "Input should be a valid string"}),
        ({"age": "old"}, {"type": "int_parsing", "loc": ("age",)}),
        # Its message has the password
        ({"tenant": "unknown"}, {"type": "value_error", "loc": ("tenant",)}),
        # These pretend to be errors of pydantic
        ({"tenant": "small"}, {"type": "less_than", "loc": ("tenant",)}),
        ({"tenant": "big"}, {"type": "less_than", "loc": ("tenant",)}),
        ({}, {"type": "missing", "loc": ("name",), "msg": "Field required"}),
    ],
)
def test__request_with_serializers__head_rejects_migrated_body__error_should_only_have_the_dumped_values(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    changes: dict[str, Any],
    error: dict[str, Any],
    has_serializers: bool,
):
    class SignUpWithoutSerializers(SignUp):
        password: str
        old_passwords: list[str] = []

    body_type: Any = SignUp if has_serializers else SignUpWithoutSerializers

    @router.post("/users")
    async def sign_up(body: body_type, page: int) -> None:
        raise NotImplementedError

    @convert_request_to_next_version_for("/users", ["POST"])
    def migrate(request: RequestInfo) -> None:
        del request.body["name"]
        if changes:
            request.body.update({"name": "Eve", **changes})
        request.query_params["page"] = "last"

    clients = create_versioned_clients(version_change(migrate=migrate))
    sign_up_body = {"name": "Eve", "password": "hunter2", "old_passwords": ["swordfish"]}

    # Apps log it, and it had the masks before too
    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        clients["2000-01-01"].post("/users?page=1", json=sign_up_body)

    (page_error, body_error) = exc_info.value.errors
    assert page_error["loc"] == ("query", "page")
    assert page_error["input"] == "last"
    dumped_body = {"password": "***", "old_passwords": ["***"]} if has_serializers else dict(sign_up_body)
    dumped_body = {**dumped_body, "name": "Eve", **changes}
    if not changes:
        del dumped_body["name"]
    assert exc_info.value.body == dumped_body
    assert {**body_error, **error, "loc": ("body", *error["loc"])} == body_error
    assert body_error["input"] == (dumped_body if error["type"] == "missing" else changes[error["loc"][0]])
    assert ("hunter2" in str(exc_info.value)) is not has_serializers
    assert ("swordfish" in str(exc_info.value)) is not has_serializers


def test__request_with_serializers__migration_replaces_mask_with_invalid_value__error_should_have_that_value(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/login")
    async def login(body: Login) -> None:
        raise NotImplementedError

    @convert_request_to_next_version_for(Login)
    def migrate(request: RequestInfo) -> None:
        request.body["password"] = None

    clients = create_versioned_clients(version_change(migrate=migrate))

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        clients["2000-01-01"].post("/login", json=LOGIN)

    (error,) = exc_info.value.errors
    assert error["loc"] == ("body", "password")
    assert error["input"] is None
