"""The settings that Cadwyn 10 turns on, alone and together.

They are `serve_unchanged_routes_natively`, `run_dependencies_only_once`, and
`migrate_bodies_of_dependencies_by_schema`.
"""

import asyncio
import contextlib
import copy
import dataclasses
import decimal
import functools
import itertools
import pickle
import threading
import warnings
from collections import Counter
from collections.abc import AsyncIterable, Callable, Coroutine, Generator, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, NewType, NotRequired, Optional, Self, Union, cast, get_args
from uuid import UUID

import httpx
import pydantic
import pytest
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    Security,
    UploadFile,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.params import Form as FormParam
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.security import APIKeyCookie, APIKeyHeader, APIKeyQuery, HTTPBearer, SecurityScopes
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    GetCoreSchemaHandler,
    Json,
    RootModel,
    TypeAdapter,
    create_model,
    field_validator,
    model_validator,
    with_config,
)
from pydantic_core import core_schema
from starlette.background import BackgroundTask
from starlette.datastructures import Headers, QueryParams
from starlette.requests import HTTPConnection
from typing_extensions import TypeAliasType, TypedDict, override

from cadwyn import (
    Cadwyn,
    RequestInfo,
    ResponseInfo,
    Version,
    VersionBundle,
    VersionChange,
    VersionedAPIRouter,
    convert_request_to_next_version_for,
    convert_response_to_previous_version_for,
    current_dependency_solver,
    endpoint,
    enum,
    generate_versioned_routers,
    migrate_request,
    schema,
)
from cadwyn._engine._body_types import keeps_everything_of
from cadwyn.exceptions import (
    CadwynError,
    CadwynHeadRequestValidationError,
    CadwynStructureError,
    RouteRequestBySchemaConverterDoesNotApplyToAnythingError,
)
from tests._resources.utils import PYDANTIC_RESOLVES_MODEL_CONFIG
from tests.conftest import version_change, versions

if TYPE_CHECKING:
    from decimal import Decimal

_OLD, _NEW = "2000-01-01", "2001-01-01"
_JSON = {"content-type": "application/json"}
_PATH = "/test"
_FLAGS = ("serve_unchanged_routes_natively", "run_dependencies_only_once")
_BY_SCHEMA = "migrate_bodies_of_dependencies_by_schema"
_Flags = dict[str, bool]
_ALL_FLAGS: _Flags = dict.fromkeys(_FLAGS, True)
_FLAG_COMBINATIONS: list[_Flags] = [
    dict(zip(_FLAGS, values, strict=True)) for values in itertools.product((False, True), repeat=2) if any(values)
]


def _get_flags_id(flags: _Flags) -> str:
    return "+".join(flag.partition("_")[0] for flag, value in flags.items() if value)


all_combinations = pytest.mark.parametrize("flags", _FLAG_COMBINATIONS, ids=_get_flags_id)


def _create_app(router: VersionedAPIRouter, change: type[VersionChange], flags: _Flags, **app_kwargs: Any) -> Cadwyn:
    app = Cadwyn(
        versions=VersionBundle(*versions(change)),
        serve_unchanged_routes_natively=flags.get("serve_unchanged_routes_natively", False),
        run_dependencies_only_once=flags.get("run_dependencies_only_once", False),
        migrate_bodies_of_dependencies_by_schema=flags.get(_BY_SCHEMA, False),
        pass_on_fields_with_aliases=flags.get("pass_on_fields_with_aliases", True),
        **app_kwargs,
    )
    app.generate_and_include_versioned_routers(router)
    return app


def _create_clients(app: Cadwyn) -> tuple[TestClient, TestClient]:
    """Return the clients of the older and of the newer version, after the startup of the app"""
    with TestClient(app):
        pass
    old, new = (TestClient(app, headers={"x-api-version": version}) for version in (_OLD, _NEW))
    return old, new


class _Item(BaseModel):
    units: int = Field(alias="unitCount")
    note: str = "nothing"


class _Unrelated(BaseModel):
    a: int = 0


def _change_nothing() -> type[VersionChange]:
    return version_change(schema(_Unrelated).field("a").didnt_exist)


def _rename_units() -> type[VersionChange]:
    return version_change(schema(_Item).field("units").had(name="count", alias="count"))


@contextlib.contextmanager
def _no_warnings() -> Generator[None]:
    """Cadwyn never lets its own warnings break a request, so turning them into errors wouldn't show them"""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield
    assert [str(warning.message) for warning in caught] == []


@pytest.fixture
def events() -> list[Any]:
    return []


################
# Every setting
################


@all_combinations
@pytest.mark.parametrize("changes_request", [False, True])
@pytest.mark.parametrize("changes_response", [False, True])
def test__settings__with_changes_in_each_direction__should_run_dependencies_and_validators_only_as_often_as_needed(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, changes_request: bool, changes_response: bool
):
    class In(BaseModel):
        a: int

        @field_validator("a")
        @classmethod
        def validate_a(cls, value: int) -> int:
            events.append("request validator")
            return value

    class Out(BaseModel):
        b: int

        @field_validator("b")
        @classmethod
        def validate_b(cls, value: int) -> int:
            events.append("response validator")
            return value

    async def dependency():
        events.append("dependency")

    @router.post(_PATH, response_model=Out, dependencies=[Depends(dependency)])
    async def endpoint(body: In):
        result = Out(b=body.a)
        events.append("endpoint")
        return result

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["a"] += 1

    @convert_response_to_previous_version_for(_PATH, ["POST"])
    def convert_response(response: ResponseInfo):
        response.body["b"] += 10

    change = version_change(
        **({"req": convert_request} if changes_request else {}),
        **({"res": convert_response} if changes_response else {}),
    )
    old, new = _create_clients(_create_app(router, change, flags))
    is_native = flags["serve_unchanged_routes_natively"]

    for client, request_changes, response_changes in (
        (old, changes_request, changes_response),
        (new, False, False),
    ):
        events.clear()
        assert client.post(_PATH, json={"a": 1}).json() == {"b": 1 + request_changes + 10 * response_changes}
        endpoint_index = events.index("endpoint")
        before, after = events[:endpoint_index], events[endpoint_index + 1 :]
        is_request_native = is_native and not request_changes
        assert before.count("request validator") == (1 if is_request_native else 2)
        assert before.count("dependency") == (1 if is_request_native or flags["run_dependencies_only_once"] else 2)
        # FastAPI doesn't validate the objects of the response model again
        assert after.count("response validator") == (0 if is_native and not response_changes else 1)


