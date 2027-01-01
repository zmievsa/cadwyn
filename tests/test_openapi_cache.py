"""Cadwyn only generates the OpenAPI document of a version again if the routes or the settings of the app change"""

from typing import Any, cast

from fastapi.testclient import TestClient
from pydantic import AnyUrl, BaseModel, ConfigDict
from starlette.routing import Route

from cadwyn import Cadwyn, VersionedAPIRouter
from cadwyn.structure import Version, VersionBundle
from tests.conftest import version_change


def _make_app(**kwargs: Any) -> Cadwyn:
    versions = VersionBundle(Version("2001-01-01", version_change()), Version("2000-01-01"))
    return Cadwyn(versions=versions, changelog_url=None, **kwargs)


def test__get_openapi__repeated_requests__should_only_generate_each_document_once():
    generated_schemas: list[dict[str, Any]] = []

    class Item(BaseModel):
        model_config = ConfigDict(json_schema_extra=generated_schemas.append)

        name: str

    router = VersionedAPIRouter()
    webhooks = VersionedAPIRouter()
    app = _make_app(webhooks=webhooks, contact={"url": AnyUrl("https://example.com")})

    @router.post("/items")
    @app.post("/unversioned_items")
    @webhooks.post("item-created")
    def create_item(item: Item) -> None:
        raise NotImplementedError

    app.generate_and_include_versioned_routers(router)

    with TestClient(app) as client:
        for version in ("2001-01-01", "2000-01-01", "unversioned"):
            generated_schemas.clear()
            response = client.get("/openapi.json", params={"version": version})
            assert response.status_code == 200
            assert generated_schemas

            generated_schemas.clear()
            for _ in range(2):
                assert client.get("/openapi.json", params={"version": version}).text == response.text
            assert generated_schemas == []


def test__get_openapi__routes_or_settings_change_after_first_request__should_document_the_current_ones():
    def endpoint() -> None:
        raise NotImplementedError

    app = _make_app(openapi_tags=[{"name": "first"}], servers=[{"url": "/first"}])
    router = VersionedAPIRouter()
    router.get("/versioned", tags=["first", "second"])(endpoint)
    app.generate_and_include_versioned_routers(router)
    app.get("/unversioned", tags=["first", "second"])(endpoint)

    with TestClient(app) as client:

        def get_openapis() -> list[dict[str, Any]]:
            return [
                client.get("/openapi.json", params={"version": version}).json()
                for version in ("2000-01-01", "unversioned")
            ]

        assert [list(openapi["paths"]) for openapi in get_openapis()] == [["/versioned"], ["/unversioned"]]

        app.get("/added")(endpoint)
        assert list(get_openapis()[1]["paths"]) == ["/unversioned", "/added"]

        routes = app.router.unversioned_routes
        [route] = [route for route in routes if isinstance(route, Route) and route.path == "/added"]
        routes.remove(route)
        assert list(get_openapis()[1]["paths"]) == ["/unversioned"]

        app.title = "New title"
        cast("list[dict[str, Any]]", app.openapi_tags).append({"name": "second"})
        app.servers[0]["url"] = "/second"
        for openapi in get_openapis():
            assert openapi["info"]["title"] == "New title"
            assert openapi["servers"] == [{"url": "/second"}]
            assert openapi["tags"] == [{"name": "first"}, {"name": "second"}]
