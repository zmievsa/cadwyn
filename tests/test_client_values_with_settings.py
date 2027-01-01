"""What clients send, hide, and can't set must not depend on the settings, nor on who else reads the body"""

import dataclasses
import json
from typing import Annotated, Any, Union

import pytest
from fastapi import Body, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    Json,
    PlainSerializer,
    Tag,
    WrapSerializer,
    model_validator,
)
from typing_extensions import override

from cadwyn import Cadwyn, VersionBundle, VersionedAPIRouter, migrate_request
from cadwyn_core.exceptions import CadwynHeadRequestValidationError
from cadwyn_core.structure import convert_request_to_next_version_for, schema
from cadwyn_core.structure.data import RequestInfo
from tests.conftest import CADWYN_10_BEHAVIOR, version_change, versions

Masked = Annotated[str, PlainSerializer(lambda _: "***")]
SETTINGS: list[dict[str, Any]] = [{}, *({name: True} for name in CADWYN_10_BEHAVIOR), CADWYN_10_BEHAVIOR]
with_all_settings = pytest.mark.parametrize("settings", SETTINGS, ids=lambda settings: ",".join(settings) or "none")
with_dumped_keys: dict[str, Any] = {"pass_on_fields_with_aliases": True}


class Login(BaseModel):
    name: str
    password: Masked
    is_admin: bool = False


class LoginWithCoupon(Login):
    coupon: str = "none"


class Inviter(BaseModel):
    code: int = 0


async def get_inviter(inviter: Inviter) -> None:
    pass


def create_app(
    router: VersionedAPIRouter, settings: dict[str, Any], *instructions: Any, dependencies: Any = (), **migrations: Any
) -> Cadwyn:
    change = version_change(*instructions, **migrations)
    app = Cadwyn(versions=VersionBundle(*versions(change)), dependencies=list(dependencies), **settings)
    app.generate_and_include_versioned_routers(router)
    return app


def create_client(*args: Any, **kwargs: Any) -> TestClient:
    return TestClient(create_app(*args, **kwargs), headers={"x-api-version": "2000-01-01"})


@convert_request_to_next_version_for(Login)
def check_mask(request: RequestInfo) -> None:
    assert request.body == {"name": "Eve", "password": "***"}


@with_all_settings
@pytest.mark.parametrize("migrations", [{}, {"migrate": check_mask}])
@pytest.mark.parametrize("dependencies", [[], [Depends(get_inviter)]])
def test__request_with_serializers__endpoint_should_get_client_value_even_if_app_dependency_has_another_body(
    settings: dict[str, Any], migrations: Any, dependencies: Any
):
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(login: Login) -> Any:
        return login.password, getattr(login, "is_admin", False)

    hidden = schema(Login).field("is_admin").didnt_exist
    client = create_client(router, settings, hidden, dependencies=dependencies, **migrations)
    login = {"name": "Eve", "password": "hunter2", "is_admin": True}

    response = client.post("/logins", json={"login": login, "inviter": {"code": 1}} if dependencies else login)

    assert response.json() == ["hunter2", False]


@with_all_settings
@pytest.mark.parametrize("dependencies", [[], [Depends(get_inviter)]])
def test__request_with_serializers__head_rejects_body_next_to_the_one_of_app_dependency__error_should_have_the_mask(
    settings: dict[str, Any], dependencies: Any
):
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(login: Login) -> None:
        raise NotImplementedError

    @convert_request_to_next_version_for(Login)
    def remove_name(request: RequestInfo) -> None:
        del request.body["name"]

    client = create_client(router, settings, dependencies=dependencies, migrate=remove_name)
    login = {"name": "Eve", "password": "hunter2"}

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        client.post("/logins", json={"login": login, "inviter": {"code": 1}} if dependencies else login)

    assert "hunter2" not in f"{exc_info.value} {exc_info.value.errors} {exc_info.value.body}"
    assert exc_info.value.errors[0]["input"] == {"password": "***"}


@with_all_settings
def test__request_with_serializers__body_param_has_the_name_of_a_field__error_should_have_the_value_of_the_right_field(
    settings: dict[str, Any],
):
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(name: Login) -> None:
        raise NotImplementedError

    @convert_request_to_next_version_for(Login)
    def set_invalid_value(request: RequestInfo) -> None:
        request.body["is_admin"] = "unknown"

    client = create_client(router, settings, dependencies=[Depends(get_inviter)], migrate=set_invalid_value)

    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        client.post("/logins", json={"name": {"name": "Eve", "password": "hunter2"}, "inviter": {"code": 1}})

    assert [error["input"] for error in exc_info.value.errors] == ["unknown"]


