from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from cadwyn import Cadwyn, Version, VersionBundle, VersionedAPIRouter
from tests.conftest import in_both_behaviors

_HTML = {"accept": "text/html"}


def _versions() -> VersionBundle:
    return VersionBundle(Version("2001-01-01"), Version("2000-01-01"))


def _version(value: str) -> dict[str, str]:
    return {"x-api-version": value}


@pytest.fixture
def frontend(tmp_path: Path):
    def make_frontend(name: str) -> Path:
        directory = tmp_path / name
        (directory / "docs").mkdir(parents=True)
        (directory / "index.html").write_text(f"{name} index")
        (directory / "app.js").write_text(f"{name} js")
        (directory / "docs" / "index.html").write_text(f"{name} docs")
        return directory

    return make_frontend


def _get_response(client: TestClient, method: str, path: str, headers: dict[str, str]) -> tuple[Any, ...]:
    response = client.request(method, path, headers=headers, follow_redirects=False)
    return response.status_code, response.headers.get("content-type"), response.headers.get("location"), response.text


def test__unversioned_frontends__requests_without_version__should_get_the_same_responses_as_in_fastapi(frontend: Any):
    main, admin, nested = frontend("main"), frontend("admin"), frontend("nested")

    async def require_token(request: Request):
        if "token" not in request.headers:
            raise HTTPException(401)

    def add_routes(app: FastAPI) -> FastAPI:
        app.frontend("/", directory=main)
        nested_router = APIRouter(prefix="/nested")
        nested_router.frontend("/", directory=nested, fallback=None)
        router = APIRouter()
        router.include_router(nested_router)
        router.frontend("/panel", directory=admin)
        app.include_router(router, prefix="/admin", dependencies=[Depends(require_token)])
        # Frontends have a lower priority than all routes, even those that the app gets later
        app.get("/app.js/route")(lambda: "route")
        app.get("/users")(lambda: "users")
        return app

    paths = ["/", "/app.js", "/docs/", "/app.js/route", "/users", "/users/", "/missing", "/admin", "/admin/panel"]
    paths += ["/admin/panel/", "/admin/panel/app.js", "/admin/panel/missing", "/admin/nested/app.js"]
    paths += ["/admin/nested/docs", "/admin/nested/missing"]
    requests = [
        (method, path, headers)
        for method in ("GET", "HEAD", "POST")
        for path in paths
        for headers in ({}, _HTML, {"token": "1"}, {"token": "1", **_HTML})
    ]
    fastapi_app = add_routes(FastAPI(docs_url=None, redoc_url=None))
    app = add_routes(Cadwyn(versions=_versions(), docs_url=None, redoc_url=None))
    with TestClient(fastapi_app) as fastapi_client, TestClient(app) as client:
        for request in requests:
            assert _get_response(client, *request) == _get_response(fastapi_client, *request), request
        assert client.get("/").text == "main index"
        assert client.get("/admin/panel/app.js", headers={"token": "1"}).text == "admin js"


def test__unversioned_frontend__docs_and_openapi__should_have_priority_over_it(frontend: Any):
    app = Cadwyn(versions=_versions())
    app.frontend("/", directory=frontend("main"))

    with TestClient(app) as client:
        assert "2001-01-01" in client.get("/docs", headers=_HTML).text
        assert client.get("/openapi.json?version=2000-01-01").json()["paths"] == {}


@pytest.mark.parametrize("version", ["2001-01-01", "2000-01-01", "2000-06-01", "1999-01-01"])
def test__unversioned_frontend__request_with_version__should_return_404_like_for_unversioned_routes(
    version: str, frontend: Any
):
    app = Cadwyn(versions=_versions())
    app.frontend("/", directory=frontend("main"))
    app.get("/unversioned")(lambda: 1)

    with TestClient(app) as client:
        for path in ("/", "/app.js", "/missing", "/unversioned"):
            assert client.get(path, headers=_version(version) | _HTML).status_code == 404


@in_both_behaviors
def test__frontends_of_versioned_routers__should_only_serve_requests_with_suitable_version(
    frontend: Any, behavior_settings: dict[str, Any]
):
    calls: list[str] = []
    app = Cadwyn(versions=_versions(), dependencies=[Depends(lambda: calls.append("app"))], **behavior_settings)
    nested_router = VersionedAPIRouter(dependencies=[Depends(lambda: calls.append("router"))])
    nested_router.frontend("/ui", directory=frontend("ui"))
    router = VersionedAPIRouter(prefix="/v")
    router.get("/ui/route")(lambda: "route")
    router.include_router(nested_router)
    app.generate_and_include_versioned_routers(router)

    with TestClient(app) as client:
        for version in ("2001-01-01", "2000-01-01", "2000-06-01"):
            calls.clear()
            assert client.get("/v/ui/app.js", headers=_version(version)).text == "ui js"
            assert calls == ["app", "router"]
            assert client.get("/v/ui/missing", headers=_version(version) | _HTML).text == "ui index"
            assert client.get("/v/ui/route", headers=_version(version)).json() == "route"
            assert client.post("/v/ui/app.js", headers=_version(version)).status_code == 405
        assert client.get("/v/ui/app.js", headers=_version("1999-01-01")).status_code == 404
        assert client.get("/v/ui/app.js").status_code == 404


@in_both_behaviors
def test__frontends__request_that_gets_default_version__should_try_all_routes_before_most_specific_frontend(
    frontend: Any, behavior_settings: dict[str, Any]
):
    app = Cadwyn(versions=_versions(), api_version_default_value="2000-01-01", **behavior_settings)
    app.frontend("/", directory=frontend("main"))
    app.get("/unversioned")(lambda: "unversioned")
    router = VersionedAPIRouter()
    router.get("/versioned")(lambda: "versioned")
    router.frontend("/", directory=frontend("shadowed"))
    router.frontend("/ui", directory=frontend("ui"))
    app.generate_and_include_versioned_routers(router)

    with TestClient(app) as client:
        assert client.get("/unversioned", headers=_HTML).json() == "unversioned"
        assert client.get("/versioned", headers=_HTML).json() == "versioned"
        assert client.get("/app.js").text == "main js"
        assert client.get("/ui/app.js").text == "ui js"
        assert client.get("/app.js", headers=_version("2000-01-01")).text == "shadowed js"


def test__unversioned_frontend__version_in_path__should_serve_paths_without_version(frontend: Any):
    app = Cadwyn(versions=_versions(), api_version_location="path", api_version_parameter_name="api_version")
    app.frontend("/", directory=frontend("main"))
    router = VersionedAPIRouter(prefix="/{api_version}")
    router.get("/users")(lambda: "users")
    app.generate_and_include_versioned_routers(router)

    with TestClient(app) as client:
        assert client.get("/app.js").text == "main js"
        assert client.get("/missing", headers=_HTML).text == "main index"
        assert client.get("/2000-01-01/users", headers=_HTML).json() == "users"
        assert client.get("/2000-01-01/missing", headers=_HTML).status_code == 404


@in_both_behaviors
def test__frontend__no_file__should_use_default_app_of_the_router_only_if_no_frontend_matches(
    frontend: Any, behavior_settings: dict[str, Any]
):
    app = Cadwyn(versions=_versions(), **behavior_settings)
    app.frontend("/ui", directory=frontend("ui"))

    async def default(scope: Any, receive: Any, send: Any) -> None:
        raise HTTPException(418)

    app.router.default = default
    with TestClient(app) as client:
        assert client.get("/ui/missing").status_code == 404
        assert client.get("/other").status_code == 418
        assert client.get("/other", headers=_version("2000-01-01")).status_code == 418
