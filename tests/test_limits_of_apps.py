"""`max_body_size` and `form_limits` of apps, routers and routes, which FastAPI has since 0.164.0 and 0.165.0"""

import inspect
from typing import Annotated, Any

import pytest
from fastapi import APIRouter, FastAPI, Form, Request
from fastapi.testclient import TestClient

from cadwyn import Cadwyn, HeadVersion, Version, VersionBundle, VersionedAPIRouter

pytestmark = [
    pytest.mark.skipif(
        "form_limits" not in inspect.signature(FastAPI.__init__).parameters,
        reason="This version of FastAPI has no form_limits",
    )
]
# We don't measure the coverage of these tests, because the FastAPI of our lock file is older
SMALL: Any = {"max_part_size": 10}
BIG: Any = {"max_part_size": 1000}
BIG_FORM: Any = {"field": (None, "a" * 100)}
VERSIONS = ["2001-01-01", "2000-01-01"]


# The type checker knows the oldest FastAPI, which doesn't have these arguments
def max_body_size(value: Any) -> Any:  # pragma: no cover
    return {"max_body_size": value}


def form_limits(value: Any) -> Any:  # pragma: no cover
    return {"form_limits": value}


async def form_endpoint(field: Annotated[str, Form()]):  # pragma: no cover
    return len(field)


async def body_endpoint(request: Request):  # pragma: no cover
    return len(await request.body())


def make_app(**kwargs: Any) -> Cadwyn:  # pragma: no cover
    return Cadwyn(versions=VersionBundle(HeadVersion(), *map(Version, VERSIONS)), **kwargs)


def post_everywhere(
    app: FastAPI, versions: list[str] | None = None, path: str = "/route", **kwargs: Any
):  # pragma: no cover
    with TestClient(app) as client:
        headers = [{"x-api-version": version} for version in versions] if versions else [{}]
        responses = [client.post(path, headers=h, **kwargs) for h in headers]
    return [(r.status_code, r.text) for r in responses]


@pytest.mark.parametrize(
    ("outer_router_limit", "include_limit", "router_limit", "route_limit", "expected_status_code"),
    [
        (None, None, None, None, 200),
        (None, None, None, 10, 413),
        (None, None, 10, None, 413),
        (None, 10, None, None, 413),
        (10, None, None, None, 413),
        # The limit closest to the route wins
        (None, None, 10, 1000, 200),
        (None, 10, 1000, None, 200),
        (None, 1000, 10, None, 413),
    ],
)
def test__max_body_size__of_routes_and_routers__should_limit_every_version_like_in_fastapi(  # pragma: no cover
    outer_router_limit: Any,
    include_limit: Any,
    router_limit: Any,
    route_limit: Any,
    expected_status_code: int,
):
    router = VersionedAPIRouter(**max_body_size(router_limit))
    router.post("/route", **max_body_size(route_limit))(body_endpoint)
    outer_router = VersionedAPIRouter(**max_body_size(outer_router_limit))
    outer_router.include_router(router, **max_body_size(include_limit))
    fastapi_app = FastAPI()
    fastapi_app.include_router(outer_router)
    app = make_app()
    app.generate_and_include_versioned_routers(outer_router)

    # The second body is sent in chunks, without a `Content-Length`
    makers_of_requests: list[Any] = [
        lambda: {"json": {"name": "a" * 20}},
        lambda: {"content": iter([b'{"name": "', b"a" * 20, b'"}'])},
    ]
    for make_request in makers_of_requests:
        expected = post_everywhere(fastapi_app, **make_request())
        assert expected[0][0] == expected_status_code
        for version in VERSIONS:
            assert post_everywhere(app, [version], **make_request()) == expected


@pytest.mark.parametrize(
    ("app_limits", "outer_router_limits", "include_limits", "router_limits", "route_limits", "expected_status_code"),
    [
        (None, None, None, None, None, 200),
        (SMALL, None, None, None, None, 400),
        (None, SMALL, None, None, None, 400),
        (None, None, SMALL, None, None, 400),
        (None, None, None, SMALL, None, 400),
        (None, None, None, None, SMALL, 400),
        # The limits closest to the route win, but the ones for other things still apply
        (SMALL, BIG, None, None, None, 200),
        (None, SMALL, BIG, None, None, 200),
        (None, None, SMALL, BIG, None, 200),
        (None, None, None, SMALL, BIG, 200),
        (BIG, None, None, None, SMALL, 400),
        (SMALL, {"max_files": 1}, {"max_fields": 5}, {"max_files": 2}, {"max_fields": 6}, 400),
        (None, SMALL, {"max_fields": 5}, {"max_files": 2}, {"max_fields": 6}, 400),
    ],
)
def test__form_limits__of_app_and_routers__should_limit_forms_of_every_version_like_in_fastapi(  # pragma: no cover
    app_limits: Any,
    outer_router_limits: Any,
    include_limits: Any,
    router_limits: Any,
    route_limits: Any,
    expected_status_code: int,
):
    router = VersionedAPIRouter(**form_limits(router_limits))
    router.post("/route", **form_limits(route_limits))(form_endpoint)
    outer_router = VersionedAPIRouter(**form_limits(outer_router_limits))
    outer_router.include_router(router, **form_limits(include_limits))
    fastapi_app = FastAPI(**form_limits(app_limits))
    fastapi_app.include_router(outer_router)
    app = make_app(form_limits=app_limits)
    app.generate_and_include_versioned_routers(outer_router)

    expected = post_everywhere(fastapi_app, files=BIG_FORM)
    assert expected[0][0] == expected_status_code
    assert post_everywhere(app, VERSIONS, files=BIG_FORM) == expected * 2


@pytest.mark.parametrize(
    ("app_limits", "router_limits", "expected_status_code"),
    [(SMALL, None, 400), (None, SMALL, 400), (SMALL, BIG, 200), (SMALL, {"max_fields": 5}, 400)],
)
@pytest.mark.parametrize("api_version_location", ["custom_header", "path"])
def test__form_limits__of_app_and_unversioned_routers__should_limit_forms_like_in_fastapi(  # pragma: no cover
    app_limits: Any, router_limits: Any, expected_status_code: int, api_version_location: Any
):
    router = APIRouter(**form_limits(router_limits))
    router.post("/route")(form_endpoint)
    outer_router = APIRouter()
    outer_router.include_router(router, prefix="/nested")
    fastapi_app = FastAPI(**form_limits(app_limits))
    app = make_app(form_limits=app_limits, api_version_location=api_version_location)
    for app_ in (fastapi_app, app):
        app_.include_router(router)
        app_.include_router(outer_router)

    for path in ("/route", "/nested/route"):
        expected = post_everywhere(fastapi_app, path=path, files=BIG_FORM)
        assert expected[0][0] == expected_status_code
        assert post_everywhere(app, path=path, files=BIG_FORM) == expected


def test__form_limits__of_app__should_limit_forms_of_mounted_apps_like_in_fastapi():  # pragma: no cover
    fastapi_app = FastAPI(**form_limits(SMALL))
    app = make_app(form_limits=SMALL)
    for app_ in (fastapi_app, app):
        sub_app = FastAPI()
        sub_app.post("/route")(form_endpoint)
        app_.mount("/mounted", sub_app)

    expected = post_everywhere(fastapi_app, path="/mounted/route", files=BIG_FORM)
    assert expected[0][0] == 400
    assert post_everywhere(app, path="/mounted/route", files=BIG_FORM) == expected
    assert post_everywhere(app, path="/mounted/route", files={"field": (None, "a")}) == [(200, "1")]
