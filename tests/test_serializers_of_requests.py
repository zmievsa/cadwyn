"""Endpoints get the values that clients have sent, whatever the serializers of the request models make of them"""

import functools
import json
import re
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, Self, Union, cast

import pytest
from fastapi import Body, Depends, FastAPI, Form, UploadFile
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    AnyUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    HttpUrl,
    PlainSerializer,
    PostgresDsn,
    PrivateAttr,
    RootModel,
    SecretStr,
    StringConstraints,
    Tag,
    ValidationInfo,
    WrapSerializer,
    create_model,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_core import PydanticCustomError, PydanticUseDefault, core_schema
from starlette.datastructures import UploadFile as StarletteUploadFile
from typing_extensions import is_typeddict, override

from cadwyn import VersionedAPIRouter, migrate_request
from cadwyn.exceptions import CadwynHeadRequestValidationError
from cadwyn_core.structure import Version, VersionBundle, convert_request_to_next_version_for, enum, schema
from cadwyn_core.structure.data import RequestInfo
from cadwyn_core.structure.versions._core_schema import _KEYS_OF_SCHEMAS
from tests.conftest import CreateVersionedClients, version_change

# These models have fields that only the settings of Cadwyn 9.3 pass on
pytestmark = pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields:UserWarning")

MASK = PlainSerializer(lambda _: "***")
Masked = Annotated[str, MASK]


def check_login(value: Any) -> Any:
    return value


def make_prefix_validator(prefix: str) -> Callable[[str], str]:
    def remove_prefix(value: str) -> str:
        return value.removeprefix(prefix)

    return remove_prefix


class Vector:
    def __init__(self, value: Any) -> None:
        super().__init__()
        self.items = value.items if isinstance(value, Vector) else value

    @override
    def __eq__(self, other: object) -> Any:
        raise TypeError

    __hash__ = None

    @override
    def __repr__(self) -> str:
        return f"Vector({self.items})"


class Login(BaseModel):
    name: str = ""
    password: str

    @field_serializer("password")
    def mask_password(self, value: str) -> str:
        return "***"


class LoginWithMaskedFields(BaseModel):
    password: Masked = ""
    passwords: list[Masked] = []
    pair: tuple[Masked, int] = ("", 0)
    by_name: dict[str, Masked] = {}
    nothing: Annotated[Optional[str], PlainSerializer(lambda _: None)] = None
    data: Annotated[bytes, PlainSerializer(lambda _: b"***")] = b""
    words: Annotated[deque[Masked], PlainSerializer(list)] = deque()
    ratio: Annotated[float, PlainSerializer(lambda _: 0.5)] = 1
    # Its values can't tell whether they are equal
    vector: Annotated[Any, BeforeValidator(lambda value: Vector(value)), PlainSerializer(Vector, return_type=Any)] = (
        None
    )
    number: Annotated[int, PlainSerializer(lambda _: 0)] = 1
    flag: Annotated[bool, PlainSerializer(int)] = False
    secret: SecretStr = SecretStr("")
    wrapped: Annotated[str, WrapSerializer(lambda value, handler: f"{handler(value)[:1]}***")] = ""
    list_as_text: Annotated[list[str], PlainSerializer(lambda value: f"{len(value)} items")] = []
    # Pydantic makes new validators for each field of these types
    webhook: Annotated[Optional[HttpUrl], PlainSerializer(lambda _: "https://example.com/***")] = None
    webhooks: list[Annotated[AnyUrl, PlainSerializer(lambda _: "***")]] = []
    database: Annotated[Optional[PostgresDsn], PlainSerializer(lambda _: "postgres://user:***@localhost/db")] = None
    path: Annotated[Optional[Path], PlainSerializer(lambda _: "***")] = None
    token: Annotated[
        Optional[str], AfterValidator(make_prefix_validator("token-")), PlainSerializer(lambda _: "***")
    ] = None


class LoginWithoutPasswordInDump(BaseModel):
    name: str = ""
    password: str = "default"

    @model_serializer(mode="wrap")
    def leave_out_password(self, handler: Callable[[Any], Any]) -> Any:
        dump = handler(self)
        dump.pop("password", None)
        return dump


class LoginAsText(BaseModel):
    password: str
    scopes: dict[str, list[str]] = {}

    @model_serializer
    def to_text(self) -> str:
        return "login"


class LoginWithOverriddenDump(BaseModel):
    password: str

    @override
    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        return {**BaseModel.model_dump(self, **kwargs), "password": "***"}


class LoginWithExtraKeys(Login):
    model_config = ConfigDict(extra="allow")


@pydantic_dataclass
class LoginDataclass:
    password: str
    other_password: Annotated[Masked, Field(validation_alias="otherPassword")] = ""

    @field_serializer("password")
    def mask_password(self, value: str) -> str:
        return "***"


class Logins(RootModel[list[Login]]):
    pass


class Nothing(RootModel["Optional[Nothing]"]):
    """It refers to itself, so it can only be null"""


class Nested(BaseModel):
    nothing: Annotated[Nothing, PlainSerializer(lambda _: "***")] = Nothing(None)
    login: Optional[Login] = None
    logins: list[Login] = []
    by_name: dict[str, Login] = {}
    pair: Optional[tuple[Login, int]] = None
    root: Optional[Logins] = None
    as_text: Optional[LoginAsText] = None
    dataclass: Optional[LoginDataclass] = None
    any_login: Union[LoginAsText, Login, None] = None


class AllOf(BaseModel):
    kind: Literal["all"] = "all"
    password: Masked = ""
    filters: "list[Annotated[Union[AllOf, AnyOf], Field(discriminator='kind')]]" = []


class AnyOf(BaseModel):
    kind: Literal["any"] = "any"
    password: Masked = ""
    filters: "list[Annotated[Union[AllOf, AnyOf], Field(discriminator='kind')]]" = []


def make_deep_filter() -> dict[str, Any]:
    """Return models of a union that refer to each other, deep enough to never finish if each level doubles the work"""
    body: dict[str, Any] = {"kind": "all", "password": "hunter2"}
    for level in range(60):
        body = {"kind": ("any", "all")[level % 2], "password": f"hunter{level}", "filters": [body]}
    return body


