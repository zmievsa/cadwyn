"""Clients get what the serializers for JSON make of the returned objects, also where the response has no type"""

import collections
import dataclasses
import gc
import json
import time
import weakref
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple, Optional, Union
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    PlainValidator,
    RootModel,
    SerializationInfo,
    SerializeAsAny,
    WrapSerializer,
    computed_field,
    create_model,
    field_serializer,
    model_serializer,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_core import PydanticSerializationError
from typing_extensions import TypedDict, override

from cadwyn import VersionedAPIRouter, migrate_response
from cadwyn_core.structure import Version, VersionBundle, convert_response_to_previous_version_for
from cadwyn_core.structure.data import ResponseInfo
from tests.conftest import CreateVersionedClients, version_change

Masked = Annotated[str, PlainSerializer(lambda _: "***", when_used="json")]


class Owner(BaseModel):
    owner: str = "Eve"


class Token(Owner):
    token: Masked = "secret"


class TokenWithInfo(BaseModel):
    token: str = "secret"
    count: Annotated[int, PlainSerializer(lambda _: "hidden", when_used="json")] = 5
    nothing: Optional[Masked] = None

    @field_serializer("token")
    def mask(self, value: str, info: SerializationInfo) -> str:
        return "***" if info.mode == "json" else value


class TokenWithLists(Token):
    numbers: list[int] = [1, 2]
    parts: Annotated[tuple[str, list[str]], PlainSerializer(lambda _: "***", when_used="json")] = ("s", ["ecret"])


class TokenWithOtherKeysInJson(BaseModel):
    token: str = "secret"
    owner: str = "Eve"

    @model_serializer(when_used="json")
    def to_json(self) -> dict[str, Any]:
        return {"owner": "E", "has_token": True}


class TokenWithDataAndOtherKeysInJson(TokenWithOtherKeysInJson):
    data: Any = None


class TokenAsText(BaseModel):
    token: str = "secret"
    data: Any = None

    @model_serializer(when_used="json")
    def to_json(self) -> str:
        return "***"


class TokenWithOverriddenDump(BaseModel):
    token: str = "secret"

    @override
    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        dump = BaseModel.model_dump(self, **kwargs)
        return {**dump, "token": "***"} if kwargs.get("mode") == "json" else dump