@with_all_settings
@pytest.mark.parametrize("dependencies", [[], [Depends(get_inviter)]])
def test__request_with_aliased_body_param__client_sends_hidden_field__endpoint_should_get_the_rest(
    settings: dict[str, Any], dependencies: Any
):
    """Cadwyn then takes the body as the client has sent it, and the dependency of the app makes the client embed it"""
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(login: Annotated[Login, Body(alias="user")]) -> Any:
        return login.password, getattr(login, "is_admin", False)

    client = create_client(router, settings, schema(Login).field("is_admin").didnt_exist, dependencies=dependencies)
    login = {"name": "Eve", "password": "hunter2", "is_admin": True}

    response = client.post("/logins", json={"user": login, "inviter": {"code": 1}} if dependencies else login)

    assert response.json() == ["hunter2", False]


@with_all_settings
@pytest.mark.parametrize("has_migration", [False, True])
def test__request_with_serializers__dependency_reads_fewer_fields_than_endpoint__both_should_get_client_value(
    settings: dict[str, Any], has_migration: bool
):
    router = VersionedAPIRouter()

    async def get_login(login: Login) -> Any:
        return login.password, getattr(login, "is_admin", False)

    @router.post("/logins")
    async def log_in(login: LoginWithCoupon, login_of_dependency: Annotated[Any, Depends(get_login)]) -> Any:
        return [login.password, login.is_admin], login_of_dependency

    @convert_request_to_next_version_for("/logins", ["POST"])
    def migrate(request: RequestInfo) -> None:
        assert request.body["password"] == "***"
        request.body["name"] += "!"

    hidden = schema(Login).field("is_admin").didnt_exist
    client = create_client(router, settings, hidden, **({"migrate": migrate} if has_migration else {}))

    response = client.post("/logins", json={"name": "Eve", "password": "hunter2", "is_admin": True, "coupon": "A"})

    assert response.json() == [["hunter2", False]] * 2


@pytest.mark.filterwarnings("ignore:Cadwyn loses fields of the request body")
@with_all_settings
def test__request_with_body__dependency_reads_other_fields_than_endpoint__client_should_not_set_the_hidden_one(
    settings: dict[str, Any],
):
    """If dependencies run once, the endpoint then gets the body as the client has sent it, without its own param"""
    router = VersionedAPIRouter()

    async def get_code(inviter: Inviter) -> int:
        return inviter.code

    @router.post("/logins", dependencies=[Depends(get_code)])
    async def log_in(login: Annotated[Login, Body()]) -> Any:
        return login.password, login.is_admin

    async def get_code_of_login(login: Inviter) -> int:
        return login.code

    @router.post("/logins_with_codes", dependencies=[Depends(get_code_of_login)])
    async def log_in_with_code(login: Login) -> Any:
        return login.password, login.is_admin

    client = create_client(router, settings, schema(Login).field("is_admin").didnt_exist)
    login = {"name": "Eve", "password": "hunter2", "is_admin": True}

    response = client.post("/logins", json={"login": login, "inviter": {"code": 1}})
    response_with_code = client.post("/logins_with_codes", json={**login, "code": 1})

    assert response.json() == response_with_code.json() == ["hunter2", False]


@pytest.mark.parametrize("settings", [{"migrate_bodies_of_dependencies_by_schema": True}, CADWYN_10_BEHAVIOR])
def test__request_with_body_of_dependency__migration_by_schema_sets_value__dependency_should_get_it(
    settings: dict[str, Any],
):
    router = VersionedAPIRouter()

    async def get_login(login: Login) -> Any:
        return login.password

    @router.post("/logins")
    async def log_in(password: Annotated[Any, Depends(get_login)]) -> Any:
        return password

    @convert_request_to_next_version_for(Login)
    def migrate(request: RequestInfo) -> None:
        request.body["password"] = "from migration"

    client = create_client(router, settings, migrate=migrate)

    response = client.post("/logins", json={"name": "Eve", "password": "hunter2"})

    assert response.json() == "from migration"


