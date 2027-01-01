"""What the endpoint gets must only depend on its own version's model, whoever else reads the same body"""

import json
from datetime import date
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import pytest
from fastapi import Body, Depends, Form, HTTPException
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    Json,
    PlainSerializer,
    SecretStr,
    create_model,
    field_validator,
)

from cadwyn import Cadwyn, VersionedAPIRouter
from cadwyn.exceptions import CadwynStructureError
from cadwyn_core.structure import convert_request_to_next_version_for, enum, schema
from cadwyn_core.structure.data import RequestInfo
from tests.test_client_values_with_settings import create_client, with_all_settings

if TYPE_CHECKING:
    from decimal import Decimal as MissingType

settings_that_share_bodies = pytest.mark.parametrize(
    "settings",
    [{"run_dependencies_only_once": True}, {"migrate_bodies_of_dependencies_by_schema": True}],
    ids=lambda settings: next(iter(settings)),
)
ignores_lost_fields = pytest.mark.filterwarnings("ignore:Cadwyn (loses|can lose) fields of the request body")
ignores_app_dependencies = pytest.mark.filterwarnings(r"ignore:The dependencies in `Cadwyn\(dependencies")
HIDDEN = "hidden"
# When the app refuses to start if dependencies run only once, because the dependency would lose fields
_Refusal = Literal["never", "always"]


class Login(BaseModel):
    name: str
    role: str = HIDDEN


class LoginWithCoupon(Login):
    coupon: str = "none"


class OtherLogin(BaseModel):
    """The version doesn't hide `role` here"""

    name: str
    role: str = HIDDEN
    coupon: str = "none"


class Coupon(BaseModel):
    coupon: str = "none"


class AnyLogin(BaseModel):
    model_config = ConfigDict(extra="allow")


class Card(BaseModel):
    number: str


class LoginWithTwoKeys(BaseModel):
    role: str = Field(default=HIDDEN, validation_alias=AliasChoices("role", "userRole"))


class Document(BaseModel):
    owner: str = Field(default="nobody", validation_alias="ownerId")