class TokenWithNarrowOverriddenDump(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    token: str = "secret"
    data: Any = None

    @override
    def model_dump(  # ty: ignore[incompatible-method-override]
        self, *, mode: str = "python", by_alias: bool = False, exclude_unset: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        if "fallback" in kwargs:
            raise TypeError("model_dump() got an unexpected keyword argument 'fallback'")
        dump = BaseModel.model_dump(self, mode=mode, by_alias=by_alias, exclude_unset=exclude_unset)
        return {**dump, "token": "***"} if mode == "json" else dump


class TokenWithoutJson(BaseModel):
    token: str = "secret"

    @model_serializer(when_used="json")
    def to_json(self) -> dict[str, Any]:
        return {}


class OptionalToken(RootModel["Optional[OptionalToken]"]):
    pass


class TokenDict(TypedDict):
    token: Masked


@pydantic_dataclass
class TokenDataclass:
    token: Masked = "secret"


@dataclasses.dataclass
class DataclassWithToken:
    token: Token


class TokenPair(NamedTuple):
    token: Token
    number: int


class TokenWithSerializerAsText(BaseModel):
    token: Annotated[Token, PlainSerializer(lambda _: "***", when_used="json-unless-none")] = Token()
    excluded: Token = Field(default=Token(), exclude=True)
    by_token: dict[Annotated[str, PlainSerializer(lambda _: "***", when_used="json")], int] = {"secret": 1}


class Anything(RootModel[Any]):
    pass


class OwnerWithSubclass(BaseModel):
    """Pydantic serializes the objects of subclasses here, though the types don't tell which ones"""

    any_owner: SerializeAsAny[Owner]
    validated: Annotated[Any, PlainValidator(lambda value: value)]
    owners: list[SerializeAsAny[Owner]]


class OwnerOfAnotherClass(BaseModel):
    """The types don't tell about the serializer of the object"""

    owner: Owner

    @classmethod
    def make(cls) -> "OwnerOfAnotherClass":
        return cls.model_construct(owner=TokenWithInfo())


class Tokens(RootModel[list[Token]]):
    pass


class Unserializable:
    pass


class TokensInFields(BaseModel):
    model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

    tokens: list[Token] = [Token()]
    by_id: dict[int, Token] = {1: Token()}
    pair: tuple[Token, int] = (Token(), 1)
    masked: tuple[Masked, ...] = ("secret",)
    as_dict: TokenDict = {"token": "secret"}
    anything: Any = None


class TokensInQueue(BaseModel):
    """The oldest versions of pydantic can't serialize a deque as `Any`"""

    queue: collections.deque[Token] = Field(default_factory=lambda: collections.deque([Token()]))


class Holder(BaseModel):
    data: Any = None


class HolderWithMetadata(BaseModel):
    """The schemas of pydantic have a key with the name of its field, too"""

    metadata: Any


class AllOf(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["all"] = "all"
    token: Masked = "secret"
    filters: "list[Annotated[Union[AllOf, AnyOf], Field(discriminator='kind')]]" = []


class AnyOf(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["any"] = "any"
    token: Masked = "secret"
    filters: "list[Annotated[Union[AllOf, AnyOf], Field(discriminator='kind')]]" = []


def make_deep_filter() -> Union[AllOf, AnyOf]:
    """Return models of a union that refer to each other, deep enough to take minutes if each level doubles the work"""
    deep_filter: Union[AllOf, AnyOf] = AllOf(extra=Token())
    for level in range(24):
        deep_filter = (AnyOf, AllOf)[level % 2](filters=[deep_filter])
    return deep_filter


SHARED_LIST = [1]


@pytest.mark.parametrize(
    ("content", "response_model"),
    [
        *(
            (content, response_model)
            for content in (
                Token(),
                TokenWithInfo(),
                TokenWithOtherKeysInJson(),
                TokenAsText(),
                TokenAsText(data=iter(["secret"])),
                TokenWithoutJson(),
                Tokens([Token()]),
                Anything(Token()),
                Holder(data=TokenPair(Token(), 1)),
                TokenWithSerializerAsText(),
                OwnerWithSubclass(any_owner=Token(), validated=Token(), owners=[Token(), Owner()]),
                TokensInFields(anything=[Token(), {"a": (Token(),)}], extra=Token()),
                Holder(data=TokenDataclass()),
                Holder(data=DataclassWithToken(Token())),
                Holder(data={1: TokenAsText(), "b": TokenWithOtherKeysInJson()}),
                [Token(), {"a": Token()}],
                (Token(),),
                {"a": Token(), 1: [Token()], "b": "text"},
                [Owner(), Owner(owner="Bob"), {"a": Owner()}],
                Holder(data=[SHARED_LIST, SHARED_LIST, Token()]),
            )
            for response_model in (None, Any, Union[Any, Token])
        ),
        # FastAPI only calls overridden methods where the response has no type
        (TokenWithOverriddenDump(), None),
        (TokenWithNarrowOverriddenDump(), None),
        (OptionalToken(None), OptionalToken),
        (OwnerOfAnotherClass.make(), None),
        (OwnerOfAnotherClass.make(), Any),
        ([Token()], list[Any]),
        ({"a": Token()}, dict[str, Any]),
        ({"a": Token()}, dict),
        (Holder(data=Token()), Holder),
        (HolderWithMetadata(metadata=Token()), HolderWithMetadata),
        (TokensInFields(anything=Token(), extra=Token()), TokensInFields),
        (TokensInQueue(), None),
        (TokensInQueue(), TokensInQueue),
        (make_deep_filter(), AllOf),
        (Token(), Union[dict[str, Any], Token]),
        (Token(), Token),
        (TokenWithDataAndOtherKeysInJson(), TokenWithDataAndOtherKeysInJson),
        (TokenAsText(), TokenAsText),
    ],
)
def test__response_with_json_serializers__migrations_change_nothing__should_be_the_same_as_in_fastapi(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, content: Any, response_model: Any
):
    app = FastAPI()
    for app_or_router in (app, router):
        app_or_router.add_api_route("/token", lambda: content, response_model=response_model)
    expected = TestClient(app).get("/token").json()
    assert "secret" not in str(expected)

    @convert_response_to_previous_version_for("/token", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        pass

    # Only the older version has a migration
    for client in create_versioned_clients(version_change(migrate=migrate)).values():
        assert client.get("/token").json() == expected


def test__response_with_json_serializers__migration_changes_body__should_get_python_values_and_client_the_json_ones(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/tokens", response_model=None)
    async def get_tokens() -> Any:
        return {
            "moved": Token(),
            "copied": Token(),
            "changed": Token(),
            "removed": Token(),
            "other_keys": TokenWithOtherKeysInJson(),
            "secret_of_other_keys": TokenWithOtherKeysInJson(),
            "from_json": Token(),
            "items": [TokenWithInfo(), TokenWithInfo(count=6)],
            "with_lists": TokenWithLists(),
            "with_changed_lists": TokenWithLists(),
        }

    @convert_response_to_previous_version_for("/tokens", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        body = response.body
        for key in ("with_lists", "with_changed_lists"):
            assert body[key] == {"owner": "Eve", "token": "secret", "numbers": [1, 2], "parts": ("s", ["ecret"])}
        body["parts_of_lists"] = body["with_lists"]["parts"]
        changed_lists = body.pop("with_changed_lists")
        changed_lists["numbers"].append(3)
        changed_lists["parts"][1].append("changed")
        assert {key: value for key, value in body.items() if key not in ("with_lists", "parts_of_lists")} == {
            key: {"owner": "Eve", "token": "secret"}
            for key in ("moved", "copied", "changed", "removed", "other_keys", "secret_of_other_keys", "from_json")
        } | {"items": [{"token": "secret", "count": count, "nothing": None} for count in (5, 6)]}
        body["moved_token"] = body.pop("moved")["token"]
        body["copied"] = {**body["copied"], "new": 1}
        body["changed"]["token"] = "changed"
        del body["removed"]["token"]
        body["secret_of_other_keys"] = body["secret_of_other_keys"]["token"]
        body["with_changed_lists"] = changed_lists
        body["added"] = {"new": {"new": 1}}
        body["from_json"], body["items"] = json.loads(json.dumps([body["from_json"], body["items"]]))

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/tokens").json() == {
        "moved_token": "***",
        "copied": {"owner": "Eve", "token": "***", "new": 1},
        "changed": {"owner": "Eve", "token": "changed"},
        "removed": {"owner": "Eve"},
        "other_keys": {"owner": "E", "has_token": True},
        # JSON has no such value
        "secret_of_other_keys": None,
        "from_json": {"owner": "Eve", "token": "***"},
        "items": [{"token": "***", "count": "hidden", "nothing": None}] * 2,
        "added": {"new": {"new": 1}},
        "with_lists": {"owner": "Eve", "token": "***", "numbers": [1, 2], "parts": "***"},
        "parts_of_lists": "***",
        "with_changed_lists": {
            "owner": "Eve",
            "token": "***",
            "numbers": [1, 2, 3],
            "parts": ["s", ["ecret", "changed"]],
        },
    }


class TokenOfAnyType(BaseModel):
    token: Annotated[Any, PlainSerializer(lambda _: "***", when_used="json")]


@pytest.mark.parametrize(
    "token",
    [
        "secret",
        b"secret",
        b"\xff\xfe",
        1234,
        1.5,
        Decimal("1.5"),
        date(1990, 1, 2),
        datetime(1990, 1, 2, tzinfo=timezone.utc),
        UUID(int=1),
        [1],
        {"a": 1},
    ],
)
def test__response_with_json_serializers__migration_moves_value__should_hide_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, token: Any
):
    @router.get("/token", response_model=None)
    async def get_token() -> Any:
        return TokenOfAnyType(token=token)

    @convert_response_to_previous_version_for("/token", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        assert response.body == {"token": token}
        response.body = {"old_token": response.body["token"]}

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/token").json() == {"old_token": "***"}


def _fail(value: Any) -> Any:
    raise RuntimeError(f"No JSON for {type(value)}")


Broken = Annotated[str, PlainSerializer(_fail, when_used="json")]


class TokenWithBrokenField(Token):
    broken: Broken = "secret"

    @computed_field
    def token_hint(self) -> Masked:
        return self.token[:3]


class TokensWithBrokenField(BaseModel):
    tokens: list[Broken] = ["secret", "secret 2"]


class TokenWithBrokenSerializer(BaseModel):
    token: str = "secret"

    @model_serializer(when_used="json")
    def to_json(self) -> Any:
        return _fail(self)


class TokenWithBrokenOverriddenDump(TokenWithBrokenField):
    @override
    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        return BaseModel.model_dump(self, **kwargs)


@pytest.mark.parametrize("response_model", [None, Any])
@pytest.mark.parametrize(
    "content",
    [
        TokenWithBrokenField(),
        TokensWithBrokenField(),
        TokenWithBrokenSerializer(),
        TokenWithBrokenOverriddenDump(),
        TokensInFields(extra=TokenWithBrokenField()),
        Holder(data={"a": [Token(), TokenWithBrokenField()]}),
        [Token(), TokenWithBrokenField()],
    ],
)
def test__response_with_json_serializers__serializer_fails_where_response_has_no_type__should_fail_like_fastapi(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, content: Any, response_model: Any
):
    app = FastAPI()
    for app_or_router in (app, router):
        app_or_router.add_api_route("/token", lambda: content, response_model=response_model)

    # FastAPI doesn't send the value that the serializer hides, so we shouldn't do it either
    for client in (TestClient(app), *create_versioned_clients(version_change()).values()):
        with pytest.raises(PydanticSerializationError, match="No JSON for"):
            client.get("/token")


def test__response_with_json_serializers__serializer_fails_and_migration_changes_only_a_part__should_fail(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/tokens", response_model=None)
    async def get_tokens() -> Any:
        return TokensWithBrokenField()

    @convert_response_to_previous_version_for("/tokens", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        # We don't know which of the items the serializer has failed for
        response.body["tokens"][0] = "changed"

    clients = create_versioned_clients(version_change(migrate=migrate))

    with pytest.raises(PydanticSerializationError, match="No JSON for"):
        clients["2000-01-01"].get("/tokens")


def test__response_with_json_serializers__own_method_can_not_dump_json__should_have_the_python_values(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class ModelWithoutMode(BaseModel):
        name: str = "Eve"

        @override
        def model_dump(  # ty: ignore[incompatible-method-override]
            self, *, by_alias: bool, exclude_unset: bool, exclude_defaults: bool, exclude_none: bool
        ) -> dict[str, Any]:
            settings = {"by_alias": by_alias, "exclude_unset": exclude_unset}
            return {"name": self.name, **settings, "excludes": exclude_defaults or exclude_none}

    @router.get("/model", response_model=None)
    async def get_model() -> Any:
        return ModelWithoutMode()

    @router.get("/unserializable", response_model=None)
    async def get_unserializable() -> Any:
        return TokenWithNarrowOverriddenDump(token="public", data=Unserializable())

    @convert_response_to_previous_version_for("/unserializable", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body["data"] = "serializable"

    client = create_versioned_clients(version_change(migrate=migrate))["2000-01-01"]

    assert client.get("/model").json() == {"name": "Eve", "by_alias": True, "exclude_unset": False, "excludes": False}
    assert client.get("/unserializable").json() == {"token": "public", "data": "serializable"}


def test__response_with_json_serializers__serializer_fails_for_field_that_migration_removes__should_not_fail(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/token", response_model=None)
    async def get_token() -> Any:
        return TokenWithBrokenField()

    @convert_response_to_previous_version_for("/token", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        del response.body["broken"]

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/token").json() == {"owner": "Eve", "token": "***", "token_hint": "***"}


class NewAccount(BaseModel):
    token: Annotated[int, PlainSerializer(lambda _: "hidden", when_used="json")]
    data: Any = None


def test__response_with_json_serializers__version_moves_value_between_typed_and_untyped_fields__should_hide_it_in_both(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/account", response_model=NewAccount)
    async def get_account() -> Any:
        return NewAccount(token=1234, data=TokenWithInfo())

    @convert_response_to_previous_version_for(NewAccount)
    def migrate(response: ResponseInfo) -> None:
        # The type of the field rejects the text that its serializer returns
        assert response.body["data"]["count"] == 5
        response.body["token"], response.body["data"] = response.body["data"]["count"], response.body["token"]

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2001-01-01"].get("/account").json()["token"] == "hidden"
    assert clients["2000-01-01"].get("/account").json() == {"token": "hidden", "data": "hidden"}


class Formats(BaseModel):
    model_config = ConfigDict(ser_json_timedelta="float", ser_json_bytes="base64", ser_json_inf_nan="strings")

    duration: timedelta = timedelta(days=1)
    data: bytes = b"\xff"
    text: bytes = b"text"
    number: float = float("inf")
    price: Decimal = Decimal("1.5")
    time: datetime = datetime(2020, 1, 1, tzinfo=timezone.utc)
    unserializable: Any = None
    token: Masked = "secret"


def test__response_with_json_serializers__config_of_model_changes_formats__other_values_should_stay_as_they_were(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/formats", response_model=Any)
    async def get_formats() -> Any:
        return Formats(unserializable=[Unserializable(), Token()])

    @convert_response_to_previous_version_for("/formats", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        assert isinstance(response.body["unserializable"].pop(0), Unserializable)
        assert response.body.pop("data") == b"\xff"

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/formats").json() == {
        "duration": "P1D",
        "text": "text",
        "number": None,
        "price": "1.5",
        "time": "2020-01-01T00:00:00Z",
        "token": "***",
        "unserializable": [{"owner": "Eve", "token": "***"}],
    }


def reverse(values: list[Any], handler: Any) -> Any:
    return handler(values[::-1])


Reversed = WrapSerializer(reverse, when_used="json")


class Log(BaseModel):
    owner: str
    key: Annotated[str, PlainSerializer(lambda key: f"{key[0]}***", when_used="json")]


class ReversedTokens(BaseModel):
    model_config = ConfigDict(ser_json_bytes="base64")

    tokens: Annotated[list[Token], Reversed]
    numbers: Annotated[list[int], Reversed] = [1, 2, 3]
    keys: Annotated[list[bytes], Reversed] = [b"\xff", b"k"]
    logs: Annotated[list[Log], Reversed] = []


@pytest.mark.parametrize("migrates", [False, True])
def test__response_with_json_serializers__serializer_moves_the_items__values_should_stay_with_their_items(
    migrates: bool, create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/tokens", response_model=None)
    async def get_tokens() -> Any:
        return ReversedTokens.model_construct(tokens=[Token(owner="Amy"), Token(owner="Zoe")], numbers=[1, 2, 3])

    @router.get("/equal_tokens", response_model=None)
    async def get_equal_tokens() -> Any:
        return ReversedTokens(
            tokens=[Token(owner="Amy"), Token(owner="Amy"), Token(owner="Zoe")],
            logs=[Log(owner="Amy", key="key"), Log(owner="Amy", key="secret"), Log(owner="Zoe", key="token")],
        )

    @convert_response_to_previous_version_for("/tokens", ["GET"])
    def greet(response: ResponseInfo) -> None:
        del response.body["keys"]
        response.body["numbers"][0] = 10
        for token in response.body["tokens"]:
            token["greeting"] = f"Hi {token['owner']}"

    @convert_response_to_previous_version_for("/equal_tokens", ["GET"])
    def number(response: ResponseInfo) -> None:
        del response.body["keys"]
        for index, item in enumerate(response.body["tokens"] + response.body["logs"]):
            item["index"] = index

    migrations = {"greet": greet, "number": number} if migrates else {}
    client = create_versioned_clients(version_change(**migrations))["2000-01-01"]

    if not migrates:
        assert client.get("/tokens").json()["tokens"] == [{"owner": name, "token": "***"} for name in ("Zoe", "Amy")]
        return
    assert client.get("/tokens").json() == {
        "tokens": [
            {"owner": "Amy", "token": "***", "greeting": "Hi Amy"},
            {"owner": "Zoe", "token": "***", "greeting": "Hi Zoe"},
        ],
        "numbers": [10, 2, 3],
        "logs": [],
    }
    response = client.get("/equal_tokens").json()
    assert response["tokens"] == [
        {"owner": "Amy", "token": "***", "index": 0},
        {"owner": "Amy", "token": "***", "index": 1},
        {"owner": "Zoe", "token": "***", "index": 2},
    ]
    # No key tells these apart, so Cadwyn doesn't know which JSON belongs to which of them
    assert response["logs"] == [
        {"owner": "Amy", "key": "key", "index": 3},
        {"owner": "Amy", "key": "secret", "index": 4},
        {"owner": "Zoe", "key": "token", "index": 5},
    ]


class Member(BaseModel):
    ids: set[int]
    token: Masked = "secret"


class Team(BaseModel):
    name: str
    members: Annotated[list[Member], Reversed]


class Teams(BaseModel):
    teams: Annotated[list[Team], Reversed]


def test__response_with_json_serializers__serializers_move_nested_lists_with_sets__values_should_stay_with_their_items(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/teams", response_model=None)
    async def get_teams() -> Any:
        first_team = Team(name="a", members=[Member(ids={1}), Member(ids={2})])
        return Teams(teams=[first_team, Team(name="b", members=[Member(ids={3})])])

    @convert_response_to_previous_version_for("/teams", ["GET"])
    def count(response: ResponseInfo) -> None:
        for team in response.body["teams"]:
            for member in team["members"]:
                member["first_id"] = min(member["ids"])

    client = create_versioned_clients(version_change(count=count))["2000-01-01"]

    members = [{"ids": [index], "token": "***", "first_id": index} for index in (1, 2, 3)]
    assert client.get("/teams").json() == {
        "teams": [{"name": "a", "members": members[:2]}, {"name": "b", "members": members[2:]}]
    }


class Comment(BaseModel):
    replies: list["Comment"] = []
    text: str = ""
    email: Masked = "me@example.com"
    tags: Annotated[list[Any], Reversed] = []


@pytest.mark.parametrize("migrates", [False, True])
def test__response_with_json_serializers__deep_tree_with_a_long_text__should_not_take_longer_for_each_level(
    migrates: bool, create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/comments", response_model=None)
    async def create_comment(body: Comment) -> Any:
        return body

    @convert_response_to_previous_version_for("/comments", ["POST"])
    def like(response: ResponseInfo) -> None:
        response.body["likes"] = 1

    client = create_versioned_clients(version_change(**({"like": like} if migrates else {})))["2000-01-01"]
    comment: dict[str, Any] = {"text": "x" * 1_000_000, "tags": [{"tag": index} for index in range(5000)]}
    expected: dict[str, Any] = {**comment, "replies": [], "email": "***", "tags": comment["tags"][::-1]}
    for index in range(80):
        # These emails are the same as their masks, so only the values further down tell that there is something to hide
        comment = {"text": str(index), "email": "***", "replies": [comment, {"text": "b"}]}
        reply = {"replies": [], "text": "b", "email": "***", "tags": []}
        expected = {**comment, "replies": [expected, reply], "tags": []}

    started = time.perf_counter()
    response = client.post("/comments", json=comment)
    # This takes milliseconds, so it only fails if we look at the same data at every level
    assert time.perf_counter() - started < 5
    assert response.json() == {**expected, **({"likes": 1} if migrates else {})}


class Extendable(BaseModel):
    model_config = ConfigDict(extra="allow")

    token: Masked


class Table(BaseModel):
    rows: list[dict[str, Any]]
    reversed_rows: Annotated[list[dict[str, Any]], Reversed]
    token: Masked = "secret"


@pytest.mark.parametrize("migrates", [False, True])
def test__response_with_json_serializers__one_item_has_many_keys_and_many_items_have_none__should_not_take_longer(
    migrates: bool, create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.post("/tables", response_model=None)
    async def create_table(body: Table) -> Any:
        return body

    @convert_response_to_previous_version_for("/tables", ["POST"])
    def number(response: ResponseInfo) -> None:
        for name in ("rows", "reversed_rows"):
            response.body[name][0]["is_first"] = True

    client = create_versioned_clients(version_change(**({"number": number} if migrates else {})))["2000-01-01"]
    wide_row = {f"key{index}": index for index in range(3000)}
    rows: list[Any] = [wide_row, *({} for _ in range(3000))]
    numbered_rows: list[Any] = [wide_row, *({"key0": -index} for index in range(1, 3000))]

    started = time.perf_counter()
    response = client.post("/tables", json={"rows": rows, "reversed_rows": numbered_rows})
    # This takes milliseconds, so it only fails if we look at every key in every row
    assert time.perf_counter() - started < 5
    expected_rows, expected_numbered_rows = rows, numbered_rows[::-1]
    if migrates:
        first_row = {**wide_row, "is_first": True}
        expected_rows, expected_numbered_rows = [first_row, *rows[1:]], [first_row, *numbered_rows[1:]]
    assert response.json() == {
        "rows": expected_rows,
        "reversed_rows": expected_numbered_rows,
        "token": "***",
    }


@pytest.mark.parametrize("response_model", [None, list[Extendable]])
def test__response__endpoint_makes_new_classes_for_each_request__they_should_not_stay_in_memory(
    response_model: Any, create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    classes: list[weakref.ref[Any]] = []

    @router.get("/objects", response_model=response_model)
    async def get_objects() -> Any:
        objects: list[Any] = []
        for _ in range(20):
            nested_class = create_model("Nested", number=(int, 1))
            new_class = create_model(
                "New", __base__=Extendable, first=(nested_class, nested_class()), second=(nested_class, nested_class())
            )
            classes.extend(map(weakref.ref, (nested_class, new_class)))
            objects.append(new_class(token="secret"))
        return objects

    client = create_versioned_clients(version_change())["2000-01-01"]
    counts: list[int] = []
    for _ in range(3):
        for _ in range(10):
            response = client.get("/objects").json()
            nested = {} if response_model else {"first": {"number": 1}, "second": {"number": 1}}
            assert response == [{"token": "***", **nested}] * 20
        gc.collect()
        counts.append(sum(ref() is not None for ref in classes))

    assert len(classes) == 1200
    # Cadwyn remembers some of them, but their number doesn't grow with the number of requests
    assert max(counts) < 600


class LazyNumbers(BaseModel):
    numbers: Iterable[int]
    token: Masked = "secret"


def test__response_with_json_serializers__model_has_lazy_values__should_have_all_of_their_items(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/numbers", response_model=Any)
    async def get_numbers() -> Any:
        return LazyNumbers(numbers=iter([1, 2]))

    @router.get("/root", response_model=Any)
    async def get_root() -> Any:
        return Anything(iter([1, 2]))

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/numbers").json() == {"numbers": [1, 2], "token": "***"}
        assert client.get("/root").json() == [1, 2]


def test__migrate_response__body_has_json_serializers__should_hide_values_where_the_body_has_no_type():
    @convert_response_to_previous_version_for(Holder)
    def migrate(response: ResponseInfo) -> None:
        assert response.body == {"data": {"owner": "Eve", "token": "secret"}}

    @convert_response_to_previous_version_for(Token)
    def turn_into_error(response: ResponseInfo) -> None:
        response.status_code = 400

    versions = VersionBundle(
        Version("2001-01-01", version_change(migrate=migrate, turn_into_error=turn_into_error)), Version("2000-01-01")
    )

    response = migrate_response(versions, Holder, body=Holder(data=Token()), version="2000-01-01")
    assert response.body.data == {"owner": "Eve", "token": "***"}
    # The error has no type, but a successful response has the models that pydantic serializes itself
    response = migrate_response(versions, Token, body=Token(), version="2000-01-01")
    assert response.body == {"owner": "Eve", "token": "***"}
    response = migrate_response(versions, Token, body=Token(), version="2001-01-01")
    assert response.body.token == "secret"