@all_combinations
def test__settings__with_converted_headers_and_query_params__params_should_get_them(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.get(_PATH)
    async def get(
        request: Request,
        x_name: Annotated[str, Header()],
        ids: Annotated[list[int], Query()],
        same: Annotated[list[int], Query()],
        added: Annotated[Optional[int], Query()] = None,
        removed: Annotated[Optional[str], Query()] = None,
    ):
        return [x_name, ids, same, added, removed, sorted(request.query_params.multi_items())]

    @convert_request_to_next_version_for(_PATH, ["GET"])
    def convert_request(request: RequestInfo):
        request.headers["x-name"] = request.headers["x-name"].upper()
        request.query_params["ids"] = "3"
        request.query_params["added"] = request.query_params.pop("removed")

    old, new = _create_clients(_create_app(router, version_change(req=convert_request), flags))
    url = f"{_PATH}?ids=1&ids=2&same=1&same=2&removed=4"

    assert old.get(url, headers={"x-name": "name"}).json() == [
        *("NAME", [3], [1, 2], 4, None),
        [["added", "4"], ["ids", "3"], ["same", "1"], ["same", "2"]],
    ]
    assert new.get(url, headers={"x-name": "name"}).json() == [
        *("name", [1, 2], [1, 2], None, "4"),
        [["ids", "1"], ["ids", "2"], ["removed", "4"], ["same", "1"], ["same", "2"]],
    ]


@all_combinations
@pytest.mark.parametrize("is_converted", [False, True])
@pytest.mark.parametrize("has_content_length", [False, True])
def test__settings__with_max_body_size__larger_bodies_should_get_413(
    router: VersionedAPIRouter, flags: _Flags, *, is_converted: bool, has_content_length: bool
):
    async def post(body: _Item):
        return body.note

    limited_router = VersionedAPIRouter(max_body_size=20)
    limited_router.post("/of_router")(post)
    limited_router.post("/of_route", max_body_size=25)(post)
    router.include_router(limited_router)

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    change = version_change(req=convert_request) if is_converted else _change_nothing()
    old, new = _create_clients(_create_app(router, change, flags))

    def get_responses(client: TestClient, path: str) -> list[Any]:
        bodies = [b'{"unitCount": 1}'.ljust(size) for size in (20, 25, 26)]
        # The client sends iterators in chunks, without a content length
        contents = bodies if has_content_length else [iter([body[:15], body[15:]]) for body in bodies]
        responses = [client.post(path, content=content, headers=_JSON) for content in contents]
        return [response.json() if response.status_code == 200 else response.status_code for response in responses]

    for client, note in ((old, "converted" if is_converted else "nothing"), (new, "nothing")):
        assert get_responses(client, "/of_router") == [note, 413, 413]
        assert get_responses(client, "/of_route") == [note, note, 413]


@all_combinations
def test__settings__with_renamed_field_with_aliases__clients_should_get_their_names(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.post(_PATH, response_model=_Item)
    async def endpoint(body: _Item):
        return body

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["unitCount"] = request.body.pop("count")

    @convert_response_to_previous_version_for(_Item)
    def convert_response(response: ResponseInfo):
        response.body["count"] = response.body.pop("unitCount")

    change = version_change(
        schema(_Item).field("units").had(name="count", alias="count"), req=convert_request, res=convert_response
    )
    old, new = _create_clients(_create_app(router, change, flags))

    assert old.post(_PATH, json={"count": "5"}).json() == {"count": 5, "note": "nothing"}
    assert new.post(_PATH, json={"unitCount": "5"}).json() == {"unitCount": 5, "note": "nothing"}
    assert old.post(_PATH, json={"unitCount": 5}).status_code == 422


class _Dog(BaseModel):
    kind: Literal["dog"]
    name: str


class _Cat(BaseModel):
    kind: Literal["cat"]
    name: str


@all_combinations
def test__settings__with_migrations_of_union_members__should_only_run_for_the_member(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.post(_PATH, response_model=Union[_Dog, _Cat])
    async def post(pet: Union[_Dog, _Cat]):
        assert type(pet) is _Dog
        return pet

    @convert_request_to_next_version_for(_Dog)
    def convert_request(request: RequestInfo):
        request.body["name"] += " converted"

    @convert_response_to_previous_version_for(_Dog)
    def convert_response(response: ResponseInfo):
        response.body["name"] += " back"

    @convert_request_to_next_version_for(_Cat)
    def convert_other_request(request: RequestInfo):
        raise NotImplementedError

    change = version_change(req=convert_request, res=convert_response, other=convert_other_request)
    old, _ = _create_clients(_create_app(router, change, flags))

    assert old.post(_PATH, json={"kind": "dog", "name": "Rex"}).json() == {"kind": "dog", "name": "Rex converted back"}


@all_combinations
def test__settings__should_not_change_openapi(flags: _Flags):
    def create_app(flags: _Flags) -> Cadwyn:
        router = VersionedAPIRouter()

        @router.post(_PATH, response_model=_Item, dependencies=[Depends(_get_token)])
        async def endpoint(body: _Item, limit: int = Query(1), background_tasks: BackgroundTasks = None):  # ty: ignore[invalid-parameter-default]
            raise NotImplementedError

        @router.post("/form")
        async def form_endpoint(file: UploadFile, name: Annotated[str, Form()]) -> list[_Item]:
            raise NotImplementedError

        return _create_app(router, _rename_units(), flags)

    async def _get_token(authorization: Annotated[str, Header()]) -> str:
        raise NotImplementedError

    expected_app, app = create_app({}), create_app(flags)
    for version in (_OLD, _NEW):
        url = f"/openapi.json?version={version}"
        assert TestClient(app).get(url).json() == TestClient(expected_app).get(url).json()


@all_combinations
def test__settings__with_dependency_overrides__should_use_the_current_ones(router: VersionedAPIRouter, flags: _Flags):
    async def get_name() -> str:
        return "original"

    async def get_other_name(name: Annotated[str, Query()] = "override") -> str:
        return name

    @router.post(_PATH)
    async def endpoint(body: _Item, name: Annotated[str, Depends(get_name)]):
        return [body.note, name]

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    app = _create_app(router, version_change(req=convert_request), flags)
    old, new = _create_clients(app)
    body = {"unitCount": 1}

    assert old.post(_PATH, json=body).json() == ["converted", "original"]
    app.dependency_overrides[get_name] = get_other_name
    assert old.post(_PATH, json=body).json() == ["converted", "override"]
    assert new.post(f"{_PATH}?name=sent", json=body).json() == ["nothing", "sent"]
    app.dependency_overrides.clear()
    assert old.post(_PATH, json=body).json() == ["converted", "original"]


@all_combinations
def test__settings__with_http_errors__should_convert_only_the_ones_that_converters_want(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.post(_PATH, response_model=_Item)
    async def endpoint(body: _Item):
        raise HTTPException(409, detail={"code": body.units}, headers={"x-reason": "conflict"})

    @convert_response_to_previous_version_for(_Item, migrate_http_errors=True)
    def convert_error(response: ResponseInfo):
        response.body["detail"]["code"] += 1
        response.status_code = 418

    old, new = _create_clients(_create_app(router, version_change(res=convert_error), flags))

    for client, status_code, code in ((old, 418, 2), (new, 409, 1)):
        response = client.post(_PATH, json={"unitCount": 1})
        assert (response.status_code, response.json()) == (status_code, {"detail": {"code": code}})
        assert response.headers["x-reason"] == "conflict"


################################
# The same behavior as FastAPI's
################################


class _MarkedResponse(JSONResponse):
    media_type = "application/marked+json"


def _add_route_with_every_dependency_feature(
    router: Any, events: list[Any], active: list[int]
) -> dict[Any, Callable[..., Any]]:
    """Add a route and return the overrides of its dependencies"""

    async def check_scopes(security_scopes: SecurityScopes, item: _Item):
        events.append(("scopes", security_scopes.scopes, item.units))

    async def check_nested_scopes(
        _: Annotated[None, Security(check_scopes, scopes=["inner"])], security_scopes: SecurityScopes
    ):
        events.append(("nested scopes", security_scopes.scopes))

    async def for_function():
        events.append("start of function")
        yield "function"
        events.append("end of function")

    async def for_request():
        events.append("start of request")
        yield "request"
        events.append("end of request")

    async def for_lifespan():
        events.append("start of lifespan")
        yield "lifespan"
        events.append("end of lifespan")

    async def run_alone(item: _Item):
        active.append(active[-1] + 1)
        await asyncio.sleep(0.01)
        active.append(active[-1] - 1)

    async def without_cache():
        events.append("without cache")

    @router.post(
        _PATH,
        dependencies=[
            Security(check_nested_scopes, scopes=["outer"]),
            Depends(for_function, scope="function"),
            Depends(run_alone, max_concurrency=1),
            Depends(without_cache, use_cache=False),
            Depends(for_lifespan, scope="lifespan"),
        ],
    )
    async def post(
        item: _Item,
        tasks: BackgroundTasks,
        request_value: Annotated[str, Depends(for_request)],
        function_value: Annotated[str, Depends(for_function, scope="function")],
        lifespan_value: Annotated[str, Depends(for_lifespan, scope="lifespan")],
        _: Annotated[None, Depends(without_cache, use_cache=False)],
        __: Annotated[None, Depends(run_alone, max_concurrency=1)],
    ):
        tasks.add_task(events.append, "task")
        events.append("endpoint")
        return [item.units, request_value, function_value, lifespan_value]

    async def override_check_scopes(security_scopes: SecurityScopes, item: _Item):
        events.append(("overridden scopes", security_scopes.scopes, item.units))

    async def override_for_function():
        events.append("start of overridden function")
        yield "overridden function"
        events.append("end of overridden function")

    async def override_for_lifespan():
        yield "overridden lifespan"

    async def override_run_alone(item: _Item):
        await run_alone(item)

    async def override_without_cache():
        events.append("overridden without cache")

    return {
        check_scopes: override_check_scopes,
        for_function: override_for_function,
        for_lifespan: override_for_lifespan,
        run_alone: override_run_alone,
        without_cache: override_without_cache,
    }


@all_combinations
@pytest.mark.parametrize("is_overridden", [False, True])
def test__settings__with_every_dependency_feature_in_fastapi_app__should_run_dependencies_like_fastapi(
    router: VersionedAPIRouter, flags: _Flags, *, is_overridden: bool
):
    """The routers of `generate_versioned_routers()` in a FastAPI app, which doesn't tell them about the version"""

    def get_results(included_router: APIRouter, events: list[Any], active: list[int], overrides: Any) -> list[Any]:
        async def dependency_of_app():
            events.append("app")

        app = FastAPI()
        app.include_router(
            included_router,
            prefix="/prefix",
            dependencies=[Depends(dependency_of_app)],
            default_response_class=_MarkedResponse,
        )
        if is_overridden:
            app.dependency_overrides = overrides
        with TestClient(app) as client:

            def post(_: int = 0) -> Any:
                return client.post(f"/prefix{_PATH}", json={"unitCount": 1})

            response = post()
            results = [response.json(), response.headers["content-type"], *events]
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(post, range(4)))
        return [*results, "most active", max(active)]

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    events, active = [], [0]
    fastapi_router = APIRouter()
    overrides = _add_route_with_every_dependency_feature(fastapi_router, events, active)
    expected = get_results(fastapi_router, events, active, overrides)
    assert expected[-1] == 1

    for version in (_OLD, _NEW):
        events, active, router = [], [0], VersionedAPIRouter()
        overrides = _add_route_with_every_dependency_feature(router, events, active)
        routers = generate_versioned_routers(
            router,
            VersionBundle(*versions(version_change(req=convert_request))),
            serve_unchanged_routes_natively=flags["serve_unchanged_routes_natively"],
            run_dependencies_only_once=flags["run_dependencies_only_once"],
        )
        results = get_results(routers.endpoints[version], events, active, overrides)
        if flags["run_dependencies_only_once"] and version == _OLD:
            # The dependencies that read the body wait for the converters
            assert sorted(map(repr, results)) == sorted(map(repr, expected))
            assert results[:2] == expected[:2]
        elif flags["run_dependencies_only_once"] or (flags["serve_unchanged_routes_natively"] and version == _NEW):
            assert results == expected
        else:
            assert results.count("endpoint") == 1
            assert results.count("app") == 1


@all_combinations
def test__settings__with_router_in_fastapi_app__should_convert_to_the_version_of_the_router(
    router: VersionedAPIRouter, flags: _Flags
):
    """No middleware picks the version, so the context of the request doesn't have any"""

    @router.post(_PATH, response_model=_Unrelated)
    async def post(body: _Unrelated):
        return _Unrelated(a=body.a * 10)

    @convert_request_to_next_version_for(_Unrelated)
    def convert_request(request: RequestInfo):
        request.body["a"] += 1

    @convert_response_to_previous_version_for(_Unrelated)
    def convert_response(response: ResponseInfo):
        response.body["a"] += 2

    routers = generate_versioned_routers(
        router,
        VersionBundle(*versions(version_change(req=convert_request, res=convert_response))),
        serve_unchanged_routes_natively=flags["serve_unchanged_routes_natively"],
        run_dependencies_only_once=flags["run_dependencies_only_once"],
    )

    for version, expected in ((_OLD, 22), (_NEW, 10)):
        app = FastAPI()
        app.include_router(routers.endpoints[version])
        assert TestClient(app).post(_PATH, json={"a": 1}).json() == {"a": expected}


@all_combinations
def test__settings__with_path_param_of_included_router__should_read_it_from_the_path(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def dependency(tenant: str):
        events.append(tenant)
        yield tenant

    @router.post(_PATH, dependencies=[Depends(dependency)])
    async def post(item: _Item, tenant: str):
        return tenant

    @router.get(_PATH)
    async def stream(tenant: str, same: Annotated[str, Depends(dependency, scope="function")]) -> AsyncIterable[str]:
        yield tenant + same

    routers = generate_versioned_routers(
        router,
        VersionBundle(*versions(_change_nothing())),
        serve_unchanged_routes_natively=flags["serve_unchanged_routes_natively"],
        run_dependencies_only_once=flags["run_dependencies_only_once"],
    )
    app = FastAPI()
    app.include_router(routers.endpoints[_OLD], prefix="/{tenant}")

    assert TestClient(app).post(f"/one{_PATH}?tenant=two", json={"unitCount": 1}).json() == "one"
    assert TestClient(app).get(f"/one{_PATH}?tenant=two").json() == "oneone"
    assert set(events) == {"one"}


@all_combinations
def test__settings__with_other_order_of_security_scopes_in_version__should_get_the_ones_of_the_version(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def check_scopes(scopes: SecurityScopes):
        events.append(scopes.scopes)

    @router.get(_PATH, dependencies=[Security(check_scopes, scopes=["a", "b"])])
    async def get():
        return "ok"

    change = version_change(
        endpoint(_PATH, ["GET"]).had(dependencies=[Security(check_scopes, scopes=["b", "a"])]),
    )
    old, new = _create_clients(_create_app(router, change, flags))

    assert old.get(_PATH).json() == "ok"
    assert events[0] == ["b", "a"]
    events.clear()
    assert new.get(_PATH).json() == "ok"
    assert events[0] == ["a", "b"]


@all_combinations
def test__settings__with_dependency_that_only_the_version_limits__should_run_it_alone(
    router: VersionedAPIRouter, flags: _Flags
):
    active = [0]

    async def run_alone():
        active.append(active[-1] + 1)
        await asyncio.sleep(0.01)
        active.append(active[-1] - 1)

    @router.get(_PATH, dependencies=[Depends(run_alone)])
    async def get():
        return "ok"

    change = version_change(endpoint(_PATH, ["GET"]).had(dependencies=[Depends(run_alone, max_concurrency=1)]))
    app = _create_app(router, change, flags)

    with TestClient(app, headers={"x-api-version": _OLD}) as old, ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: old.get(_PATH), range(4)))
    assert [response.json() for response in responses] == ["ok"] * 4
    assert max(active) == 1


@all_combinations
def test__settings__with_dependencies_that_only_the_version_has__should_keep_their_settings(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def for_function():
        yield
        events.append("end of function")

    async def without_cache():
        events.append("without cache")

    @router.get(_PATH)
    async def get(tasks: BackgroundTasks):
        tasks.add_task(events.append, "task")

    dependencies = [
        Depends(for_function, scope="function"),
        Depends(for_function, scope="function"),
        Depends(without_cache, use_cache=False),
        Depends(without_cache, use_cache=False),
    ]
    change = version_change(endpoint(_PATH, ["GET"]).had(dependencies=dependencies))
    old, new = _create_clients(_create_app(router, change, flags))

    assert old.get(_PATH).status_code == 200
    assert events == ["without cache", "without cache", "end of function", "task"]
    events.clear()
    assert new.get(_PATH).status_code == 200
    assert events == ["task"]


@all_combinations
def test__settings__with_two_body_params_of_the_same_type__each_should_get_its_own_value(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.post(_PATH)
    async def post(first: _Item, second: _Item):
        return [first.units, second.units]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        assert list(request.body) == ["first", "second"]

    old, new = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    for client in (old, new):
        assert client.post(_PATH, json={"first": {"unitCount": 1}, "second": {"unitCount": 2}}).json() == [1, 2]


@all_combinations
def test__settings__with_omitted_form_model_of_several_params__each_should_get_the_one_that_a_converter_sets(
    router: VersionedAPIRouter, flags: _Flags
):
    # FastAPI only treats form models as the same one if their type is the same object
    form_type: Any = Annotated[Optional[_Unrelated], Form()]

    async def dependency(form: form_type = None):
        return form and form.a

    @router.post(_PATH)
    async def post(form: form_type = None, a: Optional[int] = Depends(dependency)):
        return [form and form.a, a]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body = {"a": 2}

    old, new = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    assert old.post(_PATH).json() == [2, 2]
    assert new.post(_PATH).json() == [None, None]


@all_combinations
def test__settings__with_endpoint_that_takes_request_and_response__should_get_them(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.get(_PATH, response_model=_Unrelated)
    async def get(request: Request, response: Response, tasks: BackgroundTasks):
        response.headers["x-path"] = request.url.path
        return _Unrelated(a=1)

    @convert_response_to_previous_version_for(_Unrelated)
    def convert_response(response: ResponseInfo):
        response.body["a"] += 1

    old, new = _create_clients(_create_app(router, version_change(res=convert_response), flags))

    for client, expected in ((old, 2), (new, 1)):
        response = client.get(_PATH)
        assert (response.json(), response.headers["x-path"]) == ({"a": expected}, _PATH)


@all_combinations
@pytest.mark.parametrize("has_other_body", [False, True])
def test__settings__with_other_dependency_types_in_version__should_validate_the_ones_of_the_version(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, has_other_body: bool
):
    async def dependency(item: _Item):
        dump = item.model_dump()
        events.append(dump.get("count") or dump["units"])

    dependencies = [Depends(dependency)]
    if has_other_body:

        async def other_dependency(limit: Annotated[int, Body()] = 5):
            events.append(limit)

        dependencies.append(Depends(other_dependency))

    @router.post(_PATH, dependencies=dependencies)
    async def post():
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        item = request.body["item"] if has_other_body else request.body
        item["unitCount"] = item.pop("count")

    old, new = _create_clients(
        _create_app(
            router,
            version_change(
                schema(_Item).field("units").had(name="count", alias="count"), convert_request=convert_request
            ),
            flags,
        )
    )

    for client, name in ((old, "count"), (new, "unitCount")):
        other = "unitCount" if name == "count" else "count"
        body = {"item": {name: 1}} if has_other_body else {name: 1}
        wrong_body = {"item": {other: 1}} if has_other_body else {other: 1}
        assert client.post(_PATH, json=body).json() == "ok"
        assert client.post(_PATH, json=wrong_body).status_code == 422
    assert set(events) == ({1, 5} if has_other_body else {1})


#################################
# serve_unchanged_routes_natively
#################################


def test__native_routes__with_different_dependencies_in_version__should_run_the_ones_of_the_version(
    router: VersionedAPIRouter, events: list[Any]
):
    async def check_old():
        events.append("old")

    async def check_new():
        events.append("new")

    @router.get(_PATH, dependencies=[Depends(check_new)])
    async def get():
        events.append("endpoint")

    change = version_change(endpoint(_PATH, ["GET"]).had(dependencies=[Depends(check_old)]))
    old, new = _create_clients(_create_app(router, change, {"serve_unchanged_routes_natively": True}))

    old.get(_PATH)
    assert events == ["old", "new", "endpoint"]
    events.clear()
    new.get(_PATH)
    assert events == ["new", "endpoint"]


def test__native_routes__with_changed_type_of_dependency_and_no_converters__should_validate_the_type_of_the_version(
    router: VersionedAPIRouter,
):
    async def dependency(item: _Item):
        pass

    @router.post(_PATH, dependencies=[Depends(dependency)])
    async def post():
        return "ok"

    change = version_change(schema(_Item).field("note").had(type=int))
    old, new = _create_clients(_create_app(router, change, {"serve_unchanged_routes_natively": True}))

    assert old.post(_PATH, json={"unitCount": 1, "note": "text"}).status_code == 422
    assert new.post(_PATH, json={"unitCount": 1, "note": "text"}).json() == "ok"


@all_combinations
@pytest.mark.parametrize("response_model", [_Item, Annotated[_Item, ["unhashable metadata"]]])
def test__settings__with_changed_response_model_and_no_converters__should_use_the_model_of_the_version(
    router: VersionedAPIRouter, flags: _Flags, response_model: Any
):
    @router.get(_PATH, response_model=response_model)
    async def get():
        return _Item(unitCount=1)

    old, new = _create_clients(_create_app(router, version_change(schema(_Item).field("note").didnt_exist), flags))

    assert old.get(_PATH).json() == {"unitCount": 1}
    assert new.get(_PATH).json() == {"unitCount": 1, "note": "nothing"}


@all_combinations
def test__settings__with_route_that_only_exists_in_newer_version__should_only_add_it_there(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.get(_PATH)
    async def get():
        return "ok"

    @router.get("/other")
    async def get_other():
        return "other"

    old, new = _create_clients(_create_app(router, version_change(endpoint(_PATH, ["GET"]).didnt_exist), flags))

    assert old.get(_PATH).status_code == 404
    assert new.get(_PATH).json() == "ok"
    assert old.get("/other").json() == new.get("/other").json() == "other"


def test__native_routes__with_current_dependency_solver__should_still_run_both_times(
    router: VersionedAPIRouter, events: list[Any]
):
    async def dependency(solver: Annotated[str, Depends(current_dependency_solver)]):
        events.append(solver)

    @router.get(_PATH, dependencies=[Depends(dependency)])
    async def get():
        return "ok"

    old, _ = _create_clients(_create_app(router, _change_nothing(), {"serve_unchanged_routes_natively": True}))

    assert old.get(_PATH).json() == "ok"
    assert events == ["fastapi", "cadwyn"]


def test__native_routes__with_own_response_model_in_version__should_use_it(router: VersionedAPIRouter):
    class Short(BaseModel):
        a: int

    class Long(Short):
        b: int

    @router.get(_PATH, response_model=Long)
    async def get():
        return {"a": 1, "b": 2}

    change = version_change(endpoint(_PATH, ["GET"]).had(response_model=Short))
    old, new = _create_clients(_create_app(router, change, {"serve_unchanged_routes_natively": True}))

    assert old.get(_PATH).json() == {"a": 1}
    assert new.get(_PATH).json() == {"a": 1, "b": 2}


def test__native_routes__with_unchanged_model_in_several_models__should_validate_it_once_for_each(
    router: VersionedAPIRouter, events: list[Any]
):
    class Counted(BaseModel):
        a: int

        @field_validator("a")
        @classmethod
        def count(cls, value: int):
            events.append(value)
            return value

    class Inner(BaseModel):
        second: Counted

    class Outer(BaseModel):
        first: Counted
        inner: Inner

    @router.get(_PATH, response_model=Outer)
    async def get():
        return {"first": {"a": 1}, "inner": {"second": {"a": 2}}}

    old, _ = _create_clients(_create_app(router, _change_nothing(), {"serve_unchanged_routes_natively": True}))

    assert old.get(_PATH).json() == {"first": {"a": 1}, "inner": {"second": {"a": 2}}}
    assert events == [1, 2]


@pytest.mark.parametrize(
    ("flags", "response_class"),
    [
        # Without `serve_unchanged_routes_natively`, `Cadwyn` apps have a default response class that can't stream
        *(
            pytest.param(flags, None, id=f"{_get_flags_id(flags)}-default")
            for flags in _FLAG_COMBINATIONS
            if flags["serve_unchanged_routes_natively"]
        ),
        *(pytest.param(flags, StreamingResponse, id=f"{_get_flags_id(flags)}-stream") for flags in _FLAG_COMBINATIONS),
    ],
)
@pytest.mark.parametrize("is_async", [False, True])
def test__settings__with_generator_endpoint__should_stream_like_fastapi(
    router: VersionedAPIRouter, flags: _Flags, response_class: Any, *, is_async: bool
):
    async def dependency() -> AsyncIterable[str]:
        yield "a"

    async def endpoint(first: Annotated[str, Depends(dependency, scope="function")]) -> AsyncIterable[str]:
        yield first
        yield "b"

    if not is_async:

        def endpoint(first: Annotated[str, Depends(dependency, scope="function")]) -> Iterable[str]:
            yield first
            yield "b"

    kwargs = {} if response_class is None else {"response_class": response_class}
    router.get(_PATH, **kwargs)(endpoint)
    fastapi_app = FastAPI()
    fastapi_app.get(_PATH, **kwargs)(endpoint)
    expected = TestClient(fastapi_app).get(_PATH)
    clients = _create_clients(_create_app(router, _change_nothing(), flags))

    for client in clients:
        response = client.get(_PATH)
        assert response.content == expected.content
        assert response.headers.get("content-type") == expected.headers.get("content-type")


async def _stream_nothing(item: Annotated[_Item, Query()]) -> AsyncIterable[str]:
    raise NotImplementedError
    yield


def _stream_nothing_in_thread(item: Annotated[_Item, Query()]) -> Iterable[str]:
    raise NotImplementedError
    yield


async def _stream_items() -> AsyncIterable[_Item]:
    raise NotImplementedError
    yield


@all_combinations
@pytest.mark.parametrize("stream", [_stream_nothing, _stream_nothing_in_thread, _stream_items])
def test__settings__with_generator_endpoint_whose_items_change__should_raise_error(
    router: VersionedAPIRouter, flags: _Flags, stream: Any
):
    router.get(_PATH)(stream)
    app = _create_app(router, version_change(schema(_Item).field("units").had(name="count")), flags)

    with pytest.raises(CadwynStructureError, match=r"'GET'\] /test in version 2000-01-01: its endpoint is a generator"):
        _create_clients(app)


def test__native_routes__with_chosen_default_response_class__should_use_it(router: VersionedAPIRouter):
    @router.get(_PATH)
    async def get():
        return "text"

    app = _create_app(
        router, _change_nothing(), {"serve_unchanged_routes_natively": True}, default_response_class=StreamingResponse
    )
    old, _ = _create_clients(app)

    assert old.get(_PATH).text == "text"


#######################
# run_dependencies_only_once
#######################


single_run_combinations = pytest.mark.parametrize(
    "flags", [flags for flags in _FLAG_COMBINATIONS if flags["run_dependencies_only_once"]], ids=_get_flags_id
)


@single_run_combinations
def test__single_run__with_dependencies_everywhere__should_run_each_once_before_or_after_the_converters(
    router: VersionedAPIRouter, events: list[Any], flags: _Flags
):
    async def for_app(x_user: Annotated[str, Header()]):
        events.append(("app", x_user))

    async def get_uncached() -> int:
        events.append("uncached")
        return len(events)

    async def shared() -> str:
        events.append("shared")
        return "shared"

    async def for_old_version(value: Annotated[str, Depends(shared)]):
        events.append(("old version", value))

    async def for_new_version(
        value: Annotated[str, Depends(shared)],
        uncached: Annotated[int, Depends(get_uncached, use_cache=False)],
        cached: Annotated[int, Depends(get_uncached)],
    ):
        events.append(("new version", value, cached))

    async def get_session() -> Any:
        events.append("open session")
        yield "session"
        events.append("close session")

    async def get_note(
        body: _Item,
        session: Annotated[str, Depends(get_session)],
        uncached: Annotated[int, Depends(get_uncached, use_cache=False)],
        tasks: BackgroundTasks,
    ) -> Any:
        events.append(("open note", body.note, session, uncached))
        tasks.add_task(events.append, "task")
        yield body.note
        events.append("close note")

    async def get_length(note: Annotated[str, Depends(get_note)]) -> int:
        events.append("length")
        return len(note)

    @router.post(_PATH, dependencies=[Depends(shared), Depends(for_new_version)])
    async def post(
        length: Annotated[int, Depends(get_length)],
        body: _Item,
        note: Annotated[str, Depends(get_note)],
        session: Annotated[str, Depends(get_session)],
        x_tenant: Annotated[str, Header()] = "none",
    ):
        events.append("endpoint")
        return [note, length, session, x_tenant]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        events.append("converter")
        request.body["note"] = "converted"
        request.headers["x-tenant"] = "converted"

    change = version_change(
        endpoint(_PATH, ["POST"]).had(dependencies=[Depends(for_old_version), Depends(shared)]), req=convert_request
    )
    old, new = _create_clients(_create_app(router, change, flags, dependencies=[Depends(for_app)]))

    headers = {"x-user": "sent"}
    assert old.post(_PATH, json={"unitCount": 1}, headers=headers).json() == ["converted", 9, "session", "converted"]
    assert events == [
        ("app", "sent"),
        "shared",
        ("old version", "shared"),
        "converter",
        "uncached",
        ("new version", "shared", 5),
        "open session",
        "uncached",
        ("open note", "converted", "session", 8),
        "length",
        "uncached",
        "endpoint",
        "task",
        "close note",
        "close session",
    ]
    events.clear()
    assert new.post(_PATH, json={"unitCount": 1}, headers=headers).json() == ["nothing", 7, "session", "none"]
    assert events == [
        ("app", "sent"),
        "shared",
        "uncached",
        ("new version", "shared", 3),
        "open session",
        "uncached",
        ("open note", "nothing", "session", 6),
        "length",
        "uncached",
        "endpoint",
        "task",
        "close note",
        "close session",
    ]


@single_run_combinations
def test__single_run__with_dependency_that_denies_request__should_deny_valid_and_invalid_ones_before_converters(
    router: VersionedAPIRouter, flags: _Flags
):
    async def deny():
        raise HTTPException(403)

    @router.post(_PATH, dependencies=[Depends(deny)])
    async def post(body: _Item):
        raise NotImplementedError

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        raise NotImplementedError

    old, new = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    for client in (old, new):
        assert client.post(_PATH, json={"unitCount": 1}).status_code == 403
        assert client.post(_PATH, json={}).status_code == 403


@single_run_combinations
@pytest.mark.parametrize(
    ("request_kwargs", "expected_events"),
    [
        ({"json": {"a": 1}}, ["red", ("body", {"a": 1})]),
        # FastAPI only gives `None` to a required param if the client has sent it
        ({"content": "null", "headers": {"content-type": "application/json"}}, ["red", ("body", None)]),
        # The body itself is invalid, so nothing that needs the migrated request runs
        ({}, []),
        # FastAPI doesn't parse a body without a content type
        ({"content": b'{"a": 1}'}, ["red", ("body", b'{"a": 1}')]),
    ],
)
def test__single_run__with_invalid_request_and_body_that_no_migration_changes__its_readers_should_still_run(
    router: VersionedAPIRouter,
    flags: _Flags,
    events: list[Any],
    request_kwargs: dict[str, Any],
    expected_events: list[Any],
):
    async def read_color(color: _Color = _Color.red):
        events.append(color.name)

    async def read_body(body: Annotated[Any, Body()]):
        events.append(("body", body))

    async def authorize():
        events.append("authorize")

    @router.post(_PATH, dependencies=[Depends(read_color), Depends(read_body), Depends(authorize)])
    async def post(level: int):
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, version_change(enum(_Color).didnt_have("blue")), flags))

    assert old.post(f"{_PATH}?level=wrong", **request_kwargs).status_code == 422
    assert events == [*expected_events, "authorize"]


@single_run_combinations
def test__single_run__with_invalid_request_and_several_body_params__their_readers_should_still_run(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def read_color(color: Annotated[_Color, Body()]):
        events.append(color)

    async def read_note(note: Annotated[str, Body()]):
        events.append(note)

    @router.post(_PATH, dependencies=[Depends(read_color), Depends(read_note)])
    async def post(level: int):
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, version_change(enum(_Color).didnt_have("blue")), flags))

    assert old.post(f"{_PATH}?level=wrong", json={"color": "r", "note": "hi"}).status_code == 422
    assert events == [_Color.red, "hi"]


@single_run_combinations
def test__single_run__with_invalid_request_and_file_that_no_migration_changes__its_readers_should_still_run(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def read_color(color: _Color = _Color.red):
        events.append(color)

    async def read_file(file: UploadFile):
        events.append(await file.read())

    @router.post(_PATH, dependencies=[Depends(read_color), Depends(read_file)])
    async def post(level: int):
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, version_change(enum(_Color).didnt_have("blue")), flags))

    assert old.post(f"{_PATH}?level=wrong", files={"file": b"content"}).status_code == 422
    assert events == [_Color.red, b"content"]


@single_run_combinations
def test__single_run__with_dependency_that_is_cached_and_depends_on_uncached_one__should_run_them_like_fastapi(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def get_uncached():
        events.append("uncached")

    async def get_cached(_: Annotated[None, Depends(get_uncached, use_cache=False)]) -> str:
        events.append("cached")
        return "cached"

    async def read_body(body: _Item, cached: Annotated[str, Depends(get_cached)]):
        events.append("body")

    @router.post(_PATH, dependencies=[Depends(read_body)])
    async def post(body: _Item, cached: Annotated[str, Depends(get_cached)]):
        return cached

    old, new = _create_clients(_create_app(router, version_change(**_record([])), flags))

    for client in (old, new):
        events.clear()
        assert client.post(_PATH, json={"unitCount": 1}).json() == "cached"
        assert events == ["uncached", "cached", "body", "uncached"]


@single_run_combinations
def test__single_run__with_security_scopes_below_early_dependency__should_run_late_ones_for_each_scope(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def get_scopes(scopes: SecurityScopes) -> list[str]:
        return scopes.scopes

    async def check_body(body: _Item, scopes: Annotated[list[str], Depends(get_scopes)]) -> list[str]:
        events.append(scopes)
        return scopes

    async def authorize(scopes: Annotated[list[str], Depends(check_body)]) -> list[str]:
        return scopes

    @router.post(_PATH)
    async def post(
        a: Annotated[list[str], Security(authorize, scopes=["a"])],
        b: Annotated[list[str], Security(authorize, scopes=["b"])],
    ):
        return [a, b]

    clients = _create_clients(_create_app(router, version_change(**_record([])), flags))

    for client in clients:
        assert client.post(_PATH, json={"unitCount": 1}).json() == [["a"], ["b"]]
    assert events == [["a"], ["b"]] * 2


@single_run_combinations
@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"json": {}},
        {"json": {"body": {"unitCount": "wrong", "note": "a"}, "note": "b"}},
        {"json": {"body": {"unitCount": "wrong", "note": "a"}}, "headers": {"x-user": "wrong"}},
        {"json": {"body": {"unitCount": 1, "note": "a"}, "note": "b"}, "params": {"limit": "wrong"}},
        {"json": [], "params": {"deny": "1"}},
        {"json": {"note": "b"}, "params": {"deny": "after"}},
        {"content": "{", "headers": {"content-type": "application/json"}},
        {"content": "text", "headers": {"content-type": "text/plain"}},
        {},
    ],
)
@pytest.mark.parametrize("is_overridden", [False, True])
@pytest.mark.parametrize("has_converter", [False, True])
def test__single_run__with_invalid_request__should_run_dependencies_like_fastapi(
    router: VersionedAPIRouter, flags: _Flags, request_kwargs: Any, *, is_overridden: bool, has_converter: bool
):
    events: list[Any] = []

    class Counted(_Item):
        @field_validator("note")
        @classmethod
        def count(cls, value: str) -> str:
            events.append("validator")
            return value

    async def get_user(x_user: Annotated[int, Header()] = 5) -> Any:
        events.append(("open", x_user))
        try:
            yield x_user
        finally:
            events.append("close")

    async def get_other_user() -> int:
        events.append("override")
        return 6

    def limit_rate(user: Annotated[int, Depends(get_user)], tasks: BackgroundTasks, deny: str = ""):
        events.append(("rate", user))
        tasks.add_task(events.append, "task")
        if deny == "1":
            raise HTTPException(429, headers={"retry-after": "1"})

    async def audit(user: Annotated[int, Depends(get_user)]):
        events.append(("audit", user))

    async def read_note(note: Annotated[Any, Body()] = None, deny: str = ""):
        events.append(("note", note))
        if deny == "after":
            raise HTTPException(401)

    if has_converter:  # Then the dependencies that read the body wait

        async def read_note(deny: str = ""):
            if deny == "after":
                raise HTTPException(401)

    async def post(
        body: Counted,
        user: Annotated[int, Depends(get_user)],
        raw: Annotated[None, Depends(read_note)],
        limit: int = 0,
    ):
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        raise NotImplementedError

    change = version_change(
        schema(Counted).field("units").had(description="Changed"), **({"req": convert_request} if has_converter else {})
    )
    dependencies = [Depends(limit_rate), Depends(audit, use_cache=False), Depends(audit, use_cache=False)]
    router.post(_PATH, dependencies=dependencies)(post)
    app = _create_app(router, change, flags)
    fastapi_app = FastAPI()
    fastapi_app.post(_PATH, dependencies=dependencies)(post)
    if is_overridden:
        app.dependency_overrides[get_user] = fastapi_app.dependency_overrides[get_user] = get_other_user
    old, _ = _create_clients(app)

    expected = TestClient(fastapi_app).post(_PATH, **request_kwargs)
    expected_events = list(events)
    assert expected.status_code in (401, 422, 429)
    events.clear()

    response = old.post(_PATH, **request_kwargs)
    assert (response.status_code, response.json()) == (expected.status_code, expected.json())
    assert response.headers.get("retry-after") == expected.headers.get("retry-after")
    assert events == expected_events


@single_run_combinations
def test__single_run__with_repeated_dependency_without_cache__should_run_it_as_often_as_the_list_that_has_it_most(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def once_in_version():
        events.append("once in version")

    async def twice_in_version():
        events.append("twice in version")

    @router.get(
        _PATH,
        dependencies=[Depends(once_in_version, use_cache=False)] * 2 + [Depends(twice_in_version, use_cache=False)],
    )
    async def get():
        return "ok"

    dependencies = [Depends(once_in_version, use_cache=False)] + [Depends(twice_in_version, use_cache=False)] * 2
    change = version_change(endpoint(_PATH, ["GET"]).had(dependencies=dependencies))
    old, new = _create_clients(_create_app(router, change, flags))

    assert old.get(_PATH).json() == "ok"
    assert events == ["once in version", "twice in version", "twice in version", "once in version"]
    events.clear()
    assert new.get(_PATH).json() == "ok"
    assert events == ["once in version", "once in version", "twice in version"]


@single_run_combinations
@pytest.mark.parametrize("use_cache", [False, True])
def test__single_run__with_override_that_needs_security_scopes__should_run_it_like_fastapi(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, use_cache: bool
):
    async def check():
        raise NotImplementedError

    async def override_check(scopes: SecurityScopes):
        events.append(scopes.scopes)

    async def for_a(checked: Annotated[None, Depends(check, use_cache=use_cache)]):
        """Give its scope to the dependency"""

    async def for_b(checked: Annotated[None, Depends(check, use_cache=use_cache)]):
        """Give its scope to the dependency"""

    async def get():
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["GET"])
    def convert_request(request: RequestInfo):
        """Cadwyn converts the request"""

    dependencies = [Security(for_a, scopes=["a"]), Security(for_b, scopes=["b"])]
    router.get(_PATH, dependencies=dependencies)(get)
    fastapi_app = FastAPI()
    fastapi_app.get(_PATH, dependencies=dependencies)(get)
    app = _create_app(router, version_change(req=convert_request), flags)
    app.dependency_overrides[check] = fastapi_app.dependency_overrides[check] = override_check
    old, _ = _create_clients(app)

    assert TestClient(fastapi_app).get(_PATH).json() == "ok"
    expected_events = events.copy()
    assert expected_events == ([["a"]] if use_cache else [["a"], ["b"]])
    events.clear()

    assert old.get(_PATH).json() == "ok"
    assert events == expected_events


class _Filters(BaseModel):
    x_tenant: str = "none"


class _FiltersThatSeeEverything(BaseModel):
    x_tenant: str = Field(default="none", alias="x-other")

    @model_validator(mode="before")
    @classmethod
    def get_tenant(cls, data: Any) -> Any:
        return {"x-other": data.get("x-tenant", "none")}


async def _declare_header(x_tenant: Annotated[str, Header()] = "none") -> str:
    return x_tenant


async def _declare_header_with_other_alias(
    tenant: Annotated[str, Header(validation_alias=AliasChoices("X-Other", "X-Tenant"))] = "none",
) -> str:
    return tenant


async def _declare_header_model(filters: Annotated[_Filters, Header()]) -> str:
    return filters.x_tenant


async def _declare_query_param(tenant: str = "none") -> str:
    return tenant


async def _declare_query_param_list(tenant: Annotated[list[str], Query()] = []) -> str:  # noqa: B006
    return ",".join(tenant)


async def _declare_header_model_that_sees_everything(filters: Annotated[_FiltersThatSeeEverything, Header()]) -> str:
    return filters.x_tenant


async def _declare_cookie(tenant: Annotated[str, Cookie()] = "none") -> str:
    return tenant


def _read_request(read: Callable[[Request], Any]) -> Callable[..., Any]:
    async def read_from_request(request: Request) -> Any:
        return read(request)

    return read_from_request


@dataclasses.dataclass
class _Session:
    user: str
    tenant: str = "none"


def _read_cookies_with_and_without_methods(request: Request) -> _Session:
    cookies = request.cookies
    assert cookies.get("other") is None
    return TypeAdapter(_Session).validate_python(cookies)


def _read_connection(connection: HTTPConnection) -> Any:
    return connection.headers.get("X-Tenant")


@pytest.mark.parametrize("flags", [{"run_dependencies_only_once": True}, _ALL_FLAGS], ids=_get_flags_id)
@pytest.mark.parametrize("is_overridden", [False, True])
@pytest.mark.parametrize(
    ("dependency", "kind", "name"),
    [
        (_declare_header, "header", "x-tenant"),
        (_declare_header_with_other_alias, "header", "x-tenant"),
        (_declare_header_model, "header", "x-tenant"),
        (_declare_query_param, "query param", "tenant"),
        (_declare_query_param_list, "query param", "tenant"),
        (_declare_header_model_that_sees_everything, "header", "x-tenant"),
        (_declare_cookie, "cookie", "tenant"),
        (APIKeyHeader(name="X-Tenant", auto_error=False), "header", "x-tenant"),
        (APIKeyQuery(name="tenant", auto_error=False), "query param", "tenant"),
        (APIKeyCookie(name="tenant", auto_error=False), "cookie", "tenant"),
        (_read_connection, "header", "x-tenant"),
        (_read_request(lambda request: "X-Tenant" in request.headers), "header", "x-tenant"),
        (_read_request(lambda request: request.headers.getlist("X-Tenant")), "header", "x-tenant"),
        (_read_request(lambda request: dict(request.headers)), "header", "x-tenant"),
        (_read_request(lambda request: request.headers.raw), "header", "x-tenant"),
        (_read_request(lambda request: list(request.scope["headers"])), "header", "x-tenant"),
        (_read_request(lambda request: [("a", "b"), *request["headers"]]), "header", "x-tenant"),
        (_read_request(lambda request: [(b"a", b"b")] + request["headers"]), "header", "x-tenant"),
        (_read_request(lambda request: Request(request.scope).headers.get("x-tenant")), "header", "x-tenant"),
        (_read_request(lambda request: str(request.url)), "header", "host"),
        (_read_request(lambda request: str(request.base_url)), "header", "host"),
        (_read_request(lambda request: "tenant" in request.query_params), "query param", "tenant"),
        (_read_request(lambda request: request.query_params.getlist("tenant")), "query param", "tenant"),
        (_read_request(lambda request: str(request.query_params)), "query param", "tenant"),
        (_read_request(lambda request: dict(request.query_params)), "query param", "tenant"),
        (_read_request(lambda request: "tenant" in request.cookies), "cookie", "tenant"),
        (_read_request(lambda request: request.cookies["user"] and dict(request.cookies)), "cookie", "tenant"),
        (_read_request(lambda request: {**request.cookies}), "cookie", "tenant"),
        (_read_request(lambda request: request.cookies | {"other": "a"}), "cookie", "tenant"),
        (_read_request(lambda request: copy.deepcopy(request.headers)), "header", "x-tenant"),
        (_read_request(lambda request: copy.copy(request.scope["headers"])), "header", "x-tenant"),
        (_read_request(lambda request: request.scope["headers"] > []), "header", "x-tenant"),
        (_read_request(lambda request: copy.deepcopy(request.query_params)), "query param", "tenant"),
        (_read_request(lambda request: copy.deepcopy(request.cookies)), "cookie", "tenant"),
        # Pydantic serializes the dict without calling its methods
        (_read_request(lambda request: TypeAdapter(dict[str, str]).dump_json(request.cookies)), "cookie", "tenant"),
        (_read_request(_read_cookies_with_and_without_methods), "cookie", "tenant"),
    ],
)
def test__single_run__with_converter_that_changes_what_a_dependency_has_read__should_raise_error(
    router: VersionedAPIRouter, flags: _Flags, dependency: Any, kind: str, name: str, *, is_overridden: bool
):
    async def overridden():
        raise NotImplementedError

    @router.post(_PATH)
    async def post(value: Annotated[Any, Depends(overridden if is_overridden else dependency)]):
        return "ok"

    is_changed = True

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        if is_changed:
            params = {"header": request.headers, "query param": request.query_params, "cookie": request.cookies}[kind]
            params[name] = "converted"

    app = _create_app(router, version_change(req=convert_request), flags)
    if is_overridden:
        app.dependency_overrides[overridden] = dependency
    old, new = _create_clients(app)
    kwargs: Any = {"headers": {"cookie": "user=a"}}

    label = getattr(dependency, "__qualname__", type(dependency).__qualname__)
    read_by = "a dependency" if "scope[" in name else f"the dependency `{label}`"
    with pytest.raises(CadwynError, match=f"changed the {kind} `{name}`, but ") as exc_info:
        old.post(_PATH, **kwargs)
    assert read_by in str(exc_info.value) or "but a dependency had" in str(exc_info.value)
    assert new.post(_PATH, **kwargs).json() == "ok"
    is_changed = False
    assert old.post(_PATH, **kwargs).json() == "ok"


async def _read_other_params(
    request: Request,
    connection: HTTPConnection,
    token: Annotated[Any, Depends(HTTPBearer())],
    user: Annotated[str, Cookie()],
    limit: Annotated[str, Header()] = "none",
    x_first: Annotated[str, Header(validation_alias=AliasChoices("authorization", "x-tenant"))] = "none",
) -> Any:
    assert "Host" in request.headers
    assert request.headers.getlist("X-Unknown") == []
    assert request.query_params["page"] == "2"
    assert request.query_params.get("size") is None
    assert "user" in request.cookies
    assert connection.cookies["user"] == request.cookies.get("user") == "a"
    assert (request.url.path, request.url.query, request.base_url.path) == (_PATH, "page=1&page=2", "/")
    assert request.url_for("post").path == _PATH
    assert (await request.json(), await request.body()) == ({"unitCount": 1}, b'{"unitCount":1}')
    request.state.user = request["state"]["user"] = token.credentials
    return request


@single_run_combinations
def test__single_run__with_converter_that_changes_what_no_dependency_has_read__endpoint_should_get_it(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.post(_PATH)
    async def post(
        dependency_request: Annotated[Request, Depends(_read_other_params)],
        body: _Item,
        request: Request,
        x_tenant: Annotated[str, Header()] = "none",
        tenant: str = "none",
        tenant_cookie: Annotated[str, Cookie(alias="tenant")] = "none",
    ):
        for own_request in (request, dependency_request):
            assert own_request.state.user == "token"
            assert own_request.headers["x-tenant"] == x_tenant
            assert own_request.query_params["tenant"] == tenant
            assert own_request.cookies["tenant"] == tenant_cookie
            assert own_request.url.query == "page=1&page=2"
            assert own_request.base_url.path == "/"
        return [x_tenant, tenant, tenant_cookie, request.headers["host"]]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.headers["x-tenant"] = "header"
        request.query_params["tenant"] = "query"
        request.cookies["tenant"] = "cookie"
        # The dependency has read other kinds of params with these names
        request.headers["page"] = request.headers["user"] = request.query_params["user"] = "converted"
        request.query_params["limit"] = request.cookies["limit"] = request.cookies["size"] = "converted"
        request.body["note"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    headers = {"authorization": "Bearer token", "cookie": "user=a"}
    response = old.post(f"{_PATH}?page=1&page=2", content=b'{"unitCount":1}', headers={**_JSON, **headers})
    assert response.json() == ["header", "query", "cookie", "testserver"]


_COPIES: list[Callable[[Any], Any]] = [copy.copy, copy.deepcopy, lambda params: pickle.loads(pickle.dumps(params))]


def _read_params_in_every_way(request: Request) -> list[Any]:
    headers, query_params, cookies, raw = request.headers, request.query_params, request.cookies, request["headers"]
    results: list[Any] = [
        [headers["X-User"], headers.getlist("x-user"), "x-user" in headers, "x-other" in headers, len(headers)],
        [list(headers), headers.keys(), headers.values(), headers.items(), headers.raw, dict(headers), repr(raw)],
        [headers == Headers(raw=raw), headers.mutablecopy() == headers, headers == {}],
        [query_params["a"], query_params.getlist("a"), "a" in query_params, "x" in query_params, len(query_params)],
        [list(query_params), list(query_params.values()), list(query_params.items()), str(query_params)],
        [query_params.multi_items(), query_params == QueryParams("a=1&a=2"), repr(query_params) != ""],
        [cookies["user"], cookies.get("user"), cookies.get("x", "y"), "user" in cookies, "x" in cookies, len(cookies)],
        [
            list(cookies),
            list(cookies.values()),
            list(cookies.items()),
            {**cookies},
            cookies.copy(),
            cookies | {"b": "c"},
        ],
        [
            {"b": "c"} | cookies,
            cookies == {"user": "a"},
            cookies != {"user": "a"},
            repr(cookies),
            list(reversed(cookies)),
        ],
        [raw + [1], [1] + raw],  # noqa: RUF005 # `[1, *raw]` doesn't call `__radd__`
        [raw[0], raw[-1:], list(raw), raw * 2, len(raw), raw.index(raw[1]), raw[0] in raw],
        [raw < [], raw <= raw[:1], raw > [], raw >= raw[:1]],
        [make_copy(params) for make_copy in _COPIES for params in (headers, query_params, cookies, raw)],
        [request.url_for("post"), request.url, request.base_url, request.method, dict(request)["path"]],
    ]
    for missing in (lambda: headers["x-other"], lambda: query_params["x"], lambda: cookies["x"]):
        with pytest.raises(KeyError):
            missing()
    return [[str(value) for value in values] for values in results]


@pytest.mark.parametrize("has_converter", [False, True])
def test__single_run__with_dependency_that_reads_params_in_every_way__should_get_the_same_as_in_fastapi(
    router: VersionedAPIRouter, *, has_converter: bool
):
    async def post(body: _Item, params: Annotated[Any, Depends(_read_request(_read_params_in_every_way))]):
        return params

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    router.post(_PATH)(post)
    fastapi_app = FastAPI()
    fastapi_app.post(_PATH)(post)
    change = version_change(req=convert_request) if has_converter else _change_nothing()
    old, _ = _create_clients(_create_app(router, change, {"run_dependencies_only_once": True}))

    request: Any = {
        "url": f"{_PATH}?a=1&a=2",
        "json": {"unitCount": 1},
        "headers": [("x-user", "a"), ("x-user", "b"), ("cookie", "user=a"), ("x-api-version", _OLD)],
    }
    assert old.post(**request).json() == TestClient(fastapi_app).post(**request).json()


@single_run_combinations
@pytest.mark.parametrize(
    ("keep", "read"),
    [
        (lambda request: request.headers, lambda headers: headers["x-tenant"]),
        (lambda request: request.query_params, lambda query_params: query_params["tenant"]),
        (lambda request: request.cookies.get("user") and request.cookies, lambda cookies: cookies["tenant"]),
        (lambda request: request.scope["headers"], list),
    ],
)
def test__single_run__with_params_kept_from_before_converters__should_raise_error_when_changed_ones_are_read(
    router: VersionedAPIRouter, flags: _Flags, keep: Callable[..., Any], read: Callable[..., Any]
):
    async def get_params(request: Request) -> Any:
        return keep(request)

    @router.post(_PATH)
    async def post(body: _Item, params: Annotated[Any, Depends(get_params)]):
        read(params)

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        for params in (request.query_params, request.cookies):
            params["tenant"] = "converted"
        request.headers["x-tenant"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    with pytest.raises(CadwynError, match=r"but .* had already read it"):
        old.post(_PATH, json={"unitCount": 1}, headers={"cookie": "user=a"})


def test__single_run__with_params_that_a_dependency_changes__everyone_should_get_them(router: VersionedAPIRouter):
    async def change_params(request: Request):
        request.cookies["user"] = "changed"
        request.scope["headers"].append((b"x-user", b"changed"))

    @router.post(_PATH, dependencies=[Depends(change_params)])
    async def post(body: _Item, user: Annotated[str, Cookie()], x_user: Annotated[str, Header()]):
        return [user, x_user]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    app = _create_app(router, version_change(req=convert_request), {"run_dependencies_only_once": True})
    for client in _create_clients(app):
        assert client.post(_PATH, json={"unitCount": 1}, headers={"cookie": "user=a"}).json() == ["changed"] * 2


class _RequestWithUser(Request):
    @property
    @override
    def headers(self) -> Headers:
        return Headers({**super().headers, "x-user": "from the request"})


class _RouteWithOwnRequest(APIRoute):
    @override
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            return await handler(_RequestWithUser(request.scope, request.receive))

        return handle


@pytest.mark.parametrize("changes_user", [False, True])
def test__single_run__with_request_class_of_route__dependencies_should_get_it(*, changes_user: bool):
    router = VersionedAPIRouter(route_class=_RouteWithOwnRequest)

    async def get_user(request: Request) -> str:
        assert isinstance(request, _RequestWithUser)
        return request.headers["x-user"]

    @router.post(_PATH)
    async def post(body: _Item, user: Annotated[str, Depends(get_user)]):
        return user

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.headers["x-user" if changes_user else "x-tenant"] = "converted"

    app = _create_app(router, version_change(req=convert_request), {"run_dependencies_only_once": True})
    old, _ = _create_clients(app)

    # The class of the request overwrites what the converter sets, so the dependency has the same user as the endpoint
    assert old.post(_PATH, json={"unitCount": 1}).json() == "from the request"


@single_run_combinations
def test__single_run__with_response_and_tasks_of_dependencies__client_should_get_them_once(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    # As in FastAPI, a dependency only sees what the ones that have run before it have set
    names = ["first", "second"]

    def first(body: _Item, response: Response, tasks: BackgroundTasks):
        assert response.status_code is None
        response.headers.append("x-dependency", "first")
        response.set_cookie("first", "1")
        response.status_code = 202
        tasks.add_task(events.append, "first")

    def second(response: Response, tasks: BackgroundTasks):
        response.headers.append("x-dependency", "second")
        response.set_cookie("second", "1")
        response.status_code = 201
        tasks.add_task(events.append, "second")

    @router.post(_PATH, dependencies=[Depends(first), Depends(second)])
    async def post(body: _Item, response: Response, tasks: BackgroundTasks):
        response.headers.append("x-dependency", "endpoint")
        tasks.add_task(events.append, "endpoint")
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    response = old.post(_PATH, json={"unitCount": 1})
    assert response.status_code == 201
    assert response.headers.get_list("x-dependency") == [*names, "endpoint"]
    assert response.headers.get_list("set-cookie") == [f"{name}=1; Path=/; SameSite=lax" for name in names]
    assert events == [*names, "endpoint"]


async def _read_start_of_file(file: UploadFile) -> str:
    return (await file.read(3)).decode()


async def _read_start_of_file_in_request(request: Request) -> str:
    form: Any = await request.form()
    assert form["name"] == "sent"
    return await _read_start_of_file(form["file"])


@single_run_combinations
@pytest.mark.parametrize("dependency", [_read_start_of_file, _read_start_of_file_in_request])
@pytest.mark.parametrize("reads_bytes", [False, True])
@pytest.mark.parametrize("has_converter", [False, True])
def test__single_run__with_dependency_that_reads_file__endpoint_should_get_it_like_in_fastapi(
    router: VersionedAPIRouter, flags: _Flags, dependency: Any, *, reads_bytes: bool, has_converter: bool
):
    async def post(file: UploadFile, start: Annotated[str, Depends(dependency)], name: Annotated[str, Form()]):
        return [start, (await file.read()).decode(), name]

    if reads_bytes:

        async def post(
            file: Annotated[bytes, File()], start: Annotated[str, Depends(dependency)], name: Annotated[str, Form()]
        ):
            return [start, file.decode(), name]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        form = cast("list[tuple[str, Any]]", request.form)
        form[:] = [(key, "converted" if key == "name" else value) for key, value in form]

    router.post(_PATH)(post)
    change = version_change(req=convert_request) if has_converter else _change_nothing()
    fastapi_app = FastAPI()
    fastapi_app.post(_PATH)(post)

    results = [
        client.post(_PATH, data={"name": "sent"}, files={"file": b"content"}).json()
        for client in (TestClient(fastapi_app), *_create_clients(_create_app(router, change, flags)))
    ]
    assert results == [["con", "tent", name] for name in ("sent", "converted" if has_converter else "sent", "sent")]


@single_run_combinations
def test__single_run__with_invalid_params_of_dependency_that_waits__should_return_errors_of_all_of_them(
    router: VersionedAPIRouter, flags: _Flags
):
    async def check(
        body: _Item, number: int, query: int, header: Annotated[int, Header()], cookie: Annotated[int, Cookie()]
    ):
        raise NotImplementedError

    async def post(checked: Annotated[None, Depends(check)]):
        raise NotImplementedError

    @convert_request_to_next_version_for("/test/{number}", ["POST"])
    def convert_request(request: RequestInfo):
        raise NotImplementedError

    router.post("/test/{number}")(post)
    fastapi_app = FastAPI()
    fastapi_app.post("/test/{number}")(post)
    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    request: Any = {
        "url": "/test/wrong?query=wrong",
        "headers": {"header": "wrong", "cookie": "cookie=wrong", "x-api-version": _OLD},
        "json": {"unitCount": "wrong"},
    }
    response = old.post(**request)
    assert response.json() == TestClient(fastapi_app).post(**request).json()
    assert len(response.json()["detail"]) == 5


@pytest.mark.filterwarnings("ignore:Cadwyn can lose fields of the request body")
@single_run_combinations
@pytest.mark.parametrize("json", [{"unitCount": 1}, {"unitCount": "wrong"}])
def test__single_run__with_dependency_that_reads_converted_body_as_dict__should_only_run_after_converters(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], json: Any
):
    async def audit(body: Annotated[dict[str, Any], Body()]):
        events.append(body["note"])

    @router.post(_PATH, dependencies=[Depends(audit)])
    async def post(body: _Item):
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    is_valid = json == {"unitCount": 1}
    assert old.post(_PATH, json=json).status_code == (200 if is_valid else 422)
    assert events == (["converted"] if is_valid else [])


@single_run_combinations
def test__single_run__with_dependency_that_reads_raw_body__should_get_what_the_client_has_sent(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def check_signature(request: Request):
        events.append((await request.body(), await request.json()))

    async def audit(body: _Item):
        events.append(body.note)

    @router.post(_PATH, dependencies=[Depends(audit), Depends(check_signature)])
    async def post(body: _Item):
        return [body.units, body.note]

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        events.append("converter")
        request.body["note"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    content = b' {"unitCount":  1}\n'
    response = old.post(_PATH, content=content, headers={"content-type": "application/json"})
    assert (response.status_code, response.json()) == (200, [1, "converted"])
    assert events == ["converter", "converted", (content, {"unitCount": 1})]


@single_run_combinations
def test__single_run__with_dependency_that_needs_what_an_earlier_one_has_set__should_get_it(
    router: VersionedAPIRouter, flags: _Flags
):
    async def remember_note(body: _Item, request: Request):
        request.state.note = body.note

    async def get_note(request: Request) -> str:
        return getattr(request.state, "note", "unknown")

    @router.post(_PATH, dependencies=[Depends(remember_note)])
    async def post(note: Annotated[str, Depends(get_note)]):
        return note

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    assert old.post(_PATH, json={"unitCount": 1}).json() == "converted"


@single_run_combinations
@pytest.mark.parametrize(
    ("url", "status", "expected_events"),
    [
        (_PATH, 422, ["log", "user", "log", ("audit", "user"), "session", "close"]),
        # FastAPI runs neither `audit`, whose param is invalid, nor `confirm`, which depends on it
        (f"{_PATH}?level=wrong", 422, ["log", "user", "log", "session", "close"]),
        # The same if `audit` needs the result of `get_user`, whose param is invalid
        (f"{_PATH}?user=", 422, ["log", "log", "session", "close"]),
        (f"{_PATH}?deny=1", 401, ["log", "user", "log", ("audit", "user"), "session", "deny", "close"]),
    ],
)
def test__single_run__with_invalid_request__dependencies_after_one_that_reads_the_body_should_still_run(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], url: str, status: int, expected_events: list[Any]
):
    async def log():
        events.append("log")

    async def get_user(
        _: Annotated[None, Depends(log, use_cache=False)], user: Annotated[str, Query(min_length=1)] = "user"
    ) -> str:
        events.append("user")
        return user

    async def read_body(body: _Item):
        raise NotImplementedError

    async def check_body(body: Annotated[None, Depends(read_body)]):
        raise NotImplementedError

    async def for_new_version():
        raise NotImplementedError

    async def audit(user: Annotated[str, Depends(get_user)], level: int = 1):
        events.append(("audit", user))

    async def confirm(audited: Annotated[None, Depends(audit)]):
        assert ("audit", "user") in events

    async def get_session(response: Response, background_tasks: BackgroundTasks):
        assert "x-old" in response.headers
        assert len(background_tasks.tasks) == 1
        events.append("session")
        try:
            yield
        finally:
            events.append("close")

    async def authorize(deny: bool = False):
        if deny:
            events.append("deny")
            raise HTTPException(401)

    async def for_old_version(response: Response, background_tasks: BackgroundTasks):
        response.headers["x-old"] = "1"
        background_tasks.add_task(events.append, "task")

    @router.post(_PATH, dependencies=[Depends(get_user), Depends(check_body), Depends(for_new_version)])
    async def post(
        body: _Item,
        confirmed: Annotated[None, Depends(confirm)],
        session: Annotated[None, Depends(get_session)],
        authorized: Annotated[None, Depends(authorize)],
    ):
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        raise NotImplementedError

    change = version_change(
        endpoint(_PATH, ["POST"]).had(dependencies=[Depends(for_old_version), Depends(get_user), Depends(check_body)]),
        req=convert_request,
    )
    old, _ = _create_clients(_create_app(router, change, flags))

    response = old.post(url, json={"unitCount": "wrong"})
    assert response.status_code == status
    assert events == expected_events


@single_run_combinations
def test__single_run__with_invalid_request_and_changed_types__should_only_run_dependencies_without_them(
    router: VersionedAPIRouter, events: list[Any], flags: _Flags
):
    async def for_old_version():
        events.append("old version")

    async def for_new_version():
        raise NotImplementedError

    async def get_user():
        events.append("user")

    async def get_item(body: _Item, user: Annotated[None, Depends(get_user)]):
        raise NotImplementedError

    async def check_item(item: Annotated[None, Depends(get_item)]):
        raise NotImplementedError

    async def get_colors(color: _Color = _Color.red):
        raise NotImplementedError

    async def create_item() -> _Item:
        return _Item(unitCount=5)

    async def check_created_item(item: Annotated[_Item, Depends(create_item)]):
        events.append(item.units)

    @router.post(_PATH, dependencies=[Depends(for_new_version), Depends(check_item)])
    async def post(
        body: _Item,
        colors: Annotated[None, Depends(get_colors)],
        item: Annotated[None, Depends(check_created_item)],
    ):
        raise NotImplementedError

    change = version_change(
        schema(_Item).field("units").had(name="count", alias="count"),
        enum(_Color).didnt_have("blue"),
        endpoint(_PATH, ["POST"]).had(dependencies=[Depends(for_old_version), Depends(check_item)]),
    )
    old, _ = _create_clients(_create_app(router, change, flags))

    response = old.post(_PATH, json={"count": "wrong"})
    assert response.status_code == 422
    # Every dependency with the wrong type reports the error, as in FastAPI
    assert {tuple(error["loc"]) for error in response.json()["detail"]} == {("body", "count")}
    assert events == ["old version", "user", 5]


@single_run_combinations
@pytest.mark.parametrize("query", ["", "?q=1", "?level=1", "?deny=1", "?level=1&deny=1"])
@pytest.mark.parametrize("json", [{"unitCount": 1}, {"unitCount": "wrong"}, []])
def test__single_run__with_params_that_are_invalid_next_to_migrated_body__should_run_dependencies_like_fastapi(
    router: VersionedAPIRouter, flags: _Flags, query: str, json: Any
):
    events: list[Any] = []

    async def read_item(body: _Item, request: Request):
        events.append(("item", body.units, body.note))
        try:
            yield request.headers["x-user"]
        finally:
            events.append("close")

    async def check_level(item: Annotated[str, Depends(read_item)], level: int):
        events.append(("level", item, level))

    async def authorize(body: _Item, x_user: Annotated[str, Header()], deny: bool = False):
        events.append(("authorize", x_user))
        if deny:
            raise HTTPException(403)

    async def post(
        body: _Item, checked: Annotated[None, Depends(check_level)], denied: Annotated[None, Depends(authorize)], q: int
    ):
        raise NotImplementedError

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["unitCount"] = request.body.pop("count")
        request.headers["x-user"] = "new"

    router.post(_PATH)(post)
    fastapi_app = FastAPI()
    fastapi_app.post(_PATH)(post)
    change = version_change(schema(_Item).field("units").had(name="count", alias="count"), req=convert_request)
    old, _ = _create_clients(_create_app(router, change, flags))

    expected = TestClient(fastapi_app).post(_PATH + query, json=json, headers={"x-user": "new"})
    expected_events = list(events)
    events.clear()
    old_json = {"count": json["unitCount"]} if json else json
    for _ in range(2):
        events.clear()
        response = old.post(_PATH + query, json=old_json, headers={"x-user": "old"})

        assert response.status_code == expected.status_code
        assert response.text == expected.text.replace("unitCount", "count")
        assert events == expected_events


@single_run_combinations
@pytest.mark.parametrize("failure", ["error", "http_error", "changed_header", "invalid_for_head"])
@pytest.mark.parametrize("deny", [False, True])
def test__single_run__with_invalid_request_that_migrations_cant_handle__should_only_run_dependencies_without_them(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], failure: str, *, deny: bool
):
    async def get_tenant(request: Request) -> str:
        return request.headers["x-tenant"]

    async def read_item(body: _Item):
        raise NotImplementedError

    async def authorize(request: Request, x_tenant: Annotated[str, Header()], page: str, deny: bool = False):
        events.append((x_tenant, page, dict(request.cookies), await request.json()))
        if deny:
            raise HTTPException(403)

    @router.post(_PATH, dependencies=[Depends(get_tenant), Depends(read_item), Depends(authorize)])
    async def post(body: Annotated[dict[str, Any], Body()], level: int):
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        events.append("converter")
        request.body["unitCount"] = "wrong"
        request.query_params["page"] = "2"
        request.cookies["user"] = "converted"
        if failure == "invalid_for_head":
            return
        request.headers["x-tenant"] = "converted"
        if failure == "error":
            raise KeyError("level")
        if failure == "http_error":
            raise HTTPException(400)

    app = _create_app(router, version_change(req=convert_request), flags)
    invalid_requests: list[Any] = []

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, error: RequestValidationError):
        invalid_requests.append((request.headers["x-tenant"], dict(request.query_params), error.body))
        return JSONResponse({}, 422)

    old, _ = _create_clients(app)
    query = {"page": "1", **({"deny": "1"} if deny else {})}
    old.cookies["user"] = "sent"

    response = old.post(_PATH, params=query, json={"unitCount": 1}, headers={"x-tenant": "sent"})

    assert response.status_code == (403 if deny else 422)
    if failure == "invalid_for_head":
        # Then `authorize` runs after the migrations, as for a valid request
        assert events == ["converter", ("sent", "2", {"user": "converted"}, {"unitCount": 1})]
    else:
        assert events == ["converter", ("sent", "1", {"user": "sent"}, {"unitCount": 1})]
    assert invalid_requests == ([] if deny else [("sent", {"page": "1"}, {"unitCount": 1})])


@single_run_combinations
def test__single_run__with_body_that_is_invalid_for_one_of_its_params__should_not_run_converters(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    class StrictItem(_Item):
        model_config = ConfigDict(extra="forbid")

    async def read_item(body: _Item):
        raise NotImplementedError

    async def authorize():
        events.append("authorize")

    @router.post(_PATH, dependencies=[Depends(read_item), Depends(authorize)])
    async def post(body: StrictItem):
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    assert old.post(_PATH, json={"unitCount": 1, "other": 1}).status_code == 422
    assert events == ["authorize"]


@single_run_combinations
def test__single_run__with_invalid_form__dependencies_should_read_files_from_their_start(
    router: VersionedAPIRouter, events: list[Any], flags: _Flags
):
    async def check_file(file: UploadFile, name: Annotated[str, Form()]):
        events.append((name, await file.read()))

    async def post(file: Annotated[bytes, File()], checked: Annotated[None, Depends(check_file)], size: int = Form()):
        raise NotImplementedError

    router.post(_PATH)(post)

    old, _ = _create_clients(_create_app(router, _change_nothing(), flags))

    response = old.post(_PATH, data={"name": "a"}, files={"file": b"content"})
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "size"]]
    assert events == [("a", b"content")]


# FastAPI only evaluates the outer quotes, while Cadwyn's copies for versions evaluate the inner ones too
async def _get_quoted_items(items: "list['_Item']"):
    raise NotImplementedError


def test__single_run__with_invalid_request_and_type_that_only_the_version_knows__should_return_422(
    router: VersionedAPIRouter,
):
    @router.post(_PATH)
    async def post(items: Any = Depends(_get_quoted_items)):
        raise NotImplementedError

    change = _rename_units()
    old, _ = _create_clients(_create_app(router, change, {"run_dependencies_only_once": True}))

    response = old.post(_PATH, json=[{"count": "wrong"}])
    assert (response.status_code, response.json()["detail"][0]["loc"]) == (422, ["body", 0, "count"])


@pytest.mark.parametrize("is_native", [False, True])
def test__single_run__with_current_dependency_solver__should_raise_error(
    router: VersionedAPIRouter, *, is_native: bool
):
    async def dependency(solver: Annotated[str, Depends(current_dependency_solver)]):
        raise NotImplementedError

    @router.get(_PATH, dependencies=[Depends(dependency)])
    async def get():
        raise NotImplementedError

    flags = {"run_dependencies_only_once": True, "serve_unchanged_routes_natively": is_native}
    app = _create_app(router, _change_nothing(), flags)

    with pytest.raises(CadwynStructureError, match="depends on `current_dependency_solver`"):
        _create_clients(app)


def test__single_run__with_current_dependency_solver_in_override__should_raise_error(router: VersionedAPIRouter):
    async def dependency():
        return "original"

    async def override(solver: Annotated[str, Depends(current_dependency_solver)]):
        raise NotImplementedError

    @router.post(_PATH)
    async def post(body: _Item, value: Annotated[str, Depends(dependency)]):
        return value

    app = _create_app(router, _rename_units_without_aliases(), {"run_dependencies_only_once": True})
    old, _ = _create_clients(app)
    assert old.post(_PATH, json={"count": 1}).json() == "original"

    app.dependency_overrides[dependency] = override
    with pytest.raises(CadwynStructureError, match="depends on `current_dependency_solver`"):
        old.post(_PATH, json={"count": 1})


@pytest.mark.parametrize(
    "flags",
    [{"run_dependencies_only_once": True}, {"serve_unchanged_routes_natively": True}],
    ids=["single_run", "native"],
)
@pytest.mark.parametrize("calls_after_response", [False, True])
def test__single_run__with_call_of_current_dependency_solver__should_raise_error(
    router: VersionedAPIRouter, flags: _Flags, *, calls_after_response: bool
):
    async def dependency():
        if not calls_after_response:
            await current_dependency_solver()
        yield
        await current_dependency_solver()

    @router.get(_PATH, dependencies=[Depends(dependency)])
    async def get():
        return "ok"

    old, _ = _create_clients(_create_app(router, _change_nothing(), flags))

    with pytest.raises(CadwynError, match="only run once"):
        old.get(_PATH)


@pytest.mark.parametrize(
    "flags",
    [{"run_dependencies_only_once": True}, {"serve_unchanged_routes_natively": True}],
    ids=["single_run", "native"],
)
@pytest.mark.parametrize("route_class", [APIRoute, _RouteWithOwnRequest])
def test__single_run__with_call_that_gives_request_to_current_dependency_solver__should_raise_error(
    flags: _Flags, route_class: type[APIRoute]
):
    router = VersionedAPIRouter(route_class=route_class)

    async def dependency(request: Request):
        await current_dependency_solver(request)

    @router.get(_PATH, dependencies=[Depends(dependency)])
    async def get():
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, _change_nothing(), flags))

    with pytest.raises(CadwynError, match="only run once"):
        old.get(_PATH)


def test__native_routes__with_call_of_current_dependency_solver_in_converted_route__should_get_both_runs(
    router: VersionedAPIRouter, events: list[Any]
):
    async def dependency():
        events.append(await current_dependency_solver())

    @router.post(_PATH, dependencies=[Depends(dependency)])
    async def post(body: _Item):
        return "ok"

    flags = {"serve_unchanged_routes_natively": True}
    old, _ = _create_clients(_create_app(router, _rename_units_without_aliases(), flags))

    assert old.post(_PATH, json={"count": 1}).json() == "ok"
    assert events == ["fastapi", "cadwyn"]


def _rename_units_without_aliases() -> type[VersionChange]:
    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["unitCount"] = request.body.pop("count")

    return version_change(schema(_Item).field("units").had(name="count", alias="count"), req=convert_request)


def _add_route_with_repeated_dependencies(router: Any, events: list[Any]) -> dict[Any, Callable[..., Any]]:
    """Add a route and return the overrides of its dependencies"""

    async def first():
        raise NotImplementedError
        yield

    async def second(scopes: SecurityScopes):
        raise NotImplementedError

    @router.post(
        _PATH,
        dependencies=[
            Depends(first, scope="request"),
            Depends(first),
            Security(first, scopes=["a"]),
            Security(second, scopes=["b"]),
            Depends(second, use_cache=False),
            Security(second, scopes=["b"]),
        ],
    )
    async def post(body: _Unrelated, value: Annotated[Any, Depends(first)], other: Annotated[Any, Depends(second)]):
        return [value, other]

    async def override(scopes: SecurityScopes):
        events.append(scopes.scopes)
        return len(events)

    return {first: override, second: override}


def test__single_run__with_override_of_repeated_dependencies__should_run_as_often_as_in_fastapi(
    router: VersionedAPIRouter, events: list[Any]
):
    """The original dependencies decide what FastAPI caches, while the override has another scope and security scopes"""

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        request.body["a"] += 1

    fastapi_events: list[Any] = []
    fastapi_app = FastAPI()
    fastapi_app.dependency_overrides = _add_route_with_repeated_dependencies(fastapi_app, fastapi_events)
    expected = TestClient(fastapi_app).post(_PATH, json={"a": 1}).json()

    overrides = _add_route_with_repeated_dependencies(router, events)
    app = _create_app(router, version_change(req=convert_request), {"run_dependencies_only_once": True})
    app.dependency_overrides = overrides
    for client in _create_clients(app):
        events.clear()
        assert client.post(_PATH, json={"a": 1}).json() == expected
        assert events == fastapi_events


def test__single_run__with_override_of_two_dependencies__should_run_it_for_each_like_fastapi(
    router: VersionedAPIRouter, events: list[Any]
):
    async def first():
        raise NotImplementedError

    async def second():
        raise NotImplementedError

    async def override():
        events.append("override")

    @router.post(_PATH, dependencies=[Depends(first), Depends(second), Depends(first)])
    async def post(body: _Item):
        return "ok"

    app = _create_app(router, _rename_units_without_aliases(), {"run_dependencies_only_once": True})
    app.dependency_overrides = {first: override, second: override}
    old, _ = _create_clients(app)

    assert old.post(_PATH, json={"count": 1}).json() == "ok"
    assert events == ["override", "override"]


def _record(bodies: list[Any], *, path: str = _PATH, method: str = "POST") -> dict[str, Any]:
    """Return converters by path that record the bodies that they get as they are at that moment"""

    @convert_request_to_next_version_for(path, [method])
    def convert_request(request: RequestInfo):
        bodies.append(_copy(request.body))

    @convert_response_to_previous_version_for(path, [method])
    def convert_response(response: ResponseInfo):
        bodies.append(_copy(response.body))

    return {"req": convert_request, "res": convert_response}


def _copy(body: Any) -> Any:
    if isinstance(body, dict):
        return {key: _copy(value) for key, value in body.items()}
    return [_copy(item) for item in body] if isinstance(body, list) else body


class _Color(Enum):
    red = "r"
    blue = "b"


@dataclasses.dataclass
class _UnhashableEndpoint:
    to_add: int

    def __call__(self, item: _Item) -> int:
        return item.units + self.to_add


@all_combinations
def test__settings__with_endpoint_that_cant_be_hashed__should_serve_it_in_all_versions(
    router: VersionedAPIRouter, flags: _Flags
):
    router.add_api_route(_PATH, _UnhashableEndpoint(1), methods=["POST"])
    change = version_change(schema(_Item).field("note").didnt_exist)
    for client in _create_clients(_create_app(router, change, flags)):
        assert client.post(_PATH, json={"unitCount": 5}).json() == 6


def test__settings__with_sync_endpoint_and_converted_request__should_run_it(router: VersionedAPIRouter):
    @router.post(_PATH)
    def post(body: _Item):
        return threading.current_thread() is main_thread

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    main_thread = threading.current_thread()
    old, _ = _create_clients(
        _create_app(router, version_change(req=convert_request), {"serve_unchanged_routes_natively": True})
    )

    assert old.post(_PATH, json={"unitCount": 1}).json() is False


def test__native_routes__with_background_tasks_of_dependency_of_converted_route__should_warn_about_dropping_them(
    router: VersionedAPIRouter, events: list[Any]
):
    async def dependency(tasks: BackgroundTasks):
        tasks.add_task(events.append, "task")

    @router.post(_PATH, dependencies=[Depends(dependency)])
    async def post(body: _Item):
        return "ok"

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    old, new = _create_clients(
        _create_app(router, version_change(req=convert_request), {"serve_unchanged_routes_natively": True})
    )

    with pytest.warns(FutureWarning, match="Cadwyn has dropped a background task"):
        old.post(_PATH, json={"unitCount": 1})
    assert events == ["task"]
    new.post(_PATH, json={"unitCount": 1})
    assert events == ["task", "task"]


@all_combinations
@pytest.mark.parametrize("has_tasks_param", [False, True])
@pytest.mark.parametrize("has_own_task", [False, True])
def test__settings__with_background_tasks_of_dependency__should_run_like_in_fastapi_unless_dropped(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, has_tasks_param: bool, has_own_task: bool
):
    async def dependency(tasks: BackgroundTasks):
        tasks.add_task(events.append, "task of dependency")

    async def post(body: _Item):
        return JSONResponse("ok", background=BackgroundTask(events.append, "own task") if has_own_task else None)

    if has_tasks_param:

        async def post(body: _Item, tasks: BackgroundTasks):
            tasks.add_task(events.append, "task of endpoint")
            return JSONResponse("ok", background=BackgroundTask(events.append, "own task") if has_own_task else None)

    router.post(_PATH, dependencies=[Depends(dependency)])(post)

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    app = _create_app(router, version_change(req=convert_request), flags)
    old, _ = _create_clients(app)
    runs_once = flags["run_dependencies_only_once"]
    is_dropped = not runs_once and not has_tasks_param and not has_own_task

    with pytest.warns(FutureWarning, match="dropped a background task") if is_dropped else _no_warnings():
        assert old.post(_PATH, json={"unitCount": 1}).json() == "ok"

    if has_own_task:  # FastAPI drops the other ones
        assert events == ["own task"]
    elif runs_once:
        assert events == ["task of dependency", *(["task of endpoint"] if has_tasks_param else [])]
    elif has_tasks_param:
        assert events == ["task of dependency", "task of dependency", "task of endpoint"]
    else:
        assert events == ["task of dependency"]


def test__settings__with_background_tasks_of_latest_version_dependencies__should_run_them_after_both_runs(
    router: VersionedAPIRouter, events: list[Any]
):
    async def dependency(tasks: BackgroundTasks):
        tasks.add_task(events.append, "task")

    @router.post(_PATH, dependencies=[Depends(dependency)])
    async def post(body: _Item):
        return "ok"

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        pass

    app = _create_app(
        router,
        version_change(req=convert_request),
        {"serve_unchanged_routes_natively": True},
        run_background_tasks_of_latest_version_dependencies=True,
    )
    old, _ = _create_clients(app)

    with _no_warnings():
        assert old.post(_PATH, json={"unitCount": 1}).json() == "ok"
    assert events == ["task", "task"]


@all_combinations
def test__settings__without_background_tasks__should_not_warn(router: VersionedAPIRouter, flags: _Flags):
    @router.post(_PATH)
    async def post(body: _Item):
        return "ok"

    @convert_request_to_next_version_for(_Item)
    def convert_request(request: RequestInfo):
        request.body["note"] = "converted"

    old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))

    with _no_warnings():
        assert old.post(_PATH, json={"unitCount": 1}).json() == "ok"