class OpenLogin(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str


class StrictLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str


class LoginWithJob(BaseModel):
    role: str = HIDDEN
    job: str = Field(default="none", serialization_alias="role")


class Order(BaseModel):
    note: str = Field(default="none", validation_alias="n")
    owner: str = "nobody"
    payer: str = "nobody"


class OrderOwner(BaseModel):
    owner: str = Field(default="nobody", serialization_alias="payer")


class OrderOwnerWithCoupon(OrderOwner):
    coupon: str = "none"


def _pair(type_of_endpoint: Any, type_of_dependency: Any, value: str) -> tuple[Any, ...]:
    """Return a case where the dependency makes something else of the same field"""
    payment = create_model("Payment", name=(str, "Eve"), value=(type_of_endpoint, ...))
    with_coupon = create_model("PaymentWithCoupon", value=(type_of_dependency, ...), coupon=(str, "none"))
    change = schema(payment).field("name").had(description="Old")
    return payment, with_coupon, change, {"value": value, "coupon": "A"}, "always"


@field_validator("role")
def _only_guests(cls: type[BaseModel], value: str) -> str:
    return "guest"


_HIDES_ROLE = schema(Login).field("role").didnt_exist
_RENAMES_ROLE = schema(Login).field("role").had(name="old_role")
_ADMIN = {"name": "Eve", "role": "admin", "coupon": "A"}
_ALLOWS_MORE_KEYS = schema(StrictLogin).had(config=ConfigDict(extra="ignore"))


@with_all_settings
@pytest.mark.parametrize("has_migration", [False, True])
@pytest.mark.parametrize("is_app_dependency", [False, True])
@pytest.mark.parametrize(
    ("type_of_endpoint", "type_of_dependency", "change", "body", "refusal"),
    [
        pytest.param(Login, dict[str, Any], _HIDES_ROLE, _ADMIN, "never", id="hidden-dict"),
        pytest.param(Login, Annotated[Any, Body()], _HIDES_ROLE, _ADMIN, "never", id="hidden-any"),
        pytest.param(Login, Login, _HIDES_ROLE, _ADMIN, "never", id="hidden-same model"),
        pytest.param(Login, LoginWithCoupon, _HIDES_ROLE, _ADMIN, "always", id="hidden-subclass"),
        pytest.param(Login, OtherLogin, _HIDES_ROLE, _ADMIN, "always", id="hidden-other model"),
        pytest.param(Login, Coupon, _HIDES_ROLE, _ADMIN, "always", id="hidden-model without common fields"),
        pytest.param(Login, AnyLogin, _HIDES_ROLE, _ADMIN, "never", id="hidden-model with extra fields"),
        pytest.param(Login, Login | Card, _HIDES_ROLE, _ADMIN, "never", id="hidden-union"),
        pytest.param(Login, dict[str, Any], _RENAMES_ROLE, _ADMIN, "never", id="renamed-dict"),
        pytest.param(Login, OtherLogin, _RENAMES_ROLE, _ADMIN, "always", id="renamed-other model"),
        pytest.param(
            Login, OtherLogin, schema(Login).validator(_only_guests).existed, _ADMIN, "always", id="validator"
        ),
        pytest.param(
            LoginWithTwoKeys,
            dict[str, Any],
            schema(LoginWithTwoKeys).field("role").didnt_have("validation_alias"),
            {"userRole": "admin"},
            "never",
            id="key that the version doesn't read",
        ),
        pytest.param(
            Document,
            dict[str, Any],
            schema(Document).field("owner").had(validation_alias="owner_id"),
            {"ownerId": "Eve"},
            "never",
            id="key that the version reads under another name",
        ),
        pytest.param(
            OpenLogin,
            dict[str, Any],
            schema(OpenLogin).had(config=ConfigDict(extra="ignore")),
            _ADMIN,
            "never",
            id="extra keys that the version ignores",
        ),
        pytest.param(StrictLogin, dict[str, Any], _ALLOWS_MORE_KEYS, _ADMIN, "never", id="forbidden keys-dict"),
        pytest.param(
            StrictLogin, AnyLogin, _ALLOWS_MORE_KEYS, _ADMIN, "never", id="forbidden keys-model with extra fields"
        ),
        pytest.param(*_pair(str, Annotated[str, AfterValidator(str.lower)], "Eve"), id="type-other case"),
        pytest.param(*_pair(str, SecretStr, "hunter2"), id="type-secret"),
        pytest.param(*_pair(str, date, "2024-01-31"), id="type-date"),
        pytest.param(*_pair(str | int, int, "007"), id="type-number"),
        pytest.param(
            LoginWithJob,
            dict[str, Any],
            schema(LoginWithJob).field("role").didnt_exist,
            {"role": "admin"},
            "never",
            id="field dumped under a hidden key",
        ),
        pytest.param(
            Order,
            OrderOwner,
            schema(Order).field("note").didnt_exist,
            {"owner": "Eve", "n": "text"},
            "never",
            id="dependency dumps the field under another key",
        ),
        pytest.param(
            Order,
            OrderOwnerWithCoupon,
            schema(Order).field("note").had(description="Old"),
            {"owner": "Eve", "n": "text"},
            "always",
            id="dependency with more fields dumps the field under another key",
        ),
    ],
)
@ignores_lost_fields
@ignores_app_dependencies
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields")
def test__body_read_by_dependency__endpoint_should_get_the_same_as_without_the_dependency(
    settings: dict[str, Any],
    has_migration: bool,
    is_app_dependency: bool,
    type_of_endpoint: Any,
    type_of_dependency: Any,
    change: Any,
    body: dict[str, Any],
    refusal: _Refusal,
):
    async def read_body(body: type_of_dependency) -> None:
        pass

    @convert_request_to_next_version_for("/", ["POST"])
    def migrate(request: RequestInfo) -> None:
        pass

    def create(settings: dict[str, Any], *dependencies: Any) -> TestClient:
        router = VersionedAPIRouter()

        @router.post("/", dependencies=[] if is_app_dependency else dependencies)
        async def post(body: type_of_endpoint) -> Any:
            return repr(body)

        migrations = {"migrate": migrate} if has_migration else {}
        return create_client(
            router, settings, change, dependencies=dependencies if is_app_dependency else [], **migrations
        )

    expected = create(settings).post("/", json=body)
    assert expected.status_code == 200
    client = create(settings, Depends(read_body))

    if "run_dependencies_only_once" in settings and refusal == "always":
        with pytest.raises(CadwynStructureError, match="they would lose these fields"):
            client.post("/", json=body)
        return
    response = client.post("/", json=body)
    assert response.status_code == 200
    assert response.json() == expected.json()


class LoginRole(BaseModel):
    role: str = HIDDEN


@with_all_settings
@pytest.mark.parametrize("type_of_dependency", [LoginRole, LoginRole | None, dict[str, Any], AnyLogin])
@ignores_lost_fields
def test__hidden_field_checked_by_dependency__client_sends_allowed_value__check_should_see_the_same_as_endpoint(
    settings: dict[str, Any], type_of_dependency: Any
):
    """Without this, a client could pass the check with a value that the endpoint never gets"""
    router = VersionedAPIRouter()

    async def allow_admins(login: Annotated[type_of_dependency, Body()]) -> None:
        role = login.get("role") if isinstance(login, dict) else getattr(login, "role", HIDDEN)
        if role != "admin":
            raise HTTPException(403)

    @router.post("/logins", dependencies=[Depends(allow_admins)])
    async def log_in(login: Login) -> Any:
        raise NotImplementedError

    client = create_client(router, settings, _HIDES_ROLE)

    assert client.post("/logins", json={"name": "Eve", "role": "admin"}).status_code == 403


@ignores_lost_fields
def test__hidden_field_of_nested_model__client_sends_it__dependency_should_get_the_default():
    router = VersionedAPIRouter()

    class Team(BaseModel):
        owner: Login

    class OwnerRole(BaseModel):
        role: str = HIDDEN

    class TeamOwner(BaseModel):
        owner: OwnerRole

    async def check_role(team: TeamOwner) -> None:
        raise HTTPException(403, team.owner.role)

    @router.post("/teams", dependencies=[Depends(check_role)])
    async def create_team(team: Team) -> Any:
        raise NotImplementedError

    client = create_client(router, {"run_dependencies_only_once": True}, _HIDES_ROLE)

    response = client.post("/teams", json={"owner": {"name": "Eve", "role": "admin"}})
    assert (response.status_code, response.json()["detail"]) == (403, HIDDEN)


class Language(Enum):
    EN = "en"
    DE = "de"


@pytest.mark.parametrize("has_earlier_dependency", [False, True])
@pytest.mark.parametrize("waits", [False, True])
def test__dependency_with_own_fields__waits_because_of_earlier_dependency__app_should_not_start(
    has_earlier_dependency: bool, waits: bool
):
    """The version doesn't change the body, so a dependency only loses fields of it if it can't run before the rest"""
    router = VersionedAPIRouter()
    coupons: list[str] = []

    async def read_language(language: Language) -> None:
        pass

    async def read_coupon(login: Coupon) -> None:
        coupons.append(login.coupon)

    async def read_coupon_again(coupon: Annotated[None, Depends(read_coupon)]) -> None:
        pass

    dependencies = [Depends(read_coupon)] if has_earlier_dependency else []

    @router.post(
        "/logins",
        dependencies=[*dependencies, *([Depends(read_language)] if waits else []), Depends(read_coupon_again)],
    )
    async def log_in(login: Login, language: Language) -> Any:
        return login.name

    client = create_client(router, {"run_dependencies_only_once": True}, enum(Language).didnt_have("DE"))

    def log_in_with_coupon() -> Any:
        return client.post("/logins?language=en", json={"name": "Eve", "coupon": "A"}).json()

    if waits and not has_earlier_dependency:
        with pytest.raises(CadwynStructureError, match="which has fields that Login of the endpoint doesn't have"):
            log_in_with_coupon()
    else:
        assert log_in_with_coupon() == "Eve"
        assert coupons == ["A"]


@ignores_lost_fields
def test__only_dependencies_declare_body__app_dependency_would_lose_fields__app_should_not_start():
    router = VersionedAPIRouter()

    async def read_login(login: Login) -> None:
        raise NotImplementedError

    async def read_coupon(login: LoginWithCoupon) -> None:
        raise NotImplementedError

    @router.post("/logins", dependencies=[Depends(read_login)])
    async def log_in() -> Any:
        raise NotImplementedError

    settings = {"run_dependencies_only_once": True, "migrate_bodies_of_dependencies_by_schema": True}
    client = create_client(router, settings, _HIDES_ROLE, dependencies=[Depends(read_coupon)])

    with pytest.raises(CadwynStructureError, match="fields that Login of the other dependencies doesn't have"):
        client.get("/")


@ignores_lost_fields
def test__app_dependency_reads_field_that_only_the_version_has__with_single_run__should_get_it():
    router = VersionedAPIRouter()
    coupons: list[str] = []

    async def read_coupon(login: Coupon) -> None:
        coupons.append(login.coupon)

    @router.post("/logins")
    async def log_in(login: Login) -> Any:
        return login.name

    client = create_client(
        router,
        {"run_dependencies_only_once": True},
        schema(Login).field("coupon").existed_as(type=str, info=Field(default="none")),
        dependencies=[Depends(read_coupon)],
    )

    assert client.post("/logins", json={"name": "Eve", "coupon": "A"}).json() == "Eve"
    assert coupons == ["A"]


def test__app_dependency_reads_hidden_field__with_single_run__should_get_the_same_as_endpoint_without_a_warning():
    router = VersionedAPIRouter()
    roles: list[str] = []

    async def read_role(login: LoginRole) -> None:
        roles.append(login.role)

    @router.post("/logins")
    async def log_in(login: Login) -> Any:
        return login.role

    client = create_client(router, {"run_dependencies_only_once": True}, _HIDES_ROLE, dependencies=[Depends(read_role)])

    assert client.post("/logins", json={"name": "Eve", "role": "admin"}).json() == HIDDEN
    assert roles == [HIDDEN]


@pytest.mark.parametrize("has_migration", [False, True])
def test__dependency_has_other_field_that_its_version_hides__app_should_start(has_migration: bool):
    """The endpoint's version has another name for one field, and the latest one never had the other"""

    class LoginWithNote(LoginRole):
        note: str = "none"

    router = VersionedAPIRouter()
    bodies: list[Any] = []

    async def read_role(login: LoginWithNote) -> None:
        bodies.append(login)

    @router.post("/logins", dependencies=[Depends(read_role)])
    async def log_in(login: Login) -> Any:
        return login.role

    @convert_request_to_next_version_for(Login)
    def migrate(request: RequestInfo) -> None:
        request.body["role"] = request.body.pop("old_role")

    client = create_client(
        router,
        {"run_dependencies_only_once": True},
        _RENAMES_ROLE,
        schema(LoginWithNote).field("note").didnt_exist,
        **({"migrate": migrate} if has_migration else {}),
    )
    with pytest.warns(UserWarning, match="Cadwyn can lose fields"):
        client.get("/")
    response = client.post("/logins", json={"name": "Eve", "old_role": "admin"})

    role = "admin" if has_migration else HIDDEN
    assert response.json() == role
    assert bodies == [LoginWithNote(role=role)]


@with_all_settings
def test__dependency_reads_the_dumped_name_from_another_key__client_sends_the_name__dependency_should_not_get_it(
    settings: dict[str, Any],
):
    router = VersionedAPIRouter()

    class LoginWithRoleKey(BaseModel):
        name: str = Field(default="nobody", validation_alias="userName")

    bodies: list[Any] = []

    async def read_name(login: LoginWithRoleKey) -> None:
        bodies.append(login.name)

    @router.post("/logins", dependencies=[Depends(read_name)])
    async def log_in(login: OpenLogin) -> Any:
        return login.name

    client = create_client(router, settings, schema(OpenLogin).field("name").had(description="Old"))

    assert client.post("/logins", json={"name": "Eve"}).json() == "Eve"
    assert client.post("/logins", json={"name": "Eve", "userName": "Adam"}).json() == "Eve"
    assert set(bodies[: len(bodies) // 2]) == {"nobody"}
    assert set(bodies[len(bodies) // 2 :]) == {"Adam"}


class NestedLogin(BaseModel):
    name: str = Field(default="nobody", validation_alias="userName")


class LoginWithNestedOne(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    inviter: NestedLogin | None = None


class LoginAndInviter(BaseModel):
    name: str = Field(default="nobody", validation_alias="userName")
    inviter: NestedLogin | None = None


@with_all_settings
@pytest.mark.parametrize("is_list", [False, True])
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields")
@ignores_lost_fields
def test__nested_model_has_the_same_name_with_another_key__client_sends_the_name__dependency_should_not_get_it(
    settings: dict[str, Any], is_list: bool
):
    router = VersionedAPIRouter()
    bodies: list[LoginAndInviter] = []
    type_of_endpoint: Any = list[LoginWithNestedOne] if is_list else LoginWithNestedOne
    type_of_dependency: Any = list[LoginAndInviter] if is_list else LoginAndInviter

    async def read_name(login: type_of_dependency) -> None:
        bodies.append(login[0] if is_list else login)

    @router.post("/logins", dependencies=[Depends(read_name)])
    async def log_in(login: type_of_endpoint) -> Any:
        login = login[0] if is_list else login
        return login.name, login.inviter.name

    client = create_client(router, settings, schema(NestedLogin).field("name").had(description="Old"))
    login = {"name": "Eve", "inviter": {"userName": "Adam"}}

    response = client.post("/logins", json=[login] if is_list else login)

    assert bodies[-1].name == "nobody"
    if "pass_on_fields_with_aliases" in settings:
        assert response.json() == ["Eve", "Adam"]
        assert bodies[-1].inviter == NestedLogin(userName="Adam")


class LoginOfInviter(BaseModel):
    model_config = ConfigDict(extra="allow")

    inviter: NestedLogin | None = None


class Inviter(BaseModel):
    name: str = Field(default="nobody", validation_alias="userName")
    inviter: "Inviter | None" = None


class LoginOfRecursiveInviter(BaseModel):
    name: str
    inviter: Inviter | None = None


class RecursiveLogin(BaseModel):
    name: str = Field(default="nobody", validation_alias=AliasChoices("name", "userName"))
    inviter: "RecursiveLogin | None" = None


@pytest.mark.parametrize(
    ("type_of_endpoint", "type_of_dependency", "body", "expected"),
    [
        pytest.param(
            LoginOfInviter,
            NestedLogin,
            {"name": "Eve", "inviter": {"userName": "Adam"}},
            NestedLogin(),
            id="model that the endpoint's one also has in it",
        ),
        pytest.param(
            LoginOfInviter,
            dict[str, NestedLogin],
            {"inviter": {"userName": "Adam"}},
            {"inviter": NestedLogin(userName="Adam")},
            id="dict of nested models",
        ),
        pytest.param(
            LoginOfRecursiveInviter,
            RecursiveLogin,
            {"name": "Eve", "inviter": {"userName": "Adam"}},
            RecursiveLogin(name="Eve", inviter=RecursiveLogin(name="Adam")),
            id="recursive model",
        ),
    ],
)
@pytest.mark.filterwarnings("ignore:Cadwyn can lose fields")
def test__passed_on_keys_of_nested_models__should_only_be_read_where_the_client_has_sent_them(
    type_of_endpoint: Any, type_of_dependency: Any, body: dict[str, Any], expected: Any
):
    router = VersionedAPIRouter()
    bodies: list[Any] = []

    async def read_body(login: type_of_dependency) -> None:
        bodies.append(login)

    @router.post("/logins", dependencies=[Depends(read_body)])
    async def log_in(login: type_of_endpoint) -> Any:
        return login.inviter.name

    settings = {"run_dependencies_only_once": True, "pass_on_fields_with_aliases": True}
    changes = [schema(model).field("name").had(description="Old") for model in (NestedLogin, Inviter)]
    client = create_client(router, settings, *changes)

    assert client.post("/logins", json=body).json() == "Adam"
    assert bodies == [expected]


class LoginWithUnresolvedType(Login):
    """Its type is only imported for type checkers"""

    joined: "MissingType | None" = None


class OptionalLogins(BaseModel):
    name: str = "nobody"
    first: Login | None = None
    second: LoginWithUnresolvedType | None = None


@settings_that_share_bodies
# FastAPI's type adapters warn about the alias of a param if pydantic builds them later
@pytest.mark.filterwarnings("ignore:The 'alias' attribute")
@ignores_lost_fields
def test__bodies_have_unresolved_types__app_should_start_and_endpoint_should_not_get_hidden_fields(
    settings: dict[str, Any], monkeypatch: pytest.MonkeyPatch
):
    router = VersionedAPIRouter()

    async def read_body(body: dict[str, Any]) -> None:
        pass

    async def read_login(body: LoginWithUnresolvedType | None = None) -> None:
        pass

    @router.post("/logins", dependencies=[Depends(read_body)])
    async def log_in(body: OptionalLogins) -> Any:
        return body.first and body.first.role, body.second and body.second.role

    @router.post("/optional_logins", dependencies=[Depends(read_login)])
    async def log_in_with_optional_body(body: LoginWithUnresolvedType | None = None) -> Any:
        return body and body.role

    client = create_client(
        router,
        settings,
        _HIDES_ROLE,
        # The version itself has no unresolved types, only the newer ones do
        schema(LoginWithUnresolvedType).field("joined").didnt_exist,
    )
    login = {"name": "Eve", "role": "admin"}

    assert client.post("/optional_logins").json() is None
    # E.g. the endpoint has imported the module of the type
    monkeypatch.setitem(globals(), "MissingType", int)
    assert client.post("/optional_logins", json=login).json() == HIDDEN
    assert client.post("/logins", json={"name": "Adam", "first": None}).json() == [None, None]
    assert client.post("/logins", json={"name": "Adam", "first": login, "second": login}).json() == [HIDDEN, HIDDEN]


@with_all_settings
def test__form_read_by_dependency__client_sends_hidden_field__endpoint_should_not_get_it(settings: dict[str, Any]):
    router = VersionedAPIRouter()

    async def read_login(login: Annotated[LoginWithCoupon, Form()]) -> Any:
        return login.coupon

    @router.post("/logins")
    async def log_in(login: Annotated[Login, Form()], coupon: Annotated[Any, Depends(read_login)]) -> Any:
        return login.name, login.role, coupon

    client = create_client(router, settings, _HIDES_ROLE)

    response = client.post("/logins", data={"name": "Eve", "role": "admin", "coupon": "A"})

    assert response.json() == ["Eve", HIDDEN, "A"]


@with_all_settings
@pytest.mark.parametrize("is_embedded", [False, True])
@ignores_app_dependencies
@ignores_lost_fields
def test__app_dependency_reads_the_same_model__client_sends_hidden_field__route_should_not_get_it(
    settings: dict[str, Any], is_embedded: bool
):
    """The dependencies of the app have the latest models, which doesn't mean that the client may send their fields"""
    router = VersionedAPIRouter()

    async def audit(login: Login) -> None:
        pass

    async def audit_card(card: Card) -> None:
        pass

    async def get_login(login: Login) -> Login:
        return login

    @router.post("/logins")
    async def log_in(login: Annotated[Any, Depends(get_login)]) -> Any:
        return login.name, getattr(login, "role", HIDDEN)

    @router.post("/logins_or_cards")
    async def log_in_or_pay(login: Login | Card) -> Any:
        return getattr(login, "name", None), getattr(login, "role", HIDDEN)

    dependencies = [Depends(audit), *([Depends(audit_card)] if is_embedded else [])]
    client = create_client(router, settings, _HIDES_ROLE, dependencies=dependencies)
    login = {"name": "Eve", "role": "admin"}
    body = {"login": login, "card": {"number": "1"}} if is_embedded else login

    for path in ("/logins", "/logins_or_cards"):
        assert client.post(path, json=body).json() == ["Eve", HIDDEN]


@settings_that_share_bodies
@ignores_lost_fields
@ignores_app_dependencies
def test__bodies_of_app_and_route_dependencies__client_sends_hidden_field__endpoint_should_not_get_it(
    settings: dict[str, Any],
):
    """The endpoint's body is under a key then"""
    router = VersionedAPIRouter()

    async def audit_card(card: Card) -> None:
        pass

    async def read_login(login: dict[str, Any]) -> Any:
        return login

    @router.post("/logins")
    async def log_in(login: Login, data: Annotated[Any, Depends(read_login)]) -> Any:
        return login.role, data["name"]

    client = create_client(router, settings, _HIDES_ROLE, dependencies=[Depends(audit_card)])
    body = {"login": {"name": "Eve", "role": "admin"}, "card": {"number": "1"}}

    assert client.post("/logins", json=body).json() == [HIDDEN, "Eve"]


class Payment(BaseModel):
    pin: int
    password: str


class PaymentWithMasks(BaseModel):
    pin: Annotated[int, PlainSerializer(lambda _: 0)]
    password: Annotated[str, PlainSerializer(lambda _: "***")]


@settings_that_share_bodies
@pytest.mark.parametrize("has_migration", [False, True])
def test__dependency_has_serializers_that_the_endpoint_does_not_have__both_should_get_client_values(
    settings: dict[str, Any], has_migration: bool
):
    router = VersionedAPIRouter()

    async def read_payment(payment: PaymentWithMasks) -> Any:
        return payment.pin, payment.password

    @router.post("/payments")
    async def pay(payment: Payment, payment_of_dependency: Annotated[Any, Depends(read_payment)]) -> Any:
        return payment, payment_of_dependency

    @convert_request_to_next_version_for("/payments", ["POST"])
    def migrate(request: RequestInfo) -> None:
        assert request.body == {"pin": 5, "password": "hunter2"}

    client = create_client(
        router,
        settings,
        schema(PaymentWithMasks).field("password").had(min_length=1),
        **({"migrate": migrate} if has_migration else {}),
    )

    response = client.post("/payments", json={"pin": 5, "password": "hunter2"})

    assert response.json() == [{"pin": 5, "password": "hunter2"}, [5, "hunter2"]]


class Event(BaseModel):
    kind: str
    data: Json[Any]


class EventKind(BaseModel):
    kind: str


@with_all_settings
@pytest.mark.parametrize("type_of_dependency", [EventKind, dict[str, Any]])
@pytest.mark.parametrize("is_overridden", [False, True])
@ignores_lost_fields
@ignores_app_dependencies
def test__json_field__app_dependency_reads_another_type__endpoint_should_get_what_the_client_has_sent(
    settings: dict[str, Any], type_of_dependency: Any, is_overridden: bool
):
    router = VersionedAPIRouter()

    async def audit(event: type_of_dependency) -> None:
        pass

    async def audit_in_tests(event: type_of_dependency) -> None:
        pass

    @router.post("/events")
    async def receive(event: Event) -> Any:
        return [event.data]

    @convert_request_to_next_version_for(Event)
    def migrate(request: RequestInfo) -> None:
        request.body["kind"] += "!"

    client = create_client(router, settings, migrate=migrate, dependencies=[Depends(audit)])
    if is_overridden:
        cast("Cadwyn", client.app).dependency_overrides[audit] = audit_in_tests

    for data in ("123", {"a": 1}):
        assert client.post("/events", json={"kind": "a", "data": json.dumps(data)}).json() == [data]
