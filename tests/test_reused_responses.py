"""Migrations don't change the `Response` or `HTTPException` that an endpoint returns or raises for other clients too"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask

from cadwyn import Cadwyn, VersionedAPIRouter
from cadwyn.structure import ResponseInfo, Version, VersionBundle, convert_response_to_previous_version_for
from tests.conftest import CreateVersionedClients, version_change


@pytest.mark.parametrize(
    ("make_response", "old_text"),
    [
        (lambda: JSONResponse({"count": 0}), '{"count":1}'),
        (lambda: PlainTextResponse("text"), "text"),
        (lambda: HTMLResponse("html"), "html"),
        (lambda: Response(), ""),
        (lambda: RedirectResponse("/other"), ""),
        (lambda: FileResponse(__file__), Path(__file__).read_text(encoding="utf-8")),
    ],
)
@pytest.mark.parametrize("has_read_headers", [False, True])
def test__response_migration__endpoint_returns_same_response_again__only_its_client_should_get_the_changes(
    create_versioned_clients: CreateVersionedClients,
    router: VersionedAPIRouter,
    make_response: Callable[[], Response],
    old_text: str,
    has_read_headers: bool,
):
    background_tasks: list[str] = []
    shared_response = make_response()
    shared_response.background = BackgroundTask(background_tasks.append, "ran")
    if has_read_headers:
        shared_response.headers["x-endpoint"] = "endpoint"
    raw_headers, body = [*shared_response.raw_headers], getattr(shared_response, "body", None)
    status_code = shared_response.status_code

    @router.get("/test")
    async def endpoint():
        return shared_response

    users = iter(["first", "second"])

    @convert_response_to_previous_version_for("/test", ["GET"], migrate_http_errors=True)
    def migrate(response: ResponseInfo):
        user = next(users)
        response.set_cookie("session", user)
        response._response.headers["x-user"] = user
        response.status_code = 202
        if isinstance(response.body, dict):
            response.body["count"] += 1

    clients = create_versioned_clients(version_change(migrate=migrate))
    new_client = clients["2001-01-01"]
    new_client.follow_redirects = False
    new_text = new_client.get("/test").text

    for user in ("first", "second"):
        response = clients["2000-01-01"].get("/test")
        assert (response.status_code, response.text, response.headers["x-user"]) == (202, old_text, user)
        assert response.headers.get_list("set-cookie") == [f"session={user}; Path=/; SameSite=lax"]
        assert response.headers.get("x-endpoint") == ("endpoint" if has_read_headers else None)

        response = new_client.get("/test")
        assert (response.status_code, response.text) == (status_code, new_text)
        assert not {"set-cookie", "x-user"} & {*response.headers}
        assert response.headers["x-api-version"] == "2001-01-01"

        assert (shared_response.status_code, getattr(shared_response, "body", None)) == (status_code, body)
    # Starlette adds the headers of files itself when it sends them
    assert shared_response.raw_headers[: len(raw_headers)] == raw_headers
    assert b"x-api-version" not in dict(shared_response.raw_headers)
    assert background_tasks == ["ran"] * 5


@pytest.mark.parametrize("migrates_errors", [False, True])
def test__response_migration__endpoint_raises_same_exception_again__only_its_client_should_get_the_changes(
    router: VersionedAPIRouter, migrates_errors: bool
):
    cause = ValueError("cause")
    shared_exception: Any = HTTPException(400, "error", headers={"x-endpoint": "endpoint"})
    shared_exception.extra = "extra"
    handled: list[Any] = []

    @router.get("/test")
    async def endpoint():
        raise shared_exception from cause

    users = iter(["first", "second"])

    @convert_response_to_previous_version_for("/test", ["GET"], migrate_http_errors=migrates_errors)
    def migrate(response: ResponseInfo):
        response.set_cookie("session", next(users))
        response.status_code = 418
        response.body["detail"] = "old error"

    app = Cadwyn(versions=VersionBundle(Version("2001-01-01", version_change(migrate=migrate)), Version("2000-01-01")))
    app.generate_and_include_versioned_routers(router)

    @app.exception_handler(HTTPException)
    async def handle(_: Any, exc: HTTPException) -> Response:
        handled.append(exc)
        return JSONResponse(exc.detail, exc.status_code, {**(exc.headers or {}), "content-length": "0"})

    @app.middleware("http")
    async def set_length(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        del response.headers["content-length"]
        return response

    client = TestClient(app)
    for user in ("first", "second"):
        client.cookies.clear()
        response = client.get("/test", headers={"x-api-version": "2000-01-01"})
        assert response.headers.get("set-cookie") == (
            f"session={user}; Path=/; SameSite=lax" if migrates_errors else None
        )
        assert (response.status_code, response.json()) == ((418, "old error") if migrates_errors else (400, "error"))
        if migrates_errors:
            # It would keep the variables of all requests in memory
            assert shared_exception.__traceback__ is None
        assert response.headers["x-endpoint"] == "endpoint"

        client.cookies.clear()
        response = client.get("/test", headers={"x-api-version": "2001-01-01"})
        assert (response.status_code, response.json()) == (400, "error")
        assert "set-cookie" not in response.headers

    assert [exc is shared_exception for exc in handled] == [not migrates_errors, True] * 2
    assert all(
        (type(exc), exc.__cause__, exc.args, exc.extra) == (HTTPException, cause, shared_exception.args, "extra")
        for exc in handled
    )


class CustomError(HTTPException):
    def __init__(self) -> None:
        super().__init__(400, "error")


class CustomResponse(JSONResponse):
    def __init__(self) -> None:
        super().__init__({"count": 0})


@pytest.mark.parametrize("make_result", [CustomResponse, CustomError])
def test__response_migration__object_is_of_other_class__migrations_should_change_it_itself(
    create_versioned_clients: CreateVersionedClients, router: VersionedAPIRouter, make_result: Callable[[], Any]
):
    """A copy of it could behave differently. The changelog tells to return a new object for each request"""
    result = make_result()

    @router.get("/test")
    async def endpoint():
        if isinstance(result, Exception):
            raise result
        return result

    @convert_response_to_previous_version_for("/test", ["GET"], migrate_http_errors=True)
    def migrate(response: ResponseInfo):
        response.status_code = 418

    clients = create_versioned_clients(version_change(migrate=migrate))

    assert clients["2000-01-01"].get("/test").status_code == 418
    assert result.status_code == 418


def test__response_with_api_version_header__unversioned_route_returns_it_later__should_not_have_the_header():
    shared_response = PlainTextResponse("text")
    router = VersionedAPIRouter()
    app = Cadwyn(versions=VersionBundle(Version("2001-01-01"), Version("2000-01-01")))

    @router.get("/versioned")
    @app.get("/unversioned")
    async def endpoint():
        return shared_response

    app.generate_and_include_versioned_routers(router)
    with TestClient(app) as client:
        response = client.get("/versioned", headers={"x-api-version": "2000-01-01"})
        assert response.headers["x-api-version"] == "2000-01-01"
        assert "x-api-version" not in client.get("/unversioned").headers