@pytest.mark.parametrize("flags", [{}, {"serve_unchanged_routes_natively": True}], ids=["no flags", "native"])
def test__settings__with_dependency_that_calls_another_app__should_keep_its_own_request(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    """The transport calls the other app in the task of the request, so both requests have the same context"""

    def convert_units(units: int) -> type[VersionChange]:
        @convert_request_to_next_version_for(_PATH, ["POST"])
        def convert_request(request: RequestInfo):
            request.body["a"] += units

        return version_change(req=convert_request)

    async def call_other_app():
        transport = httpx.ASGITransport(other_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(_PATH, json={"a": 5})
        events.append((response.json(), await current_dependency_solver()))

    @router.post(_PATH, dependencies=[Depends(call_other_app)])
    async def post(item: _Unrelated):
        return item.a

    other_router = VersionedAPIRouter()

    @other_router.post(_PATH)
    async def post_to_other_app(other_item: _Unrelated):
        return other_item.a

    # The middleware of a `Cadwyn` app would run it in another context
    other_app = FastAPI()
    routers = generate_versioned_routers(
        other_router,
        VersionBundle(*versions(convert_units(100))),
        serve_unchanged_routes_natively=True,
        run_dependencies_only_once=True,
    )
    other_app.include_router(routers.endpoints[_OLD])
    old, _ = _create_clients(_create_app(router, convert_units(10), flags))

    assert old.post(_PATH, json={"a": 1}).json() == 11
    assert events == [(105, "fastapi"), (105, "cadwyn")]


@pytest.mark.parametrize(
    "flags",
    [{}, {"serve_unchanged_routes_natively": True}, {"run_dependencies_only_once": True}],
    ids=["no flags", "native", "single run"],
)
@pytest.mark.parametrize("passes_its_scope", [False, True])
def test__settings__with_endpoint_that_calls_app_with_two_runs__should_tell_dependencies_of_that_app_about_both(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, passes_its_scope: bool
):
    async def dependency(solver: Annotated[str, Depends(current_dependency_solver)]):
        events.append((solver, await current_dependency_solver()))

    @router.get(_PATH)
    async def get(request: Request):
        async def call_other_app(scope: Any, receive: Any, send: Any) -> None:
            passed_on = {**request.scope, "path": scope["path"]} if passes_its_scope else scope
            await other_app(passed_on, receive, send)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(call_other_app), base_url="http://test") as client:
            return [(await client.get(path)).json() for path in (_PATH, "/without_versions")]

    other_router = VersionedAPIRouter()

    @other_router.get(_PATH, dependencies=[Depends(dependency)])
    async def get_from_other_app():
        return "other"

    # A `Cadwyn` app would forget what the endpoint of the other app has set
    other_app = FastAPI()
    routers = generate_versioned_routers(
        other_router,
        VersionBundle(*versions(_change_nothing())),
        serve_unchanged_routes_natively=True,
        run_dependencies_only_once=False,
    )
    other_app.include_router(routers.endpoints[_OLD])

    @other_app.get("/without_versions")
    async def get_without_versions(solver: Annotated[str, Depends(current_dependency_solver)]):
        return solver

    old, _ = _create_clients(_create_app(router, _change_nothing(), flags))

    assert old.get(_PATH).json() == ["other", "fastapi"]
    assert events == [("fastapi", "fastapi"), ("cadwyn", "cadwyn")]


###########################################
# migrate_bodies_of_dependencies_by_schema
###########################################

all_combinations_and_none = pytest.mark.parametrize("flags", [{}, *_FLAG_COMBINATIONS], ids=_get_flags_id)


class _Order(BaseModel):
    amount: int
    note: str = "nothing"


class _Refund(BaseModel):
    reason: str


async def _get_order(order: _Order) -> _Order:
    return order


def _get_order_by_string(order: "_Order") -> "Decimal":
    """Can't be resolved by FastAPI in a partial, because it doesn't find the return type, which isn't imported"""
    return cast("Decimal", order)


async def _get_other_body(reason: Annotated[str, Body()]) -> str:
    return reason


def _rename_amount(*applies_to: Any, **converters: Any) -> type[VersionChange]:
    """Return the change that renames `amount`, whose converter runs for the schemas, or for the path and methods"""

    @convert_request_to_next_version_for(*applies_to)
    def convert_request(request: RequestInfo):
        request.body["amount"] = request.body.pop("qty")

    return version_change(schema(_Order).field("amount").had(name="qty"), req=convert_request, **converters)


def _show(value: Any) -> Any:
    return value.model_dump() if isinstance(value, BaseModel) else value


def _add_routes_that_declare_order(
    annotation: Any, where: str, events: list[Any], *, is_declared_by_endpoint: bool = False
) -> tuple[VersionedAPIRouter, dict[str, Any]]:
    async def first(order: annotation):
        events.append(("first", _show(order)))
        return order

    async def second(order: annotation, value: Annotated[Any, Depends(first)]):
        events.append(("second", _show(order), _show(value)))
        return value

    in_place = {where: [Depends(second), Depends(first)]}
    router = VersionedAPIRouter(dependencies=in_place.get("router"))
    nothing: Any = Annotated[None, Depends(lambda: None)]
    value_annotation: Any = Annotated[Any, Depends(second)] if where == "endpoint" else nothing
    order_annotation: Any = annotation if is_declared_by_endpoint else nothing

    async def endpoint(value: value_annotation, order: order_annotation) -> str:
        events.append(("endpoint", _show(value)))
        return "ok"

    router.post(_PATH, dependencies=in_place.get("route"))(endpoint)
    return router, {"dependencies": in_place.get("app")}


class _OrderWithDetails(BaseModel):
    amount: int
    note: str = "nothing"
    full_name: str = Field(default="nobody", alias="fullName")


class _NamedOrder(BaseModel):
    full_name: str = Field(alias="fullName")


_OrderWithDetailsAlias = TypeAliasType("_OrderWithDetailsAlias", _OrderWithDetails)


@all_combinations_and_none
@pytest.mark.parametrize("applies_to", [(_OrderWithDetails,), (_PATH, ["POST"])], ids=["schema", "path"])
@pytest.mark.parametrize("where", ["endpoint", "route", "router"])
@pytest.mark.parametrize(
    ("annotation", "kind"),
    [
        pytest.param(_OrderWithDetails, "json", id="model"),
        pytest.param(Annotated[_OrderWithDetails, Body()], "json", id="body"),
        pytest.param(Annotated[_OrderWithDetails, Form()], "data", id="form"),
        pytest.param(Annotated[Optional[_OrderWithDetails], Body()], "json", id="nullable"),
        pytest.param(Annotated[Union[_OrderWithDetails, _Refund, None], Body()], "json", id="union"),
        pytest.param(_OrderWithDetailsAlias, "json", id="alias"),
    ],
)
def test__bodies_of_dependencies__with_setting__migrations_should_get_the_same_body_as_from_the_endpoint(
    flags: _Flags, events: list[Any], annotation: Any, kind: str, where: str, applies_to: Any
):
    @convert_request_to_next_version_for(*applies_to)
    def convert_request(request: RequestInfo):
        events.append(("converter", dict(request.body)))
        if "qty" in request.body:
            request.body["amount"] = request.body.pop("qty")

    results: list[Any] = []
    for is_declared_by_endpoint in (False, True):
        events.clear()
        change = version_change(schema(_OrderWithDetails).field("amount").had(name="qty"), req=convert_request)
        router, _ = _add_routes_that_declare_order(
            annotation, where, events, is_declared_by_endpoint=is_declared_by_endpoint
        )
        app = _create_app(router, change, {**flags, _BY_SCHEMA: not is_declared_by_endpoint})
        for client, body in itertools.product(
            _create_clients(app),
            (
                {"qty": "5"},
                {"qty": "6", "fullName": "f", "unknown": "u"},
                {"amount": "5"},
                {"qty": "wrong"},
                {"reason": "broken"},
            ),
        ):
            request: Any = {kind: body}
            response = client.post(_PATH, **request)
            # The param of the endpoint has the same errors once more
            errors = {repr(error) for error in response.json()["detail"]} if response.status_code == 422 else None
            events.append((response.status_code, errors))
        results.append(events.copy())

    assert results[0] == results[1]
    assert ("first", {"amount": 6, "note": "nothing", "full_name": "f"}) in results[0]
    assert ("converter", {"qty": 6, "fullName": "f"}) in results[0]


@all_combinations_and_none
@pytest.mark.parametrize("applies_to", [(_Order,), (_PATH, ["POST"])], ids=["schema", "path"])
@pytest.mark.parametrize("content", [b"", b"null", b'{"amount": "5"}'])
@pytest.mark.parametrize("annotation", [_Order, Optional[_Order], Union[_Order, _Refund, None]])
def test__bodies_of_dependencies__with_default__migrations_should_get_the_same_body_as_from_the_endpoint(
    flags: _Flags, events: list[Any], annotation: Any, content: bytes, applies_to: Any
):
    async def get_body(body: annotation = None):
        events.append(("dependency", _show(body)))

    async def post_with_body(body: annotation = None):
        return "ok"

    async def post():
        return "ok"

    @convert_request_to_next_version_for(*applies_to)
    def convert_request(request: RequestInfo):
        events.append(("converter", repr(request.body)))

    results: list[Any] = []
    for function, kwargs in ((post, {_BY_SCHEMA: True}), (post_with_body, {})):
        events.clear()
        router = VersionedAPIRouter()
        router.post(_PATH, dependencies=[Depends(get_body)])(function)
        old, _ = _create_clients(_create_app(router, version_change(req=convert_request), {**flags, **kwargs}))
        response = old.post(_PATH, content=content, headers={"content-type": "application/json"})
        results.append((response.status_code, events.copy()))

    assert results[0] == results[1]


@pytest.mark.parametrize("flags", [{}, {"serve_unchanged_routes_natively": True, "run_dependencies_only_once": True}])
@pytest.mark.parametrize("is_form", [False, True])
def test__bodies_of_dependencies__with_converter_by_path__should_only_get_the_validated_body_with_the_setting(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, is_form: bool
):
    annotation: Any = Annotated[_Order, Form()] if is_form else _Order

    async def get_order(order: annotation):
        return order

    @router.post(_PATH)
    async def post(order: Annotated[Any, Depends(get_order)]):
        return order

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        events.append(request.body if request.form is None else dict(request.form))

    request: Any = {"data" if is_form else "json": {"amount": "5", "unknown": "u"}}
    invalid_request: Any = {"data" if is_form else "json": {"amount": "wrong"}}
    responses: list[Any] = []
    for has_setting in (False, True):
        app = _create_app(router, version_change(req=convert_request), {**flags, _BY_SCHEMA: has_setting})
        old, _ = _create_clients(app)
        responses.append([old.post(_PATH, **request).json(), old.post(_PATH, **invalid_request).json()])

    assert events == [{"amount": "5", "unknown": "u"}, {"amount": 5}]
    assert responses[0] == responses[1]
    assert responses[0][0] == {"amount": 5, "note": "nothing"}
    assert [error["loc"] for error in responses[0][1]["detail"]] == [["body", "amount"]]


@pytest.mark.filterwarnings("ignore:Cadwyn can lose fields of the request body")
@pytest.mark.parametrize("flags", _FLAG_COMBINATIONS, ids=_get_flags_id)
@pytest.mark.parametrize(
    ("others", "expected"),
    [
        pytest.param([dict[str, Any]], {"amount": 5}, id="untyped"),
        pytest.param([_Order, dict[str, Any]], {"amount": 5}, id="same model"),
        pytest.param([_OrderWithDetails], {"amount": "5", "fullName": "f", "x": "y"}, id="model with more fields"),
        pytest.param([_NamedOrder], {"amount": "5", "fullName": "f", "x": "y"}, id="other fields"),
    ],
)
def test__bodies_of_dependencies__with_several_dependencies_and_converter_by_path__should_get_all_their_fields(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], others: list[Any], expected: dict[str, Any]
):
    def create_dependency(annotation: Any) -> Any:
        async def get_order(order: annotation):
            return order

        return Depends(get_order)

    @router.post(_PATH, dependencies=[create_dependency(other) for other in [*others, _Order]])
    async def post():
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        events.append(dict(request.body))

    app = _create_app(router, version_change(req=convert_request), {**flags, _BY_SCHEMA: True})
    old, _ = _create_clients(app)

    assert old.post(_PATH, json={"amount": "5", "fullName": "f", "x": "y"}).json() == "ok"
    assert events == [expected]


