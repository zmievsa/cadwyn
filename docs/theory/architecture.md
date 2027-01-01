# Architecture

This page describes how Cadwyn works inside, at the level you need to change it. It doesn't repeat how to use Cadwyn: the [concepts](../concepts/index.md) pages cover that. For why Cadwyn works this way and what it has already decided, read [Design decisions and trade-offs](design_decisions.md).

## The big picture

You write one version of the app, called HEAD. Each older version is described only by how it differs from the next newer one, in version changes. From these, Cadwyn builds two things:

1. Before the first request, it generates a copy of the models and the routes for every version.
2. On every request, it validates the request with the routes of the client's version, migrates it up to HEAD, calls your HEAD endpoint, and migrates the response back down to the client's version.

So your business logic only ever sees HEAD, and every version's OpenAPI comes from real FastAPI routes.

## Where the code lives

| Module | What it does |
| --- | --- |
| `cadwyn-core/cadwyn_core/structure/versions/` | `VersionChange`, `Version`, and `HeadVersion` (`_changes.py`), and `VersionBundle` (`_bundle.py`). `_migrations.py` has the loops that run request and response migrations, which routes, `migrate_request()`, `migrate_response()`, and `migrate_response_body()` share, and `_migration_targets.py` picks the migrations by schema. |
| `cadwyn/structure/versions/` | The submodules that run the migrations during a request, which need FastAPI (`_versioned()` in `_versioned_endpoints.py` and the functions it calls): `_requests.py` and `_responses.py` run them, and most of the rest prepare request bodies, forms, and files for the HEAD version. The package also has every name of `cadwyn_core.structure.versions`, as the same objects, and its other submodules are their old names. |
| `cadwyn-core/cadwyn_core/structure/schemas.py`, `enums.py`, `endpoints.py` | The `schema()`, `enum()`, and `endpoint()` instructions. They only hold data: the generators apply them. |
| `cadwyn-core/cadwyn_core/structure/data.py` | `RequestInfo`, `ResponseInfo`, and the `convert_request_to_next_version_for()` and `convert_response_to_previous_version_for()` migrations. |
| `cadwyn-core/cadwyn_core/schema_generation/` | Copies of models and enums for every version. `_versioned_models.py` has `generate_versioned_models()`, `migrate_request()`, `migrate_response()`, and `migrate_response_body()`, and `_schema_generator.py` has `SchemaGenerator`. `_models.py`, `_fields.py`, and `_enums.py` describe models, fields, and enums, and `_instructions.py` applies schema instructions to them. `_annotation_transformer.py` replaces models in annotations with their copies, `_annotation_evaluation.py` evaluates annotations, `_callables.py` copies endpoints and dependencies, and `_generics.py` and `_references.py` handle generics and models that refer to each other. |
| `cadwyn/_engine/` | How routes work with the settings of the [Cadwyn 10 behavior](../concepts/cadwyn_10_behavior.md). `_routes.py` decides which directions of a route are unchanged and builds its handler, `_dependants.py` builds the trees of dependencies that FastAPI solves before and after the request migrations, and `_param_reads.py` finds out whether a migration has changed what a dependency had already read. `_invalid_requests.py` runs the dependencies that FastAPI would still run for an invalid request. `_dependency_bodies.py` finds out what the migrations get for the bodies that only dependencies declare, and which migrations by schema run for them. `_body_types.py` compares the types that several params declare for the same body, `_dump_validation.py` gives the HEAD route the validators that also read the keys of Cadwyn's dumps, and warns about the fields that get lost, `_unversioned_types.py` finds the types, such as dataclasses, that have the latest models in older versions, and `_app_dependencies.py` warns if the dependencies of the app can read other values from the body than the endpoints. |
| `cadwyn/route_generation.py` | Copies of routes for every version: `generate_versioned_routers()` and `VersionedAPIRouter`. |
| `cadwyn/applications.py` | `Cadwyn`, the FastAPI app. It wires everything together and serves the OpenAPI and docs pages of every version. |
| `cadwyn/middleware.py` | `VersionPickingMiddleware` and the version managers that read the version from a header or the path. `URLVersionManager` reads it from the version path parameter of the route that each version's router would pick, and hands that route to `_RootCadwynAPIRouter` so it isn't matched twice. If no versioned route matches, it uses the first version anywhere in the URL. The middleware picks the version of HTTP requests; `_RootCadwynAPIRouter` picks it for WebSockets with the same manager. |
| `cadwyn/routing.py` | `_RootCadwynAPIRouter`, which sends a request to the routes of its version. |
| `cadwyn/dependencies.py`, `cadwyn/_internal/context_vars.py` | `current_dependency_solver()` and the context variables behind it. |
| `cadwyn-core/` | `cadwyn-core`, the package of Cadwyn's versioning without FastAPI, which `cadwyn` depends on in exactly the same version ([#203](https://github.com/zmievsa/cadwyn/issues/203)). It has `structure/` and `schema_generation/` (above), `exceptions.py` with the errors that they raise, `_utils.py` with helpers, `_asts.py`, which renders values as code and inspects annotations, and `_stand_ins.py`, which gives its modules the classes of Starlette and FastAPI that their annotations name, so that `typing.get_type_hints()` can resolve them: Starlette's classes if it's installed, the classes of what Cadwyn gives instead of their objects or stand-ins without it, and stand-ins for FastAPI's. `__init__.py` exports its public API. It must not import `cadwyn`, and `cadwyn-core/tests/`, which the `standalone` tox environment runs, check that it works when it's installed on its own. |
| `cadwyn/_utils.py`, `cadwyn/_asts.py`, `cadwyn/structure/`, `cadwyn/schema_generation/` | The old names of what moved to `cadwyn-core`. Each moved module puts itself into `sys.modules` under its old name, so both names are the same module object. `cadwyn.structure`, `cadwyn.structure.versions`, and `cadwyn.schema_generation` stay packages of their own, as `cadwyn.structure.versions` still has the submodules that need FastAPI. `keep_names_of_moved_package()` in `cadwyn/_internal/old_names.py` gives them every name of the moved packages. |
| `cadwyn/exceptions.py` | The errors of the FastAPI integration and the CLI, and the errors of `cadwyn-core`, which it imports, so they're the same classes under both names. |
| `cadwyn/_internal/fastapi_bindings.py` | What the FastAPI integration gives the modules that standalone use will be built from ([#203](https://github.com/zmievsa/cadwyn/issues/203)), which don't import FastAPI: the modules of `cadwyn_core`. It replaces the stand-ins for FastAPI's classes in their annotations with FastAPI's classes, gives `ResponseInfo.set_cookie()` and `delete_cookie()` the signatures of Starlette's, and imports the submodules of `cadwyn.structure.versions` that migrate requests and responses in routes. `tests/test_imports_without_fastapi.py` checks that the others work without FastAPI. |
| `cadwyn/__main__.py`, `_render.py` | The `cadwyn render` CLI, which prints a version's copies of models as code with `cadwyn_core._asts`. |

`cadwyn.structure.versions` and `cadwyn.schema_generation` used to be single modules. `present_private_submodules_as_package()` gives every object in their private submodules the package as its `__module__`: `cadwyn_core.schema_generation`, `cadwyn_core.structure.versions` for the objects that moved there, and `cadwyn.structure.versions` for the others. Their `__init__.py` files export only the public names, so Cadwyn's own code imports private names from the submodules.

## Versions and version changes

A `VersionBundle` lists the versions from newest to oldest, optionally after a `HeadVersion`. `VersionBundle.versions` keeps that order, and `VersionBundle.reversed_versions` goes from oldest to newest. The oldest version can't have version changes, and each version change belongs to exactly one version.

The changes of a version describe how to turn that version into the previous, older one. When a `VersionChange` subclass is created, `VersionChange.__init_subclass__()` checks it and sorts its instructions by kind:

* `instructions_to_migrate_to_previous_version` goes into `alter_schema_instructions`, `alter_enum_instructions`, and `alter_endpoint_instructions`.
* The request and response migrations in the class body go into `alter_request_by_schema_instructions`, `alter_request_by_path_instructions`, `alter_response_by_schema_instructions`, and `alter_response_by_path_instructions`.

Schema generation and route generation read only these sorted attributes. See [Version changes](../concepts/version_changes.md) for how users write them.

## Schema generation

`generate_versioned_models()` returns a `SchemaGenerator` for every version:

1. It wraps the models and enums that schema and enum instructions or request migrations by schema mention (`VersionBundle.versioned_schemas` and `versioned_enums`) into an editable description of the class: a `_PydanticModelWrapper` (fields, annotations, validators, and bases) or an `_EnumWrapper` (members). Other models are wrapped when they are first needed.
2. It applies the `HeadVersion` instructions to these wrappers. Then it goes through the versions from newest to oldest. For each version, it saves a copy of the current wrappers in that version's `SchemaGenerator`, and then applies that version's schema and enum instructions so that the next, older version sees them.
3. `SchemaGenerator[Model]` returns the version's copy of `Model` and creates it on first use. The copy is a new class built from the wrapper with the model's own metaclass. The models it refers to (in fields, bases, and so on) are replaced by their copies for the same version. The type args of generics, such as `Item` in `Page[Item]`, are replaced only if they reach a model or enum with instructions, and some shapes keep the HEAD classes (see `_should_version_generic_args()` and the [known limitations](design_decisions.md#known-limitations)). The copy keeps a link to its HEAD model in `__cadwyn_original_model__`.

Cadwyn copies every model for every version, even models without instructions, because the copies differ from HEAD in small ways that older versions rely on, such as their OpenAPI names. The exceptions are enums and models in reference cycles whose copies would be the same as HEAD: enum members must stay the same objects, and a cycle can only be copied as a whole (`_CycleCopier`). `SchemaGenerator._needs_copy()` makes this decision. See [Schema migrations](../concepts/schema_migrations.md), [Enum migrations](../concepts/enum_migrations.md), and [Schema generation](../concepts/schema_generation.md) for the user's side.

## Route generation

`Cadwyn.generate_and_include_versioned_routers()` only collects your routers. Cadwyn generates the routes before the first request, when the app gets its first ASGI call (`Cadwyn._cadwyn_initialize()`). It calls `generate_versioned_routers()` in `route_generation.py`, which works like schema generation, with a router instead of models:

1. It copies your router once as the HEAD router. Cadwyn never serves the HEAD router directly. It keeps it to call your endpoints with HEAD data.
2. It goes through the versions from newest to oldest with another copy of the router. For each version, it:
    1. replaces the models in the response models, dependencies, and endpoint signatures of every route with the version's copies from its `SchemaGenerator`, and rebuilds FastAPI's dependants for them;
    2. links the request and response migrations by path of the version's changes to the matching HEAD routes;
    3. saves the router as the router of this version;
    4. copies it and applies the version's endpoint instructions to get the routes of the previous version. `endpoint(...).didnt_exist` tags a route as deleted instead of removing it, `endpoint(...).existed` removes the tag (routes marked with `@router.only_exists_in_older_versions` start tagged), and `endpoint(...).had(...)` changes the route's attributes.
3. Because routes are only tagged and never removed during this loop, every route keeps its index in every copy. Cadwyn uses that index to find the HEAD route of each versioned route. It wraps the endpoint of every versioned route, including the routes of the newest version, with `_versioned()`, which holds both routes.
4. Finally, it drops the routes tagged as deleted.

`Cadwyn` then adds each version's router to `_RootCadwynAPIRouter.versioned_routers`, with a dependency that documents the version header or path parameter in OpenAPI. `Cadwyn.openapi_jsons()` builds each version's OpenAPI from that version's routes. See [Endpoint migrations](../concepts/endpoint_migrations.md) for the user's side.

## The path of a request

```mermaid
sequenceDiagram
    participant C as Client
    participant M as VersionPickingMiddleware
    participant R as _RootCadwynAPIRouter
    participant F as FastAPI route of the client's version
    participant W as Cadwyn's endpoint wrapper
    participant E as Your HEAD endpoint
    C->>M: request with version 2000-01-01
    M->>R: store the version in api_version_var
    R->>F: pick the routes of 2000-01-01
    F->>W: validate with the 2000-01-01 models
    W->>W: migrate the request up to HEAD
    W->>W: validate again with the HEAD route
    W->>E: call with HEAD arguments
    E-->>W: HEAD response
    W->>W: migrate the response down to 2000-01-01
    W-->>F: response body
    F-->>C: serialize with the 2000-01-01 response model
```

1. `VersionPickingMiddleware` reads the version with a `HeaderVersionManager` or a `URLVersionManager`, falls back to `api_version_default_value`, and stores the version in `VersionBundle.api_version_var`. It also returns the version that was used in the response header.
2. `_RootCadwynAPIRouter` picks the routes: the unversioned routes if there's no version, the version's routes if it exists, or else, for date versions, the routes of the closest older version ([waterfalling](../concepts/api_version_parameter.md#api-version-waterfalling)). If the middleware used the default version, the router tries the unversioned routes before that version's routes. If none of these routes matches, it tries the [frontends](../concepts/main_app.md#serving-a-frontend).
3. The matched route is an ordinary FastAPI route of that version. FastAPI validates the request with the version's models and solves its dependencies, and then calls the route's endpoint, which is Cadwyn's wrapper.
4. The wrapper turns the validated body back into data (or reads the raw body or form, without the keys that only newer models read, see `_remove_hidden_fields()`) and puts it in a `RequestInfo`. `_migrate_request()` runs the request migrations of every version newer than the client's, from oldest to newest. They get the values that the serializers of the models return, e.g. a mask instead of a password. After the migrations, Cadwyn puts the values that the client sent back wherever the migrations left the serialized ones, even under another key (`_Replacements`). It only does so for fields that HEAD validates exactly like the client's version, and it never matches these values by equality, because the same mask can stand for the values of several users. A body that is a container of models, such as `list[Model]`, keeps the models of the client's version for the migrations. After the migrations, Cadwyn turns each of these models into the data of its set fields and extra keys, because FastAPI would read the models by their attributes (`from_attributes=True`) and lose their extra keys and set fields. It does so only where the body schemas of both the client's version and the HEAD version have models of the same class, through lists, dicts, and unions only, and only if every param of the HEAD version's dependencies that reads the body would validate it the same way and the app has no dependency overrides.
5. It then solves the dependencies of the HEAD route with FastAPI's `solve_dependencies()`. This validates the migrated request with the HEAD models and runs the dependencies a second time ([dependency re-execution](../concepts/version_changes.md#dependency-re-execution-warning)). If this validation fails, a migration is wrong, so Cadwyn raises `CadwynHeadRequestValidationError` instead of returning a 422.
6. It calls your endpoint with the HEAD arguments.
7. It puts the result, or the `HTTPException` that the endpoint raised, in a `ResponseInfo`. `VersionBundle._migrate_response()` runs the response migrations of every version newer than the client's, from newest to oldest. It migrates error responses only if the migration sets `migrate_http_errors=True`. The migrations get the models that the endpoint returned as `model_dump(by_alias=True)`. After the migrations, Cadwyn takes care of the values in these dumps that FastAPI wouldn't send and that the migrations left as they were (`_find_returned_values()`):
    * where the response has no type, e.g. without a response model or in an `Any` field, it puts in what `model_dump(mode="json")` has instead, because serializers for JSON only (`when_used="json"`) don't change the other dump. We only use the JSON for the values that a serializer has changed, because FastAPI writes some types in another format than pydantic there, e.g. `Decimal`, and clients rely on it;
    * where a response model takes extra keys, it leaves out the fields that only the class of the returned object has, because these aren't extra keys. The fields that the model has in the client's version or in the newest one stay.
8. If the endpoint returned a body rather than a `Response`, FastAPI serializes the migrated body with the response model of the client's version.
9. After the response and its background tasks, `_RootCadwynAPIRouter` closes FastAPI's uploads by exiting FastAPI's file stack (`scope["fastapi_middleware_astack"]`) itself. It shields this from cancellation, because `VersionPickingMiddleware` (a `BaseHTTPMiddleware`) cancels the request when the client disconnects, which would interrupt FastAPI's own closing of the files. It passes on the request's exception, like `async with` would. Then `Cadwyn.__call__` closes the uploads that are still open, including the ones that migrations put into the form. Both stop waiting after three seconds, except for the close of a file on disk: Starlette runs it in a worker thread that can't be cancelled, so they wait until it returns.

With the settings of the [Cadwyn 10 behavior](../concepts/cadwyn_10_behavior.md), route generation gives the route a handler from `cadwyn/_engine/` instead of the wrapper. If the request and the response are both unchanged, it's the handler that FastAPI makes for the HEAD route. Otherwise:

1. FastAPI validates the request with the version's models and runs its dependencies. With `run_dependencies_only_once`, it only runs the ones before the first one that has to see the migrated request. The others have a stand-in in this step, which only has their params, and remembers that they are valid. If the request is invalid, `cadwyn/_engine/_invalid_requests.py` migrates it and runs the ones whose params are valid, because FastAPI would. If a migration fails, or the body is invalid, it only runs the ones that don't need the migrated request. We keep the results of the ones that ran for step 3.
2. The request migrations run.
3. FastAPI's `solve_dependencies()` solves HEAD's tree on the migrated request. With `run_dependencies_only_once`, this tree only has the dependencies that didn't run in step 1, and first fails if a migration has changed what those had read. The body is the same dump that HEAD validates without these settings.
4. The endpoint runs, then the response migrations, and FastAPI validates and serializes the result with the version's response model.

Migrations by schema run only when the schema is the route's body or response model itself, or a member of a union that is. For a union, the wrapper picks the member that the validated body is (`_get_union_member_of_body()`), or the member whose model the endpoint returns an object of (`_get_union_member_of_response()`). `_get_schema_migration_target()` decides what a route's migrations are looked up by. Migrations by path run for the HEAD routes that route generation linked to them. With `migrate_bodies_of_dependencies_by_schema`, `BodyTargets` in `cadwyn/_engine/_dependency_bodies.py` decides what the body is looked up by instead if only dependencies declare it, separately for each version change, because the versions of a route can have different dependencies. It also picks the param of a dependency (`body_reader`) that we migrate the body with as if the endpoint declared it, also with `run_dependencies_only_once`, if the endpoint declares the body as a model with fewer fields. FastAPI only gives the validated body to the dependency, so we validate the body once more for the migrations. See [Data migrations](../concepts/version_changes.md#data-migrations) for how users write migrations, and [Costs of the architecture](design_decisions.md#costs-of-the-architecture) for what this design costs.

A route that no version change touches should behave exactly like plain FastAPI: Cadwyn should not be stricter or safer than FastAPI or Pydantic. `tests/test_fastapi_equivalence.py` checks this. Each of its cases has one route and an app with two versions whose version change touches only a schema that the route doesn't use. The few cases whose version change must change a model or enum of the route compare only the newer version, which no version change touches. It sends a request to plain FastAPI and to each compared version, checks that the route of that version served it, and compares the status, the content type, and the bytes of the body, and what the endpoint, its dependencies, and its background tasks did. `_FASTAPI_DEVIATIONS` lists the cases that still differ today, with the reason and the issue, and may only shrink.

### WebSocket connections

`VersionPickingMiddleware` is a `BaseHTTPMiddleware`, so it passes WebSocket connections through untouched. Unless something else already set `api_version_var`, `_RootCadwynAPIRouter` picks the version of a socket itself. It first tries the unversioned routes. If none matches, it reads the version with the same `HeaderVersionManager` or `URLVersionManager`, falls back to a constant `api_version_default_value`, and picks the routes with the same waterfalling as HTTP (only for header and default versions). It closes the connection with code `1008` before acceptance if there is no version, a date version is invalid, or no version's routes match. It sets `api_version_var` before the route's dependencies run and restores it after the connection ends. The route then runs only that version's dependencies and endpoint: Cadwyn doesn't wrap WebSocket endpoints, so there are no migrations and no second dependency solve.