@with_all_settings
@pytest.mark.parametrize("dependencies", [[], [Depends(get_inviter)]])
def test__request_with_body_of_dependency__client_sends_hidden_field__migration_should_not_get_it(
    settings: dict[str, Any], dependencies: Any
):
    router = VersionedAPIRouter()

    async def get_login(login: Login) -> Any:
        return login.password, getattr(login, "is_admin", False)

    @router.post("/logins")
    async def log_in(login: Annotated[Any, Depends(get_login)]) -> Any:
        return login

    @convert_request_to_next_version_for("/logins", ["POST"])
    def migrate(request: RequestInfo) -> None:
        assert request.body.get("login", request.body).keys() == {"name", "password"}

    # There are no migrations by schema for one of several bodies
    if settings.get("migrate_bodies_of_dependencies_by_schema") and not dependencies:
        migration = convert_request_to_next_version_for(Login)(migrate.transformer)
    else:
        migration = migrate
    hidden = schema(Login).field("is_admin").didnt_exist
    client = create_client(router, settings, hidden, migrate=migration, dependencies=dependencies)
    login = {"name": "Eve", "password": "hunter2", "is_admin": True}

    response = client.post("/logins", json={"login": login, "inviter": {"code": 1}} if dependencies else login)

    assert response.json() == ["hunter2", False]


class LoginWithOtherKeys(BaseModel):
    model_config = ConfigDict(extra="allow")

    password: Masked = Field(default="default", validation_alias="pass", serialization_alias="secret")
    role: str = Field(default="viewer", validation_alias="userRole")


class NestedLoginWithOtherKeys(BaseModel):
    login: LoginWithOtherKeys


class LoginWithValidator(BaseModel):
    """The validator takes the key that clients can't use for the format of the serializer"""

    password: Annotated[str, PlainSerializer(lambda value: value[::-1])] = Field(
        validation_alias="pass", serialization_alias="reversed"
    )

    @model_validator(mode="before")
    @classmethod
    def read_reversed_password(cls, data: dict[str, Any]) -> Any:
        return {"pass": data["reversed"][::-1]} if "reversed" in data else data


@pytest.mark.parametrize("settings", [with_dumped_keys, CADWYN_10_BEHAVIOR])
@pytest.mark.parametrize(
    "instructions",
    [(), (schema(LoginWithOtherKeys).field("note").existed_as(type=str | None, info=Field(default=None)),)],
)
def test__pass_on_fields_with_aliases__model_has_serializers__endpoint_should_get_client_value(
    settings: dict[str, Any], instructions: Any
):
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(body: LoginWithOtherKeys) -> Any:
        return body.password

    @router.post("/nested")
    async def log_in_with_nested_body(body: NestedLoginWithOtherKeys) -> Any:
        return body.login.password

    @router.post("/validated")
    async def log_in_with_validator(body: LoginWithValidator) -> Any:
        return body.password

    app = create_app(router, settings, *instructions)
    client = TestClient(app, headers={"x-api-version": "2000-01-01"})
    body = {"pass": "hunter2"}

    assert client.post("/logins", json=body).json() == "hunter2"
    assert client.post("/nested", json={"login": body}).json() == "hunter2"
    assert client.post("/validated", json=body).json() == "hunter2"
    request = migrate_request(app.versions, LoginWithOtherKeys, body=body, version="2000-01-01", **with_dumped_keys)
    assert request.body.password == "hunter2"


@pytest.mark.parametrize("settings", [with_dumped_keys, CADWYN_10_BEHAVIOR])
@pytest.mark.parametrize("has_migration", [False, True])
def test__pass_on_fields_with_aliases__client_sends_key_that_no_field_is_read_from__it_should_not_set_the_field(
    settings: dict[str, Any], has_migration: bool
):
    """Otherwise, the client could set a field that its version, like FastAPI, hasn't read"""
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(body: LoginWithOtherKeys) -> Any:
        return body.role, body.password, body.model_extra

    @router.post("/nested")
    async def log_in_with_nested_body(body: NestedLoginWithOtherKeys) -> Any:
        return body.login.role, body.login.password, body.login.model_extra

    @convert_request_to_next_version_for(LoginWithOtherKeys, NestedLoginWithOtherKeys)
    def migrate(request: RequestInfo) -> None:
        assert request.body.get("login", request.body).keys() <= {"role", "secret", "note"}

    # A change of the models, so that FastAPI doesn't serve the request itself
    change = schema(LoginWithOtherKeys).field("old").existed_as(type=str | None, info=Field(default=None))
    app = create_app(router, settings, change, **({"migrate": migrate} if has_migration else {}))
    client = TestClient(app, headers={"x-api-version": "2000-01-01"})

    for body, expected in [
        ({"role": "admin", "secret": "x", "note": "y"}, ["viewer", "default", {"note": "y"}]),
        ({"role": "admin", "userRole": "editor", "pass": "hunter2"}, ["editor", "hunter2", {}]),
    ]:
        # The version doesn't have the field `old`, so the client can't set it either
        assert client.post("/logins", json=body).json() == expected
        assert client.post("/nested", json={"login": body}).json() == expected
        request = migrate_request(app.versions, LoginWithOtherKeys, body=body, version="2000-01-01", **with_dumped_keys)
        assert [request.body.role, request.body.password, request.body.model_extra] == expected