@all_combinations_and_none
@pytest.mark.parametrize("annotation", [Union[_Order, _Refund], Optional[Union[_Order, _Refund]]])
def test__bodies_of_dependencies__with_union__should_only_get_the_converters_of_their_member(
    router: VersionedAPIRouter, flags: _Flags, annotation: Any
):
    async def get_body(body: Annotated[annotation, Body()]):
        return body

    @router.post(_PATH)
    async def post(body: Annotated[Any, Depends(get_body)]):
        return body

    old, new = _create_clients(_create_app(router, _rename_amount(_Order), {**flags, _BY_SCHEMA: True}))

    assert old.post(_PATH, json={"qty": 5}).json() == {"amount": 5, "note": "nothing"}
    assert old.post(_PATH, json={"reason": "broken"}).json() == {"reason": "broken"}
    assert new.post(_PATH, json={"amount": 5}).json() == {"amount": 5, "note": "nothing"}


@all_combinations_and_none
@pytest.mark.parametrize("applies_to", [(_Order,), (_PATH, ["POST"])], ids=["schema", "path"])
def test__bodies_of_dependencies__with_omitted_optional_body__converter_should_get_none_like_by_path(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], applies_to: Any
):
    async def get_order(order: _Order = None):  # ty: ignore[invalid-parameter-default]
        events.append(order)

    @router.post(_PATH, dependencies=[Depends(get_order)])
    async def post():
        return "ok"

    @convert_request_to_next_version_for(*applies_to)
    def convert_request(request: RequestInfo):
        events.append(("converter", request.body))

    app = _create_app(router, version_change(req=convert_request), {**flags, _BY_SCHEMA: applies_to == (_Order,)})
    old, _ = _create_clients(app)

    assert old.post(_PATH).json() == "ok"
    assert ("converter", None) in events
    assert events[-1] is None