class LoginWithCodecs(BaseModel):
    """Serializers that are the counterparts of validators, next to one that isn't"""

    amount: Annotated[
        Decimal, BeforeValidator(lambda value: value.replace(",", "")), PlainSerializer(lambda value: f"{value:,}")
    ]
    day: Annotated[date, PlainSerializer(lambda value: value.isoformat())] = date(2000, 1, 1)
    currency: str = ""
    price: str = ""
    cents: int = 0
    password: Annotated[Masked, Field(min_length=5)] = ""

    @field_validator("price", mode="before")
    @classmethod
    def remove_currency(cls, value: str, info: ValidationInfo) -> str:
        return value.removeprefix(info.data["currency"])

    @field_serializer("price")
    def add_currency(self, value: str) -> str:
        return self.currency + value

    @field_serializer("cents")
    def to_dollars(self, value: int) -> str:
        return f"${value / 100}"

    @model_validator(mode="before")
    @classmethod
    def from_dollars(cls, data: Any) -> Any:
        if isinstance(data.get("cents"), str):
            return {**data, "cents": round(float(data["cents"].removeprefix("$")) * 100)}
        return data

    @model_validator(mode="after")
    def check_cents(self) -> Self:
        assert self.cents >= 0
        return self


class Price(BaseModel):
    amount: int
    currency: str
    _id: Any = PrivateAttr(default_factory=object)

    @model_validator(mode="before")
    @classmethod
    def parse(cls, data: str) -> dict[str, str]:
        amount, currency = data.split()
        return {"amount": amount, "currency": currency}

    @model_serializer
    def to_text(self) -> str:
        return f"{self.amount} {self.currency}"


class Payment(BaseModel):
    price: Price


class LoginWithTagsAsText(Login):
    tags: list[str] = []

    @model_validator(mode="before")
    @classmethod
    def split_tags_in_place(cls, data: Any) -> Any:
        if isinstance(data["tags"], str):
            data["tags"] = data["tags"].split(",")
        return data

    @field_serializer("tags")
    def join_tags(self, value: list[str]) -> str:
        return ",".join(value)


class Order(BaseModel):
    """Its values only make sense together, and only the serializer of one of them changes it"""

    unit: str
    total: Annotated[int, PlainSerializer(str)]

    @model_validator(mode="before")
    @classmethod
    def convert_to_cents(cls, data: Any) -> Any:
        return {"unit": "cents", "total": data["total"] * 100} if data["unit"] == "dollars" else data


class LoginsInFieldsWithNamesOfSchemaKeys(BaseModel):
    """The schemas of pydantic have keys with these names, too"""

    default: Login
    expected: Login
    metadata: Login


LOGIN = {"name": "Eve", "password": "hunter2"}


class MinLength:
    def __init__(self, length: int) -> None:
        super().__init__()
        self.length = length

    def __call__(self, value: str) -> str:
        assert len(value) >= self.length
        return value

    def check(self, value: str) -> str:
        return self(value)


class Stripper:
    """It has no attributes"""

    def strip(self, value: str) -> str:
        return value.strip()


class AllowedNames(list[str]):
    __slots__ = ("message",)

    def __call__(self, value: str) -> str:
        assert value in self, self.message
        return value


allowed_names = AllowedNames(["hunter2"])
allowed_names.message = "Unknown name"


class Role(Enum):
    admin = "admin"


def require_role(role: Role, value: str) -> str:
    assert role.value == "admin"
    return value


class LoginWithValidatorsThatAreObjects(BaseModel):
    """Each version has its own copies of them"""

    password: Annotated[Masked, AfterValidator(MinLength(3))]
    pin: Annotated[Masked, AfterValidator(MinLength(3).check)]
    token: Annotated[Masked, AfterValidator(Stripper().strip)]
    name: Annotated[Masked, AfterValidator(allowed_names)]
    code: Annotated[Masked, AfterValidator(functools.partial(require_role, Role.admin))]


class Cat(BaseModel):
    kind: Literal["cat"]
    secret: Masked


class Dog(BaseModel):
    kind: Literal["dog"]
    secret: Masked


class PetOwner(BaseModel):
    """The schema of its field has data that looks like another schema"""

    pet: Annotated[
        Union[Annotated[Cat, Tag("cat")], Annotated[Dog, Tag("dog")]],
        Discriminator(
            lambda value: value["kind"] if isinstance(value, dict) else value.kind,
            custom_error_type="unknown_pet",
            custom_error_message="Unknown {type}",
            custom_error_context={"type": "model"},
        ),
    ]


class LoginWithConstraintsAfterValidators(BaseModel):
    """The fields of every version also have the constraints before the validators"""

    password: Annotated[str, AfterValidator(check_login), Field(min_length=1, max_length=99), MASK]
    pattern: Annotated[str, AfterValidator(check_login), Field(pattern="^h"), MASK]
    stripped: Annotated[str, AfterValidator(check_login), StringConstraints(strip_whitespace=True, max_length=9), MASK]
    nothing: Annotated[Optional[str], AfterValidator(check_login), Field(max_length=99), MASK]
    text_or_list: Annotated[Union[str, list[str]], AfterValidator(check_login), Field(max_length=99), MASK]
    data: Annotated[Any, AfterValidator(check_login), Field(max_length=99), MASK]
    strict: Annotated[str, AfterValidator(check_login), Field(strict=True), MASK]
    passwords: list[Annotated[str, AfterValidator(check_login), Field(max_length=99), MASK]]
    number: Annotated[int, BeforeValidator(check_login), Field(gt=0), PlainSerializer(lambda _: 1)]
    even: Annotated[int, AfterValidator(check_login), Field(multiple_of=2), PlainSerializer(lambda _: 2)]
    ratio: Annotated[float, AfterValidator(check_login), Field(allow_inf_nan=False), PlainSerializer(lambda _: 0.5)]


class LoginWithSettings(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, str_max_length=20)

    password: Masked
    old_passwords: list[Masked]
    by_name: dict[str, Masked]