class Member(BaseModel):
    """The key of a field is the name of another one"""

    name: str = Field(default="-", validation_alias="displayName")
    username: str = Field(default="-", validation_alias="name")
    role: str = Field(default="viewer", validation_alias=AliasChoices("userRole", AliasPath("data", "role")))


class MemberWithExtraKeys(Member):
    model_config = ConfigDict(extra="allow")

    @override
    def __repr__(self) -> str:
        return f"{self.name} {self.username} {self.role} {(self.model_extra or {}).get('other')}"

    __str__ = __repr__


class MemberReadByName(Member):
    model_config = ConfigDict(populate_by_name=True)


class MemberWithInit(Member):
    def __init__(self, **data: Any) -> None:
        super().__init__(**data)


class MemberWithSharedKey(Member):
    nick: str = Field(default="-", serialization_alias="name")


class MemberWithExcludedField(Member):
    nick: str = Field(default="-", exclude=True)


class MemberWithPath(Member):
    """A field has the key that another one is read from the inside of"""

    model_config = ConfigDict(extra="allow")

    role: str = Field(default="viewer", validation_alias=AliasPath("role", "name"))

    @override
    def __repr__(self) -> str:
        return self.role

    __str__ = __repr__


def swap_keys(member: Any) -> Any:
    return {"displayName": member["name"]} if isinstance(member, dict) and "name" in member else member


@dataclasses.dataclass
class Group:
    members: list[Member]


def keep(value: Any) -> Any:
    return value


@pytest.mark.parametrize("settings", [with_dumped_keys, CADWYN_10_BEHAVIOR])
@pytest.mark.parametrize(
    ("type_of_members", "make_members", "is_certain"),
    [
        pytest.param(Member, keep, True, id="model"),
        pytest.param(Member | None, keep, True, id="optional"),
        pytest.param(list[Member], lambda member: [member], True, id="list"),
        pytest.param(dict[str, list[Member]], lambda member: {"a": [member]}, True, id="dict of lists"),
        pytest.param(Group, lambda member: {"members": [member]}, True, id="dataclass"),
        pytest.param(MemberReadByName, keep, True, id="read by name"),
        pytest.param(MemberWithExtraKeys, keep, True, id="extra keys"),
        pytest.param(list[MemberWithExtraKeys], lambda member: [member], True, id="list with extra keys"),
        pytest.param(list[Member | None], lambda member: [member, None], True, id="list of optionals"),
        pytest.param(tuple[Member, int], lambda member: [member, 1], True, id="tuple"),
        pytest.param(list[Member | Inviter], lambda member: [member], False, id="list of unions"),
        pytest.param(str | Member, keep, True, id="string or model"),
        pytest.param(Member | Inviter, keep, False, id="union"),
        pytest.param(MemberWithInit, keep, False, id="custom init"),
        pytest.param(MemberWithSharedKey, keep, False, id="shared key"),
        pytest.param(list[MemberWithSharedKey], lambda member: [member], False, id="list with shared key"),
        pytest.param(list[MemberWithExcludedField], lambda member: [member], False, id="list with excluded field"),
        pytest.param(MemberWithPath, keep, True, id="path"),
        pytest.param(list[MemberWithPath], lambda member: [member], True, id="list with path"),
        pytest.param(
            list[Annotated[Member, BeforeValidator(swap_keys)]],
            lambda member: [member],
            False,
            id="list with validator before",
        ),
        pytest.param(list[MemberWithInit], lambda member: [member], False, id="list with custom init"),
        pytest.param(dict[str, MemberWithInit], lambda member: {"a": member}, False, id="dict with custom init"),
        pytest.param(Annotated[Member, BeforeValidator(keep)], keep, False, id="validator before"),
    ],
)
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields")
def test__pass_on_fields_with_aliases__serializer_returns_whole_value__values_should_stay_in_their_fields(
    settings: dict[str, Any], type_of_members: Any, make_members: Any, is_certain: bool
):
    """If we aren't certain which fields the client's keys belong to, the serializer's value stays"""

    class Team(BaseModel):
        members: type_of_members
        title: str = ""

    class SerializedTeam(Team):
        members: Annotated[type_of_members, WrapSerializer(lambda value, handler: handler(value))]

    def get_members(team: Any) -> str:
        return str(team.members)

    async def endpoint(team: Team) -> str:
        return get_members(team)

    async def endpoint_with_serializer(team: SerializedTeam) -> str:
        return get_members(team)

    router, fastapi_app = VersionedAPIRouter(), FastAPI()
    for app_or_router in (router, fastapi_app):
        app_or_router.post("/teams")(endpoint)
        app_or_router.post("/serialized_teams")(endpoint_with_serializer)
    app = create_app(router, settings, schema(Team).field("title").had(min_length=0))
    client = TestClient(app, headers={"x-api-version": "2000-01-01"})
    fastapi_client = TestClient(fastapi_app)

    for member in (
        {"name": "eve"},
        {"displayName": "Eve", "name": "eve"},
        {"name": "eve", "role": "admin"},
        {"data": {"role": "editor"}, "username": "adam"},
        {"userRole": "owner", "data": {"role": "editor"}, "other": 1},
        {"displayName": "Eve", "nick": "evie"},
        {"role": {"name": "admin"}},
    ):
        if type_of_members is MemberReadByName and isinstance(member.get("role"), dict):
            continue  # It reads the key itself, and the value is invalid
        body = {"members": make_members(member)}
        expected = (fastapi_client if is_certain else client).post("/teams", json=body).json()

        assert client.post("/serialized_teams", json=body).json() == expected
        request = migrate_request(
            app.versions, SerializedTeam, body=body, version="2000-01-01", pass_on_fields_with_aliases=True
        )
        assert get_members(request.body) == expected