@all_combinations_and_none
@pytest.mark.parametrize("is_declared_by_endpoint", [False, True])
@pytest.mark.parametrize("annotation", [_Order, Union[_Order, _Refund], Union[_Order, _Refund, None]])
def test__bodies_of_dependencies__with_omitted_body_that_a_converter_makes__should_be_converted_like_from_the_endpoint(
    router: VersionedAPIRouter, flags: _Flags, annotation: Any, events: list[Any], *, is_declared_by_endpoint: bool
):
    """Only the body of the request decides which member of a union it is"""

    async def get_body(body: annotation = None):
        return body

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def make_body(request: RequestInfo):
        request.body = {"amount": 5}

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        events.append(dict(request.body))

    if is_declared_by_endpoint:

        @router.post(_PATH)
        async def post(body: annotation = None):
            return body
    else:

        @router.post(_PATH)
        async def post(body: Annotated[Any, Depends(get_body)]):
            return body

    app = _create_app_with_three_versions(
        router, version_change(req=convert_request), version_change(req=make_body), flags
    )
    old, _ = _create_clients(app)

    assert old.post(_PATH).json() == {"amount": 5, "note": "nothing"}
    assert events == ([{"amount": 5}] if annotation is _Order else [])


@all_combinations_and_none
@pytest.mark.parametrize("kwargs", [{}, {_BY_SCHEMA: True}])
def test__bodies_of_dependencies__with_untyped_param_of_endpoint__should_be_converted(
    router: VersionedAPIRouter, flags: _Flags, kwargs: dict[str, bool]
):
    @router.post(_PATH, dependencies=[Depends(_get_order)])
    async def post(order: dict[str, Any]):
        return order

    @router.post("/direct")
    async def post_directly(order: _Order):
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, _rename_amount(_Order), {**flags, **kwargs}))

    if kwargs:
        assert old.post(_PATH, json={"qty": 5}).json() == {"amount": 5}
    else:
        with pytest.raises(CadwynHeadRequestValidationError):
            old.post(_PATH, json={"qty": 5})


def test__bodies_of_dependencies__with_endpoint_that_declares_a_list__no_request_should_be_valid(
    router: VersionedAPIRouter,
):
    @router.post(_PATH, dependencies=[Depends(_get_order)])
    async def post(order: list[int]):
        raise NotImplementedError

    old, _ = _create_clients(_create_app(router, _rename_amount(_Order), {_BY_SCHEMA: True}))

    assert old.post(_PATH, json={"qty": 5}).status_code == 422
    assert old.post(_PATH, json=[1]).status_code == 422


@all_combinations_and_none
@pytest.mark.parametrize("is_body_in_newer_version", [False, True])
def test__bodies_of_dependencies__with_body_that_only_the_app_declares__should_not_be_converted_by_schema(
    router: VersionedAPIRouter, flags: _Flags, *, is_body_in_newer_version: bool
):
    """Versions don't have their own app dependencies, so clients of all versions have to send the head's body"""
    amounts: list[int] = []
    bodies: list[Any] = []

    async def get_order(order: _Order):
        amounts.append(order.amount)

    # It gives the converter by schema a use
    @router.post("/other")
    async def post_other(order: _Order):
        raise NotImplementedError

    @router.post(_PATH, dependencies=[Depends(_get_order)] if is_body_in_newer_version else [])
    async def post():
        return "ok"

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request_by_path(request: RequestInfo):
        bodies.append(request.body)

    change = version_change(
        schema(_Order).field("amount").had(name="qty"),
        *([endpoint(_PATH, ["POST"]).had(dependencies=[])] if is_body_in_newer_version else []),
        req=convert_request,
        by_path=convert_request_by_path,
    )
    app = _create_app(router, change, {**flags, _BY_SCHEMA: True}, dependencies=[Depends(get_order)])
    # The app's dependency also runs for the route that gives the converter a use
    runs_once = flags.get("run_dependencies_only_once")
    warning = "The dependencies in .* _Order.amount, which is different in 2000-01-01 .*/other"
    with _no_warnings() if runs_once else pytest.warns(UserWarning, match=f"(?s){warning}"):
        old, new = _create_clients(app)

    for client in (old, new):
        amounts.clear()
        assert client.post(_PATH, json={"amount": 5}).json() == "ok"
        assert amounts == [5]
    assert bodies == [{"amount": 5}]
    assert old.post(_PATH, json={"qty": 5}).status_code == 422


@pytest.mark.parametrize(
    ("where", "kwargs", "advice"),
    [
        ("route", {}, "Only dependencies declare .* Pass `migrate_bodies_of_dependencies_by_schema=True`"),
        ("app", {}, r"Only `Cadwyn\(dependencies=\[...\]\)` declares .* there is nothing to convert"),
        ("app", {_BY_SCHEMA: True}, r"Only `Cadwyn\(dependencies=\[...\]\)` declares .* there is nothing to convert"),
    ],
)
def test__converter_by_schema__with_body_that_only_dependencies_declare__error_should_say_why_it_has_no_use(
    events: list[Any], where: str, kwargs: dict[str, bool], advice: str
):
    router, app_kwargs = _add_routes_that_declare_order(_Order, where, events)
    app = _create_app(router, _rename_amount(_Order), kwargs, **app_kwargs)

    with pytest.raises(RouteRequestBySchemaConverterDoesNotApplyToAnythingError, match=advice):
        _create_clients(app)


@pytest.mark.parametrize("kwargs", [{}, {_BY_SCHEMA: True}])
@pytest.mark.parametrize("dependencies", [[], [Depends(_get_order), Depends(_get_other_body)]])
def test__converter_by_schema__with_schema_that_nothing_declares_as_the_whole_body__should_raise_error_without_advice(
    router: VersionedAPIRouter, kwargs: dict[str, bool], dependencies: list[Any]
):
    @router.post(_PATH, dependencies=dependencies)
    async def post():
        raise NotImplementedError

    with pytest.raises(
        RouteRequestBySchemaConverterDoesNotApplyToAnythingError, match=r"converter to non-existing endpoint\(s\)\. $"
    ):
        _create_clients(_create_app(router, _rename_amount(_Order), kwargs))


@all_combinations_and_none
def test__bodies_of_dependencies__with_several_params_in_the_body__should_not_be_converted(
    router: VersionedAPIRouter, flags: _Flags
):
    @router.post(_PATH, dependencies=[Depends(_get_other_body)])
    async def post(order: Annotated[_Order, Depends(_get_order)]):
        raise NotImplementedError

    @router.post("/direct")
    async def post_directly(order: _Order):
        return order.amount

    old, _ = _create_clients(_create_app(router, _rename_amount(_Order), {**flags, _BY_SCHEMA: True}))

    assert old.post("/direct", json={"qty": 5}).json() == 5
    with pytest.raises(CadwynHeadRequestValidationError) as exc_info:
        old.post(_PATH, json={"order": {"qty": 5}, "reason": "r"})
    assert [error["loc"] for error in exc_info.value.errors] == [("body", "order", "amount")]


@pytest.mark.parametrize("flags", [{}, _ALL_FLAGS], ids=_get_flags_id)
def test__bodies_of_dependencies__with_converters_by_path_of_other_changes__should_run_in_the_order_of_versions(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    @router.post(_PATH, dependencies=[Depends(_get_order)])
    async def post():
        return "ok"

    def convert(name: str, *applies_to: Any) -> type[VersionChange]:
        @convert_request_to_next_version_for(*applies_to)
        def convert_request(request: RequestInfo):
            events.append((name, request.body["amount"]))
            request.body["amount"] += 1

        return version_change(req=convert_request)

    by_path = _PATH, ["POST"]
    bundle = VersionBundle(
        Version("2002-01-01", convert("path 2002", *by_path), convert("schema 2002", _Order), convert("last", _Order)),
        Version(_NEW, convert("schema 2001", _Order), convert("path 2001", *by_path)),
        Version(_OLD),
    )
    app = Cadwyn(
        versions=bundle,
        serve_unchanged_routes_natively=flags.get("serve_unchanged_routes_natively", False),
        run_dependencies_only_once=flags.get("run_dependencies_only_once", False),
        migrate_bodies_of_dependencies_by_schema=True,
    )
    app.generate_and_include_versioned_routers(router)
    old, new = _create_clients(app)

    assert old.post(_PATH, json={"amount": 1}).json() == "ok"
    assert events == [("schema 2001", 1), ("path 2001", 2), ("path 2002", 3), ("schema 2002", 4), ("last", 5)]
    events.clear()
    assert new.post(_PATH, json={"amount": 1}).json() == "ok"
    assert events == [("path 2002", 1), ("schema 2002", 2), ("last", 3)]


def test__bodies_of_dependencies__with_converter_by_path_in_the_same_change__should_raise_error(
    router: VersionedAPIRouter,
):
    @router.post(_PATH, dependencies=[Depends(_get_order)])
    async def post():
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_by_path(request: RequestInfo):
        raise NotImplementedError

    app = _create_app(router, _rename_amount(_Order, by_path=convert_by_path), {_BY_SCHEMA: True})

    with pytest.raises(
        CadwynStructureError,
        match=r"POST.* /test in version 2000-01-01: MyVersionChange migrates the request twice: by path, and by the "
        r"schema _Order",
    ):
        _create_clients(app)


def test__bodies_of_dependencies__with_union_without_migrations__should_only_get_the_converters_by_path(
    router: VersionedAPIRouter,
):
    async def get_body(body: Union[_Refund, _Item]):
        return body

    @router.post(_PATH)
    async def post(body: Annotated[Any, Depends(get_body)]):
        return body

    @router.post("/direct")
    async def post_directly(order: _Order):
        raise NotImplementedError

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_by_path(request: RequestInfo):
        request.body["reason"] += "!"

    change = _rename_amount(_Order, by_path=convert_by_path)
    old, _ = _create_clients(_create_app(router, change, {_BY_SCHEMA: True}))

    assert old.post(_PATH, json={"reason": "broken"}).json() == {"reason": "broken!"}


def test__bodies_of_dependencies__with_body_that_newer_versions_embed__should_be_converted(
    router: VersionedAPIRouter, events: list[Any]
):
    async def get_other(other: dict[str, Any]):
        events.append(other)

    @router.post(_PATH, dependencies=[Depends(get_other)])
    async def post(order: Annotated[_Order, Depends(_get_order)]):
        return order

    @router.post("/direct")
    async def post_directly(order: _Order):
        raise NotImplementedError

    app = _create_app_with_three_versions(
        router,
        _rename_amount(_Order),
        version_change(endpoint(_PATH, ["POST"]).had(dependencies=[])),
        {"run_dependencies_only_once": True},
    )
    old, _ = _create_clients(app)

    assert old.post(_PATH, json={"qty": 5}).json() == {"amount": 5, "note": "nothing"}
    # The request has no keys for the params, so HEAD reads both from the whole body, like the version does
    assert events == [{"amount": 5}]


@pytest.mark.parametrize("has_union", [False, True])
def test__bodies_of_dependencies__with_several_changes__should_only_validate_the_body_once_more(
    router: VersionedAPIRouter, events: list[Any], *, has_union: bool
):
    class Body(BaseModel):
        amount: int

        @field_validator("amount")
        @classmethod
        def validate_amount(cls, value: int) -> int:
            events.append("validator")
            return value

    annotation: Any = Union[Body, _Refund] if has_union else Body

    async def get_body(body: annotation):
        return body

    @router.post(_PATH)
    async def post(body: Annotated[Any, Depends(get_body)]):
        return body

    def increment() -> type[VersionChange]:
        @convert_request_to_next_version_for(Body)
        def convert_request(request: RequestInfo):
            request.body["amount"] += 1

        return version_change(req=convert_request)

    old, _ = _create_clients(_create_app_with_three_versions(router, increment(), increment(), {}))

    assert old.post(_PATH, json={"amount": 5}).json() == {"amount": 7}
    # For the dependency of the request's version, for the converters, and for the dependency of HEAD
    assert events == ["validator"] * 3


@pytest.mark.parametrize("has_other_converter", [False, True])
def test__bodies_of_dependencies__with_different_models_for_the_same_body__should_raise_error(
    router: VersionedAPIRouter, *, has_other_converter: bool
):
    async def get_refund(order: _Refund):
        raise NotImplementedError

    @convert_request_to_next_version_for(_Refund)
    def convert_refund(request: RequestInfo):
        raise NotImplementedError

    @router.post(_PATH, dependencies=[Depends(_get_order), Depends(get_refund)])
    async def post():
        raise NotImplementedError

    change = _rename_amount(_Order, **({"refund": convert_refund} if has_other_converter else {}))
    error = (
        "as _Order and as _Refund, and MyVersionChange has different request converters by schema"
        if has_other_converter
        else "as _Order and as _Refund. Request converters by schema get the data of one of them"
    )
    with pytest.raises(CadwynStructureError, match=f"declare the same body {error}"):
        _create_clients(_create_app(router, change, {_BY_SCHEMA: True}))


@pytest.mark.parametrize("flags", [{}, *_FLAG_COMBINATIONS, {_BY_SCHEMA: True}, {**_ALL_FLAGS, _BY_SCHEMA: True}])
@pytest.mark.parametrize("applies_to", [(_Order,), (_PATH, ["POST"])], ids=["by schema", "by path"])
@pytest.mark.parametrize(
    ("kind_of_body", "request_kwargs"),
    [
        (Body(), {"json": {"reason": "r", "order": {"qty": 5, "note": "n"}}}),
        (Body(alias="wire"), {"json": {"reason": "r", "wire": {"qty": 5, "note": "n"}}}),
        (Form(), {"data": {"reason": "r", "qty": "5", "note": "n"}}),
    ],
    ids=["json", "alias", "form"],
)
def test__settings__with_body_that_only_the_app_embeds__converters_should_only_get_the_one_of_the_endpoint(
    flags: _Flags, applies_to: Any, kind_of_body: Any, request_kwargs: dict[str, Any], events: list[Any]
):
    reason_kind: Any = Form() if isinstance(kind_of_body, type(Form())) else Body()

    async def get_reason(reason: Annotated[str, reason_kind]):
        events.append(reason)

    async def get_order(order: Annotated[_Order, kind_of_body]):
        events.append(_show(order))

    router = VersionedAPIRouter()

    @router.post(_PATH, dependencies=[Depends(get_order)])
    async def post(order: Annotated[_Order, kind_of_body]):
        return _show(order)

    app = _create_app(router, _rename_amount(*applies_to), flags, dependencies=[Depends(get_reason)])
    old_client, _ = _create_clients(app)

    response = old_client.post(_PATH, **request_kwargs)
    order = {"amount": 5, "note": "n"}
    assert (response.status_code, response.json()) == (200, order)
    # In the first of two runs, dependencies get the order of the version
    assert events[-1] == order
    assert events.count("r") == 1


@pytest.mark.parametrize("flags", [{}, *_FLAG_COMBINATIONS, {_BY_SCHEMA: True}, {**_ALL_FLAGS, _BY_SCHEMA: True}])
@pytest.mark.parametrize("request_kwargs", [{}, {"json": {"reason": "r"}}], ids=["no body", "only the other one"])
def test__settings__with_omitted_body_that_only_the_app_embeds__converter_should_be_able_to_make_it(
    router: VersionedAPIRouter, flags: _Flags, request_kwargs: dict[str, Any]
):
    async def get_reason(reason: Annotated[str, Body()] = "none"): ...

    @router.post(_PATH)
    async def post(order: Optional[_Order] = None):
        return order

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        assert request.body is None
        if request.headers.get("x-make"):
            request.body = {"amount": 5}

    app = _create_app(router, version_change(req=convert_request), flags, dependencies=[Depends(get_reason)])
    old_client, _ = _create_clients(app)

    assert old_client.post(_PATH, **request_kwargs).json() is None
    made = old_client.post(_PATH, headers={"x-make": "1"}, **request_kwargs)
    assert (made.status_code, made.json()) == (200, {"amount": 5, "note": "nothing"})


@pytest.mark.parametrize("flags", [{}, *_FLAG_COMBINATIONS, {_BY_SCHEMA: True}, {**_ALL_FLAGS, _BY_SCHEMA: True}])
@pytest.mark.parametrize("has_own_body", [False, True])
def test__settings__with_body_that_only_the_latest_version_reads_next_to_one_of_the_app__converter_should_add_it(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any], *, has_own_body: bool
):
    async def get_reason(reason: dict[str, int]): ...

    async def get_order(order: dict[str, int]):
        events.append(order)

    if has_own_body:

        @router.post(_PATH, dependencies=[Depends(get_order)])
        async def post_payload(payload: dict[str, int]):
            return payload

    else:

        @router.post(_PATH, dependencies=[Depends(get_order)])
        async def post(): ...

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        if request.headers.get("x-skip") is None:
            # Without a body of its own, the route of the version leaves the whole body to the app
            request.body = {**(request.body if has_own_body else {"reason": {"r": 1}}), "order": {"qty": 5}}

    change = version_change(endpoint(_PATH, ["POST"]).had(dependencies=[]), req=convert_request)
    old_client, _ = _create_clients(_create_app(router, change, flags, dependencies=[Depends(get_reason)]))
    json = {"reason": {"r": 1}, "payload": {"p": 1}} if has_own_body else {"r": 1}

    response = old_client.post(_PATH, json=json)
    assert (response.status_code, response.json()) == (200, {"p": 1} if has_own_body else None)
    assert events == [{"qty": 5}]
    # The dependency must not get the body of another param instead
    with pytest.raises(CadwynHeadRequestValidationError):
        old_client.post(_PATH, json=json, headers={"x-skip": "1"})