class LoginWithOwnSchema(Login):
    """Its schema has a field that the model doesn't know"""

    @classmethod
    @override
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        schema = handler(source)
        default = core_schema.with_default_schema(core_schema.int_schema(), default=3)
        schema["schema"]["fields"]["version"] = core_schema.model_field(default, validation_alias="v")
        return schema


@pytest.mark.parametrize(
    ("body_type", "body"),
    [
        (Login, LOGIN),
        (Optional[Login], LOGIN),
        (Union[Login, LoginWithExtraKeys], LOGIN),
        (list[Login], [LOGIN]),
        (dict[str, Login], {"a": LOGIN}),
        (Annotated[Login, PlainSerializer(lambda _: {"password": "***"})], LOGIN),
        (Logins, [LOGIN, {"password": "swordfish"}]),
        (
            LoginWithMaskedFields,
            {
                "password": "hunter2",
                "passwords": ["hunter2", "swordfish"],
                "pair": ["hunter2", 1],
                "by_name": {"a": "hunter2"},
                "nothing": "hunter2",
                "data": "hunter2",
                "ratio": 1.5,
                "vector": [1, 2],
                "number": 42,
                "flag": True,
                "secret": "hunter2",
                "wrapped": "hunter2",
                "list_as_text": ["hunter2"],
                "words": ["hunter2"],
                "webhook": "https://example.com/hunter2",
                "webhooks": ["https://example.com/hunter2"],
                "database": "postgres://user:hunter2@localhost/db",
                "path": "/hunter2",
                "token": "token-hunter2",
            },
        ),
        (LoginWithMaskedFields, {}),
        (LoginAsText, LOGIN),
        (LoginWithOverriddenDump, LOGIN),
        (LoginWithExtraKeys, {**LOGIN, "other_password": "swordfish"}),
        (
            Nested,
            {
                "nothing": None,
                "login": LOGIN,
                "logins": [LOGIN, {"password": "swordfish"}],
                "by_name": {"a": LOGIN},
                "pair": [LOGIN, 1],
                "root": [LOGIN],
                "as_text": {**LOGIN, "scopes": {"a": ["b"]}},
                "dataclass": {"password": "hunter2", "otherPassword": "swordfish"},
                "any_login": LOGIN,
            },
        ),
        (AllOf, make_deep_filter()),
        # A validator before the fields can take other data than the fields
        (Payment, {"price": "10 USD"}),
        (LoginWithTagsAsText, {"password": "hunter2", "tags": "a,b"}),
        (Order, {"unit": "dollars", "total": 5}),
        (Order, {"unit": "cents", "total": 5}),
        (
            LoginWithCodecs,
            {
                "amount": "1,000",
                "day": "2020-02-02",
                "currency": "EUR",
                "price": "EUR5",
                "cents": 150,
                "password": "hunter2",
            },
        ),
        (LoginWithCodecs, {"amount": "1", "cents": "$1.5"}),
        (LoginsInFieldsWithNamesOfSchemaKeys, dict.fromkeys(("default", "expected", "metadata"), LOGIN)),
        (LoginWithValidatorsThatAreObjects, dict.fromkeys(("password", "pin", "token", "name", "code"), "hunter2")),
        (PetOwner, {"pet": {"kind": "cat", "secret": "hunter2"}}),
        (LoginWithOwnSchema, LOGIN),
        (
            LoginWithConstraintsAfterValidators,
            {
                **dict.fromkeys(("password", "pattern", "stripped", "nothing"), "hunter2"),
                **dict.fromkeys(("text_or_list", "data", "strict"), "hunter2"),
                "passwords": ["hunter2"],
                "number": 42,
                "even": 42,
                "ratio": 4.2,
            },
        ),
        (
            list[LoginWithSettings],
            [{"password": "hunter2 ", "old_passwords": ["swordfish "], "by_name": {"a": "hunter2 "}}],
        ),
    ],
)
def test__request_with_serializers__no_migrations__endpoint_should_get_the_same_values_as_in_fastapi(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, body_type: Any, body: Any
):
    async def get_body(body: Annotated[body_type, Body()]) -> str:
        return repr(body)

    async def endpoint(body: Annotated[body_type, Body()], body_of_dependency: Annotated[str, Depends(get_body)]):
        return [repr(body), body_of_dependency]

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


def _rename_in_new_body(request: RequestInfo) -> None:
    request.body = {"name": request.body["name"], "secret": request.body["password"]}


def _copy_body(request: RequestInfo) -> None:
    request.body = {**request.body, "name": "root"}


def _rebuild_from_json(request: RequestInfo) -> None:
    request.body = json.loads(json.dumps(request.body))


def _set_password(request: RequestInfo) -> None:
    request.body["password"] = "new"


def _set_mask(request: RequestInfo) -> None:
    request.body["name"] = "***"


@pytest.mark.parametrize(
    ("migration", "expected"),
    [
        (_change_nothing, {"name": "Eve", "password": "hunter2"}),
        (_rename, {"name": "Eve", "secret": "hunter2"}),
        (_rename_in_new_body, {"name": "Eve", "secret": "hunter2"}),
        (_copy_body, {"name": "root", "password": "hunter2"}),
        # The mask doesn't tell whose value it stands for
        (_rebuild_from_json, {"name": "Eve", "password": "***"}),
        (_set_password, {"name": "Eve", "password": "new"}),
        (_set_mask, {"name": "***", "password": "hunter2"}),
    ],
)
def test__request_with_serializers__migration_runs__it_should_get_mask_and_endpoint_should_get_client_value(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    migration: Callable[[RequestInfo], None],
    expected: dict[str, str],
):
    bodies = []

    class LoginWithAnyField(Login):
        password: str = ""
        secret: str = ""

    @router.post("/login")
    async def login(body: LoginWithAnyField) -> dict[str, str]:
        return {name: getattr(body, name) for name in body.model_fields_set}

    @convert_request_to_next_version_for(LoginWithAnyField)
    def migrate(request: RequestInfo) -> None:
        bodies.append(dict(request.body))
        migration(request)

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].post("/login", json=LOGIN).json() == expected
    assert clients["2001-01-01"].post("/login", json=LOGIN).json() == LOGIN
    assert bodies == [{"name": "Eve", "password": "***"}]