@with_all_settings
def test__request_with_serializer_of_list_of_unions__endpoint_should_get_client_value(settings: dict[str, Any]):
    router = VersionedAPIRouter()

    class Invitation(BaseModel):
        inviters: Annotated[list[Inviter | str], PlainSerializer(lambda _: [])]
        title: str = ""

    @router.post("/invitations")
    async def invite(invitation: Invitation) -> Any:
        return str(invitation.inviters)

    client = create_client(router, settings, schema(Invitation).field("title").had(min_length=0))

    response = client.post("/invitations", json={"inviters": [{"code": 5}, "Eve"]})

    assert response.json() == "[Inviter(code=5), 'Eve']"


@pytest.mark.parametrize("settings", [with_dumped_keys, CADWYN_10_BEHAVIOR])
@pytest.mark.filterwarnings("ignore:.*fields of the request body")
def test__pass_on_fields_with_aliases__serializer_decodes_json__request_should_fail_instead_of_mixing_up_fields(
    settings: dict[str, Any],
):
    """The keys in the client's string aren't the ones of the dump, and we don't look into strings"""

    class Team(BaseModel):
        members: Annotated[Json[Member], WrapSerializer(lambda value, handler: handler(value))]
        title: str = ""

    router = VersionedAPIRouter()

    @router.post("/teams")
    async def endpoint(team: Team) -> Any:
        raise NotImplementedError

    client = create_client(router, settings, schema(Team).field("title").had(min_length=0))

    with pytest.raises(CadwynHeadRequestValidationError, match="JSON input should be string"):
        client.post("/teams", json={"members": json.dumps({"name": "eve"})})


class LoginWithRenamedKey(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str = Field(default="viewer", validation_alias="userRole")


def test__pass_on_fields_with_aliases__version_reads_every_field_from_another_key__clients_should_not_set_the_field():
    router = VersionedAPIRouter()

    @router.post("/logins")
    async def log_in(body: LoginWithRenamedKey) -> Any:
        return body.role

    client = create_client(
        router, with_dumped_keys, schema(LoginWithRenamedKey).field("role").had(validation_alias="oldRole")
    )

    assert client.post("/logins", json={"role": "admin"}).json() == "viewer"
    assert client.post("/logins", json={"oldRole": "editor"}).json() == "editor"


class Cat(BaseModel):
    kind: str
    name: str = Field(default="?", validation_alias="catName")


class Dog(BaseModel):
    kind: str


class PetOwner(BaseModel):
    pet: Annotated[
        Union[Annotated[Cat, Tag("cat")], Annotated[Dog, Tag("dog")]],
        Discriminator(
            lambda value: value["kind"] if isinstance(value, dict) else value.kind,
            custom_error_type="unknown_pet",
            custom_error_message="Unknown {type}",
            custom_error_context={"type": "model"},
        ),
    ]


def test__pass_on_fields_with_aliases__schema_has_data_that_looks_like_a_schema__endpoint_should_get_all_fields():
    router = VersionedAPIRouter()

    @router.post("/owners")
    async def post_owner(body: PetOwner) -> Any:
        return body.pet

    client = create_client(router, with_dumped_keys)

    assert client.post("/owners", json={"pet": {"kind": "cat", "catName": "Tom"}}).json() == {
        "kind": "cat",
        "name": "Tom",
    }
