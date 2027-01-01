"""Compare the startup time and the memory of an app with the settings that Cadwyn 10 will turn on by default.

`uv run python scripts/benchmark_startup.py [--routes 60] [--versions 10] [--repeat 3] [--modes off native once ...]`

Each app starts in its own process. "Startup" is everything from `Cadwyn()` to the end of the first request.
"""

import argparse
import datetime
import gc
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Optional

from fastapi import Depends, Header, Query
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, create_model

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
    schema,
)

MODES: dict[str, dict[str, bool]] = {
    "off": {},
    "native": {"serve_unchanged_routes_natively": True},
    "once": {"run_dependencies_only_once": True},
    "native+once": {"serve_unchanged_routes_natively": True, "run_dependencies_only_once": True},
    "bodies": {"migrate_bodies_of_dependencies_by_schema": True},
    "all": {
        "serve_unchanged_routes_natively": True,
        "run_dependencies_only_once": True,
        "migrate_bodies_of_dependencies_by_schema": True,
    },
}
_ROUTES_PER_MODEL = 3


class _Address(BaseModel):
    street: str = ""
    tags: list[str] = []


class _Filters(BaseModel):
    limit: int = 10
    cursor: Optional[str] = None


async def _get_settings(x_tenant: Annotated[str, Header()] = "main") -> str:
    return x_tenant


async def _get_session(settings: Annotated[str, Depends(_get_settings)]):
    yield settings


async def _get_token(authorization: Annotated[str, Header()] = "") -> str:
    return authorization


async def _get_user(
    token: Annotated[str, Depends(_get_token)], session: Annotated[str, Depends(_get_session)]
) -> tuple[str, str]:
    return token, session


async def _check_permissions(user: Annotated[tuple[str, str], Depends(_get_user)]) -> None:
    pass


async def _get_filters(
    filters: Annotated[_Filters, Query()], session: Annotated[str, Depends(_get_session)]
) -> _Filters:
    return filters


def _create_router(route_count: int) -> tuple[VersionedAPIRouter, list[type[BaseModel]]]:
    router = VersionedAPIRouter()
    models: list[type[BaseModel]] = []
    for index in range(-(-route_count // _ROUTES_PER_MODEL)):
        fields: dict[str, Any] = {
            f"field_{i}": (Optional[_Address] if i % 2 else int, Field(default=None if i % 2 else 0, alias=f"field{i}"))
            for i in range(15)
        }
        model = create_model(f"Model{index}", **fields)
        models.append(model)
        dependencies = [Depends(_check_permissions)]

        @router.post(f"/{index}", response_model=model, dependencies=dependencies)
        async def create(
            body: model,  # ty: ignore[invalid-type-form]
            user: Annotated[tuple[str, str], Depends(_get_user)],
        ) -> Any:
            return body

        @router.get(f"/{index}/{{item_id}}", response_model=model, dependencies=dependencies)
        async def get(
            item_id: int, user: Annotated[tuple[str, str], Depends(_get_user)], model: type[BaseModel] = Depends(lambda m=model: m)
        ) -> Any:
            return model()

        @router.get(
            f"/{index}",
            response_model=list[model],  # ty: ignore[invalid-type-form]
            dependencies=dependencies,
        )
        async def list_all(
            filters: Annotated[_Filters, Depends(_get_filters)], user: Annotated[tuple[str, str], Depends(_get_user)]
        ) -> Any:
            return []

    return router, models


def _create_change(index: int, model: type[BaseModel]) -> type[VersionChange]:
    @convert_request_to_next_version_for(model)
    def convert_request(request: RequestInfo) -> None:
        request.body["field0"] = request.body.pop("old")

    @convert_response_to_previous_version_for(model)
    def convert_response(response: ResponseInfo) -> None:
        response.body["old"] = response.body.pop("field0")

    return type(VersionChange)(
        f"Change{index}",
        (VersionChange,),
        {
            "description": "Rename a field",
            "instructions_to_migrate_to_previous_version": (schema(model).field("field_0").had(name="old", alias="old"),),
            "convert_request": convert_request,
            "convert_response": convert_response,
        },
    )


def _get_memory() -> float:
    pages = int(Path("/proc/self/statm").read_text().split()[1])
    return pages * 4096 / 1e6


def _measure(mode: str, route_count: int, version_count: int) -> dict[str, float]:
    flags = MODES[mode]
    router, models = _create_router(route_count)
    # Each version changes another model, so the older a version is, the more of its routes are changed
    versions = [
        Version(
            datetime.date(2000 + version_count - i, 1, 1).isoformat(),
            *([_create_change(i, models[i % len(models)])] * (i < version_count - 1)),
        )
        for i in range(version_count)
    ]
    gc.collect()
    memory, start = _get_memory(), time.perf_counter()
    app = Cadwyn(
        versions=VersionBundle(*versions),
        serve_unchanged_routes_natively=flags.get("serve_unchanged_routes_natively", False),
        run_dependencies_only_once=flags.get("run_dependencies_only_once", False),
        migrate_bodies_of_dependencies_by_schema=flags.get("migrate_bodies_of_dependencies_by_schema", False),
    )
    app.generate_and_include_versioned_routers(router)
    with TestClient(app) as client:
        response = client.post("/0", json={"old": 1}, headers={"x-api-version": versions[-1].value})
    seconds = time.perf_counter() - start
    if response.json()["old"] != 1:
        raise ValueError(response.text)
    gc.collect()
    return {"seconds": seconds, "megabytes": _get_memory() - memory}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--routes", type=int, default=60)
    parser.add_argument("--versions", type=int, default=10)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--measure", choices=MODES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.measure:
        print(json.dumps(_measure(args.measure, args.routes, args.versions)))
        return
    results: dict[str, list[dict[str, float]]] = {mode: [] for mode in args.modes}
    for _ in range(args.repeat):
        for mode, runs in results.items():
            command = [sys.executable, __file__, "--measure", mode, "--routes", str(args.routes)]
            output = subprocess.run(  # noqa: S603
                [*command, "--versions", str(args.versions)], check=True, stdout=subprocess.PIPE
            ).stdout
            runs.append(json.loads(output))
    print(f"{args.routes} routes in {args.versions} versions, the best of {args.repeat}")
    for mode, runs in results.items():
        print(
            f"{mode:12} {min(run['seconds'] for run in runs):6.2f} s "
            f"{min(run['megabytes'] for run in runs):6.0f} MB"
        )


if __name__ == "__main__":
    main()
