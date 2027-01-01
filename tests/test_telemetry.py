from typing import Any

import pytest
from fastapi import APIRouter, FastAPI, WebSocket
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route

from cadwyn import Cadwyn, Version, VersionBundle, VersionedAPIRouter
from tests.conftest import in_both_behaviors

_VERSION_HEADERS = {"x-api-version": "2000-01-01"}


class _Telemetry:
    def __init__(self) -> None:
        self._exporter = InMemorySpanExporter()
        tracer_provider = TracerProvider()
        tracer_provider.add_span_processor(SimpleSpanProcessor(self._exporter))
        self._metric_reader = InMemoryMetricReader()
        self.config: Any = {
            "tracer_provider": tracer_provider,
            "meter_provider": MeterProvider(metric_readers=[self._metric_reader]),
        }

    def get_spans(self) -> list[tuple[str, Any]]:
        return [(span.name, (span.attributes or {}).get("http.route")) for span in self._exporter.get_finished_spans()]

    def get_routes_of_metrics(self) -> set[Any]:
        data: Any = self._metric_reader.get_metrics_data()
        return {
            point.attributes.get("http.route")
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == "http.server.request.duration"
            for point in metric.data.data_points
        }


def _versions() -> VersionBundle:
    return VersionBundle(Version("2001-01-01"), Version("2000-01-01"))


def _add_routes(router: APIRouter, path_prefix: str = "") -> None:
    @router.websocket(path_prefix + "/socket/{socket_id}")
    async def socket(websocket: WebSocket, socket_id: str):
        await websocket.accept()
        await websocket.close()

    router.get(path_prefix + "/users/{user_id}")(lambda user_id: user_id)
    nested_router = APIRouter()
    nested_router.get("/items/{item_id}")(lambda item_id: item_id)
    router.include_router(nested_router, prefix=path_prefix + "/nested")


def _send_requests(app: FastAPI, headers: dict[str, str], path_prefix: str = "") -> None:
    with TestClient(app, follow_redirects=False) as client:
        for method, path, status_code in [
            ("GET", "/users/1", 200),
            ("POST", "/users/1", 405),
            ("GET", "/users/1/", 307),
            ("GET", "/nested/items/1", 200),
            ("GET", "/nested/items/1/", 307),
            ("GET", "/unknown", 404),
        ]:
            assert client.request(method, path_prefix + path, headers=headers).status_code == status_code
        with client.websocket_connect(path_prefix + "/socket/1", headers=headers):
            pass


@pytest.mark.parametrize("is_versioned", [False, True])
@in_both_behaviors
def test__telemetry__requests_to_all_kinds_of_routes__should_have_the_same_routes_as_in_fastapi(
    is_versioned: bool, behavior_settings: dict[str, Any]
):
    fastapi_telemetry, telemetry = _Telemetry(), _Telemetry()
    fastapi_app = FastAPI(telemetry=fastapi_telemetry.config)
    app = Cadwyn(versions=_versions(), telemetry=telemetry.config, **behavior_settings)
    router = VersionedAPIRouter()
    _add_routes(router)
    fastapi_app.include_router(router)
    if is_versioned:
        app.generate_and_include_versioned_routers(router)
    else:
        app.include_router(router)

    _send_requests(fastapi_app, {})
    _send_requests(app, _VERSION_HEADERS if is_versioned else {})

    assert telemetry.get_spans() == fastapi_telemetry.get_spans()
    assert telemetry.get_routes_of_metrics() == fastapi_telemetry.get_routes_of_metrics()
    assert ("GET /users/{user_id}", "/users/{user_id}") in telemetry.get_spans()


def test__telemetry__routes_of_app_and_mounts__should_have_the_same_routes_as_in_fastapi():
    fastapi_telemetry, telemetry = _Telemetry(), _Telemetry()
    for app in (
        FastAPI(telemetry=fastapi_telemetry.config),
        Cadwyn(versions=_versions(), telemetry=telemetry.config),
    ):
        app.get("/app/{id_}")(lambda id_: id_)

        async def endpoint(_request: Any):
            return PlainTextResponse("")

        app.router.add_route("/starlette/{id_}", endpoint)
        sub_app = FastAPI()
        sub_app.get("/{id_}")(lambda id_: id_)
        app.mount("/mounted", sub_app)
        app.include_router(APIRouter(routes=[Mount("/other", routes=[Route("/{id_}", endpoint)])]))
        with TestClient(app, follow_redirects=False) as client:
            for path in ("/app/1", "/app/1/", "/starlette/1", "/mounted/1", "/other/1"):
                assert client.get(path).is_error is False

    assert telemetry.get_spans() == fastapi_telemetry.get_spans()
    assert ("GET /mounted/{id_}", "/mounted/{id_}") in telemetry.get_spans()


@in_both_behaviors
def test__telemetry__version_in_path__should_have_routes_with_the_version_parameter(behavior_settings: dict[str, Any]):
    telemetry = _Telemetry()
    app = Cadwyn(
        versions=_versions(),
        telemetry=telemetry.config,
        api_version_location="path",
        api_version_parameter_name="api_version",
        **behavior_settings,
    )
    router = VersionedAPIRouter()
    _add_routes(router, "/{api_version}")
    app.generate_and_include_versioned_routers(router)

    _send_requests(app, {}, "/2000-01-01")

    user_route, item_route = "/{api_version}/users/{user_id}", "/{api_version}/nested/items/{item_id}"
    socket_route = "/{api_version}/socket/{socket_id}"
    assert [span for span in telemetry.get_spans() if span[1] is not None] == [
        (f"GET {user_route}", user_route),
        (f"POST {user_route}", user_route),
        (f"GET {user_route}", user_route),
        (f"GET {item_route}", item_route),
        (f"GET {item_route}", item_route),
        (f"WS {socket_route}", socket_route),
    ]
