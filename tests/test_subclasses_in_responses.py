"""Clients don't get the fields that only a subclass of the response model has"""

import copy
from collections import OrderedDict, defaultdict
from collections.abc import Callable
from typing import Annotated, Any, Optional, Union
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    RootModel,
    SerializeAsAny,
    computed_field,
    create_model,
)
from typing_extensions import TypeAliasType

from cadwyn import VersionedAPIRouter
from cadwyn.structure import ResponseInfo, _subclass_fields, convert_response_to_previous_version_for, schema
from tests.conftest import CreateVersionedClients, version_change


class User(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str


class UserInDB(User):
    hashed_password: str = "secret"
    api_key: str = Field(default="secret", alias="apiKey")
    login_count: int = 5

    @computed_field
    @property
    def session(self) -> str:
        return f"secret of {self.name}"


class UserThatSendsSubclasses(User):
    model_config = ConfigDict(polymorphic_serialization=True)  # pyright: ignore[reportCallIssue]


class PolymorphicUserInDB(UserThatSendsSubclasses):
    model_config = ConfigDict(polymorphic_serialization=True)  # pyright: ignore[reportCallIssue]

    hashed_password: str = "secret"


class Page(BaseModel):
    items: list[User] = Field(validation_alias=AliasChoices("users", "items"))
    by_name: dict[str, User] = {}
    pairs: list[tuple[str, User]] = []
    either: Union[User, "Page", None] = None
    total: int = 1
    # FastAPI sends all fields of these
    data: Any = None
    any_user: Optional[SerializeAsAny[User]] = None
    in_db: Optional[UserInDB] = None
    data_by_name: dict[str, Any] = {}


class PageOfUsersInDB(Page):
    items: list[UserInDB]  # pyright: ignore[reportIncompatibleVariableOverride]


class Users(RootModel[list[User]]):
    pass


class UsersInDB(Users):
    root: list[UserInDB]  # pyright: ignore[reportIncompatibleVariableOverride]


UserAlias = TypeAliasType("UserAlias", User)


class Mailbox(BaseModel):
    model_config = ConfigDict(extra="allow")

    mail: str = Field(validation_alias=AliasChoices("mail", "email"))
    first_owner: Optional[str] = Field(default=None, validation_alias=AliasChoices("first_owner", "owner"))


class MailboxOfUser(Mailbox):
    mail: str = Field(serialization_alias="email")
    # The response model could take it for its own field
    owner: str


class Error(BaseModel):
    detail: str


class Contact(BaseModel):
    api_key: str = Field(alias="apiKey")
    hashed_password: Optional[str] = None


class Owner(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    password: str = Field(validation_alias="hashed_password")


class Team(BaseModel):
    lead: User
    members: list[User] = []


class TeamInDB(Team):
    lead: UserInDB  # pyright: ignore[reportIncompatibleVariableOverride]
    members: list[UserInDB] = []  # pyright: ignore[reportIncompatibleVariableOverride]


USER = UserInDB.model_validate({"name": "Eve", "note": "extra"})
OTHER_USER = UserInDB(name="Bob")
PAGE = {
    "items": [USER, {"name": "Ann", "hashed_password": "hash"}],
    "by_name": {"a": USER},
    "pairs": [["a", USER]],
    "either": {"items": [USER]},
    "data": USER,
    "any_user": USER,
    "in_db": USER,
    "data_by_name": {"a": USER},
}


def _change_nothing(response: ResponseInfo) -> None:
    pass


@pytest.mark.parametrize(
    ("response_model", "content"),
    [
        (User, USER),
        (Annotated[User, "metadata"], USER),
        (Optional[User], USER),
        (Union[User, Error], USER),
        (list[User], [USER, OTHER_USER, User(name="Ann")]),
        (dict[str, list[User]], {"users": [USER]}),
        (dict[str, User], defaultdict(None, {"a": USER})),
        (dict[str, User], OrderedDict(a=USER)),
        (Page, OrderedDict(PAGE)),
        (Mailbox, MailboxOfUser(mail="eve@example.com", owner="secret")),
        (dict[UUID, User], {UUID(int=1): USER}),
        (dict[UUID, Page], {UUID(int=1): PAGE}),
        (Page, PAGE),
        (Page, Page.model_validate(PAGE)),
        (Page, {"users": [USER]}),
        (Page, PageOfUsersInDB(items=[USER])),
        (Optional[dict[str, Page]], {"a": PAGE}),
        (Union[Page, Error], PAGE),
        (Users, [USER]),
        (Users, UsersInDB([USER])),
        (list[UserAlias], [USER]),
        # FastAPI sends all fields of these
        (dict[str, Union[User, Any]], {"a": USER}),
        (UserInDB, USER),
        (Union[User, UserInDB], USER),
        (dict[str, Any], {"user": 1}),
        (User, {"name": "Eve", "hashed_password": "hash"}),
        (User, User.model_validate({"name": "Eve", "hashed_password": "hash"})),
        (SerializeAsAny[User], USER),
        (None, USER),
    ],
)
@pytest.mark.parametrize("migrates", [False, True])
def test__response_model_with_extra_keys__endpoint_returns_subclass__should_send_the_same_as_fastapi(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    response_model: Any,
    content: Any,
    migrates: bool,
):
    async def endpoint():
        return content

    router.get("/users", response_model=response_model)(endpoint)
    fastapi_app = FastAPI()
    fastapi_app.get("/users", response_model=response_model)(endpoint)
    expected = TestClient(fastapi_app).get("/users").json()

    migrate = convert_response_to_previous_version_for("/users", ["GET"])(_change_nothing)
    for client in create_versioned_clients(version_change(**({"migrate": migrate} if migrates else {}))).values():
        assert client.get("/users").json() == expected


def test__response_model_with_extra_keys__field_of_subclass_is_left_out__should_send_the_other_fields(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class UserWithToken(User):
        token: Optional[str] = None

    @router.get("/users", response_model=User, response_model_exclude_none=True)
    async def get_user():
        return UserWithToken(name="Eve")

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/users").json() == {"name": "Eve"}


def test__response_model_with_extra_keys__it_sends_fields_of_subclasses__should_keep_them(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users", response_model=UserThatSendsSubclasses)
    async def get_user():
        return PolymorphicUserInDB(name="Eve")

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/users").json() == {"name": "Eve", "hashed_password": "secret"}


def test__response_model_with_extra_keys__migration_uses_fields_of_subclass__client_should_only_get_what_it_adds(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users")
    async def get_users() -> list[User]:
        return [USER, OTHER_USER]

    @convert_response_to_previous_version_for("/users", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        user, other_user = response.body
        assert user["hashed_password"] == user["apiKey"] == "secret"
        user["has_password"] = bool(user["hashed_password"])
        user["login_count"] += 1
        response.body = [{**other_user}, user]

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/users").json() == [
        # Nothing tells whether the migration has set this number
        {"name": "Bob", "login_count": 5},
        {"name": "Eve", "note": "extra", "has_password": True, "login_count": 6},
    ]
    assert clients["2001-01-01"].get("/users").json() == [{"name": "Eve", "note": "extra"}, {"name": "Bob"}]


@pytest.mark.parametrize("migrates", [False, True])
def test__response_model_with_extra_keys__extra_key_has_same_object_as_field_of_subclass__should_keep_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, migrates: bool
):
    user = User.model_validate({"name": "Ann", "hashed_password": USER.hashed_password, "login_count": 5})

    @router.get("/users")
    async def get_users() -> list[User]:
        return [user, USER]

    @convert_response_to_previous_version_for("/users", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body = [response.body[0] | {}, response.body[1]]

    for client in create_versioned_clients(version_change(**({"migrate": migrate} if migrates else {}))).values():
        assert client.get("/users").json() == [
            {"name": "Ann", "hashed_password": "secret", "login_count": 5},
            {"name": "Eve", "note": "extra"},
        ]


def test__response_model_with_extra_keys__version_has_field_of_subclass__should_send_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users")
    async def get_user() -> User:
        return USER

    clients = create_versioned_clients(version_change(schema(User).field("login_count").existed_as(type=int)))

    assert clients["2000-01-01"].get("/users").json() == {"name": "Eve", "note": "extra", "login_count": 5}
    assert clients["2001-01-01"].get("/users").json() == {"name": "Eve", "note": "extra"}


class Employee(User):
    mail: str = "eve@example.com"
    phones: list[str] = ["123", "456"]
    hashed_password: str = "secret"


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("mail", "eve@example.com"),
        (AliasChoices("contact", "mail"), "eve@example.com"),
        (AliasChoices("mail", "phones"), "eve@example.com"),
        (AliasPath("phones", 0), "123"),
        (AliasChoices(AliasPath("phones", 5), AliasPath("phones", 1), "mail"), "456"),
    ],
)
@pytest.mark.parametrize("default", [..., "none"])
def test__response_model_with_extra_keys__version_reads_field_of_subclass_with_alias__should_send_it(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    alias: Union[str, AliasChoices, AliasPath],
    expected: str,
    default: Any,
):
    @router.get("/users")
    async def get_users() -> list[User]:
        return [Employee(name="Eve"), Employee(name="Ann")]

    contact = Field(default=default, validation_alias=alias)
    clients = create_versioned_clients(version_change(schema(User).field("contact").existed_as(type=str, info=contact)))

    assert clients["2000-01-01"].get("/users").json() == [
        {"name": "Eve", "contact": expected},
        {"name": "Ann", "contact": expected},
    ]
    assert clients["2001-01-01"].get("/users").json() == [{"name": "Eve"}, {"name": "Ann"}]


def test__response_model_with_extra_keys__nothing_has_the_alias_of_the_version__should_send_its_default(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users", response_model=User)
    async def get_user():
        return Employee(name="Eve")

    contact = Field(default="none", validation_alias=AliasChoices("address", AliasPath("phones", 5)))
    clients = create_versioned_clients(version_change(schema(User).field("contact").existed_as(type=str, info=contact)))

    assert clients["2000-01-01"].get("/users").json() == {"name": "Eve", "contact": "none"}


def test__response_model_with_extra_keys__version_reads_another_key_first__should_not_send_field_of_subclass(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users", response_model=User)
    async def get_user():
        return Employee(name="Eve")

    @convert_response_to_previous_version_for("/users", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body["contact"] = "from the migration"

    contact = Field(validation_alias=AliasChoices("address", "contact", "mail"))
    clients = create_versioned_clients(
        version_change(schema(User).field("contact").existed_as(type=str, info=contact), migrate=migrate)
    )

    assert clients["2000-01-01"].get("/users").json() == {"name": "Eve", "contact": "from the migration"}


@pytest.mark.parametrize(
    "alias",
    [
        "mail",
        AliasChoices("mail", "contact"),
        AliasChoices("contact", "mail"),
        AliasPath("phones", 0),
        AliasChoices(AliasPath("phones", 0), "contact"),
    ],
)
@pytest.mark.parametrize("populate_by_name", [True, False])
def test__response_model_with_extra_keys__its_alias_is_the_name_of_a_field_of_subclass__should_send_its_own_value(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    alias: Union[str, AliasChoices, AliasPath],
    populate_by_name: bool,
):
    class Person(BaseModel):
        model_config = ConfigDict(extra="allow", populate_by_name=populate_by_name)

        name: str
        contact: str = Field(validation_alias=alias)

    class PersonInDB(Person):
        mail: str
        phones: list[str]

    @router.get("/users", response_model=Person)
    async def get_user():
        user = PersonInDB.model_validate({"name": "Eve", "mail": "secret", "phones": ["secret"]})
        user.contact = "own"
        return user

    for client in create_versioned_clients(version_change()).values():
        response = client.get("/users")
        assert response.json() == {"name": "Eve", "contact": "own"}
        assert "secret" not in response.text


def test__response_model_with_extra_keys__excluded_field_reads_field_of_subclass__should_send_the_same_as_fastapi(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class UserWithPassword(User):
        password: str = Field(validation_alias="hashed_password", exclude=True)
        optional_password: Optional[str] = Field(default=None, validation_alias="hashed_password", exclude=True)

        @computed_field
        @property
        def has_password(self) -> bool:
            return self.optional_password is not None

    class UserWithPasswordInDB(UserWithPassword):
        hashed_password: str
        api_key: str = "secret"

    @router.get("/users", response_model=UserWithPassword)
    async def get_user():
        return UserWithPasswordInDB.model_validate({"name": "Eve", "hashed_password": "secret"})

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/users").json() == {"name": "Eve", "has_password": True}


def test__response_model_with_extra_keys__subclass_excludes_required_field__should_send_it_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    """The response would fail without the only value that the field can have"""

    class UserWithContact(User):
        contact: str = Field(validation_alias="mail")
        address: str = Field(default="none", validation_alias="street")

    class UserWithContactInDB(UserWithContact):
        contact: str = Field(default="own", exclude=True)
        address: str = Field(default="own", exclude=True)
        mail: str = "a@b.c"
        street: str = "secret"

    @router.get("/users", response_model=UserWithContact)
    async def get_user():
        return UserWithContactInDB(name="Eve")

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/users").json() == {"name": "Eve", "contact": "a@b.c", "address": "none"}


def test__response_model_with_extra_keys__many_hidden_fields_and_aliases__should_look_at_each_alias_once_per_object(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, monkeypatch: pytest.MonkeyPatch
):
    fields: Any = {f"field_{i}": (int, Field(default=i, alias=f"field{i}")) for i in range(20)}
    hidden_fields: Any = {f"hidden_{i}": (str, "secret") for i in range(20)}
    public_type: Any = create_model("Public", __config__=ConfigDict(extra="allow", populate_by_name=True), **fields)
    private_type: Any = create_model("Private", __base__=public_type, **hidden_fields)
    count = 0
    get_read_key = _subclass_fields._get_read_key

    def count_calls(*args: Any) -> Any:
        nonlocal count
        count += 1
        return get_read_key(*args)

    monkeypatch.setattr(_subclass_fields, "_get_read_key", count_calls)

    @router.get("/users", response_model=list[public_type])
    async def get_users():
        return [private_type() for _ in range(3)]

    client = create_versioned_clients(version_change())["2000-01-01"]

    assert client.get("/users").json() == [{f"field{i}": i for i in range(20)}] * 3
    assert count == 3 * 20


def test__response_model_with_extra_keys__union_has_field_with_the_same_key_as_alias__should_send_it_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    """The changelog names it"""

    class Person(BaseModel):
        model_config = ConfigDict(extra="allow")

        name: str = Field(validation_alias=AliasChoices("mail", "name"))

    class Admin(Person):
        mail: str
        name: str
        level: int = 1

    class Developer(Person):
        mail: str
        level: int = 2

    @router.get("/users", response_model=Union[Person, Admin])
    async def get_user():
        developer = Developer.model_validate({"mail": "eve@example.com"})
        developer.name = "Eve"
        return developer

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/users").json()["mail"] == "eve@example.com"


def test__response_model_with_extra_keys__version_lacks_field_with_aliased_object__should_send_it_as_extra_key(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Person(BaseModel):
        model_config = ConfigDict(extra="allow")

        name: str = Field(validation_alias=AliasChoices("mail", "name"))

    class PersonInDB(Person):
        mail: str = "secret"

    class Company(BaseModel):
        model_config = ConfigDict(extra="allow")

        boss: Person

    @router.get("/company", response_model=Company)
    async def get_company():
        boss = PersonInDB.model_validate({"mail": "secret"})
        boss.name = "Eve"
        return {"boss": boss}

    clients = create_versioned_clients(version_change(schema(Company).field("boss").didnt_exist))

    for client in clients.values():
        assert client.get("/company").json() == {"boss": {"name": "Eve"}}


def test__response_model_with_extra_keys__migration_moves_object_to_model_that_reads_a_part__should_send_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    class Phone(BaseModel):
        number: str = Field(validation_alias=AliasPath("phones", 0))

    class Company(BaseModel):
        boss: User

    @router.get("/company", response_model=Company)
    async def get_company():
        return {"boss": Employee(name="Eve")}

    @convert_response_to_previous_version_for("/company", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body["phone"] = response.body["boss"]

    clients = create_versioned_clients(
        version_change(schema(Company).field("phone").existed_as(type=Phone), migrate=migrate)
    )

    assert clients["2000-01-01"].get("/company").json() == {"boss": {"name": "Eve"}, "phone": {"number": "123"}}


@pytest.mark.parametrize(("replaces", "expected"), [(True, {"phones": ["123", "456", "789"]}), (False, {})])
def test__response_model_with_extra_keys__migration_adds_to_list_of_subclass__only_a_new_list_should_count(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    replaces: bool,
    expected: dict[str, Any],
):
    """The changelog names it"""

    @router.get("/users", response_model=User)
    async def get_user():
        return Employee(name="Eve")

    @convert_response_to_previous_version_for("/users", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        if replaces:
            response.body["phones"] = [*response.body["phones"], "789"]
        else:
            response.body["phones"].append("789")

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/users").json() == {"name": "Eve", **expected}


def test__response_model_with_extra_keys__version_has_field_of_subclass_in_nested_model__should_send_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users", response_model=Page, response_model_exclude_unset=True)
    async def get_users():
        return {"items": [USER]}

    change = version_change(
        schema(User).field("login_count").existed_as(type=int), schema(Page).field("items").had(name="users")
    )
    clients = create_versioned_clients(change)

    # The older version reads the renamed field from the first alias
    assert clients["2001-01-01"].get("/users").json() == {"items": [{"name": "Eve", "note": "extra"}]}


def test__response_model_with_extra_keys__migration_copies_nested_objects__client_should_only_get_what_it_adds(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/users", response_model=Page)
    async def get_users():
        return {"items": [USER]}

    @convert_response_to_previous_version_for("/users", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        user = response.body["items"][0]
        user = {**user, "has_password": bool(user["hashed_password"])}
        response.body["items"] = [user, user]

    clients = create_versioned_clients(version_change(migrate=migrate))

    user = {"name": "Eve", "note": "extra", "has_password": True, "login_count": 5}
    assert clients["2000-01-01"].get("/users").json()["items"] == [user, user]


def test__response_model_with_extra_keys__type_can_send_all_fields__should_send_them_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    """The changelog names it"""

    @router.get("/users", response_model=Union[Page, dict[str, Any]])
    async def get_users():
        return {"items": [USER]}

    for client in create_versioned_clients(version_change()).values():
        assert client.get("/users").json()["items"][0]["hashed_password"] == "secret"


def _pop_from_lead(body: Any) -> None:
    body["hashed_password"] = body["lead"].pop("hashed_password")


def _copy_from_lead(body: Any) -> None:
    body["hashed_password"] = body["lead"]["hashed_password"]


def _flatten_lead(body: Any) -> None:
    lead = body.pop("lead")
    body.update(hashed_password=lead["hashed_password"], name=lead["name"])


def _merge_lead(body: Any) -> None:
    body.update(body.pop("lead"))


def _collect_passwords(body: Any) -> None:
    body["passwords"] = [member.pop("hashed_password") for member in (body["lead"], *body["members"])]


def _nest_contacts(body: Any) -> None:
    for member in (body["lead"], *body["members"]):
        member["contact"] = {key: member[key] for key in ("apiKey", "hashed_password")}


def _move_lead(body: Any) -> None:
    body["owner"] = body.pop("lead")


def _copy_lead(body: Any) -> None:
    body["owner"] = {**body["lead"]}


def _share_lead(body: Any) -> None:
    body["owner"] = body["lead"]


def _replace_lead(body: Any) -> None:
    body["lead"] = body["lead"]["hashed_password"]


LEAD = {"name": "Eve", "note": "extra"}
OLD_USER = {**LEAD, "login_count": 5}
NEW_FIELD = schema(Team).field("hashed_password").existed_as(type=str)
NEW_OWNER = schema(Team).field("owner").existed_as(type=Owner)
WITHOUT_LEAD = schema(Team).field("lead").didnt_exist


@pytest.mark.parametrize(
    ("migrate_body", "instructions", "expected"),
    [
        (_pop_from_lead, [NEW_FIELD], {"lead": LEAD, "members": [LEAD], "hashed_password": "secret"}),
        (_copy_from_lead, [NEW_FIELD], {"lead": LEAD, "members": [LEAD], "hashed_password": "secret"}),
        (
            _flatten_lead,
            [NEW_FIELD, WITHOUT_LEAD, schema(Team).field("name").existed_as(type=str)],
            {"name": "Eve", "members": [LEAD], "hashed_password": "secret"},
        ),
        (
            _merge_lead,
            [NEW_FIELD, WITHOUT_LEAD, schema(Team).field("name").existed_as(type=str)],
            {"name": "Eve", "members": [LEAD], "hashed_password": "secret"},
        ),
        (
            _collect_passwords,
            [schema(Team).field("passwords").existed_as(type=list[str])],
            {"lead": LEAD, "members": [LEAD], "passwords": ["secret", "secret"]},
        ),
        (
            _nest_contacts,
            [schema(User).field("contact").existed_as(type=Contact)],
            {
                "lead": {**LEAD, "contact": {"apiKey": "secret", "hashed_password": "secret"}},
                "members": [{**LEAD, "contact": {"apiKey": "secret", "hashed_password": "secret"}}],
            },
        ),
        (_move_lead, [NEW_OWNER, WITHOUT_LEAD], {"members": [LEAD], "owner": {**LEAD, "password": "secret"}}),
        (_share_lead, [NEW_OWNER], {"lead": LEAD, "members": [LEAD], "owner": {**LEAD, "password": "secret"}}),
        (
            _replace_lead,
            [schema(Team).field("lead").had(type=str)],
            {"lead": "secret", "members": [LEAD]},
        ),
        # The changelog names these
        (
            _copy_lead,
            [NEW_OWNER],
            {
                "lead": LEAD,
                "members": [LEAD],
                "owner": {**OLD_USER, "password": "secret", "apiKey": "secret", "session": "secret of Eve"},
            },
        ),
        (
            _change_nothing,
            [schema(Team).field("lead").had(type=dict[str, Any])],
            {
                "lead": {**OLD_USER, "hashed_password": "secret", "apiKey": "secret", "session": "secret of Eve"},
                "members": [LEAD],
            },
        ),
    ],
)
@pytest.mark.parametrize("team", [{"lead": USER, "members": [USER]}, TeamInDB(lead=USER, members=[USER])])
def test__response_model_with_extra_keys__migration_moves_fields_of_subclass__version_should_get_its_fields(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    migrate_body: Callable[[Any], None],
    instructions: list[Any],
    expected: dict[str, Any],
    team: Any,
):
    @router.get("/team", response_model=Team)
    async def get_team():
        return team

    @convert_response_to_previous_version_for("/team", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        migrate_body(response.body)

    clients = create_versioned_clients(version_change(*instructions, migrate=migrate))

    assert clients["2000-01-01"].get("/team").json() == expected
    assert clients["2001-01-01"].get("/team").json() == {"lead": LEAD, "members": [LEAD]}


def test__response_model_with_extra_keys__migration_moves_field_between_users__client_should_get_it(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    @router.get("/team", response_model=Team)
    async def get_team():
        return {"lead": USER, "members": [OTHER_USER]}

    @convert_response_to_previous_version_for("/team", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body["lead"]["hashed_password"] = response.body["members"][0]["hashed_password"]

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/team").json() == {
        "lead": {**LEAD, "hashed_password": "secret"},
        "members": [{"name": "Bob"}],
    }


def test__response_model_with_extra_keys__migration_makes_deep_copy__client_should_get_lists_and_numbers_as_before(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter
):
    """The changelog names it"""

    class UserWithRoles(User):
        hashed_password: str = "secret"
        roles: list[str] = ["admin"]
        login_count: int = 5

    @router.get("/users", response_model=User)
    async def get_user():
        return UserWithRoles(name="Eve")

    @convert_response_to_previous_version_for("/users", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        response.body = copy.deepcopy(response.body)

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/users").json() == {"name": "Eve", "roles": ["admin"], "login_count": 5}
    assert clients["2001-01-01"].get("/users").json() == {"name": "Eve"}


def _leave_out_inner_folders(folders: list[Any]) -> list[Any]:
    """Keep pydantic from taking every path of a migrated body"""
    return [{"name": folder["name"]} if isinstance(folder, dict) else folder for folder in folders]


class Folder(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    folders: Annotated[list["Folder"], BeforeValidator(_leave_out_inner_folders)] = []


class FolderInDB(Folder):
    hashed_password: str = "secret"


def _put_into_itself(body: Any) -> None:
    for folder in body["folders"]:
        folder["folders"] = [body, body]


def _put_into_itself_as_a_tuple(body: Any) -> None:
    body["folders"] = (*body["folders"], body, body)


def _nest_twice_on_each_level(body: Any) -> None:
    folder = body["folders"][0]
    for _ in range(50):
        folder = {"name": "x", "folders": [folder, folder]}
    body["folders"] = [folder]


@pytest.mark.parametrize(
    ("nest", "names"),
    [
        (_put_into_itself, ["b", "c"]),
        (_put_into_itself_as_a_tuple, ["b", "c", "a", "a"]),
        (_nest_twice_on_each_level, ["x"]),
    ],
)
def test__response_model_with_extra_keys__migration_puts_body_into_places_with_endless_paths__should_end(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    nest: Callable[[Any], None],
    names: list[str],
):
    @router.get("/folders", response_model=Folder)
    async def get_folder():
        return FolderInDB(name="a", folders=[FolderInDB(name="b"), FolderInDB(name="c")])

    @convert_response_to_previous_version_for("/folders", ["GET"])
    def migrate(response: ResponseInfo) -> None:
        nest(response.body)

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/folders").json() == {
        "name": "a",
        "folders": [{"name": name, "folders": []} for name in names],
    }
