import inspect
import json
import warnings
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import date
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Optional, Union, cast, overload
from urllib.parse import quote

import fastapi
from fastapi import APIRouter, FastAPI, HTTPException, routing
from fastapi.datastructures import Default
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.openapi.utils import get_openapi
from fastapi.params import Depends
from fastapi.responses import HTMLResponse
from fastapi.routing import _EffectiveRouteContext, _IncludedRouter, _iter_routes_with_context
from fastapi.templating import Jinja2Templates
from fastapi.utils import generate_unique_id
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route
from starlette.types import Lifespan, Receive, Scope, Send
from typing_extensions import Self, assert_never, deprecated, override

from cadwyn._internal.context_vars import CURRENT_DEPENDENCY_SOLVER_VAR
from cadwyn.changelogs import _CHANGELOG_DEPRECATION_MESSAGE, CadwynChangelogResource, _generate_changelog
from cadwyn.exceptions import CadwynStructureError
from cadwyn.middleware import (
    APIVersionFormat,
    APIVersionLocation,
    HeaderVersionManager,
    URLVersionManager,
    VersionPickingMiddleware,
    _generate_api_version_dependency,
)
from cadwyn.route_generation import copy_route, generate_versioned_routers
from cadwyn.routing import _RootCadwynAPIRouter
from cadwyn.structure import VersionBundle

if TYPE_CHECKING:
    from enum import Enum

    from cadwyn.structure.common import VersionType

CURR_DIR = Path(__file__).resolve()
logger = getLogger(__name__)
_OPENAPI_PREFIX_REMOVAL_MESSAGE = (
    "`openapi_prefix` is deprecated, and FastAPI 0.145.0 removed it, so Cadwyn can only pass it to older versions "
    "of FastAPI. Configure the root path of your server instead, or use `root_path`."
)
_FASTAPI_ACCEPTS_OPENAPI_PREFIX = "openapi_prefix" in inspect.signature(FastAPI.__init__).parameters


def _get_effective_include_in_schema(route: BaseRoute, effective_route_context: _EffectiveRouteContext | None) -> bool:
    if effective_route_context is not None:
        starlette_route = effective_route_context.starlette_route
        if starlette_route is not None:
            return bool(getattr(starlette_route, "include_in_schema", False))
        return bool(effective_route_context.include_in_schema)
    return bool(getattr(route, "include_in_schema", False))


def _materialize_routes(routes: Sequence[BaseRoute]) -> list[BaseRoute]:
    return [
        copy_route(route, effective_route_context) if effective_route_context is not None else route
        for route, effective_route_context in _iter_routes_with_context(routes)
    ]


class _RootRouterAttribute:
    """`Cadwyn.router`: reads return Cadwyn's root router, writes accept any `APIRouter` like `FastAPI.router` does.

    `FastAPI.__init__` assigns a plain `APIRouter` to `router`, and Cadwyn replaces it with its root router right after.
    So the attribute must keep accepting the writes that FastAPI allows, while reads stay narrowed for Cadwyn and users.
    A property with a setter would type the same way, but ty 0.0.86 rejects `@override` on its setter and ty 0.0.89
    requires it.
    """

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> Self: ...
    @overload
    def __get__(self, instance: "Cadwyn", owner: type[Any]) -> _RootCadwynAPIRouter: ...
    def __get__(self, instance: "Cadwyn | None", owner: type[Any]) -> "Self | _RootCadwynAPIRouter":
        if instance is None:
            return self
        try:
            return instance.__dict__["router"]
        except KeyError:
            raise AttributeError("router") from None

    def __set__(self, instance: "Cadwyn", value: APIRouter) -> None:
        instance.__dict__["router"] = value

    def __delete__(self, instance: "Cadwyn") -> None:
        try:
            del instance.__dict__["router"]
        except KeyError:
            raise AttributeError("router") from None