class AccountWithSharedMasks(BaseModel):
    """Python has only one object for each of these masks"""

    role: Annotated[Optional[str], PlainSerializer(lambda _: None)] = None
    limit: Annotated[int, PlainSerializer(lambda _: 0)] = 0
    is_admin: Annotated[bool, PlainSerializer(lambda _: False)] = False


def _set_shared_masks(request: RequestInfo) -> None:
    request.body.update(role=None, limit=0, is_admin=False)


@pytest.mark.parametrize("migration", [_change_nothing, _set_shared_masks])
def test__request_with_serializers__migration_can_have_set_the_same_mask__endpoint_should_get_the_mask(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    migration: Callable[[RequestInfo], None],
):
    @router.post("/accounts")
    async def create_account(body: AccountWithSharedMasks) -> Any:
        return [body.role, body.limit, body.is_admin]

    @convert_request_to_next_version_for(AccountWithSharedMasks)
    def migrate(request: RequestInfo) -> None:
        migration(request)

    clients = create_versioned_clients(version_change(migrate=migrate))
    account = {"role": "admin", "limit": 500, "is_admin": True}

    # Nothing tells whether the migration has set them, and its values must win
    assert clients["2000-01-01"].post("/accounts", json=account).json() == [None, 0, False]
    # No migration has run
    assert clients["2001-01-01"].post("/accounts", json=account).json() == ["admin", 500, True]


def _reverse(body: Any) -> Any:
    return body[::-1]


def _keep_second(body: Any) -> Any:
    return [login for login in body if login["name"] == "Bob"]


def _copy_each(body: Any) -> Any:
    return [{**login} for login in body]


@pytest.mark.parametrize("rebuilds", [False, True])
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_reverse, [["Bob", "swordfish"], ["Eve", "hunter2"]]),
        (_keep_second, [["Bob", "swordfish"]]),
        (_copy_each, [["Eve", "hunter2"], ["Bob", "swordfish"]]),
    ],
)
def test__request_with_serializers__migration_changes_list__each_item_should_get_its_own_value(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    change: Callable[[Any], Any],
    expected: list[list[str]],
    rebuilds: bool,
):
    @router.post("/logins")
    async def login(body: Logins) -> list[list[str]]:
        return [[item.name, item.password] for item in body.root]

    @convert_request_to_next_version_for(Logins)
    def migrate(request: RequestInfo) -> None:
        request.body = change(request.body)
        if rebuilds:
            request.body = json.loads(json.dumps(request.body))

    clients = create_versioned_clients(version_change(migrate=migrate))
    response = clients["2000-01-01"].post("/logins", json=[LOGIN, {"name": "Bob", "password": "swordfish"}])

    if rebuilds:
        # Nothing tells whose values these are, but nobody gets the value of another item
        expected = [[name, "***"] for name, _ in expected]
    assert response.json() == expected


class LoginWithLeftOutValues(LoginWithoutPasswordInDump):
    excluded: str = Field(default="default", exclude=True)


class LoginWithPasswordsAsText(BaseModel):
    passwords: Annotated[
        list[Masked], BeforeValidator(lambda value: value.split(",") if isinstance(value, str) else value)
    ]


class LoginWithOtherAlias(BaseModel):
    """The validator takes a key that only the dumps of the model have"""

    cents: int = Field(validation_alias="cents", serialization_alias="dollars")

    @field_serializer("cents")
    def to_dollars(self, value: int) -> float:
        return value / 100

    @model_validator(mode="before")
    @classmethod
    def from_dollars(cls, data: Any) -> Any:
        return {"cents": data["dollars"] * 100} if "dollars" in data else data


@pytest.mark.parametrize(
    ("body_type", "body", "expected"),
    [
        (LoginWithLeftOutValues, {**LOGIN, "excluded": "sent"}, "name='Eve' password='default' excluded='default'"),
        (LoginWithOtherAlias, {"cents": 100}, "cents=100"),
        (LoginWithPasswordsAsText, {"passwords": "hunter2,swordfish"}, "passwords=['***', '***']"),
    ],
)
def test__request_with_serializers__it_is_unclear_what_client_value_belongs_to_a_place__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    body_type: Any,
    body: Any,
    expected: str,
):
    @router.post("/login")
    async def login(body: body_type) -> str:
        return str(body)

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/login", json=body).json() == expected


class Prefix:
    def __init__(self, prefix: str) -> None:
        super().__init__()
        self.prefix = prefix

    def remove(self, value: str) -> str:
        return value.removeprefix(self.prefix)

    def __call__(self, value: str) -> str:
        return self.remove(value)


class Marker:
    """Validators can only tell its objects apart by their identity"""


EURO = Marker()


def make_config_validator(prefix: str) -> Callable[[str], str]:
    # It looks like a schema whose metadata doesn't matter
    config = {"type": "str", "metadata": {"prefix": prefix}}
    return lambda value: value.removeprefix(cast("Any", config["metadata"])["prefix"])


def make_pattern_validator(prefix: str) -> Callable[[str], str]:
    pattern = re.compile(f"^{prefix}")
    return lambda value: pattern.sub("", value)


def make_marker_validator(prefix: str) -> Callable[[str], str]:
    currency = EURO if prefix == "EUR " else Marker()
    return lambda value: value.removeprefix("EUR " if currency is EURO else "USD ")


def make_validator_with_attribute(prefix: str) -> Callable[[str], str]:
    def validate(value: str) -> str:
        return value.removeprefix(cast("Any", validate).prefix)

    cast("Any", validate).prefix = prefix
    return validate


@dataclass
class PrefixThatIsEqualToOthers:
    prefix: str = dataclass_field(compare=False)

    def __call__(self, value: str) -> str:
        return value.removeprefix(self.prefix)