def _create_app_with_three_versions(
    router: VersionedAPIRouter, newest: type[VersionChange], older: type[VersionChange], flags: _Flags
) -> Cadwyn:
    app = Cadwyn(
        versions=VersionBundle(*versions(older, newest)),
        serve_unchanged_routes_natively=flags.get("serve_unchanged_routes_natively", False),
        run_dependencies_only_once=flags.get("run_dependencies_only_once", False),
        migrate_bodies_of_dependencies_by_schema=True,
    )
    app.generate_and_include_versioned_routers(router)
    return app


@all_combinations_and_none
def test__bodies_of_dependencies__with_dependency_that_only_older_versions_have__should_be_converted(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def get_order(order: _Order):
        events.append(order.model_dump())

    @router.post(_PATH)
    async def post():
        return "ok"

    add_dependency = endpoint(_PATH, ["POST"]).had(dependencies=[Depends(get_order)])

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        request.body["amount"] = request.body.pop("qty")

    change = version_change(schema(_Order).field("amount").had(name="qty"), add_dependency, req=convert_request)
    old, new = _create_clients(_create_app(router, change, {**flags, _BY_SCHEMA: True}))

    assert old.post(_PATH, json={"qty": 5}).json() == "ok"
    ran_once = flags.get("run_dependencies_only_once", False)
    assert events == [{"note": "nothing", "amount": 5} if ran_once else {"note": "nothing", "qty": 5}]
    assert new.post(_PATH).json() == "ok"


@all_combinations_and_none
@pytest.mark.parametrize("makes_body", [False, True])
@pytest.mark.parametrize("annotation", [_Order, Optional[_Order]])
def test__bodies_of_dependencies__with_dependency_that_older_version_lacks__should_only_convert_the_body_of_a_converter(
    router: VersionedAPIRouter, flags: _Flags, annotation: Any, *, makes_body: bool
):
    async def get_order(order: annotation = None):
        return order

    @router.post(_PATH, dependencies=[Depends(get_order)])
    async def post(request: Request):
        return "ok"

    @router.post("/direct")
    async def post_directly(order: _Order):
        raise NotImplementedError

    seen: list[Any] = []

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def make_body(request: RequestInfo):
        seen.append(request.body)
        if makes_body:
            request.body = {"qty": 5}

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        seen.append(dict(request.body))
        request.body["amount"] = request.body.pop("qty")

    old, _ = _create_clients(
        _create_app_with_three_versions(
            router,
            version_change(schema(_Order).field("amount").had(name="qty"), req=convert_request),
            version_change(endpoint(_PATH, ["POST"]).had(dependencies=[]), req=make_body),
            flags,
        )
    )

    assert old.post(_PATH).json() == "ok"
    assert seen == ([None, {"qty": 5}] if makes_body else [None])


@all_combinations_and_none
def test__bodies_of_dependencies__with_union_that_a_converter_makes__should_get_the_converters_of_its_member(
    router: VersionedAPIRouter, flags: _Flags
):
    bodies: list[Any] = []

    async def get_body(order: Union[_Order, _Refund]):
        bodies.append(_show(order))

    @router.post(_PATH, dependencies=[Depends(get_body)])
    async def post():
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def make_body(request: RequestInfo):
        request.body = dict(request.query_params)

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        request.body["amount"] = request.body.pop("qty")

    app = _create_app_with_three_versions(
        router,
        version_change(schema(_Order).field("amount").had(name="qty"), req=convert_request),
        version_change(endpoint(_PATH, ["POST"]).had(dependencies=[]), req=make_body),
        flags,
    )
    old, _ = _create_clients(app)

    assert old.post(_PATH, params={"qty": 5}).json() == "ok"
    assert old.post(_PATH, params={"reason": "broken"}).json() == "ok"
    assert bodies == [{"amount": 5, "note": "nothing"}, {"reason": "broken"}]
    with pytest.raises(CadwynError, match="can't tell which member of"):
        old.post(_PATH, params={"unknown": 5})


@pytest.mark.parametrize("flags", [{}, {"run_dependencies_only_once": True}], ids=_get_flags_id)
def test__bodies_of_dependencies__with_overrides_that_need_no_body__should_only_convert_the_bodies_that_requests_have(
    router: VersionedAPIRouter, flags: _Flags
):
    async def get_body(body: Union[_Order, _Refund]):
        raise NotImplementedError

    @router.post(_PATH)
    async def post(order: Annotated[Any, Depends(_get_order)]):
        return order

    @router.post("/union")
    async def post_union(body: Annotated[Any, Depends(get_body)]):
        return body

    app = _create_app(router, _rename_amount(_Order), {**flags, _BY_SCHEMA: True})
    app.dependency_overrides = {_get_order: lambda: "override", get_body: lambda: "override"}
    old, _ = _create_clients(app)

    assert old.post(_PATH).json() == "override"
    assert old.post(_PATH, json={"qty": 5}).json() == "override"
    assert old.post("/union", json={"qty": "wrong"}).json() == "override"


@all_combinations_and_none
def test__bodies_of_dependencies__with_override_that_accepts_other_bodies__converter_by_path_should_get_them(
    router: VersionedAPIRouter, flags: _Flags, events: list[Any]
):
    async def get_any_body(order: dict[str, Any]):
        return order

    @router.post(_PATH)
    async def post(order: Annotated[Any, Depends(_get_order)]):
        return order

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        events.append(dict(request.body))

    app = _create_app(router, version_change(req=convert_request), {**flags, _BY_SCHEMA: True})
    app.dependency_overrides = {_get_order: get_any_body}
    old, _ = _create_clients(app)

    assert old.post(_PATH, json={"other": "5"}).json() == {"other": "5"}
    assert events == [{"other": "5"}]


def test__bodies_of_dependencies__with_annotation_that_fastapi_cant_resolve__should_be_converted(
    router: VersionedAPIRouter, events: list[Any]
):
    @router.post(_PATH, dependencies=[Depends(functools.partial(_get_order_by_string))])
    async def post():
        raise NotImplementedError

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        events.append(dict(request.body))

    change = version_change(schema(_Order).field("amount").had(name="qty"), req=convert_request)
    old, _ = _create_clients(_create_app(router, change, {_BY_SCHEMA: True}))

    # FastAPI takes the param of HEAD's dependency for a query param
    with pytest.raises(CadwynHeadRequestValidationError, match="'loc': \\('query', 'order'\\)"):
        old.post(_PATH, json={"qty": 5})
    assert events == [{"qty": 5}]


def test__bodies_of_dependencies__with_generated_routers__should_be_converted(router: VersionedAPIRouter):
    @router.post(_PATH)
    async def post(order: Annotated[_Order, Depends(_get_order)]):
        return order.amount

    router.mount("/mounted", FastAPI())

    routers = generate_versioned_routers(
        router, VersionBundle(*versions(_rename_amount(_Order))), migrate_bodies_of_dependencies_by_schema=True
    )
    app = FastAPI()
    app.include_router(routers.endpoints[_OLD], prefix="/old", dependencies=[Depends(_get_order)])

    assert TestClient(app).post(f"/old{_PATH}", json={"qty": 5, "amount": 1}).json() == 5


class _DetailedOrder(_Order):
    detail: str = "none"


class _OrderId(BaseModel):
    """Has nothing to do with `_Order`, but reads the same key"""

    order_amount: int = Field(alias="amount")


class _OrderLine(BaseModel):
    order: _Order
    lines: "list[_OrderLine]" = []


class _DetailedOrderLine(BaseModel):
    order: _DetailedOrder
    lines: "list[_DetailedOrderLine]" = []


_DETAILED = {"amount": 5, "detail": "d"}
settings_that_keep_fields = pytest.mark.parametrize(
    "flags",
    [{"run_dependencies_only_once": True}, {_BY_SCHEMA: True}, {"run_dependencies_only_once": True, _BY_SCHEMA: True}],
    ids=["once", "bodies", "both"],
)


async def _get_order_from_body(body: _Order):
    raise NotImplementedError


def _add_route_with_two_readers(
    router: VersionedAPIRouter, type_of_endpoint: Any, type_of_dependency: Any
) -> Callable[..., Any]:
    def show(value: Any) -> Any:
        return jsonable_encoder(value, by_alias=True, exclude_unset=True)

    async def get_body(body: type_of_dependency):
        return body

    @router.post(_PATH)
    async def post(body: type_of_endpoint, other: Annotated[Any, Depends(get_body)]) -> Any:
        return [show(body), show(other)]

    return get_body


@settings_that_keep_fields
@pytest.mark.parametrize("is_wide_in_endpoint", [False, True])
@pytest.mark.parametrize(
    ("narrow", "wide", "body", "narrow_body"),
    [
        pytest.param(_Order, _DetailedOrder, _DETAILED, {"amount": 5}, id="subclass"),
        pytest.param(_OrderId, Optional[_DetailedOrder], _DETAILED, {"amount": 5}, id="other model"),
        pytest.param(
            _OrderLine,
            _DetailedOrderLine,
            {"order": _DETAILED, "lines": [{"order": _DETAILED}]},
            {"order": {"amount": 5}, "lines": [{"order": {"amount": 5}}]},
            id="nested",
        ),
    ],
)
def test__body_with_several_models__with_one_that_has_all_fields__endpoint_should_decide_what_others_get(
    router: VersionedAPIRouter,
    flags: _Flags,
    narrow: Any,
    wide: Any,
    body: Any,
    narrow_body: Any,
    *,
    is_wide_in_endpoint: bool,
):
    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        assert dict(request.body) == (body if is_wide_in_endpoint else narrow_body)

    _add_route_with_two_readers(router, *([wide, narrow] if is_wide_in_endpoint else [narrow, wide]))
    app = _create_app(router, version_change(req=convert_request), flags)

    if is_wide_in_endpoint:
        for client in _create_clients(app):
            assert client.post(_PATH, json=body).json() == [body, narrow_body]
    elif "run_dependencies_only_once" in flags:
        with pytest.raises(CadwynStructureError, match=r"lose these fields\. Declare a type that has all of them"):
            _create_clients(app)
    else:
        with pytest.warns(UserWarning, match="Cadwyn loses fields"):
            clients = _create_clients(app)
        for client in clients:
            assert client.post(_PATH, json=body).json() == [narrow_body, narrow_body]


class _StrictOrder(_Order):
    model_config = ConfigDict(extra="forbid")


class _OpenOrder(_Order):
    model_config = ConfigDict(extra="allow")


class _OrderWithTwoKeys(BaseModel):
    total: int = Field(default=0, validation_alias=AliasChoices("amount", "sum"))


class _DetailedOrderWithTwoKeys(_OrderWithTwoKeys):
    detail: str = "none"


class _OrderWithOtherKeyInDumps(BaseModel):
    amount: int = Field(default=0, serialization_alias="total")


class _DetailedOrderWithOtherKeyInDumps(_OrderWithOtherKeyInDumps):
    detail: str = "none"


class _OrderWithoutAmountInDumps(BaseModel):
    amount: int = Field(default=0, exclude=True)


class _DetailedOrderWithoutAmountInDumps(_OrderWithoutAmountInDumps):
    detail: str = "none"


class _DetailWithPath(BaseModel):
    length: int = Field(default=0, validation_alias=AliasPath("detail", "length"))


class _OpenDetail(BaseModel):
    detail: Any = None


class _DetailOfNumbers(BaseModel):
    detail: dict[str, int] = {}


class _OrderOfOneKind(_Order):
    kind: Literal["sale"] = "sale"


class _OrderKind(BaseModel):
    kind: str = "sale"


class _OrderTypedDict(TypedDict):
    amount: int


class _DetailedOrderTypedDict(_OrderTypedDict):
    detail: NotRequired[str]


@with_config(ConfigDict(extra="allow"))
class _OpenOrderTypedDict(_OrderTypedDict):
    note: NotRequired[str]


class _OrderTypedDictWithAlias(TypedDict):
    amount: Annotated[int, Field(alias="amount")]


@dataclasses.dataclass
class _OrderDataclass:
    amount: int


class _OrderWithAlias(BaseModel):
    amount: int = Field(default=0, alias="Amount")


class _OrderWithAliasAndName(_OrderWithAlias):
    model_config = ConfigDict(populate_by_name=True)


class _StrictOrderWithAliasAndName(_OrderWithAliasAndName):
    model_config = ConfigDict(extra="forbid")


class _OrderWithTwoKeysAndName(BaseModel):
    amount: int = Field(default=0, validation_alias=AliasChoices("sum", "amount"))


class _OrderWithIds(BaseModel):
    ids: list[int] = []


class _OrderWithUniqueIds(BaseModel):
    ids: set[int] = set()


class _OrderWithDefaultOfSeven(BaseModel):
    amount: int = 7


class _StrictOrderWithTax(BaseModel, extra="forbid"):
    amount: int
    tax: int


class _OrderWithIntegerExtra(BaseModel, extra="allow"):
    __pydantic_extra__: dict[str, int]  # ty: ignore[incompatible-mutable-override]
    amount: int


class _OpenOrderWithTypedExtra(BaseModel, extra="allow"):
    __pydantic_extra__: dict[str, _OrderWithOtherKeyInDumps]  # ty: ignore[incompatible-mutable-override]


class _OrderOfOrders(BaseModel):
    order: _Order


class _OrderWithTotalAsAmount(BaseModel, extra="forbid"):
    total: int = Field(default=0, alias="Total", serialization_alias="amount")


class _OrderWithTwoAmounts(BaseModel):
    amount: int = 0
    sum: int = 0


class _OrderWithTwoFieldsOfOneKey(BaseModel):
    amount: int = 0
    total: int = Field(default=0, serialization_alias="amount")


@with_config(ConfigDict(alias_generator=str.upper))
class _OrderTypedDictWithGeneratedAlias(TypedDict):
    amount: int


_OrderNewType = NewType("_OrderNewType", _Order)


class _StringEnum(StrEnum):
    A = "a"


class _PlainEnum(Enum):
    A = "a"


class _OtherPlainEnum(Enum):
    A = "a"


def _create_model_of_value(type_: Any) -> type[BaseModel]:
    return create_model("_Value", value=(type_, ...))


_LOSES, _CAN_LOSE = "Cadwyn loses fields", "Cadwyn can lose fields"


def test__keeps_everything_of__recursive_union__should_distinguish_reading_dumps_from_reading_objects():
    class Amount(BaseModel):
        value: int = Field(alias="amount")

    class Order(BaseModel):
        amount: int

    class Batch(BaseModel):
        child: Union[Amount, list["Batch"]]

    class Orders(BaseModel):
        child: Union[Order, list["Orders"]]

    # A dump has "amount", but an object inside a list has only the attribute "value".
    # On the second visit to the same union the comparison must remember which one the reader gets.
    assert keeps_everything_of(Amount, Order) is True
    assert keeps_everything_of(Union[Amount, list[Batch]], Union[Order, list[Orders]]) is None


@pytest.mark.parametrize(
    ("type_of_endpoint", "type_of_dependency", "body", "warning"),
    [
        pytest.param(_Order, _DetailedOrder, _DETAILED, _LOSES, id="subclass"),
        pytest.param(_DetailedOrder, _Order, _DETAILED, None, id="base"),
        pytest.param(_Order, Annotated[Optional[_OrderNewType], Body()], _DETAILED, None, id="same model"),
        pytest.param(list[_Order], list[_DetailedOrder], [_DETAILED], _LOSES, id="list"),
        pytest.param(list[_DetailedOrder], list[_Order], [_DETAILED], None, id="list of subclass"),
        pytest.param(list[_Order], list[_Order], [_DETAILED], None, id="same list"),
        pytest.param(list[_OrderId], list[_Order], [_DETAILED], _LOSES, id="list with alias"),
        pytest.param(dict[str, _Order], dict[str, _DetailedOrder], {"a": _DETAILED}, _LOSES, id="dict"),
        pytest.param(RootModel[_Order], _DetailedOrder, _DETAILED, _LOSES, id="root model"),
        pytest.param(_DetailedOrder, RootModel[_Order], _DETAILED, None, id="root model in dependency"),
        pytest.param(list[RootModel[_DetailedOrder]], list[_Order], [_DETAILED], _CAN_LOSE, id="list of roots"),
        pytest.param(Union[_Order, _Refund], Union[_Refund, _Order], _DETAILED, None, id="same union"),
        pytest.param(Union[_Order, _DetailedOrder], _DetailedOrder, _DETAILED, _CAN_LOSE, id="union"),
        pytest.param(_Order, Union[_Order, _Refund], _DETAILED, _CAN_LOSE, id="union in dependency"),
        pytest.param(
            _create_model_of_value(UUID),
            _create_model_of_value(str),
            {"value": "00000000-0000-0000-0000-000000000001"},
            _CAN_LOSE,
            id="uuid as string",
        ),
        pytest.param(
            _create_model_of_value(UUID | None),
            _create_model_of_value(str | None),
            {"value": "00000000-0000-0000-0000-000000000001"},
            _CAN_LOSE,
            id="optional uuid as string",
        ),
        pytest.param(
            _create_model_of_value(UUID),
            _create_model_of_value(str | None),
            {"value": "00000000-0000-0000-0000-000000000001"},
            _CAN_LOSE,
            id="uuid as optional string",
        ),
        pytest.param(
            _create_model_of_value(UUID | None),
            _create_model_of_value(str),
            {"value": "00000000-0000-0000-0000-000000000001"},
            _CAN_LOSE,
            id="optional uuid as string-required",
        ),
        pytest.param(
            _create_model_of_value(UUID),
            _create_model_of_value(str | int),
            {"value": "00000000-0000-0000-0000-000000000001"},
            _CAN_LOSE,
            id="uuid as string or int",
        ),
        pytest.param(
            _create_model_of_value(UUID),
            _create_model_of_value(str | UUID),
            {"value": "00000000-0000-0000-0000-000000000001"},
            None,
            id="uuid as string or uuid",
        ),
        pytest.param(
            _create_model_of_value(list[int]),
            _create_model_of_value(list[str | None]),
            {"value": ["5"]},
            _CAN_LOSE,
            id="ints as optional strings",
        ),
        pytest.param(
            _create_model_of_value(dict[UUID, int]),
            _create_model_of_value(dict[str, int]),
            {"value": {"00000000-0000-0000-0000-000000000001": 1}},
            _CAN_LOSE,
            id="keys as strings",
        ),
        pytest.param(
            _create_model_of_value(dict[UUID, int]),
            _create_model_of_value(dict),
            {"value": {"00000000-0000-0000-0000-000000000001": 1}},
            None,
            id="keys as anything",
        ),
        pytest.param(
            _create_model_of_value(_PlainEnum),
            _create_model_of_value(_StringEnum),
            {"value": "a"},
            None,
            id="enum as string enum",
        ),
        pytest.param(
            _create_model_of_value(_PlainEnum),
            _create_model_of_value(_OtherPlainEnum),
            {"value": "a"},
            _CAN_LOSE,
            id="enum as other enum",
        ),
        pytest.param(
            _create_model_of_value(decimal.Decimal),
            _create_model_of_value(int | str),
            {"value": "5"},
            _CAN_LOSE,
            id="decimal as int or string",
        ),
        pytest.param(
            _create_model_of_value(int | str),
            _create_model_of_value(str),
            {"value": "5"},
            None,
            id="int or string as string",
        ),
        pytest.param(
            _create_model_of_value(str),
            _create_model_of_value(UUID),
            {"value": "00000000-0000-0000-0000-000000000001"},
            None,
            id="string as uuid",
        ),
        pytest.param(_create_model_of_value(int), _create_model_of_value(float), {"value": 5}, None, id="int as float"),
        pytest.param(
            _create_model_of_value(int), _create_model_of_value(str), {"value": "5"}, _CAN_LOSE, id="int as string"
        ),
        pytest.param(
            _create_model_of_value(int),
            _create_model_of_value(Literal["5"]),
            {"value": "5"},
            _CAN_LOSE,
            id="int as literal string",
        ),
        pytest.param(
            _create_model_of_value(int), _create_model_of_value(Literal[5]), {"value": 5}, None, id="int as literal"
        ),
        pytest.param(
            _create_model_of_value(EmailStr),
            _create_model_of_value(str),
            {"value": "a@example.com"},
            None,
            id="email as string",
        ),
        pytest.param(
            _create_model_of_value(_StringEnum),
            _create_model_of_value(Literal["a"]),
            {"value": "a"},
            None,
            id="string enum as literal",
        ),
        pytest.param(
            _create_model_of_value(_PlainEnum),
            _create_model_of_value(Literal["a"]),
            {"value": "a"},
            _CAN_LOSE,
            id="enum as literal",
        ),
        pytest.param(
            _create_model_of_value(_PlainEnum), _create_model_of_value(str), {"value": "a"}, None, id="enum as string"
        ),
        pytest.param(
            _create_model_of_value(Literal["a"]),
            _create_model_of_value(_PlainEnum),
            {"value": "a"},
            None,
            id="literal as enum",
        ),
        pytest.param(
            _create_model_of_value(datetime),
            _create_model_of_value(date),
            {"value": "2027-01-01T00:00:00"},
            None,
            id="datetime as date",
        ),
        pytest.param(
            _create_model_of_value(date),
            _create_model_of_value(datetime),
            {"value": "2027-01-01"},
            None,
            id="date as datetime",
        ),
        pytest.param(_StrictOrder, _DetailedOrder, {"amount": 5}, None, id="strict model"),
        pytest.param(_StrictOrder, dict[str, Any], {"amount": 5}, None, id="strict model and dict"),
        pytest.param(_Order, _OpenOrder, _DETAILED, _CAN_LOSE, id="open model"),
        pytest.param(_OpenOrder, _DetailedOrder, _DETAILED, None, id="open model in endpoint"),
        pytest.param(dict[str, Any], _DetailedOrder, _DETAILED, None, id="dict in endpoint"),
        pytest.param(_Order, dict[str, Any], _DETAILED, _CAN_LOSE, id="dict in dependency"),
        pytest.param(list[_Order], list[Any], [_DETAILED], _CAN_LOSE, id="list of anything"),
        pytest.param(_OrderWithTwoKeys, _DetailedOrderWithTwoKeys, _DETAILED, _LOSES, id="alias choices"),
        pytest.param(_OpenDetail, _DetailWithPath, {"detail": {"length": 2}}, None, id="alias path"),
        pytest.param(
            _OrderWithOtherKeyInDumps,
            _DetailedOrderWithOtherKeyInDumps,
            _DETAILED,
            _LOSES,
            id="serialization alias",
        ),
        pytest.param(
            _DetailedOrderWithoutAmountInDumps,
            _OrderWithoutAmountInDumps,
            _DETAILED,
            _CAN_LOSE,
            id="excluded",
        ),
        pytest.param(_DetailOfNumbers, _DetailWithPath, _DETAILED, _CAN_LOSE, id="alias path of dict"),
        pytest.param(_OrderOfOneKind, _OrderKind, {"amount": 5, "kind": "sale"}, None, id="literal"),
        pytest.param(_Order, _OrderTypedDict, {"amount": 5}, None, id="typed dict"),
        pytest.param(_DetailedOrderTypedDict, _OrderId, _DETAILED, None, id="typed dict in endpoint"),
        pytest.param(_Order, _DetailedOrderTypedDict, _DETAILED, _LOSES, id="typed dict with details"),
        pytest.param(_Order, _OpenOrderTypedDict, {"amount": 5}, _CAN_LOSE, id="open typed dict"),
        pytest.param(_Order, _OrderTypedDictWithAlias, {"amount": 5}, _CAN_LOSE, id="typed dict with alias"),
        pytest.param(_Order, _OrderDataclass, {"amount": 5}, _CAN_LOSE, id="dataclass"),
        pytest.param(_OrderDataclass, _Order, {"amount": 5}, _CAN_LOSE, id="dataclass in endpoint"),
        pytest.param(_StrictOrderWithAliasAndName, _Order, {"amount": 5}, _CAN_LOSE, id="name of field"),
        pytest.param(
            _OrderWithAlias, _OrderWithAliasAndName, {"amount": 5}, _CAN_LOSE, id="name of field in dependency"
        ),
        pytest.param(
            _StrictOrderWithAliasAndName, _OrderWithAliasAndName, {"amount": 5}, None, id="name of both fields"
        ),
        pytest.param(_StrictOrderWithAliasAndName, dict[str, int], {"amount": 5}, _CAN_LOSE, id="name in dict"),
        pytest.param(_OrderWithTwoKeysAndName, _OrderWithTwoKeysAndName, {"sum": 5}, None, id="same two keys"),
        pytest.param(_OrderWithIds, _OrderWithUniqueIds, {"ids": [2, 2, 1]}, None, id="set in dependency"),
        pytest.param(_OrderWithUniqueIds, _OrderWithIds, {"ids": [2, 2, 1]}, _CAN_LOSE, id="set"),
        pytest.param(_OpenOrderWithTypedExtra, _OrderOfOrders, {"order": {"amount": 5}}, _LOSES, id="extra"),
        pytest.param(Counter[str], dict[str, int], {"amount": 5}, None, id="counter"),
        pytest.param(list[_StrictOrder], list[dict[str, int]], [{"amount": 5}], _CAN_LOSE, id="list of dicts"),
        pytest.param(_OrderWithTotalAsAmount, _Order, {"Total": 5}, _CAN_LOSE, id="value of other key"),
        pytest.param(
            _OrderWithTwoFieldsOfOneKey,
            _OrderWithTwoKeysAndName,
            {"amount": 5, "total": 6},
            _CAN_LOSE,
            id="same key in dump",
        ),
        pytest.param(_Order, _OrderTypedDictWithGeneratedAlias, {"AMOUNT": 5}, _CAN_LOSE, id="generated alias"),
        pytest.param(list[_OrderWithTwoAmounts], list[_OrderWithTwoKeys], [{"sum": 5}], _CAN_LOSE, id="two fields"),
    ],
)
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields:UserWarning")
def test__body_with_several_types__with_and_without_loss_of_fields__should_only_warn_if_fields_can_get_lost(
    router: VersionedAPIRouter,
    type_of_endpoint: Any,
    type_of_dependency: Any,
    body: Any,
    warning: Union[str, None],
):
    reads: list[Any] = []

    async def get_body(body: type_of_dependency):
        reads.append(body)

    @router.post(_PATH, dependencies=[Depends(get_body)])
    async def post(body: type_of_endpoint):
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        pass

    for flags in ({}, {"run_dependencies_only_once": True}):
        app = _create_app(router, version_change(req=convert_request), flags)
        if flags and warning == _LOSES:
            with pytest.raises(CadwynStructureError, match="they would lose these fields"):
                _create_clients(app)
            continue
        with _no_warnings() if warning is None else pytest.warns(UserWarning, match=warning) as caught:
            clients = _create_clients(app)
        # Another warning is about the fields that even the endpoint doesn't get
        assert caught is None or sum("declare the body as" in str(warning.message) for warning in caught) == 1
        if warning is None:
            for client in clients:
                reads.clear()
                assert client.post(_PATH, json=body).json() == "ok"
                assert [jsonable_encoder(read) for read in reads] == [
                    jsonable_encoder(TypeAdapter(type_of_dependency).validate_python(body))
                ] * len(reads)


def test__body_with_several_types__with_typed_dicts_that_only_pydantic_can_resolve__should_warn(
    router: VersionedAPIRouter,
):
    class Detail(BaseModel):
        length: int

    class Order(TypedDict):
        detail: "Detail"

    class DetailedOrder(TypedDict):
        detail: "Detail"

    class Body(BaseModel):
        order: Order

    class DetailedBody(BaseModel):
        order: DetailedOrder

    async def get_body(body: DetailedBody):
        raise NotImplementedError

    @router.post(_PATH, dependencies=[Depends(get_body)])
    async def post(body: Body):
        raise NotImplementedError

    with pytest.warns(UserWarning, match=_CAN_LOSE):
        _create_clients(_create_app(router, _change_nothing(), {}))


_READ_BY_OTHER_KEY = Field(default=0, validation_alias="in")
_NOT_DUMPED = Field(default=0, exclude=True)
_NO_CONFIG = ConfigDict()
_CANNOT_ENCODE = "it has a decoded `Json[...]` value, which Cadwyn can't encode again"
_DECODED_TWICE = "Cadwyn decodes the strings in its `Json[...]` value twice, unless a migration encodes them again"


class _JsonWithAlias(BaseModel):
    data: Json[Any] = Field(default=None, validation_alias="in")


def _create_model(name: str = "_Model", config: Union[ConfigDict, None] = None, **fields: Any) -> Any:
    definitions: Any = {key: (int, field) for key, field in fields.items()}
    return create_model(name, __config__=config, **definitions)


def _read_from(*keys: Union[str, AliasPath], dumped_to: Union[str, None] = None, default: int = 0) -> Any:
    return Field(default=default, validation_alias=AliasChoices(*keys), serialization_alias=dumped_to)


@pytest.mark.parametrize(
    ("type_of_endpoint", "type_of_dependency", "body", "value_of_dependency", "wrong_value"),
    [
        pytest.param(
            _create_model(id=_read_from("a", "b", dumped_to="a")),
            _create_model(id=_read_from("b", "a")),
            {"a": 1, "b": 2},
            {"id": 2},
            {"id": 1},
            id="keys in another order",
        ),
        pytest.param(
            _create_model(id=_read_from("c", "a", dumped_to="a"), other=_read_from("b", dumped_to="b")),
            _create_model(id=_read_from("a", "b")),
            {"c": 1, "b": 2},
            {"id": 2},
            {"id": 1},
            id="dumped key of another field",
        ),
        pytest.param(
            _create_model(config=ConfigDict(extra="forbid"), id=_read_from("a", "b", dumped_to="b")),
            _create_model(id=_read_from("a", AliasPath("b", 0))),
            {"a": 5},
            {"id": 5},
            {"id": 0},
            id="part of another key",
        ),
        pytest.param(
            _create_model(
                config=ConfigDict(extra="allow"), id=_read_from("a", dumped_to="a"), n=_read_from("b", dumped_to="b")
            ),
            _create_model(id=_read_from("b", "a")),
            {"a": 1, "n": 5},
            {"id": 1},
            {"id": 0},
            id="extra key with the name of a field",
        ),
        pytest.param(
            list[_StrictOrderWithTax],
            list[_OrderWithIntegerExtra],
            [{"amount": 5, "tax": 1}],
            [{"amount": 5, "tax": 1}],
            [{"amount": 5}],
            id="extra keys of objects",
        ),
        pytest.param(
            list[_OrderWithTwoAmounts],
            list[_OrderWithDefaultOfSeven],
            [{}],
            [{"amount": 7}],
            [{"amount": 0}],
            id="default of objects",
        ),
    ],
)
@pytest.mark.filterwarnings("ignore:Cadwyn can't pass these fields:UserWarning")
def test__body_with_several_types__dependency_gets_another_value_of_the_body__should_warn(
    router: VersionedAPIRouter,
    type_of_endpoint: Any,
    type_of_dependency: Any,
    body: Any,
    value_of_dependency: Any,
    wrong_value: Any,
):
    reads: list[Any] = []

    async def get_body(body: type_of_dependency):
        reads.append(jsonable_encoder(body, by_alias=False))

    @router.post(_PATH, dependencies=[Depends(get_body)])
    async def post(body: type_of_endpoint):
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        pass

    with pytest.warns(UserWarning, match=_CAN_LOSE):
        old_client, _ = _create_clients(
            _create_app(router, version_change(req=convert_request), {"pass_on_fields_with_aliases": True})
        )

    assert old_client.post(_PATH, json=body).json() == "ok"
    assert reads == [value_of_dependency, wrong_value]


def _add_route_with_body(router: VersionedAPIRouter, type_: Any, bodies: list[Any], **route_kwargs: Any) -> None:
    @router.post(_PATH, **route_kwargs)
    async def post(body: type_):
        bodies.append(body)


@contextlib.contextmanager
def _warning_about_lost_fields(
    *lines: str, can_find_more: bool = False, can_encode_more: bool = False
) -> Generator[None]:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield
    [warning] = caught
    first_line, *other_lines = str(warning.message).split("\n")
    assert first_line.startswith(f"Cadwyn can't pass these fields of the request body of ['POST'] {_PATH} on")
    if can_encode_more:
        assert other_lines.pop().startswith("Pass `decode_json_fields_once=True` to `Cadwyn`")
    if can_find_more:
        assert other_lines.pop().startswith("Pass `pass_on_fields_with_aliases=True` to `Cadwyn`")
    assert other_lines == [f"- {line}" for line in lines]


class _Tree(BaseModel):
    a: int = _READ_BY_OTHER_KEY
    child: "Optional[_Tree]" = None


class _Model(BaseModel):
    a: int = _READ_BY_OTHER_KEY


class _ModelInTypedDict(TypedDict):
    model: _Model


_ModelWithAlias: Any = _create_model(a=Field(default=0, alias="in"))
_ModelWithSecondField: Any = _create_model(a=_READ_BY_OTHER_KEY, b=Field(alias="B"))


def _create_typed_dict(field: Any, config: ConfigDict = _NO_CONFIG) -> Any:
    return with_config(config)(TypedDict("_Dict", {"a": Annotated[int, field]}, total=False))


def _create_dataclass(field: Any) -> Any:
    return dataclasses.make_dataclass("_Data", [("a", Annotated[int, field], 0)])


def _create_dataclass_with_validators(field: Any) -> Any:
    class WithValidators:
        @model_validator(mode="before")
        @classmethod
        def validate_input(cls, value: Any) -> Any:
            return value

        @model_validator(mode="after")
        def validate(self) -> Self:
            return self

    fields = [("a", Annotated[int, field], 0)]
    return pydantic.dataclasses.dataclass(dataclasses.make_dataclass("_Data", fields, bases=(WithValidators,)))


def _create_outer_model(type_: Any) -> Any:
    return create_model("_Outer", m=type_)


class _CatWithAlias(BaseModel):
    kind: Literal["cat"]
    a: int = Field(validation_alias="in")


class _TaggedDog(BaseModel):
    kind: Literal["dog"]


_BY_OTHER_KEY = Field(validation_alias="in")
_ANIMAL = Annotated[Union[_CatWithAlias, _TaggedDog], Field(discriminator="kind")]
_CAT = {"kind": "cat", "in": 5}


def _find_values(value: Any) -> Iterator[int]:
    """Find the values of all fields `a`"""
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _find_values(item)
    elif value is not None and not isinstance(value, (int, str)):
        fields = value if isinstance(value, dict) else {**vars(value), **(getattr(value, "model_extra", None) or {})}
        for name, field in fields.items():
            if name == "a":
                yield field
            else:
                yield from _find_values(field)


class _ValidatedTwice:
    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        return core_schema.chain_schema([handler(source), handler(source)])


def _create_model_with_type_field(*, defer_build: bool = False) -> Any:
    config = ConfigDict(defer_build=defer_build)
    inner = create_model("_Inner", __config__=config, a=(int, _BY_OTHER_KEY), type=(int, 0))
    return create_model("_Outer", m=(Optional[inner], Field(None, validation_alias="M")))  # ty: ignore[invalid-type-form]


def _convert_requests() -> type[VersionChange]:
    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo): ...

    return version_change(req=convert_request)