class Cadwyn(FastAPI):
    _templates = Jinja2Templates(directory=CURR_DIR.parent / "static")
    router: _RootRouterAttribute = _RootRouterAttribute()

    def __init__(
        self,
        *,
        versions: VersionBundle,
        api_version_header_name: Annotated[
            Union[str, None],
            deprecated(
                "api_version_header_name is deprecated and will be removed in the future. "
                "Use api_version_parameter_name instead."
            ),
        ] = None,
        api_version_location: APIVersionLocation = "custom_header",
        api_version_format: APIVersionFormat = "date",
        api_version_parameter_name: str = "x-api-version",
        api_version_default_value: Union[str, Callable[[Request], Awaitable[str]], None] = None,
        api_version_title: Optional[str] = None,
        api_version_description: Optional[str] = None,
        versioning_middleware_class: type[VersionPickingMiddleware] = VersionPickingMiddleware,
        changelog_url: Annotated[Union[str, None], deprecated(_CHANGELOG_DEPRECATION_MESSAGE)] = "/changelog",
        include_changelog_url_in_schema: Annotated[bool, deprecated(_CHANGELOG_DEPRECATION_MESSAGE)] = True,
        debug: bool = False,
        title: str = "FastAPI",
        summary: Union[str, None] = None,
        description: str = "",
        version: str = "0.1.0",
        openapi_url: Union[str, None] = "/openapi.json",
        openapi_tags: Union[list[dict[str, Any]], None] = None,
        servers: Union[list[dict[str, Union[str, Any]]], None] = None,
        dependencies: Union[Sequence[Depends], None] = None,
        default_response_class: type[Response] = JSONResponse,
        redirect_slashes: bool = True,
        routes: Union[list[BaseRoute], None] = None,
        docs_url: Union[str, None] = "/docs",
        redoc_url: Union[str, None] = "/redoc",
        swagger_ui_oauth2_redirect_url: Union[str, None] = "/docs/oauth2-redirect",
        swagger_ui_init_oauth: Union[dict[str, Any], None] = None,
        middleware: Union[Sequence[Middleware], None] = None,
        exception_handlers: (
            Union[
                dict[
                    Union[int, type[Exception]],
                    Callable[[Request, Any], Coroutine[Any, Any, Response]],
                ],
                None,
            ]
        ) = None,
        on_startup: Union[Sequence[Callable[[], Any]], None] = None,
        on_shutdown: Union[Sequence[Callable[[], Any]], None] = None,
        lifespan: Union[Lifespan[Self], None] = None,
        terms_of_service: Union[str, None] = None,
        contact: Union[dict[str, Union[str, Any]], None] = None,
        license_info: Union[dict[str, Union[str, Any]], None] = None,
        openapi_prefix: Annotated[str, deprecated(_OPENAPI_PREFIX_REMOVAL_MESSAGE)] = "",
        root_path: str = "",
        root_path_in_servers: bool = True,
        responses: Union[dict[Union[int, str], dict[str, Any]], None] = None,
        callbacks: Union[list[BaseRoute], None] = None,
        webhooks: Union[APIRouter, None] = None,
        deprecated: Union[bool, None] = None,
        include_in_schema: bool = True,
        swagger_ui_parameters: Union[dict[str, Any], None] = None,
        swagger_js_url: str = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js",
        swagger_css_url: str = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css",
        swagger_favicon_url: str = "https://fastapi.tiangolo.com/img/favicon.png",
        redoc_js_url: str = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js",
        redoc_favicon_url: str = "https://fastapi.tiangolo.com/img/favicon.png",
        generate_unique_id_function: Callable[[routing.APIRoute], str] = Default(  # noqa: B008
            generate_unique_id
        ),
        separate_input_output_schemas: bool = True,
        strict_content_type: bool = True,
        **extra: Any,
    ) -> None:
        self.versions = versions
        self._cadwyn_initialized = False
        # By version: the settings and the routes that the document is for, and the document
        self._cached_openapis: dict[str, tuple[str, list[BaseRoute], dict[str, Any]]] = {}

        if api_version_header_name is not None:
            warnings.warn(
                "api_version_header_name is deprecated and will be removed in the future. "
                "Use api_version_parameter_name instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            api_version_parameter_name = api_version_header_name
        if changelog_url is not None:
            warnings.warn(
                _CHANGELOG_DEPRECATION_MESSAGE,
                DeprecationWarning,
                stacklevel=2,
            )
        if api_version_default_value is not None and api_version_location == "path":
            raise CadwynStructureError(
                "You tried to pass an api_version_default_value while putting the API version in Path. "
                "This is not currently supported by Cadwyn. "
                "Please, open an issue on our github if you'd like to have it."
            )
        # FastAPI 0.145.0 removed openapi_prefix, so we only forward it when it is set
        if openapi_prefix:
            if not _FASTAPI_ACCEPTS_OPENAPI_PREFIX:  # pragma: no cover # FastAPI >= 0.145
                raise TypeError(_OPENAPI_PREFIX_REMOVAL_MESSAGE)
            warnings.warn(_OPENAPI_PREFIX_REMOVAL_MESSAGE, DeprecationWarning, stacklevel=2)
            extra["openapi_prefix"] = openapi_prefix

        super().__init__(
            debug=debug,
            title=title,
            summary=summary,
            description=description,
            version=version,
            openapi_tags=openapi_tags,
            servers=servers,
            dependencies=dependencies,
            default_response_class=default_response_class,
            redirect_slashes=redirect_slashes,
            openapi_url=None,
            docs_url=None,
            redoc_url=None,
            swagger_ui_oauth2_redirect_url=swagger_ui_oauth2_redirect_url,
            swagger_ui_init_oauth=swagger_ui_init_oauth,
            middleware=middleware,
            exception_handlers=exception_handlers,
            on_startup=on_startup,
            on_shutdown=on_shutdown,
            lifespan=lifespan,
            terms_of_service=terms_of_service,
            contact=contact,
            license_info=license_info,
            root_path=root_path,
            root_path_in_servers=root_path_in_servers,
            responses=responses,
            callbacks=callbacks,
            webhooks=webhooks,
            deprecated=deprecated,
            include_in_schema=include_in_schema,
            swagger_ui_parameters=swagger_ui_parameters,
            generate_unique_id_function=generate_unique_id_function,
            separate_input_output_schemas=separate_input_output_schemas,
            strict_content_type=strict_content_type,
            **extra,
        )

        self._versioned_webhook_routers: dict[VersionType, APIRouter] = {}
        self._latest_version_router = APIRouter(dependency_overrides_provider=self)

        self.changelog_url = changelog_url
        self.include_changelog_url_in_schema = include_changelog_url_in_schema

        self.docs_url = docs_url
        self.redoc_url = redoc_url
        self.openapi_url = openapi_url
        self.redoc_url = redoc_url
        self.swagger_js_url = swagger_js_url
        self.swagger_css_url = swagger_css_url
        self.swagger_favicon_url = swagger_favicon_url
        self.redoc_js_url = redoc_js_url
        self.redoc_favicon_url = redoc_favicon_url

        # NOTE: lifespan/on_startup/on_shutdown are intentionally NOT included here. This dict is reused to
        # construct the unversioned and versioned child routers, which are then merged into the root router via
        # include_router. FastAPI's include_router merges lifespans and re-registers startup/shutdown handlers,
        # so including them here would run the user's lifespan/handlers once per child router (see issue #372).
        # They belong solely to the root router and are passed to it explicitly below.
        self._kwargs_to_router: dict[str, Any] = {
            "routes": routes,
            "redirect_slashes": redirect_slashes,
            "dependency_overrides_provider": self,
            "default_response_class": default_response_class,
            "dependencies": dependencies,
            "callbacks": callbacks,
            "deprecated": deprecated,
            "include_in_schema": include_in_schema,
            "responses": responses,
            "generate_unique_id_function": generate_unique_id_function,
            "strict_content_type": strict_content_type,
        }
        self.api_version_format = api_version_format
        self._api_version_location: APIVersionLocation = api_version_location
        self._api_version_has_default_value = api_version_default_value is not None
        self.api_version_parameter_name = api_version_parameter_name
        self.api_version_pythonic_parameter_name = api_version_parameter_name.replace("-", "_")
        self.api_version_title = api_version_title
        self.api_version_description = api_version_description
        if api_version_location == "custom_header":
            self._api_version_manager = HeaderVersionManager(api_version_parameter_name=api_version_parameter_name)
            self._api_version_fastapi_depends_class = fastapi.Header
        elif api_version_location == "path":
            self._api_version_manager = URLVersionManager(possible_version_values=self.versions._version_values_set)
            self._api_version_fastapi_depends_class = fastapi.Path
        else:
            assert_never(api_version_location)
        # TODO: Add a test validating the error message when there are no versions
        default_version_example = next(iter(self.versions._version_values_set))
        if api_version_format == "date":
            self.api_version_validation_data_type = date
        elif api_version_format == "string":
            self.api_version_validation_data_type = str
        else:
            assert_never(default_version_example)
        self.router = _RootCadwynAPIRouter(
            **self._kwargs_to_router,
            # FastAPI has them since 0.165.0
            **({"form_limits": form_limits} if (form_limits := getattr(self.router, "form_limits", None)) else {}),
            on_startup=on_startup,
            on_shutdown=on_shutdown,
            lifespan=lifespan,
            api_version_parameter_name=api_version_parameter_name,
            api_version_var=self.versions.api_version_var,
            api_version_format=api_version_format,
        )
        unversioned_router = APIRouter(**self._kwargs_to_router)
        self._add_utility_endpoints(unversioned_router)
        self._add_default_versioned_routers()
        route_count_before_include = len(self.router.routes)
        unversioned_route_count_before_include = len(self.router.unversioned_routes)
        self.include_router(unversioned_router)
        utility_routes = _materialize_routes(self.router.routes[route_count_before_include:])
        self.router.routes[route_count_before_include:] = utility_routes
        self.router.unversioned_routes[unversioned_route_count_before_include:] = utility_routes
        self.router._mark_routes_changed()
        self.add_middleware(
            versioning_middleware_class,
            api_version_parameter_name=api_version_parameter_name,
            api_version_manager=self._api_version_manager,
            api_version_var=self.versions.api_version_var,
            api_version_default_value=api_version_default_value,
        )
        if self.api_version_format == "date" and (
            sorted(self.versions.versions, key=lambda v: v.value, reverse=True) != list(self.versions.versions)
        ):
            raise CadwynStructureError(
                "Versions are not sorted correctly. Please sort them in descending order.",
            )

    # The parameters must be explicit: uvicorn treats any app that can be called without arguments as an app factory
    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._cadwyn_initialized:
            self._cadwyn_initialize()
        # The request can start in the context of another one that calls this app
        solver_of_context = CURRENT_DEPENDENCY_SOLVER_VAR.get("fastapi")
        CURRENT_DEPENDENCY_SOLVER_VAR.set("fastapi")
        try:
            await super().__call__(scope, receive, send)
        finally:
            CURRENT_DEPENDENCY_SOLVER_VAR.set(solver_of_context)

    def _cadwyn_initialize(self) -> None:
        try:
            generated_routers = generate_versioned_routers(
                self._latest_version_router,
                webhooks=self.webhooks,
                versions=self.versions,
                api_version_parameter_name=self.api_version_parameter_name,
                api_version_location=self._api_version_location,
            )
        except RecursionError as e:
            raise ImportError(
                "You are likely missing an import from typing such as typing.Literal which causes RecursionError"
            ) from e
        for version, router in generated_routers.endpoints.items():
            self._add_versioned_routers(router, version=version)

        for version, router in generated_routers.webhooks.items():
            self._versioned_webhook_routers[version] = router
        self._cadwyn_initialized = True

    def _add_default_versioned_routers(self) -> None:
        for version in self.versions:
            self.router.versioned_routers[version.value] = APIRouter(**self._kwargs_to_router)

    @deprecated(_CHANGELOG_DEPRECATION_MESSAGE)
    def generate_changelog(self) -> CadwynChangelogResource:
        return _generate_changelog(self.versions, self.router)

    def _add_utility_endpoints(self, unversioned_router: APIRouter):
        if self.changelog_url is not None:
            unversioned_router.add_api_route(
                path=self.changelog_url,
                endpoint=self.generate_changelog,  # ty: ignore[deprecated]  # Keep serving the legacy endpoint.
                response_model=CadwynChangelogResource,
                methods=["GET"],
                include_in_schema=self.include_changelog_url_in_schema,
            )

        if self.openapi_url is not None:
            unversioned_router.add_route(
                path=self.openapi_url,
                endpoint=self.openapi_jsons,
                include_in_schema=False,
            )
            if self.docs_url is not None:
                unversioned_router.add_route(
                    path=self.docs_url,
                    endpoint=self.swagger_dashboard,
                    include_in_schema=False,
                )
                if self.swagger_ui_oauth2_redirect_url:

                    async def swagger_ui_redirect(req: Request) -> HTMLResponse:
                        return (
                            get_swagger_ui_oauth2_redirect_html()  # pragma: no cover # unimportant right now but # TODO
                        )

                    self.add_route(
                        self.swagger_ui_oauth2_redirect_url,
                        swagger_ui_redirect,
                        include_in_schema=False,
                    )
            if self.redoc_url is not None:
                unversioned_router.add_route(
                    path=self.redoc_url,
                    endpoint=self.redoc_dashboard,
                    include_in_schema=False,
                )

    def generate_and_include_versioned_routers(self, *routers: APIRouter) -> None:
        for router in routers:
            self._latest_version_router.include_router(router)

    async def openapi_jsons(self, req: Request) -> JSONResponse:
        version = req.query_params.get("version") or req.headers.get(self.router.api_version_parameter_name)

        is_versioned = version is not None and version in self.router.versioned_routers
        if is_versioned:
            routes = self.router.versioned_routers[version].routes
            formatted_version = version
        elif version == "unversioned" and self._there_are_public_unversioned_routes():
            routes = self.router.unversioned_routes
            formatted_version = "unversioned"
        else:
            raise HTTPException(
                status_code=404,
                detail=f"OpenApi file with version `{version}` not found",
            )

        # Add root path to servers when mounted as sub-app or proxy is used
        urls = (server_data.get("url") for server_data in self.servers)
        server_urls = {url for url in urls if url}
        root_path = self._extract_root_path(req)
        if root_path and root_path not in server_urls and self.root_path_in_servers:
            self.servers.insert(0, {"url": root_path})

        webhook_routes = None
        if version is not None and version in self._versioned_webhook_routers:
            webhook_routes = self._versioned_webhook_routers[version].routes

        tags = self._filter_openapi_tags(routes)

        settings: dict[str, Any] = {
            "title": self.title,
            "openapi_version": self.openapi_version,
            "description": self.description,
            "summary": self.summary,
            "terms_of_service": self.terms_of_service,
            "contact": self.contact,
            "license_info": self.license_info,
            "tags": tags,
            "servers": self.servers,
            "separate_input_output_schemas": self.separate_input_output_schemas,
        }
        # Generating the document can take seconds and blocks the event loop, so we only do it again after changes, like
        # FastAPI. The ids of the routes only identify them while we keep the routes alive.
        settings_key = json.dumps(settings, default=repr)
        all_routes = [*routes, *(route for route, _ in _iter_routes_with_context(routes)), *(webhook_routes or ())]
        cached = self._cached_openapis.get(formatted_version)
        if cached is None or cached[0] != settings_key or [*map(id, cached[1])] != [*map(id, all_routes)]:
            openapi = get_openapi(version=formatted_version, routes=routes, webhooks=webhook_routes, **settings)
            # The API version header dependency of versioned routes defaults to their version so that requests
            # without the header still reach them when api_version_default_value or a custom versioning middleware
            # picks their version. FastAPI therefore documents the header as optional, but without
            # api_version_default_value the server returns a 404 for requests without it. We keep the default so that
            # clients generated from OpenAPI keep sending the version of the document.
            if (
                is_versioned
                and self._api_version_location == "custom_header"
                and not self._api_version_has_default_value
            ):
                self._mark_api_version_header_as_required_in_openapi(openapi)
            cached = self._cached_openapis[formatted_version] = settings_key, all_routes, openapi
        return JSONResponse(cached[2])

    def _mark_api_version_header_as_required_in_openapi(self, openapi: dict[str, Any]) -> None:
        # Every route of a versioned document is only reachable with this header, so we also mark it as required
        # when a route declares a header with the same name itself.
        header_name = self.api_version_pythonic_parameter_name.replace("_", "-")
        for path_item in openapi.get("paths", {}).values():
            for operation in path_item.values():
                for parameter in operation.get("parameters", ()):
                    # Parameters from openapi_extra can be references such as {"$ref": "..."} without "in"
                    if parameter.get("in") == "header" and parameter.get("name") == header_name:
                        parameter["required"] = True

    def _there_are_public_unversioned_routes(self):
        return any(
            isinstance(route, Route) and _get_effective_include_in_schema(route, effective_route_context)
            for route, effective_route_context in _iter_routes_with_context(self.router.unversioned_routes)
        )

    def _filter_openapi_tags(self, routes: list[BaseRoute]) -> Union[list[dict[str, Any]], None]:
        if not self.openapi_tags:
            return self.openapi_tags
        used_tags: set[str | Enum] = set()
        for route, effective_route_context in _iter_routes_with_context(routes):
            route_data = cast("Any", effective_route_context or route)
            if isinstance(route, routing.APIRoute) and route_data.include_in_schema:
                used_tags.update(route_data.tags)
        return [tag for tag in self.openapi_tags if tag.get("name") in used_tags]

    async def swagger_dashboard(self, req: Request) -> Response:
        version = req.query_params.get("version")

        if version:
            root_path = self._extract_root_path(req)
            openapi_url = root_path + f"{self.openapi_url}?version={quote(version, safe='')}"
            oauth2_redirect_url = self.swagger_ui_oauth2_redirect_url
            if oauth2_redirect_url:
                oauth2_redirect_url = root_path + oauth2_redirect_url
            return get_swagger_ui_html(
                openapi_url=openapi_url,
                title=f"{self.title} - Swagger UI",
                oauth2_redirect_url=oauth2_redirect_url,
                init_oauth=self.swagger_ui_init_oauth,
                swagger_ui_parameters=self.swagger_ui_parameters,
                swagger_js_url=self.swagger_js_url,
                swagger_css_url=self.swagger_css_url,
                swagger_favicon_url=self.swagger_favicon_url,
            )
        return self._render_docs_dashboard(req, cast("str", self.docs_url))

    async def redoc_dashboard(self, req: Request) -> Response:
        version = req.query_params.get("version")

        if version:
            root_path = self._extract_root_path(req)
            openapi_url = root_path + f"{self.openapi_url}?version={quote(version, safe='')}"
            return get_redoc_html(
                openapi_url=openapi_url,
                title=f"{self.title} - ReDoc",
                redoc_js_url=self.redoc_js_url,
                redoc_favicon_url=self.redoc_favicon_url,
            )

        return self._render_docs_dashboard(req, docs_url=cast("str", self.redoc_url))

    def _extract_root_path(self, req: Request):
        return req.scope.get("root_path", "").rstrip("/")

    def _render_docs_dashboard(self, req: Request, docs_url: str):
        # req.base_url already contains the app root path, so we only take the scheme and host from it
        base_url = f"{req.url.scheme}://{req.url.netloc}{self._extract_root_path(req)}"
        table = {version: f"{base_url}{docs_url}?version={version}" for version in self.router.versions}
        if self._there_are_public_unversioned_routes():
            table |= {"unversioned": f"{base_url}{docs_url}?version=unversioned"}
        return self._templates.TemplateResponse(
            request=req,
            name="docs.html",
            context={"table": table},
        )

    @deprecated("Use generate_and_include_versioned_routers and VersionBundle versions instead")
    def add_header_versioned_routers(
        self,
        first_router: APIRouter,
        *other_routers: APIRouter,
        header_value: str,
    ) -> list[BaseRoute]:
        """Add all routes from routers to be routed using header_value and return the added routes"""
        try:
            date.fromisoformat(header_value)
        except ValueError as e:
            raise ValueError("header_value should be in ISO 8601 format") from e

        return self._add_versioned_routers(first_router, *other_routers, version=header_value)

    def _add_versioned_routers(
        self, first_router: APIRouter, *other_routers: APIRouter, version: str
    ) -> list[BaseRoute]:
        added_routes: list[BaseRoute] = []
        if version not in self.router.versioned_routers:  # pragma: no branch
            self.router.versioned_routers[version] = APIRouter(**self._kwargs_to_router)

        versioned_router = self.router.versioned_routers[version]
        if self.openapi_url is not None:  # pragma: no branch
            versioned_router.add_route(
                path=self.openapi_url,
                endpoint=self.openapi_jsons,
                include_in_schema=False,
            )
            added_routes.append(versioned_router.routes[-1])

        for router in (first_router, *other_routers):
            route_count_before_include = len(versioned_router.routes)
            self.router.versioned_routers[version].include_router(
                router,
                dependencies=[
                    Depends(
                        _generate_api_version_dependency(
                            api_version_pythonic_parameter_name=self.api_version_pythonic_parameter_name,
                            default_value=version,
                            fastapi_depends_class=self._api_version_fastapi_depends_class,
                            validation_data_type=self.api_version_validation_data_type,
                            title=self.api_version_title,
                            description=self.api_version_description,
                        )
                    )
                ],
            )
            newly_added_routes = versioned_router.routes[route_count_before_include:]
            if not any(isinstance(route, _IncludedRouter) for route in router.routes):
                # There is no nested FastAPI include tree to preserve, so Cadwyn can materialize the plain
                # routes here and keep the root router's version bookkeeping stable.
                newly_added_routes = _materialize_routes(newly_added_routes)
                versioned_router.routes[route_count_before_include:] = newly_added_routes
                versioned_router._mark_routes_changed()
            added_routes.extend(newly_added_routes)

        self.router.extend_routes(added_routes)

        return added_routes