@pytest.mark.parametrize(
    ("old_type", "head_type", "old_value"),
    [
        (str, Decimal, "$1000"),
        # Only the version of the client has these constraints, or has them only before the validator
        *(
            (old_type, Annotated[str, AfterValidator(check_login), Field(max_length=9)], "$1000")
            for old_type in (
                Annotated[str, AfterValidator(check_login)],
                Annotated[str, AfterValidator(check_login), Field(max_length=8)],
                Annotated[str, Field(max_length=9), AfterValidator(check_login)],
                Annotated[str, AfterValidator(check_login), Field(max_length=9, pattern="0$")],
            )
        ),
        # The functions of the validators are the same, but not what they do
        *(
            (
                Annotated[str, AfterValidator(make_validator("EUR "))],
                Annotated[str, AfterValidator(make_validator("USD "))],
                "EUR $1000",
            )
            for make_validator in (
                make_prefix_validator,
                lambda prefix: Prefix(prefix).remove,
                Prefix,
                make_config_validator,
                make_pattern_validator,
                make_marker_validator,
                make_validator_with_attribute,
                PrefixThatIsEqualToOthers,
            )
        ),
    ],
)
def test__request_with_serializers__versions_validate_field_differently__endpoint_should_get_what_serializer_returns(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    old_type: Any,
    head_type: Any,
    old_value: str,
):
    class Payout(BaseModel):
        amount: head_type

    @router.post("/payouts")
    async def create_payout(body: Payout) -> str:
        return str(body.amount)

    # The older version has another format, and its serializer converts it for the latest one
    old_amount = Annotated[old_type, PlainSerializer(lambda value: value.replace("$", ""))]
    clients = create_versioned_clients(version_change(schema(Payout).field("amount").had(type=old_amount)))

    assert clients["2000-01-01"].post("/payouts", json={"amount": old_value}).json() == "1000"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (ConfigDict(str_strip_whitespace=True), ["***", ["***"]]),
        (ConfigDict(str_to_lower=True), ["***", ["***"]]),
        (ConfigDict(strict=True), ["***", ["***"]]),
        # These don't change how it validates the values of its fields
        (ConfigDict(extra="forbid", title="OldLogin"), ["Hunter2 ", ["Swordfish "]]),
    ],
)
def test__request_with_serializers__version_has_other_settings__endpoint_should_only_get_values_of_same_validation(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, config: ConfigDict, expected: Any
):
    class SignIn(BaseModel):
        password: Masked
        old_passwords: list[Masked]

    class OldSignIn(SignIn):
        model_config = config

    class LoginRequest(BaseModel):
        sign_in: SignIn

    @router.post("/login")
    async def login(body: LoginRequest) -> Any:
        return [body.sign_in.password, body.sign_in.old_passwords]

    clients = create_versioned_clients(version_change(schema(LoginRequest).field("sign_in").had(type=OldSignIn)))

    data = {"sign_in": {"password": "Hunter2 ", "old_passwords": ["Swordfish "]}}
    assert clients["2000-01-01"].post("/login", json=data).json() == expected
    assert clients["2001-01-01"].post("/login", json=data).json() == ["Hunter2 ", ["Swordfish "]]


def test__request_with_serializers__models_of_a_union_have_other_settings__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class SignIn(BaseModel):
        passwords: list[Masked]

    class StrippedSignIn(SignIn):
        model_config = ConfigDict(str_strip_whitespace=True)

    class LoginRequest(BaseModel):
        sign_in: Union[StrippedSignIn, SignIn]

    @router.post("/login")
    async def login(body: LoginRequest) -> Any:
        return body.sign_in.passwords

    for client in create_versioned_clients(version_change()).values():
        # Any of the models can have accepted it
        assert client.post("/login", json={"sign_in": {"passwords": ["hunter2 "]}}).json() == ["***"]


@pytest.mark.parametrize(
    ("old_default", "sent", "expected"),
    [
        ({"default": "viewer"}, "", "viewer*"),
        ({"default_factory": lambda: "viewer"}, "", "viewer*"),
        ({"default": "viewer"}, "editor", "editor"),
    ],
)
def test__request_with_serializers__validator_takes_other_default_of_version__endpoint_should_get_its_dump(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    old_default: Any,
    sent: str,
    expected: str,
):
    def use_default(value: str) -> str:
        if not value:
            raise PydanticUseDefault
        return value

    class Invite(BaseModel):
        role: Annotated[str, BeforeValidator(use_default), PlainSerializer(lambda value: f"{value}*")] = "admin"

    @router.post("/invites")
    async def invite(body: Invite) -> str:
        return body.role

    clients = create_versioned_clients(
        version_change(
            schema(Invite).field("role").didnt_have("default"), schema(Invite).field("role").had(**old_default)
        )
    )

    assert clients["2000-01-01"].post("/invites", json={"role": sent}).json() == expected


def test__request_with_serializers__version_renames_nested_model__endpoint_should_get_the_values_of_the_client(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Card(BaseModel):
        number: str

    class Wallet(BaseModel):
        cards: Annotated[list[Card], PlainSerializer(lambda cards: [{"number": "***"} for _ in cards])]

    @router.post("/wallets")
    async def create_wallet(body: Wallet) -> str:
        return body.cards[0].number

    for client in create_versioned_clients(version_change(schema(Card).had(name="OldCard"))).values():
        assert client.post("/wallets", json={"cards": [{"number": "4242"}]}).json() == "4242"


class EnumWithNames(Enum):
    @classmethod
    @override
    def _missing_(cls, value: object) -> Any:
        return cls.__members__.get(str(value))


@pytest.mark.parametrize(("base", "sent"), [(Enum, "usd"), (EnumWithNames, "usd"), (EnumWithNames, "USD")])
def test__request_with_serializers__only_an_older_version_changes_the_enum__endpoint_should_get_the_value_of_the_client(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, base: type[Enum], sent: str
):
    class Currency(base):
        EUR = "eur"
        USD = "usd"

    class Price(BaseModel):
        currency: Annotated[Currency, PlainSerializer(lambda _: "eur")]

    @router.post("/prices")
    async def create_price(body: Price) -> str:
        return body.currency.value

    clients = create_versioned_clients(version_change(enum(Currency).had(GBP="gbp")), version_change(), router=router)
    currencies = {
        version: client.post("/prices", json={"currency": sent}).json() for version, client in clients.items()
    }
    # The oldest version has other members, so it might need what the serializer returns
    assert currencies == {"2000-01-01": "eur", "2001-01-01": "usd", "2002-01-01": "usd"}


# The schemas of pydantic have keys with the other names, too
@pytest.mark.parametrize("name", ["amount", "metadata", "ref", "schema_ref", "serialization"])
def test__request_with_serializers__versions_validate_nested_field_differently__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, name: str
):
    fields: dict[str, Any] = {name: (Decimal, ...)}
    price_type: Any = create_model("Price", **fields)

    def remove_currency(price: Any) -> dict[str, str]:
        return {name: str(getattr(price, name)).replace("$", "")}

    class Payout(BaseModel):
        price: Annotated[price_type, PlainSerializer(remove_currency)]

    @router.post("/payouts")
    async def create_payout(body: Payout) -> str:
        return str(getattr(body.price, name))

    clients = create_versioned_clients(version_change(schema(price_type).field(name).had(type=str)))

    assert clients["2000-01-01"].post("/payouts", json={"price": {name: "$1000"}}).json() == "1000"