@pytest.mark.parametrize(
    ("type_", "json"),
    [
        pytest.param(_Model, {"in": 5}, id="validation alias"),
        pytest.param(_create_model(a=Field(0, alias="x", validation_alias="in")), {"in": 5}, id="both aliases"),
        pytest.param(_create_model(a=Field(0, serialization_alias="out")), {"a": 5}, id="serialization alias"),
        pytest.param(
            _create_model(a=Field(0, validation_alias=AliasChoices("in", AliasPath("n", 0)))),
            {"n": [5]},
            id="alias choices",
        ),
        pytest.param(_create_model(a=Field(validation_alias=AliasPath("n", "a"))), {"n": {"a": 5}}, id="alias path"),
        pytest.param(
            _create_model(config={"validate_by_alias": False}, a=Field(0, alias="in")), {"a": 5}, id="only by name"
        ),
        pytest.param(_create_model(config={"extra": "forbid"}, a=_READ_BY_OTHER_KEY), {"in": 5}, id="forbids others"),
        pytest.param(_create_model(config={"extra": "allow"}, a=_READ_BY_OTHER_KEY), {"in": 5}, id="allows others"),
        pytest.param(
            _create_model(config={"validate_by_name": True}, a=_READ_BY_OTHER_KEY), {"in": 5}, id="also by name"
        ),
        pytest.param(
            _create_model(
                config={"validate_by_name": True},
                a=_READ_BY_OTHER_KEY,
                b=Field(0, validation_alias="a"),
            ),
            {"in": 5, "a": 1},
            id="also by name, with key of other field",
        ),
        # The dump has the first field under the key that the second one reads
        pytest.param(
            _create_model(
                a=Field(0, validation_alias="in", serialization_alias="b"), b=Field(0, serialization_alias="c")
            ),
            {"in": 5, "b": 1},
            id="key of other field",
        ),
        pytest.param(_Tree, {"in": 5, "child": {"in": 5, "child": {"in": 5}}}, id="recursive model"),
        pytest.param(create_model("_Outer", data=_ModelInTypedDict), {"data": {"model": {"in": 5}}}, id="typed dict"),
        pytest.param(Union[_Refund, Union[_Model, None]], {"in": 5}, id="union"),
        pytest.param(list[_create_model(a=_NOT_DUMPED)], [{"a": 5}], id="list"),  # ty: ignore[invalid-type-form]
        pytest.param(Annotated[dict[str, Optional[_ModelWithAlias]], Body()], {"k": {"in": 5}}, id="dict"),
        pytest.param(list[_Model], [{"in": 5}], id="list with other key"),
        pytest.param(
            list[_create_model(a=Field(alias="b"), b=Field(alias="a"))],  # ty: ignore[invalid-type-form]
            [{"b": 5, "a": 5}],
            id="list with swapped keys",
        ),
        pytest.param(tuple[_ModelWithAlias, ...], [{"in": 5}], id="tuple with alias"),
        pytest.param(tuple[_ModelWithSecondField, ...], [{"in": 5, "B": 1}], id="tuple with required field"),
        pytest.param(Annotated[_Model, Body(alias="wire")], {"in": 5}, id="param with alias"),
        pytest.param(Annotated[_Model, _ValidatedTwice()], {"in": 5}, id="chain of validators"),
        pytest.param(Annotated[_Model, Body(embed=True)], {"body": {"in": 5}}, id="embedded"),
        pytest.param(
            _create_typed_dict(Field(), {"alias_generator": str.upper}), {"A": 5}, id="typed dict with alias generator"
        ),
        pytest.param(list[_create_typed_dict(_BY_OTHER_KEY)], [{"in": 5}], id="list of typed dicts"),  # ty: ignore[invalid-type-form]
        pytest.param(
            _create_outer_model(_create_typed_dict(_BY_OTHER_KEY)), {"m": {"in": 5}}, id="typed dict in model"
        ),
        pytest.param(_create_outer_model(_create_dataclass(_BY_OTHER_KEY)), {"m": {"in": 5}}, id="dataclass in model"),
        pytest.param(
            _create_outer_model(_create_dataclass_with_validators(_BY_OTHER_KEY)),
            {"m": {"in": 5}},
            id="dataclass with validators",
        ),
        pytest.param(
            Annotated[list[_ModelWithAlias], AfterValidator(lambda body: body)], [{"in": 5}], id="list with validator"
        ),
        pytest.param(Union[list[_ModelWithAlias], list[int]], [{"in": 5}], id="union of lists"),
        pytest.param(
            Union[_Model, list[_Model]],
            [{"in": 5}],
            id="union of model and list",
        ),
        pytest.param(
            _create_outer_model(TypeAliasType("_Alias", _Model)),  # ty: ignore[invalid-type-alias-type]
            {"m": {"in": 5}},
            id="type alias",
        ),
        pytest.param(
            _create_outer_model(tuple[Annotated[_Model, Field(title="A")], ...]),
            {"m": [{"in": 5}]},
            id="tuple in model",
        ),
        pytest.param(RootModel[dict[str, _Model]], {"k": {"in": 5}}, id="root model"),
        pytest.param(_ANIMAL, _CAT, id="tagged union"),
        pytest.param(_create_outer_model(list[_ANIMAL]), {"m": [_CAT]}, id="list of tagged unions"),
        pytest.param(Union[_CatWithAlias, _create_model("_Other", c=Field())], _CAT, id="union with other fields"),  # ty: ignore[invalid-type-form]
        pytest.param(Annotated[_Model, Form()], {"in": 5}, id="form"),
        pytest.param(_create_model_with_type_field(), {"M": {"in": 5, "type": 5}}, id="field named type"),
        pytest.param(
            _create_model_with_type_field(defer_build=True), {"M": {"in": 5, "type": 5}}, id="deferred field named type"
        ),
    ],
)
@pytest.mark.parametrize("flags", [{}, {**_ALL_FLAGS, _BY_SCHEMA: True}], ids=["none", "all"])
def test__body__with_field_that_is_dumped_to_another_key__endpoint_should_get_it(
    router: VersionedAPIRouter, type_: Any, json: Any, flags: _Flags
):
    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo): ...

    bodies: list[Any] = []
    _add_route_with_body(router, type_, bodies)
    app = _create_app(router, version_change(req=convert_request), flags)
    with _no_warnings():
        clients = _create_clients(app)
    is_form = any(isinstance(item, FormParam) for item in get_args(type_)[1:])
    for client in clients:
        assert client.post(_PATH, **({"data": json} if is_form else {"json": json})).status_code == 200
    for body in bodies:
        assert set(_find_values(body)) == {5}


@pytest.mark.parametrize("defer_build", [False, True])
def test__body_with_field_named_type__without_passing_on_fields__should_get_default_and_warn(
    router: VersionedAPIRouter, *, defer_build: bool
):
    bodies: list[Any] = []
    _add_route_with_body(router, _create_model_with_type_field(defer_build=defer_build), bodies)
    app = _create_app(router, _convert_requests(), {"pass_on_fields_with_aliases": False})
    with _warning_about_lost_fields(_moved("_Outer.m", "m"), can_find_more=True):
        client, _ = _create_clients(app)
    assert client.post(_PATH, json={"M": {"in": 5, "type": 5}}).status_code == 200
    assert [body.model_dump() for body in bodies] == [{"m": None}]


def _create_outer_model_with_required_field() -> Any:
    return create_model("_Outer", m=_Model, b=(int, Field(validation_alias="B")))


class _OpenModel(BaseModel, extra="allow"):
    a: int = 0


class _OpenModelWithValidator(_OpenModel):
    @model_validator(mode="before")
    @classmethod
    def validate_input(cls, value: Any) -> Any:
        return value


def _moved(field: str, key: str) -> str:
    return f'{field}, because it\'s passed on as "{key}", but not read from there'


_ModelWithSwappedKeys: Any = _create_model(
    a=Field(0, validation_alias="in", serialization_alias="b"), b=Field(0, serialization_alias="c")
)
_ModelWithRequiredField: Any = _create_model(a=_READ_BY_OTHER_KEY, b=Field(validation_alias="B"))


@pytest.mark.parametrize("type_", [tuple[_OpenModel, ...], list[_OpenModel], list[_OpenModelWithValidator]])
@pytest.mark.parametrize("pass_on_fields_with_aliases", [False, True])
def test__body_with_extra_keys_in_models_that_are_passed_on_as_objects__should_warn(
    router: VersionedAPIRouter, type_: Any, *, pass_on_fields_with_aliases: bool
):
    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo): ...

    bodies: list[Any] = []
    _add_route_with_body(router, type_, bodies)
    flags = {"pass_on_fields_with_aliases": pass_on_fields_with_aliases}
    app = _create_app(router, version_change(req=convert_request), flags)
    # Cadwyn passes on what the client has sent
    is_passed_on = type_ == list[_OpenModel]
    line = (
        f"The extra keys of {get_args(type_)[0].__name__}, because the head only gets the attributes of the models "
        "in a body that isn't a model itself"
    )
    with _no_warnings() if is_passed_on else _warning_about_lost_fields(line):
        client, _ = _create_clients(app)
    assert client.post(_PATH, json=[{"extra": 5}]).status_code == 200
    assert bodies[0][0].model_extra == ({"extra": 5} if is_passed_on else {})


@pytest.mark.parametrize(
    ("type_", "json", "lines"),
    [
        pytest.param(_Model, {"in": 5}, [_moved("_Model.a", "a")], id="model"),
        pytest.param(_create_outer_model(_Model), {"m": {"in": 5}}, [_moved("_Model.a", "a")], id="nested model"),
        pytest.param(list[_Model], [{"in": 5}], [_moved("_Model.a", "a")], id="list"),
        pytest.param(tuple[_ModelWithAlias, ...], [{"in": 5}], [_moved("_Model.a", "a")], id="tuple"),
        pytest.param(_Tree, {"in": 5}, [_moved("_Tree.a", "a")], id="recursive model"),
        pytest.param(
            _create_outer_model(_create_typed_dict(_BY_OTHER_KEY)),
            {"m": {"in": 5}},
            [_moved("_Dict.a", "a")],
            id="typed dict in model",
        ),
        pytest.param(
            _create_model(a=Field(0, validation_alias=AliasPath("n", "a")), b=Field(validation_alias="B")),
            {"n": {"a": 5}, "B": 1},
            [_moved("_Model.a", "a")],
            id="alias path next to required field",
        ),
        pytest.param(
            _ModelWithSwappedKeys,
            {"in": 5, "b": 1},
            [_moved("_Model.a", "b"), "_Model.b, because it's read from the key of another field"],
            id="key of other field",
        ),
        pytest.param(
            Union[
                create_model("_Cat", cat=(int, 0)), create_model("_Dog", a=(int, Field(validation_alias="dog")))  # ty: ignore[invalid-type-form]
            ],
            {"dog": 5},
            [_moved("_Dog.a", "a")],
            id="required field in union",
        ),
        pytest.param(
            _create_outer_model(Union[_Refund, _Tree, None]),
            {"m": {"in": 5}},
            [_moved("_Tree.a", "a")],
            id="recursive model in union",
        ),
        pytest.param(
            tuple[_create_model(config={"extra": "forbid"}, a=_READ_BY_OTHER_KEY)],  # ty: ignore[invalid-type-form]
            [{"in": 5}],
            [_moved("_Model.a", "a")],
            id="tuple of models that forbid other keys",
        ),
        pytest.param(
            create_model("_Json", data=(Json[Any], None), b=(int, Field(validation_alias="B"))),
            {"data": '"12"', "B": 1},
            [f"_Json.data, because {_DECODED_TWICE}"],
            id="JSON next to required field",
        ),
        pytest.param(
            create_model("_Json", data=(Json[Any], None), a=(int, _READ_BY_OTHER_KEY)),
            {"data": '"12"', "in": 5},
            [_moved("_Json.a", "a"), f"_Json.data, because {_DECODED_TWICE}"],
            id="JSON next to optional field",
        ),
        pytest.param(
            create_model(
                "_Json",
                __config__=ConfigDict(populate_by_name=False, validate_by_alias=False),
                data=(Json[Any], None),
            ),
            {"data": '"12"'},
            [] if PYDANTIC_RESOLVES_MODEL_CONFIG else [f"_Json.data, because {_DECODED_TWICE}"],
            id="JSON next to settings that Pydantic ignores",
        ),
        # Nothing gets lost in these, because Cadwyn passes on what the client has sent, or restores it
        pytest.param(
            _create_model(config={"extra": "forbid"}, a=_READ_BY_OTHER_KEY), {"in": 5}, [], id="forbids other keys"
        ),
        pytest.param(list[_create_outer_model(_ModelWithAlias)], [{"m": {"in": 5}}], [], id="list of nested models"),  # ty: ignore[invalid-type-form]
        pytest.param(list[_ModelWithAlias], [{"in": 5}], [], id="list with alias"),
        pytest.param(_ModelWithRequiredField, {"in": 5, "B": 1}, [], id="next to required field"),
        pytest.param(
            _create_outer_model_with_required_field(),
            {"m": {"in": 5}, "B": 1},
            [],
            id="nested model next to required field",
        ),
    ],
)
@pytest.mark.parametrize("runs_once", [False, True])
def test__body_without_pass_on_fields_with_aliases__should_only_warn_if_fields_get_lost(
    router: VersionedAPIRouter, type_: Any, json: Any, lines: list[str], *, runs_once: bool
):
    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo): ...

    bodies: list[Any] = []
    _add_route_with_body(router, type_, bodies)
    flags = {"pass_on_fields_with_aliases": False, "run_dependencies_only_once": runs_once}
    app = _create_app(router, version_change(req=convert_request), flags)
    # With it, Cadwyn doesn't need the additional keys to encode the values of such models
    can_encode_more = getattr(type_, "model_config", {}).get("validate_by_alias") is False
    with (
        _warning_about_lost_fields(*lines, can_find_more=True, can_encode_more=can_encode_more)
        if lines
        else _no_warnings()
    ):
        clients = _create_clients(app)
    for client in clients:
        assert client.post(_PATH, json=json).status_code == 200
    expected = TypeAdapter(type_).validate_python(json)
    assert all((repr(body) == repr(expected)) is (not lines) for body in bodies)


def test__body__with_field_that_is_dumped_to_another_key__migrations_should_see_the_same_keys_and_can_set_both(
    router: VersionedAPIRouter,
):
    bodies: list[Any] = []
    _add_route_with_body(router, _create_model(a=_READ_BY_OTHER_KEY, b=Field(0, validation_alias="B")), bodies)

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        assert request.body == {"a": 1, "b": 1}
        request.body["a"] = 2
        # Converters had to set the key that the head reads
        request.body["B"] = 3

    client, _ = _create_clients(_create_app(router, version_change(req=convert_request), {}))
    client.post(_PATH, json={"in": 1, "B": 1})
    assert (bodies[0].a, bodies[0].b) == (2, 3)


@pytest.mark.parametrize(
    "type_", [dict, dict[str, Any], create_model("_Extra", __config__={"extra": "allow"}, b=(int, 0))]
)
def test__body__with_extra_key_that_is_the_dumped_key_of_a_field_of_another_param__field_should_not_get_it(
    router: VersionedAPIRouter, type_: Any
):
    """The dump of the endpoint's body has the client's own keys, so `a` is not the field `a`"""
    bodies: list[Any] = []
    model = _create_model(a=_READ_BY_OTHER_KEY)

    async def dependency(body: model):  # ty: ignore[invalid-type-form]
        bodies.append(body)

    @router.post(_PATH, dependencies=[Depends(dependency)])
    async def endpoint(body: type_):
        bodies.append(body)

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo): ...

    client, _ = _create_clients(
        _create_app(router, version_change(req=convert_request), {**_ALL_FLAGS, _BY_SCHEMA: True})
    )
    assert client.post(_PATH, json={"a": 5}).status_code == 200
    assert bodies[0].a == 0
    assert (bodies[1] if isinstance(bodies[1], dict) else bodies[1].model_dump(exclude_unset=True)) == {"a": 5}
    assert client.post(_PATH, json={"in": 5}).status_code == 200
    assert bodies[2].a == 5


class _ModelWithInit(BaseModel):
    a: int = _READ_BY_OTHER_KEY

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)


@pytest.mark.parametrize(
    ("type_", "json", "lines"),
    [
        pytest.param(
            _create_model(a=_NOT_DUMPED), {"a": 5}, ["_Model.a, because it has `exclude=True`"], id="excluded"
        ),
        pytest.param(
            _create_model(a=Field(0, alias="b", validation_alias="in"), b=Field(0)),
            {"in": 5, "b": 1},
            [
                "_Model.a, because another field has the same key",
                "_Model.b, because another field has the same key",
            ],
            id="same key",
        ),
        pytest.param(
            _create_model(a=Field(0, validation_alias=AliasChoices("in", "b")), b=Field(0)),
            {"in": 5, "b": 1},
            ["_Model.a, because another field has the same key"],
            id="alias of other field",
        ),
        pytest.param(
            tuple[_create_model(config={"populate_by_name": True}, b=Field(0), a=Field(0, alias="b"))],  # ty: ignore[invalid-type-form]
            [{"a": 5}],
            ["_Model.b, because another field has the same key"],
            id="name of other field",
        ),
        pytest.param(
            _ModelWithInit, {"in": 5}, ["_ModelWithInit.a, because its model has its own `__init__`"], id="own init"
        ),
        pytest.param(
            Union[
                _create_model("_Cat", b=Field(0, validation_alias="cat")), _create_model("_Dog", a=_READ_BY_OTHER_KEY)  # ty: ignore[invalid-type-form]
            ],
            {"in": 5},
            [],
            id="union with other names",
        ),
        pytest.param(
            Union[
                create_model("_Cat", name=(int, Field(0, validation_alias="cat"))),  # ty: ignore[invalid-type-form]
                create_model("_Dog", name=(int, Field(0, validation_alias="dog"))),  # ty: ignore[invalid-type-form]
            ],
            {"dog": 5},
            [
                '_Cat | _Dog, because both types have the key "name", so one of them can become the other one',
                '_Dog | _Cat, because both types have the key "name", so one of them can become the other one',
            ],
            id="union with same names",
        ),
        pytest.param(
            Union[
                create_model("_Cat", name=(int, 0)),  # ty: ignore[invalid-type-form]
                create_model(
                    "_Dog", __config__={"validate_by_name": True}, name=(int, Field(0, validation_alias="dog"))
                ),  # ty: ignore[invalid-type-form]
            ],
            {"dog": 5},
            ['_Dog | _Cat, because both types have the key "name", so one of them can become the other one'],
            id="union with field that is also read by name",
        ),
        pytest.param(
            list[_JsonWithAlias],
            [{"in": '"12"'}],
            [f"_JsonWithAlias.data, because {_CANNOT_ENCODE}"],
            id="JSON in list of models",
        ),
        pytest.param(
            create_model("_Outer", __config__={"extra": "allow"}, item=(_JsonWithAlias, _JsonWithAlias())),
            {"item": {"in": '"12"'}},
            [f"_JsonWithAlias.data, because {_CANNOT_ENCODE}"],
            id="JSON in model with extra keys",
        ),
    ],
)
def test__body__with_field_that_cannot_be_passed_on__should_warn(
    router: VersionedAPIRouter, type_: Any, json: Any, lines: list[str]
):
    bodies: list[Any] = []
    _add_route_with_body(router, type_, bodies)
    app = _create_app(router, _change_nothing(), {})
    can_encode_more = type_ == list[_JsonWithAlias]
    with _warning_about_lost_fields(*lines, can_encode_more=can_encode_more) if lines else _no_warnings():
        clients = _create_clients(app)
    for client in clients:
        assert client.post(_PATH, json=json).status_code == 200
    expected = TypeAdapter(type_).validate_python(json)
    assert all((repr(body) == repr(expected)) is (not lines) for body in bodies)


class _Digit(StrEnum):
    ONE = "1"


_TextInLists = TypeAliasType("_TextInLists", "Union[str, list[_TextInLists]]")


@pytest.mark.parametrize(
    ("type_", "value", "can_be_string"),
    [
        (Json[Any], '"12"', True),
        (Json, '"12"', True),
        (Json[Union[int, str]], '"12"', True),
        (Json[Literal["1", 1]], '"1"', True),
        (Json[RootModel[str]], '"12"', True),
        (Json[_TextInLists], '"12"', True),
        (list[Optional[Json[Optional[str]]]], ['"12"'], True),
        (Json[dict[str, Any]], '{"a": 1}', False),
        (Json[Optional[int]], "1", False),
        (Json[Literal["1"]], '"1"', False),
        (Json[_Digit], '"1"', False),
        (Json[_Model], '{"in": 5}', False),
        (Json[Annotated[_Model, AfterValidator(lambda model: model)]], '{"in": 5}', False),
        (Union[list[_Model], dict[str, _Model]], [{"in": 5}], False),
    ],
)
def test__body_with_json_that_is_decoded_twice__should_warn_if_it_can_be_a_string(
    router: VersionedAPIRouter, type_: Any, value: Any, *, can_be_string: bool
):
    """The endpoint can only get another value than the client has sent, without an error, if there's a warning"""
    bodies: list[Any] = []
    model = create_model("_Outer", data=(type_, ...))
    _add_route_with_body(router, list[model], bodies)  # ty: ignore[invalid-type-form]
    app = _create_app(router, _change_nothing(), {})
    warning = f"_Outer.data, because {_DECODED_TWICE}"
    # Cadwyn can't read what a recursive union in the JSON is, even with `decode_json_fields_once`
    can_encode_more = type_ != Json[_TextInLists]
    with _warning_about_lost_fields(warning, can_encode_more=can_encode_more) if can_be_string else _no_warnings():
        clients = _create_clients(app)
    expected = TypeAdapter(list[model]).validate_python([{"data": value}])  # ty: ignore[invalid-type-form]
    for client in clients:
        bodies.clear()
        with contextlib.suppress(CadwynHeadRequestValidationError):
            client.post(_PATH, json=[{"data": value}])
        assert bodies != [expected] if can_be_string else bodies in ([], [expected])


@pytest.mark.parametrize(
    ("type_", "json"),
    [
        (create_model("_Outer", data=Json[_Model]), {"data": '{"in": 5}'}),
        (create_model("_Outer", data=(Optional[Json[_Model]], None)), {"data": '{"in": 5}'}),
        (Annotated[Json[_Model], Body()], '{"in": 5}'),
    ],
    ids=["JSON", "optional JSON", "JSON body"],
)
def test__body_with_json_of_model_with_aliases__should_get_its_fields(
    router: VersionedAPIRouter, type_: Any, json: Any
):
    bodies: list[Any] = []
    _add_route_with_body(router, type_, bodies)
    with _no_warnings():
        clients = _create_clients(_create_app(router, _change_nothing(), {}))
    for client in clients:
        assert client.post(_PATH, json=json).status_code == 200
    assert bodies == [TypeAdapter(type_).validate_python(json)] * 2


class _UploadDetails(BaseModel):
    size: Json[Any] = Field(validation_alias="sizeJson")


class _Upload(BaseModel):
    data: Json[Any] = Field(validation_alias="dataJson")
    model: Optional[Json[_Model]] = Field(default=None, alias="modelJson", serialization_alias="model_json")
    details: Optional[_UploadDetails] = Field(default=None, validation_alias=AliasChoices("detail", "more"))
    # Cadwyn restores the keys of the client because of this field, with or without `pass_on_fields_with_aliases`
    names: list[str] = Field(validation_alias="fileNames")
    count: int = Field(default=0, validation_alias="fileCount")
    note: str = "nothing"


def test__body_with_json_and_other_fields_with_aliases__should_get_all_of_them(router: VersionedAPIRouter):
    json = {
        "dataJson": '"12"',
        "modelJson": '{"in": 5}',
        "more": {"sizeJson": '"34"'},
        "fileNames": ["a"],
        "fileCount": 2,
    }
    bodies: list[Any] = []
    _add_route_with_body(router, _Upload, bodies)

    @convert_request_to_next_version_for(_Upload)
    def convert_request(request: RequestInfo):
        assert request.body["data"] == "12"

    app = _create_app(router, version_change(req=convert_request), {})
    with _no_warnings():
        clients = _create_clients(app)
        for client in clients:
            assert client.post(_PATH, json=json).status_code == 200
        migrated_request = migrate_request(
            app.versions, _Upload, body=json, version=_OLD, pass_on_fields_with_aliases=True
        )
        bodies.append(migrated_request.body)
    assert bodies == [_Upload.model_validate(json)] * 3


@pytest.mark.filterwarnings("ignore:Cadwyn can lose fields:UserWarning")
def test__body_with_json_with_alias__dependency_reads_it_as_dict__should_warn(router: VersionedAPIRouter):
    bodies: list[Any] = []

    async def get_body(body: dict[str, Any]):
        pass

    _add_route_with_body(router, _JsonWithAlias, bodies, dependencies=[Depends(get_body)])
    app = _create_app(router, _change_nothing(), {})
    with pytest.warns(UserWarning, match=r"_JsonWithAlias.data, because it has a decoded `Json"):
        client, _ = _create_clients(app)

    # The dependency would get the encoded value
    assert client.post(_PATH, json={"in": '"12"'}).status_code == 200
    assert bodies == [_JsonWithAlias()]


class _OrderWithAliases(BaseModel):
    amount: int = Field(default=0, alias="Amount")
    detail: int = Field(default=0, validation_alias="Detail")
    note: str = "nothing"


@pytest.mark.parametrize(
    ("type_", "instruction", "json"),
    [
        pytest.param(
            _OrderWithAliases, schema(_OrderWithAliases).field("detail").didnt_exist, {"Amount": 5}, id="no field"
        ),
        # Migrations have to rename it anyway
        pytest.param(
            _OrderWithAliases,
            schema(_OrderWithAliases).field("detail").had(name="info", serialization_alias="Info"),
            {"Amount": 5},
            id="other key",
        ),
        pytest.param(
            list[_OrderWithAliases],
            schema(_OrderWithAliases).field("detail").didnt_exist,
            [{"Amount": 5}],
            id="list of changed model",
        ),
    ],
)
def test__body__with_other_model_in_version__endpoint_should_get_the_fields_that_both_have(
    router: VersionedAPIRouter, type_: Any, instruction: Any, json: Any
):
    bodies: list[Any] = []
    _add_route_with_body(router, type_, bodies)
    app = _create_app(router, version_change(instruction), {"serve_unchanged_routes_natively": True})
    with _no_warnings():
        old_client, _ = _create_clients(app)

    assert old_client.post(_PATH, json=json).status_code == 200
    [body] = bodies[0] if isinstance(bodies[0], list) else bodies
    assert body.amount == 5


def test__body_with_several_types__with_field_that_all_of_them_lose__should_warn_about_both(
    router: VersionedAPIRouter,
):
    async def get_body(body: _DetailedOrderWithoutAmountInDumps):
        raise NotImplementedError

    _add_route_with_body(router, _OrderWithoutAmountInDumps, [], dependencies=[Depends(get_body)])

    with pytest.warns(UserWarning, match="Cadwyn") as caught:
        _create_clients(_create_app(router, _change_nothing(), {}))
    about_dependency, about_fields = (str(warning.message) for warning in caught)
    assert "but the latter only get what _OrderWithoutAmountInDumps keeps of it" in about_dependency
    assert "- _OrderWithoutAmountInDumps.amount, because it has `exclude=True`" in about_fields


@pytest.mark.parametrize("by_schema", [False, True])
def test__body_of_dependency__with_lost_field__should_warn_if_converters_get_it(
    router: VersionedAPIRouter, *, by_schema: bool
):
    bodies: list[Any] = []

    async def get_body(body: _OrderWithoutAmountInDumps):
        bodies.append(body.amount)

    @router.post(_PATH, dependencies=[Depends(get_body)])
    async def post(): ...

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo): ...

    app = _create_app(router, version_change(req=convert_request), {**_ALL_FLAGS, _BY_SCHEMA: by_schema})
    line = "_OrderWithoutAmountInDumps.amount, because it has `exclude=True`"
    # Without the setting, dependencies get the body as the client has sent it
    with _warning_about_lost_fields(line) if by_schema else _no_warnings():
        client, _ = _create_clients(app)
    client.post(_PATH, json={"amount": 5})
    assert bodies == [0 if by_schema else 5]


@pytest.mark.parametrize("flags", [{}, {"serve_unchanged_routes_natively": True}], ids=["none", "native"])
def test__body_with_several_types__with_dependencies_without_second_run__should_only_warn_if_fields_get_lost(
    router: VersionedAPIRouter, flags: _Flags
):
    async def get_detailed(body: _DetailedOrder):
        raise NotImplementedError

    async def get_other(other: _Order):
        raise NotImplementedError

    @router.post("/only-in-old")
    async def post_with_other_dependency_in_old(body: _Order):
        raise NotImplementedError

    @router.post("/embedded", dependencies=[Depends(get_detailed), Depends(get_other)])
    async def post_embedded(body: _Order):
        raise NotImplementedError

    @router.post("/only-in-dependencies", dependencies=[Depends(get_detailed), Depends(_get_order_from_body)])
    async def post_without_body():
        raise NotImplementedError

    @router.post("/unchanged", dependencies=[Depends(get_detailed)])
    async def post_unchanged(body: _Order):
        raise NotImplementedError

    @convert_request_to_next_version_for("/embedded", ["POST"])
    def convert_request(request: RequestInfo):
        # It can't change what the app's dependency reads, so there's no warning about that
        raise NotImplementedError(request.headers)

    change = version_change(
        endpoint("/only-in-old", ["POST"]).had(dependencies=[Depends(get_detailed)]), req=convert_request
    )
    app = _create_app(router, change, flags, dependencies=[Depends(get_detailed)])
    if flags:
        with _no_warnings():
            _create_clients(app)
    else:
        # FastAPI itself serves the unchanged route with the setting
        with pytest.warns(UserWarning, match=r"loses fields of the request body of \['POST'\] /unchanged ") as caught:
            _create_clients(app)
        assert len(caught) == 1


@settings_that_keep_fields
def test__body_with_several_models__with_other_fields_in_each__should_only_be_served_if_nothing_gets_lost(
    router: VersionedAPIRouter, flags: _Flags
):
    _add_route_with_two_readers(router, _Order, _Refund)

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        pass

    change = version_change(req=convert_request)
    if "run_dependencies_only_once" not in flags:
        with pytest.warns(UserWarning, match=_LOSES):
            old, _ = _create_clients(_create_app(router, change, flags))
        # The refund of the dependency has lost its reason
        with pytest.raises(CadwynHeadRequestValidationError):
            old.post(_PATH, json={"amount": 5, "reason": "r"})
        return
    for client in _create_clients(_create_app(router, version_change(), flags)):
        assert client.post(_PATH, json={"amount": 5, "reason": "r"}).json() == [{"amount": 5}, {"reason": "r"}]
    with pytest.raises(
        CadwynStructureError, match="_Refund, which has fields that _Order of the endpoint doesn't have"
    ):
        _create_clients(_create_app(router, change, flags))


@settings_that_keep_fields
def test__body_with_several_models__with_nullable_one_of_endpoint__should_be_migrated_by_its_schema(
    router: VersionedAPIRouter, flags: _Flags
):
    """The converter is for a member of the endpoint's union, and the dependency's model isn't its subclass"""

    class OrderAmount(BaseModel):
        amount: int

    get_body = _add_route_with_two_readers(router, Optional[_Order], OrderAmount)

    @convert_request_to_next_version_for(_Order)
    def convert_request(request: RequestInfo):
        request.body["amount"] += 1

    app = _create_app(router, version_change(req=convert_request), flags)
    old, _ = _create_clients(app)

    assert old.post(_PATH, json=_DETAILED).json() == [{"amount": 6}, {"amount": 6}]
    app.dependency_overrides = {get_body: lambda: "override"}
    assert old.post(_PATH, json={"amount": 5}).json() == [{"amount": 6}, "override"]


@settings_that_keep_fields
def test__body_with_several_models__with_converters_for_two_of_them__should_only_run_the_one_of_the_endpoint(
    router: VersionedAPIRouter, flags: _Flags
):
    _add_route_with_two_readers(router, _DetailedOrder, _Order)

    @router.post("/other")
    async def post_order(body: _Order):
        raise NotImplementedError

    @convert_request_to_next_version_for(_Order)
    def convert_order(request: RequestInfo):
        raise NotImplementedError

    @convert_request_to_next_version_for(_DetailedOrder)
    def convert_detailed_order(request: RequestInfo):
        request.body["amount"] += 1

    app = _create_app(router, version_change(order=convert_order, detailed=convert_detailed_order), flags)
    old, _ = _create_clients(app)

    assert old.post(_PATH, json=_DETAILED).json() == [{"amount": 6, "detail": "d"}, {"amount": 6}]


@settings_that_keep_fields
def test__body_with_several_models__with_converter_for_the_one_of_the_dependency__should_not_change_endpoint(
    router: VersionedAPIRouter, flags: _Flags
):
    _add_route_with_two_readers(router, _DetailedOrder, _Order)

    @router.post("/other")
    async def post_order(body: _Order) -> Any:
        return body

    @convert_request_to_next_version_for(_Order)
    def convert_order(request: RequestInfo):
        request.body["amount"] += 1

    old, _ = _create_clients(_create_app(router, version_change(order=convert_order), flags))

    assert old.post(_PATH, json=_DETAILED).json() == [_DETAILED, {"amount": 5}]
    assert old.post("/other", json={"amount": 5}).json()["amount"] == 6


class _OrderAmount(BaseModel):
    """What only some dependencies need. It isn't a base class of the model, so versions don't change it"""

    amount: int | None = None


@settings_that_keep_fields
def test__body_with_several_models__version_renames_field_that_dependency_reads__app_should_start_with_a_warning(
    router: VersionedAPIRouter, flags: _Flags
):
    amounts: list[Any] = []

    async def check_amount(body: _OrderAmount):
        amounts.append(body.amount)

    @router.post(_PATH, dependencies=[Depends(check_amount)])
    async def post(body: _Order) -> Any:
        return body.amount

    with pytest.warns(UserWarning, match=_CAN_LOSE):
        old, _ = _create_clients(_create_app(router, _rename_amount(_Order), flags))

    assert old.post(_PATH, json={"qty": 5}).json() == 5
    assert amounts[-1] == 5


@pytest.mark.parametrize(
    "kwargs", [{"serve_unchanged_routes_natively": True}, {_BY_SCHEMA: True}], ids=["native", "bodies"]
)
def test__settings__with_file_that_a_dependency_reads_as_bytes__head_should_get_it_from_the_start(
    router: VersionedAPIRouter, kwargs: dict[str, bool]
):
    contents: list[bytes] = []

    async def keep(upload: Annotated[bytes, File()]):
        contents.append(upload)

    async def read(upload: UploadFile):
        await upload.read()

    @router.post(_PATH, dependencies=[Depends(keep), Depends(read)])
    async def post():
        return "ok"

    @convert_request_to_next_version_for(_PATH, ["POST"])
    def convert_request(request: RequestInfo):
        pass

    for flags in ({}, kwargs):
        old, _ = _create_clients(_create_app(router, version_change(req=convert_request), flags))
        assert old.post(_PATH, files={"upload": b"file"}).json() == "ok"

    # Both versions have the same dependencies, so Cadwyn moves the file back to where FastAPI's reading started
    assert contents == [b"file"] * 4