def test__request_with_serializers__version_excludes_field_that_head_lacks__endpoint_should_not_get_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class StrictLogin(BaseModel):
        model_config = ConfigDict(extra="forbid")

        password: str

    @router.post("/login")
    async def login(body: StrictLogin) -> str:
        return body.password

    clients = create_versioned_clients(
        version_change(schema(StrictLogin).field("old").existed_as(type=str, info=Field(exclude=True)))
    )

    assert clients["2000-01-01"].post("/login", json={"password": "hunter2", "old": "o"}).json() == "hunter2"


def test__request_with_serializers__body_is_no_json__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class LoginFromText(Login):
        @model_validator(mode="before")
        @classmethod
        def parse(cls, data: Any) -> Any:
            return {"password": data.decode()} if isinstance(data, bytes) else data

    @router.post("/login")
    async def login(body: LoginFromText) -> str:
        return body.password

    for client in create_versioned_clients(version_change()).values():
        response = client.post("/login", content="hunter2", headers={"content-type": "text/plain"})
        assert response.json() == "***"


class LoginForm(Login):
    codes: list[Annotated[int, PlainSerializer(lambda _: 5000)]] = []


def test__form_with_serializers__endpoint_should_get_the_values_of_the_client(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/login")
    async def login(body: Annotated[LoginForm, Form()]) -> str:
        return repr(body)

    @convert_request_to_next_version_for(LoginForm)
    def migrate(request: RequestInfo) -> None:
        assert request.body == {"name": "Eve", "password": "***", "codes": [5000, 5000]}

    clients = create_versioned_clients(version_change(migrate=migrate))

    for client in clients.values():
        response = client.post("/login", data={**LOGIN, "codes": ["1", "2"]})
        assert response.json() == "LoginForm(name='Eve', password='hunter2', codes=[1, 2])"


def sort_logins(logins: list[Login], handler: Any) -> Any:
    return handler(sorted(logins, key=lambda login: login.name))


class Team(BaseModel):
    logins: Annotated[list[Login], WrapSerializer(sort_logins)]
    scores: Annotated[list[int], PlainSerializer(sorted)]
    codes: Annotated[dict[str, int], PlainSerializer(lambda codes: dict(sorted(codes.items())))]


class TeamWithSerializer(BaseModel):
    logins: list[Login]
    scores: list[int]
    codes: dict[str, int]

    @model_serializer(mode="wrap")
    def sort(self, handler: Any) -> Any:
        team = handler(self)
        team["logins"].sort(key=lambda login: login["name"])
        return {**team, "scores": sorted(team["scores"]), "codes": dict(sorted(team["codes"].items()))}


@pytest.mark.parametrize("team_type", [Team, TeamWithSerializer])
@pytest.mark.parametrize("migration", ["none", "changes_nothing", "changes_item"])
def test__request_with_serializers_that_sort_values__endpoint_should_never_get_mixed_up_values(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, team_type: Any, migration: str
):
    @router.post("/teams")
    async def create_team(body: team_type) -> Any:
        return {login.name: login.password for login in body.logins}, body.scores, body.codes

    @convert_request_to_next_version_for(team_type)
    def migrate(request: RequestInfo) -> None:
        if migration == "changes_item":
            request.body["logins"][0]["name"] = "Ann"
            request.body["scores"][0] = 6
            request.body["codes"]["a"] = 6

    migrations = {} if migration == "none" else {"migrate": migrate}
    client = create_versioned_clients(version_change(**migrations))["2000-01-01"]

    body = {
        "logins": [{"name": "Zoe", "password": "hunter2"}, {"name": "Amy", "password": "swordfish"}],
        "scores": [300, 5, 400, 7],
        "codes": {"b": 300, "a": 5},
    }
    response = client.post("/teams", json=body)

    if migration == "changes_item":
        # It has changed the serialized values, so it isn't clear anymore where the client's ones belong
        assert response.json() == [{"Ann": "***", "Zoe": "***"}, [6, 7, 300, 400], {"a": 6, "b": 300}]
    else:
        assert response.json() == [{"Zoe": "hunter2", "Amy": "swordfish"}, body["scores"], body["codes"]]


def test__request_with_serializer_that_sorts_lists_in_a_union__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Tournament(BaseModel):
        rounds: list[Union[list[Annotated[list[Login], WrapSerializer(sort_logins)]], int]]
        winners: Union[list[Login], int]

    @router.post("/tournaments")
    async def create_tournament(body: Tournament) -> Any:
        groups: list[Any] = [group for games in body.rounds for group in cast("Any", games)]
        groups.append(body.winners)
        return [[(login.name, login.password) for login in logins] for logins in groups]

    logins = [{"name": "Zoe", "password": "hunter2"}, {"name": "Amy", "password": "swordfish"}]
    for client in create_versioned_clients(version_change()).values():
        response = client.post("/tournaments", json={"rounds": [[logins], [logins]], "winners": logins})
        rounds = [["Amy", "***"], ["Zoe", "***"]]
        assert response.json() == [rounds, rounds, [["Zoe", "hunter2"], ["Amy", "swordfish"]]]


class ProfileForm(BaseModel):
    model_config = ConfigDict(extra="allow")

    day: Annotated[date, PlainSerializer(date.isoformat)]
    password: Annotated[str, PlainSerializer(lambda _: "***"), Field(alias="Password")] = "none"
    level: Annotated[int, PlainSerializer(str)] = Field(default=0, validation_alias=AliasChoices("lvl", "level"))
    codes: Annotated[list[int], PlainSerializer(lambda codes: ["***"] * len(codes))] = []


class ProfileFormWithFiles(ProfileForm):
    avatar: Annotated[UploadFile, PlainSerializer(lambda file: file.filename)]
    scans: Annotated[list[UploadFile], PlainSerializer(len)] = []


def get_names_of_files(value: Any) -> Any:
    if isinstance(value, list):
        return [get_names_of_files(item) for item in value]
    return value.filename if isinstance(value, StarletteUploadFile) else value


class PetForm(BaseModel):
    pet: Annotated[str, PlainSerializer(lambda _: "***")]


@pytest.mark.parametrize("migrates", [False, True])
@pytest.mark.parametrize(
    ("form_type", "files"),
    [
        (ProfileForm, []),
        (Union[ProfileForm, PetForm], []),
        (
            ProfileFormWithFiles,
            [("avatar", "a.txt"), ("avatar", "b.txt"), ("scans", "c.txt"), ("scans", "d.txt"), ("scans", "c.txt")],
        ),
    ],
)
@pytest.mark.parametrize(
    "form",
    [
        {"day": ["2020-01-01", "2021-01-01"], "level": "1"},
        {"day": "2020-01-01", "Password": ["x", "y"], "level": ["1", "2"], "codes": "1"},
        {"day": "2020-01-01", "Password": ["x", ""], "lvl": ["1", "2"], "codes": ["1", "2", "1"]},
        {"day": ["2020-01-01", "2020-01-01", "2021-01-01"], "level": ["2", "1"], "note": "a", "notes": ["a", "b"]},
    ],
)
def test__form_with_serializers__client_repeats_keys__endpoint_should_get_the_values_that_fastapi_takes(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    form_type: Any,
    files: Any,
    form: dict[str, Any],
    migrates: bool,
):
    async def update_profile(body: Annotated[form_type, Form()]) -> str:
        return repr({name: get_names_of_files(value) for name, value in dict(body).items()})

    @convert_request_to_next_version_for(ProfileForm, check_usage=False)
    def migrate(request: RequestInfo) -> None:
        pass

    app = FastAPI()
    app.post("/profile")(update_profile)
    router.post("/profile")(update_profile)
    clients = create_versioned_clients(version_change(**({"migrate": migrate} if migrates else {})))

    data: Any = {"data": form, "files": [(key, (name, b"")) for key, name in files]}
    expected_response = TestClient(app).post("/profile", **data)
    assert expected_response.status_code == 200, expected_response.json()
    for client in clients.values():
        response = client.post("/profile", **data)
        assert (response.status_code, response.json()) == (200, expected_response.json())


def test__form_with_serializers__validator_returns_another_model__endpoint_should_get_the_dump(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class LoginFormOfRobot(LoginForm):
        pass

    @router.post("/login")
    async def login(
        body: Annotated[LoginForm, AfterValidator(lambda form: LoginFormOfRobot(**form.__dict__)), Form()],
    ) -> str:
        return body.password

    for client in create_versioned_clients(version_change()).values():
        assert client.post("/login", data=LOGIN).json() == "***"


def test__keys_of_schemas__pydantic_has_schemas_under_a_key__cadwyn_should_look_into_it():
    """Cadwyn would silently ignore the serializers and the models under a key that it doesn't know"""
    # E.g. `list[CoreSchema]`, `SerSchema`, `dict[str, ModelField]`, and `list[ArgumentsParameter]`. What follows
    # "owner=" in the representation of a reference is the class that it's in.
    keys = {
        key
        for part in vars(core_schema).values()
        if is_typeddict(part)
        for key, annotation in part.__annotations__.items()
        if re.search(r"(Schema|[a-z]Field|Parameter)\b", str(annotation).split("owner=")[0])
    }

    assert keys == _KEYS_OF_SCHEMAS


class SignUpForm(BaseModel):
    password: Masked
    backup_logins: list[Login] = []
    is_admin: bool = False


async def sign_up_with_two_bodies(user: SignUpForm, inviter: SignUpForm) -> Any:
    return user, inviter


async def sign_up_with_embedded_body(user: Annotated[SignUpForm, Body(embed=True)]) -> Any:
    return (user,)


async def sign_up(user: SignUpForm) -> Any:
    return (user,)


@pytest.mark.parametrize("migrates", [True, False])
@pytest.mark.parametrize(
    ("endpoint", "get_body", "count"),
    [
        (sign_up_with_two_bodies, lambda user: {"user": user, "inviter": {**user, "password": "swordfish"}}, 2),
        (sign_up_with_embedded_body, lambda user: {"user": user}, 1),
        (sign_up, lambda user: user, 1),
    ],
)
def test__request_with_serializers__version_hides_another_field__endpoint_should_get_client_values_without_that_field(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    endpoint: Callable[..., Any],
    get_body: Callable[[Any], Any],
    count: int,
    migrates: bool,
):
    received: list[Any] = []

    @router.post("/users", response_model=None)
    async def create_user(users: Annotated[Any, Depends(endpoint)]) -> None:
        received.extend(users)

    @convert_request_to_next_version_for("/users", ["POST"])
    def migrate(request: RequestInfo) -> None:
        assert "is_admin" not in str(request.body)

    clients = create_versioned_clients(
        version_change(schema(SignUpForm).field("is_admin").didnt_exist, **({"migrate": migrate} if migrates else {}))
    )
    user = {"password": "hunter2", "backup_logins": [{"name": "Eve", "password": "1234"}], "is_admin": True}

    for version, is_admin in (("2000-01-01", False), ("2001-01-01", True)):
        received.clear()
        assert clients[version].post("/users", json=get_body(user)).status_code == 200
        assert received == [
            SignUpForm(password=password, backup_logins=[Login(name="Eve", password="1234")], is_admin=is_admin)
            for password in ("hunter2", "swordfish")[:count]
        ]


def test__migrate_request__model_has_serializers__should_return_the_values_of_the_client():
    @convert_request_to_next_version_for(Login)
    def migrate(request: RequestInfo) -> None:
        assert request.body == {"name": "Eve", "password": "***"}
        request.body["name"] = "root"

    versions = VersionBundle(Version("2001-01-01", version_change(migrate=migrate)), Version("2000-01-01"))

    request = migrate_request(versions, Login, body=LOGIN, version="2000-01-01")

    assert request.body == Login(name="root", password="hunter2")


class SignUp(BaseModel):
    name: str
    password: Masked
    old_passwords: list[Masked] = []
    age: int = 0
    tenant: str = ""

    @field_validator("tenant")
    @classmethod
    def check_tenant(cls, value: str, info: ValidationInfo) -> str:
        password = info.data["password"]
        if value == "short":
            # Other texts under the types of pydantic
            raise PydanticCustomError("string_too_short", "{user} is too short", {"user": password})
        if value == "missing":
            raise PydanticCustomError("missing", cast("Any", f"{password} is unknown"))
        if value == "forgotten":
            raise PydanticCustomError("missing", "Field required", {"user": password})
        if value == "unregistered":
            raise PydanticCustomError("unregistered", "{user} is unknown", {"user": password})
        raise ValueError(f"{password} is no password of {value}")


def _remove_name(request: RequestInfo) -> None:
    del request.body["name"]


def _set_invalid_age(request: RequestInfo) -> None:
    request.body["age"] = "old"


def _add_invalid_password(request: RequestInfo) -> None:
    request.body["old_passwords"].append(1)


def _make_tenant_migration(tenant: str) -> Callable[[RequestInfo], None]:
    def set_tenant(request: RequestInfo) -> None:
        request.body["tenant"] = tenant

    return set_tenant


_SIGN_UP = {"name": "Eve", "password": "hunter2", "old_passwords": ["swordfish"]}
_DUMPED_SIGN_UP = {"name": "Eve", "password": "***", "old_passwords": ["***"]}
_ERRORS_OF_SIGN_UP = [
    (
        _remove_name,
        {"password": "***", "old_passwords": ["***"]},
        {
            "type": "missing",
            "loc": ("name",),
            "msg": "Field required",
            "input": {"password": "***", "old_passwords": ["***"]},
        },
    ),
    (
        _set_invalid_age,
        {**_DUMPED_SIGN_UP, "age": "old"},
        {
            "type": "int_parsing",
            "loc": ("age",),
            "msg": "Input should be a valid integer, unable to parse string as an integer",
            "input": "old",
        },
    ),
    (
        _add_invalid_password,
        {**_DUMPED_SIGN_UP, "old_passwords": ["***", 1]},
        {
            "type": "string_type",
            "loc": ("old_passwords", 1),
            "msg": "Input should be a valid string",
            "input": 1,
        },
    ),
    # Their messages have the password
    *(
        (
            _make_tenant_migration(tenant),
            {**_DUMPED_SIGN_UP, "tenant": tenant},
            {
                "type": error_type,
                "loc": ("tenant",),
                "msg": "This message can have values that a serializer hides, so Cadwyn leaves it out",
                "input": tenant,
            },
        )
        for tenant, error_type in (
            ("unknown", "value_error"),
            ("short", "string_too_short"),
            ("missing", "missing"),
            ("forgotten", "missing"),
            ("unregistered", "unregistered"),
        )
    ),
]


def _get_error_text(error: BaseException) -> str:
    """Return what logs have of the error, with the ones that it comes from"""
    return "".join(traceback.format_exception(error))


@pytest.mark.parametrize(("migration", "body", "error"), _ERRORS_OF_SIGN_UP)
def test__request_with_serializers__head_rejects_migrated_body__error_should_only_have_the_dumped_values(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    migration: Callable[[RequestInfo], None],
    body: dict[str, Any],
    error: dict[str, Any],
):
    @router.post("/users")
    async def sign_up(body: SignUp, page: int) -> None:
        raise NotImplementedError

    @convert_request_to_next_version_for(SignUp)
    def migrate(request: RequestInfo) -> None:
        migration(request)
        request.query_params["page"] = "last"

    clients = create_versioned_clients(version_change(migrate=migrate))

    # Apps log it, and it had the masks before too
    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        clients["2000-01-01"].post("/users?page=1", json=_SIGN_UP)
    page_error, body_error = exc_info.value.errors
    assert page_error["loc"] == ("query", "page")
    assert page_error["input"] == "last"
    assert body_error == {**error, "loc": ("body", *error["loc"])}
    assert exc_info.value.body == body
    assert "hunter2" not in _get_error_text(exc_info.value)
    assert "swordfish" not in _get_error_text(exc_info.value)


@pytest.mark.parametrize(("migration", "body", "error"), _ERRORS_OF_SIGN_UP)
def test__migrate_request__head_rejects_body_of_model_with_serializers__error_should_only_have_the_dumped_values(
    migration: Callable[[RequestInfo], None], body: dict[str, Any], error: dict[str, Any]
):
    @convert_request_to_next_version_for(SignUp)
    def migrate(request: RequestInfo) -> None:
        migration(request)

    versions = VersionBundle(Version("2001-01-01", version_change(migrate=migrate)), Version("2000-01-01"))

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        migrate_request(versions, SignUp, body=_SIGN_UP, version="2000-01-01")
    (body_error,) = exc_info.value.errors
    body_error.pop("url", None)
    assert body_error == error
    assert exc_info.value.body == body
    assert "hunter2" not in _get_error_text(exc_info.value)
    assert "swordfish" not in _get_error_text(exc_info.value)
