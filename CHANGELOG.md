# Changelog

All notable changes to this project will be documented in this file.
Please follow [the Keep a Changelog standard](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

## [7.4.2]

### Fixed

- **Security:** Clients can no longer set most of the fields that their API version hides, e.g. with `schema(User).field("is_admin").didnt_exist` in an older version or in `HeadVersion`. If a route had several body params, `Body(embed=True)`, or a body that only a dependency declares, Cadwyn passed the client's JSON or form on as it was. So any client could set `is_admin`, without an error or a warning. Now Cadwyn drops the keys of the fields that only newer versions or your latest models have. It does so in models, in their nested models, and in `Optional`, lists, and dicts of models. All other keys, names, and values stay as the client sent them. Routes with a single body param already ignored these fields.
    - **Upgrade notes** for these routes:
        - Request migrations and `await request.json()` no longer have the hidden keys, while `await request.body()` and `await request.form()` still have everything that the client sent. If you check signatures, use `await request.body()`: Cadwyn runs dependencies twice, and `request.json()` can differ in the second run.
        - If your latest model requires a field that a version hides, clients of that version now get a 500 even if they send it, as they always have on routes with a single body param. Set the field in a request migration, or add it to that version with `schema(...).field(...).existed_as(...)`.
        - If a version has a field under another name, e.g. with `schema(User).field("name").had(name="nick")`, Cadwyn drops the newer name too. Clients of that version that already send `name` instead of `nick` now get the default of the field.
    - **Clients can still set hidden fields** where Cadwyn can't tell for sure what a key means, and outside of bodies. To close these cases, give the endpoint a separate model without the field.
        - **Validators:** in models and fields with a `before`, `wrap`, or `plain` validator, and in everything nested in them. This includes models that inherit such a validator, e.g. from a base model of your whole app.
        - **Other types around the model:** in tuples, `Sequence`, `Json[...]`, and unions, e.g. `User | Account` or `User | dict`. Only unions of one model, list, or dict with `None`, `str`, `bool`, numbers, dates, times, and `UUID` are safe.
        - **Different types for the same data:** if the version has another model there, e.g. with `schema(Order).field("user").had(type=OldUser)`, or if another param reads the same data as a type that has the field, e.g. as a plain `dict`.
        - **Special aliases:** in the values of fields whose alias is or contains an `AliasPath`, and if the hidden field reads a value that the version reads for another field.
        - **Any key is welcome or nothing is migrated:** in models with `extra="allow"`, and in models of `Query()`, `Header()`, and `Cookie()` params.
        - **Dataclasses and typed dicts:** in models inside dataclasses, `TypedDict`s, and `NamedTuple`s, on any route, also if it has a single body param. Cadwyn doesn't version these models at all.
        - **Generics:** in models that are type args of a generic model or a `RootModel`, e.g. `Page[User]` or `RootModel[list[User]]`, on any route. This major doesn't version them either.
        - **`Annotated` dependencies whose type doesn't change:** `Annotated[str, Depends(get_user)]` runs `get_user` with your latest models in every version, because `str` is the same in all of them. Write `user: str = Depends(get_user)` or give `get_user` a separate model.
- **Security:** Serializers of request models no longer replace what the client has sent. Cadwyn dumps the body for the migrations, so with a `@field_serializer("password")` that returns `"***"`, the endpoint got `"***"` instead of the password in every version, and a login that compared or stored it accepted any password. Now Cadwyn puts back what the client sent, in JSON and in forms, for the fields of models and the items of lists and dicts in them, unless the case is listed below. Everywhere else the endpoint still gets the serialized value. Migrations still find `"***"` in `request.body`.
    - **Upgrade note:** if your data was written by such an endpoint, e.g. hashes of passwords, it may come from the serialized values, so reset it. A value that a migration sets itself always wins. Serializers no longer normalize the values of requests, e.g. with `value.strip().lower()`: use a validator for that. With Pydantic below 2.12, a value that only fails a constraint after a validator has changed it, e.g. `"  a"` with `AfterValidator(str.strip)` and then `Field(min_length=3)`, now gives a 500, as it always has for fields without a serializer. Before, the endpoint got `"***"`.
    - **`CadwynHeadRequestValidationError`** still has the serialized values, so logs of it don't get the client's password. No serializer runs for the extra keys of a model with `extra="allow"`, though. So if an older version reads the password from other keys than your latest model, and the client sends several of them, `request.body` and the error still have it, as before. If Cadwyn has put back any values of the client, the messages of your own validators are replaced, because they can have these values in them. Only the ones of `PydanticKnownError` stay, so don't put passwords into these.
    - **These stay as they were, so the endpoint still gets the serialized value**, or fails with a 500 if your latest model rejects it. If you hide passwords in dumps, `SecretStr` works everywhere.
        - **Different validation:** fields whose type, constraints, or validators differ between the versions. This includes validators that Cadwyn can't compare, e.g. objects with their own `__getstate__`, nulls that only the older version allows, and fields of another model that only the older version has there. Also values that a validator of a model or its container can have changed, and defaults that a validator uses with `PydanticUseDefault` if the versions have different ones.
        - **Migrations:** values that a migration has computed from a serialized one, rebuilt from JSON, or moved to another field or model, unless it's the new name of the same field. If a request migration runs, also all serialized values that aren't strings or bytes, or that are shorter than two characters, because Python shares these objects. So Cadwyn can't tell whether the migration has set them. This includes a list or dict that its own serializer sorts or rebuilds, e.g. with `sorted([item.model_dump() for item in value], key=...)`. The endpoint then gets all of the masks inside of it.
        - **Other types:** strings, numbers, and other simple values in unions, e.g. `Union[int, Password]` (`Optional[Password]` is fine), values in unions of several models, lists, or dicts, values in tuples, sets, deques, `Sequence[...]`, `Iterable[...]`, `Json[...]`, typed dicts, named tuples, and dataclasses, and with older Pydantic versions in `Mapping[...]`, also if there are models in them, and the extra keys of models with `extra="allow"`. Also fields with an `AliasPath`, and form fields that share an alias with another field. A form field that is a set or tuple itself is fine if no request migration runs.
        - **Left out:** fields that a serializer leaves out or that have `exclude=True` get their default. The same goes for fields with a `serialization_alias` that your latest model doesn't read. In a model with `extra="allow"`, a field with an alias gets its serialized default, e.g. `"***"`, if the client sends the field's name instead of the alias. With older FastAPI versions, a form field still gets its serialized default, e.g. `"***"`, if the client doesn't send it or only sends it with a key that FastAPI ignores, such as the name of a field with an alias.
- **Security:** Migrations no longer change the `Response` or `HTTPException` object that an endpoint returns or raises. If it uses the same object for several requests, such as a cached response, the cookies, headers, status code, and body changes that a migration gave to one client reached the clients after it, in every version. So one user could get the session cookie of another. Now migrations get a copy of the object, also as `ResponseInfo._response`, and its headers no longer keep the API version header of earlier responses either. If no migration runs, the client gets the object of the endpoint itself, as before.
    - **What is protected:** objects of `Response`, `JSONResponse`, `HTMLResponse`, `PlainTextResponse`, `RedirectResponse`, `FileResponse`, and FastAPI's `HTTPException` themselves. Return or raise a new object of any other class for each request, such as `StreamingResponse` and all subclasses, including those from libraries, because its cookies and other changes can otherwise still reach other clients. The same goes for tasks that a migration adds to the `BackgroundTasks` of a response: if the endpoint returns the same object again, they also run for later requests.
    - **Upgrade note:** if something else keeps the object that the endpoint returned, such as a background task that reads `response.status_code` or `response.headers`, it now sees them without the changes of the migrations.
- **Security:** Cadwyn now generates the OpenAPI document of each version once and keeps it, like FastAPI. Before, it generated the document again for each request to `/openapi.json`. This can take seconds in large apps and blocks the event loop, so a few clients that kept requesting the document could freeze the whole app. Cadwyn still generates the document again if you add or remove routes or change the settings of the app, such as `app.title`. Like in FastAPI, a change to an existing route object, such as `route.tags.append(...)`, is only in the document if you make it before the first request for that document. The same goes for anything else that changes between requests, such as the output of a `json_schema_extra` function.
- **Security:** An extra key in a request body no longer replaces the value of a field in a model with `extra="allow"`. This concerned fields that the model can read from several keys, e.g. with `AliasChoices` or `populate_by_name`. A client could send two of these keys with different values. An access check in `Cadwyn(dependencies=[...])` got the value of the first one, and the endpoint got the value of the other one. Now, if the client's version has read a field from one of its keys, Cadwyn leaves the other ones out, so the request works as if the client had only sent the first key. This also applies to nested models.
    - **Upgrade note:** nothing changes for clients that send each field once, except for the case with validators below. For the others, request migrations and `model_extra` no longer have the other keys, even if all of them have the same value.
        - **Fields without their own name among their keys,** e.g. `account` with `AliasChoices("accountId", "id")`: if a client sends several of the keys, the endpoint now gets the default, or the request fails with a 500 if the field is required. This has always happened to clients that only send the first key, because Cadwyn passes the field on under its name. Add the name to the keys to fix this for all clients. If the field has a `serialization_alias`, that one has to be among the keys instead of the name. If it has `exclude=True`, no key helps.
        - **The key under which Cadwyn passes the field on** is left out, too, even if the model doesn't read it. So if the client sends `accountId` and an undeclared `account`, migrations and `model_extra` have the value of the field there. This is the `serialization_alias` of the field, or otherwise its name in the client's version. It also applies to fields with a single alias. If the client only sends the undeclared key, migrations and `model_extra` still have it, unless a validator has replaced the default of the field, e.g. an "after" validator that sets it: then Cadwyn can't tell that the client hasn't sent the field, so the undeclared key is left out. The other way around, if the client sends both and the value of the field is its default, or the field has a `default_factory`, the undeclared key isn't left out.
        - **`AliasPath`:** with `AliasPath("user", "account")`, only `account` is left out of `user`. If the path leads into a list, the whole list is left out, e.g. `ids` in `user` for `AliasPath("user", "ids", 0)`. If it leads into a model or a dataclass, because the extra keys have a type, all of that object is left out. With a dataclass, this even happens if the object doesn't have an `account`, because Cadwyn can't tell.
        - **"Before" validators that add another key of the same field:** Cadwyn can't tell such a key from one that the client has sent, so it is left out, too. If such a validator copies `accountId` to `id` or the other way around, and the field doesn't have its own name among its keys, the endpoint gets the default. Add the name to the keys here as well. If the validator converts the value, e.g. `"acc_5"` to `5`, it also has to accept its own result, because your latest model runs it again.
    - **This stays as it was, so the endpoint can still get the value of another key:**
        - **Different keys:** the client's version reads the field from other keys than your latest model, or in another order, e.g. because of `schema(...).field(...).had(alias=...)`, or because the version has another model there.
        - **Keys of several fields:** one of the keys is also the key of another field in `request.body`, e.g. if the model with `AliasChoices("accountId", "id")` also has a field `id`.
        - **Bodies that are a list or a dict themselves,** e.g. `list[Transfer]`.
        - **Typed dicts** with `extra="allow"`.
        - **Iterators and other objects:** models in iterators and generators, e.g. in a field of the type `Iterable[Transfer]`, and models that only a validator puts there, e.g. into an `Any` field or an object of your own class.
        - **"Before" validators that read another key,** e.g. `{**data, "account": data["old"]}`: your latest model runs them again with the migrated body.
        - **Forms with FastAPI older than 0.148.0:** FastAPI passes the default of a field on if the client doesn't send the key that FastAPI looks for. If the client only sends another key of the field, the endpoint still gets its value, although the dependencies of the app get the default. This is also the case if a validator of the model takes the first key from somewhere else.
    - **Dependencies in `Cadwyn(dependencies=[...])`** always read the client's body with your latest models, so they can get another value than the endpoint. Put checks of the body into the endpoint, the route, or `VersionedAPIRouter(dependencies=[...])` instead. These also run with the migrated body. Cadwyn first runs them with the model of the client's version, so if that version has the field under another name, the check fails with a 500. In that case, skip the first run: return early if `cadwyn.current_dependency_solver`, used as a dependency, gives `"fastapi"`. Never do this in `Cadwyn(dependencies=[...])`, because it turns the check off there.
- **Security:** Responses no longer have the fields of a subclass of the response model. If the response model had `extra="allow"` and the endpoint returned an object of a subclass, clients of every version got its other fields too, e.g. `hashed_password`. This also happened if the endpoint returned such objects in a dict, e.g. `{"items": [user_in_db], "total": 1}` for a `Page` with `items: list[User]`. Now they get the fields of the response model and its extra keys, as in FastAPI.
    - **Upgrade note:** if clients need such a field, add it to the response model, or to the versions that have it with `schema(...).field(...).existed_as(...)`. Response migrations still get these fields and can move them to any place where the client's version has a field for them, e.g. `body["email"] = body["user"].pop("email")` with `existed_as` for `email`. The client also gets the ones that they replace or put under another key. Changes inside of a list or a dict don't count: after `body["roles"].append("admin")`, the client doesn't get `roles`. Assign a new list instead, e.g. `body["roles"] = [*body["roles"], "admin"]`, or declare the field in the versions that have it. The validators and serializers of the response model don't get these fields anymore. Dictionaries that the endpoint returns keep all of their own keys.
    - **This stays as it was, so clients still get the other fields:** return an object of the response model itself, or remove `extra="allow"` from it, if any of these apply to you.
        - **Other types:** objects of another model that isn't a subclass of the response model, objects in dataclasses, typed dicts, and sets, and values whose type also allows any data, e.g. `User | dict[str, Any]`.
        - **Moved fields:** fields that a migration moves to a place where the client's version has no such field but allows any data or extra keys. This includes merging the whole object into another one, e.g. `body.update(body.pop("user"))`, and versions where the field with the object is a `dict`.
        - **Aliases:** fields that a field of the response model reads a part of, e.g. with `validation_alias=AliasPath("roles", 0)`, or that it has as a `validation_alias` in a union of several models, or if the field is required and the returned object leaves it out, e.g. with `exclude_if`. Without `extra="allow"`, also fields that a field of your latest model has as a `validation_alias`, so removing `extra="allow"` doesn't help here. Return an object of the response model itself.
        - **Copied objects:** if a migration copies the dict of the object, fields that aren't strings, bytes, lists, or dicts, or strings that are shorter than two characters. In deep copies, lists and dicts too.

## [7.4.1]

### Fixed

- `current_dependency_solver` is now `"fastapi"` in the first run of the dependencies, and in apps without Cadwyn, also if a versioned endpoint calls another app in the same process, e.g. with `httpx.ASGITransport` or by passing on its own scope. It was always `"cadwyn"` there, so the called app silently skipped whatever its dependencies only do for `"fastapi"`, such as checking a token. In a FastAPI app with the routers of `generate_versioned_routers()`, clients could cause the same by pipelining two requests on one connection to uvicorn.
- Fixed apps served with `uvicorn module:app` returning a 500 for every request since 7.1.1.

## [7.4.0]

### Fixed

- Preserve SQLAlchemy and SQLModel classes during API version generation, fixing startup failures for annotated ORM dependencies. Reject migrations targeting these classes with guidance to use separate Pydantic models, and document this restriction in the schema migrations guide (#410).

## [7.3.0]

### Added

- Added native View Transition API animations to documentation navigation, with reduced-motion and unsupported-browser fallbacks.

### Changed

- Updated Starlette documentation links to the project's current official domain.

### Fixed

- Restored compatibility with ty 0.0.78 while preserving FastAPI's coroutine detection on every supported Python version.
- Preserved the `classmethod` binding of `@field_serializer` decorators during model generation. Previously, such serializers were re-registered as instance methods, shifting their arguments by one and raising `PydanticSerializationError` on every serialization.

## [7.2.0]

### Deprecated

- Deprecated changelog generation, including the default `GET /changelog` endpoint, `Cadwyn.generate_changelog()`, `cadwyn.hidden()`, and the `changelog_url` and `include_changelog_url_in_schema` constructor arguments. The feature remains available for backwards compatibility.

## [7.1.2]

### Changed

- Simplified contributor setup and development commands (#387)
- Standardized test names around the `what`, `when`, and `expected` convention and documented test organization (#397)
- Expanded Ruff coverage, including return annotations, preview correctness checks, and explicit tracking of reviewed rules

### Fixed

- Restored compatibility with FastAPI 0.140.2+ after it stopped retaining flattened dependency trees

## [7.1.1]

### Changed

- Migrated static type checking from Pyright to ty

### Fixed

- Return the matched API version in the response header after waterfalling, by @Sanjays2402 (#384)

## [7.1.0]

### Added

- Support FastAPI 0.137.1+ included-router trees, including routes added to included routers after inclusion, for Cadwyn's versioned and unversioned routing

## [7.0.0]

- Breaking change if you relied on lifespan running multiple times: Fixed duplicated lifecycle callbacks in Cadwyn routers, see [this issue](https://github.com/zmievsa/cadwyn/issues/372) for more details
- Fixed `Cadwyn.mount()` routes, including `StaticFiles`, returning 404 instead of being served as unversioned routes (#374)

## [6.2.2]

## [6.2.1]

### Fixed

- Fixed `openapi_tags` to only include tags used by served routes (#368)
- Fixed `response_model` not being respected on routes (#365)

## [6.2.0]

### Added

- Added `swagger_js_url`, `swagger_css_url`, `swagger_favicon_url`, `redoc_js_url`, and `redoc_favicon_url` parameters to `Cadwyn` for customizing docs static asset URLs (#361)

## [6.1.1]

### Fixed

- Fixed compatibility with Starlette 1.0.0 which removed the deprecated `TemplateResponse(name, context)` calling convention

## [6.1.0]

### Added

- Added `form` property to `RequestInfo` for reading and modifying multipart/form-encoded fields (strings and file uploads) inside `convert_request_to_next_version_for` handlers (#359)

### Fixed

- Fixed false `RouterPathParamsModifiedError` when renaming path-versioned endpoints (#357)

## [6.0.4]

### Added

- Python 3.14 support (#345)

### Fixed

- Fixed missing type imports with future annotations in `Depend` leading to `RecursionError` in `generate_versioned_routers` by @Shigerman (#329)
- Resolved `'__getitem__' requires a 'typing.Union'` error by @ulgens (#336)
- Adopted Python 3.14 related union handling changes by @ulgens (#337)
- Adopted Python 3.14 related `http.cookies` changes by @ulgens (#338)

### Removed

- Python 3.9 support by @ulgens (#342)

## [6.0.3]

### Fixed

- Tolerate FastAPI 0.128+ utils removal, restrict fastapi >= 0.128.6 by @shahar1 (#327)

## [6.0.2]

### Fixed

- Resolved `...has no attribute '__annotations__'` error by @ulgens (#334)

## [6.0.1]

### Fixed

- Fixed AttributeError when using callable class dependencies with `from __future__ import annotations`. Note that this introduces another problem in python 3.9 in the same case that is currently not yet solved (#321)

## [6.0.0]

### Fixed

- Support for FastAPI>=0.128.0+

### Removed

- Support for FastAPI < 0.128.0 and Pydantic v1

## [5.6.2]

### Fixed

- Support for FastAPI 0.126.0+ where `_prepare_response_content` may return Pydantic model instances instead of dicts, breaking response migrations (#314)

## [5.6.1]

### Fixed

- Support for FastAPI 0.121.0

## [5.6.0]

### Added

- `schema(...).had(json_schema_extra=...)` support by @csemanish12

## [5.5.0]

- Fix the rest of the issues from fastapi==0.119.0

## [5.4.5]

### Fixed

- Many issues after GenerateJsonSchema getting removed in fastapi==0.119.0

### Changed

- A lot of documentation improvements by @Shigerman

## [5.4.4]

### Fixed

- Fixed KeyError when versioning Pydantic models containing ClassVar annotations

## [5.4.3]

### Fixed

- XSS vulnerability in `/docs` and `/redoc` endpoints where the `version` parameter was not properly sanitized, allowing potential cross-site scripting attacks

## [5.4.2]

### Fixed

- Added support for computed fields

## [5.4.1]

### Fixed

- Fixed import error in python 3.9 when using typing_extensions==3.14.0

## [5.4.0]

### Added

- `typing_inspection` dependency from pydantic team for complex isinstance checks that must be the same between `typing` and `typing_extensions`
- Support for `pydantic>=2.12.0` FieldInfo refactoring from <https://github.com/pydantic/pydantic/pull/11898>

## [5.3.3]

### Fixed

- Fixed pypi badge link in README

## [5.3.2]

### Fixed

- Add support for `pydantic_settings.BaseSettings` in dependencies

## [5.3.1]

### Fixed

- Fix invalid content-length header with custom exception handlers (#273)

## [5.3.0]

### Added

- `api_version_title` and `api_version_description` arguments to `Cadwyn` to allow customizing the API version parameter in the OpenAPI schema

## [5.2.2]

### Fixed

- Whenever a route was migrated by path, we used the path and methods of the request. So if the request wanted "/v1/webhook_settings" and we renamed them to "/v1/webhook_subscriptions" -- all migrations for "/v1/webhook_subscriptions" would not get applied to any requests that wanted "/v1/webhook_settings". This effectively means that previously route renamings were incompatible with by path converters. Now we use the head route id instead of the path and methods of the request for matching so we always know which migrations to apply.

## [5.2.1]

### Fixed

- [#268](https://github.com/zmievsa/cadwyn/issues/268) A bug where we received 404 for all unversioned routes when a default api version was passed to Cadwyn at initialization

## [5.2.0]

### Removed

- `issubclass` dependency

## [5.1.4]

### Fixed

- a bug where a custom HTTP exception was not being copied correctly so its unique properties are ignored

## [5.1.3]

### Fixed

- `__doc__` attribute is now copied from the original enum to the generated enum
- Python 3.12 type aliases and their typing_extensions backports are now supported (including `pydantic.JsonValue` and other `typing_extensions.TypeAliasType` instances)
- The bug when solve_dependencies error on the migration of a request to the latest version responds with a non-json serializable error and cadwyn showed a failed to serialize error instead of the actual error
- Updated minimum FastAPI version to 0.112.4 because embed_body_fields was added in 0.112.4

## [5.1.2]

### Fixed

- Generators not being called when FastAPI validates the initial request

### Added

- `cadwyn.current_dependency_solver` function to check whether cadwyn or FastAPI is currently solving dependencies. It can be used as a dependency for versioned endpoints like so: `current_dependency_solver: Annotated[Literal["fastapi", "cadwyn"], Depends(current_dependency_solver)]`. If your dependency has side effects, you would likely want to only run it once per request. If you want to run it once we migrated the request to the latest version, you should only run it when `current_dependency_solver` is `"cadwyn"`. If you want your dependency to run at the very beginning of handling the request, you should only run it when `current_dependency_solver` is `"fastapi"`.

## [5.1.1]

### Fixed

- Support for `WithJsonSchema` in schema generation

## [5.1.0]

### Added

- Support for python 3.9

## [5.0.0]

### Added

- Support for URL path version prefixes instead of version headers. You can control it with the `api_version_location` argument of `cadwyn.Cadwyn`.
- Support for arbitrary strings as versions. You can control the format of the version with the `api_version_format` argument of `cadwyn.Cadwyn`.
- Extensibility of version picking logic with a new `VersionPickingMiddleware` class that you can pass to the `versioning_middleware_class` argument of `cadwyn.Cadwyn`.
- `api_version_default_value` argument to `cadwyn.Cadwyn` to set a default version for unversioned requests. It can be a string or an async callable that returns a string.

### Changed

- `cadwyn.Version`, `cadwyn.VersionBundle`, and `cadwyn.VersionBundle.api_version_var` now store versions as strings instead of dates. Date types can still be passed to `cadwyn.Version` but there is no guarantee that they will be supported in the future. However, ISO dates with a string type are guaranteed to be supported.
- Cadwyn's `api_version_header_name` argument is now deprecated in favor of `api_version_parameter_name`
- `cadwyn.Cadwyn.add_header_versioned_routers` method is now deprecated in favor of `cadwyn.Cadwyn.generate_and_include_versioned_routers`. It will be removed in version 6.0.0

## Removed

- `HeaderVersioningMiddleware` in favor of `VersionPickingMiddleware` because we now support more than just headers

## [4.6.0]

### Added

- Support for more field attributes in `schema.had()` and `schema.didnt_have()`: `field_title_generator`, `fail_fast`, `coerce_numbers_to_str`, `union_mode`, `allow_mutation`, `pattern`, `discriminator`
- Support for forwardrefs in body fields (for example, when you use `from __future__ import annotations` in the file with your routes)
- Support for forwardrefs in route dependencies

## [4.5.0]

### Added

- `check_usage` argument to request/response by schema converters. Cadwyn always checks whether a schema mentioned in a converter applies to one or more endpoints to guarantee that the converter will apply to at least one endpoint. Sometimes, however, you do not need this validation. For example, when you use these converters for converting webhook bodies. Setting `check_usage=False` makes it possible to skip the validation

## [4.4.5]

### Fixed

- Fix invalid migration of pydantic v1 style root validators when pydantic erases information about their "skip_on_failure" attribute

## [4.4.4]

### Fixed

- Type hints for newest pydantic versions

## [4.4.3]

### Changed

- Bumped package versions

## [4.4.2]

### Fixed

- Non-function (object instances) dependencies not supporting dependency overrides in testing

## [4.4.1]

### Added

- Python 3.13 to CI

## [4.4.0]

### Added

- Support for [webhooks](https://fastapi.tiangolo.com/advanced/openapi-webhooks/) in swagger
- Automatic generation of versioned routes and webhooks upon the first request to Cadwyn. Notice that if you were using some of cadwyn's internal interfaces, this might break your code. If it did, make an issue and let's discuss your use case

## [4.3.1]

### Fixed

- Removed typer from main dependencies

## [4.3.0]

### Changed

- Migrated from poetry to uv (Contributed by @bastienpo)
- Removed CLI and Uvicorn dependencies from Cadwyn installations by default. Added a `standard` extras group to mirror FastAPI (Contributed by @bastienpo)

## [4.2.4]

### Fixed

- Background tasks not functioning in versioned endpoints

## [4.2.3]

### Fixed

- Added support for `embed_body_fields` in `solve_dependencies` and `create_model_field` in FastAPI. FastAPI has made a breaking change for these interfaces which is why we had to fix it
- Fixed invalid imports in quickstart docs
- Fixed default dependencies not including the CLI for FastAPI, thus causing the quickstart docs to be invalid

## [4.2.2]

### Fixed

- FastAPI Servers list did not include root path when mounted as a sub-app unless specified directly within the user defined server list (Contributed by @OD-tpeko)
- OpenAPI spec did not include the `summary` field (Contributed by @OD-tpeko)

## [4.2.1]

### Fixed

- Previously the docs were showing wrong versioned doc paths when cadwyn was mounted as a sub-app (Contributed by @OD-tpeko)

## [4.2.0]

### Added

- Automatic changelog generation from version changes using `Cadwyn.generate_changelog` method and `GET /changelog` endpoint.
- Automatic creation of versioned_routers based on the `VersionBundle` passed to `Cadwyn` which means that all versions mentioned in the version bundle will already be available for routing even without the use of `generate_and_include_versioned_routers`

## Changed

- Renamed `Version.version_changes` to `Version.changes`

### Removed

- `regex`, `include`, `min_items`, `max_items`, and `unique_items` arguments were removed from `schema(...).field(...).had`. Notice that it's not a breaking change for most cases because passing these arguments caused exceptions

## [4.1.0]

### Added

- Exposed `cadwyn.generate_versioned_models` that allow you to generate pydantic models and enums even without a FastAPI app

## [4.0.0]

Versions 3.x.x are still supported in terms of bug and security fixes but all the new features will go into versions 4.x.x.

### Added

- Runtime schema/enum generation
- Support for versions as ISO date strings instead of dates in `cadwyn.migrate_response_body` and `cadwyn.Version`

### Removed

- Pydantic 1 support
- Code generation from everywhere. It is now completely replaced by runtime generation (so schemas/enums are generated in the same manner as endpoints). This allows Cadwyn to version things outside of your project and allows you to pick any project structure unlike codegen that required a single "head" directory with all the versioned modules.
- CLI commands for codegen
- `cadwyn.main` because it is replaced by `cadwyn.__init__`
- `cadwyn.structure.module` as it was only necessary in codegen
- `cadwyn.VersionBundle.latest_schemas_package` and `cadwyn.VersionBundle.head_schemas_package`, `cadwyn.VersionBundle.versioned_modules`, `cadwyn.VersionBundle.versioned_directories_with_head`, `cadwyn.VersionBundle.versioned_directories_without_head`, because they were only necessary in code generation
- `cadwyn.Cadwyn.add_unversioned_routers` as you can now simply use FastAPI's `include_router`
- `cadwyn.Cadwyn.add_unversioned_routes` as you can now simply use any of FastAPI's methods for adding routes directly to the app
- `cadwyn.Cadwyn.enrich_swagger` as its functionality has been automated
- `cadwyn.InternalRepresentationOf` as it was deprecated previously and is now replaced with HeadVersion migrations

### Changed

- `VersionBundle.migrate_response_body` is no longer a method of `VersionBundle` and is now importable directly from `cadwyn` as a function
- `cadwyn.structure` is no longer recommended to be used directly because everything from it is now available in `cadwyn` directly

## [3.15.8]

### Fixed

- Invalid unparseable JSON response without quotes when the response was a raw string JSONResponse
- An exception raised during codegen if a pydantic model or its parent were created within some indent such as classes defined under if statements

## [3.15.7]

### Fixed

- Wrong globals being used for wrapped endpoints in older versions, sometimes causing FastAPI to fail to resolve forward references on endpoint generation (see #192 for more details)
- dependency_overrides not working for old versions of the endpoints because they were wrapped and wraps did not have the same `__hash__` and `__eq__` as the original dependencies

## [3.15.6]

### Added

- `HeadVersion` and `Version` into `cadwyn.__init__` so now they are directly importable from `cadwyn`

### Fixed

- Fix dependencies from other libraries not resolving if they use fastapi.Request or fastapi.Response (added svcs-specific test)
- Now a proper exception is used when no dated version was passed into `VersionBundle`

## [3.15.5]

### Fixed

- Fix dependency overrides not working for versioned routes

## [3.15.4]

### Changed

- `Cadwyn.enrich_swagger` is now completely unnecessary: OpenAPI is now generated at runtime. It also now does not do anything, is deprecated, and will be removed in a future version

### Fixed

- fastapi-pagination now does not require an explicit call to `Cadwyn.enrich_swagger`

## [3.15.3]

### Changed

- `Cadwyn.router.routes` now includes all existing routers within the application instead of just unversioned routes

### Fixed

- Compatibility with fastapi-pagination
- High cardinality of metrics for routers with path variables in starlette-exporter

## [3.15.2]

### Fixed

- OpenAPI not being generated when lifespan was used

## [3.15.1]

### Fixed

- Badge links in the readme

## [3.15.0]

### Changed

- Optimized the calls to enrich_swagger which now happen on the startup event, once for the whole application

### Fixed

- Oauth2 authentication parameters did not get passed to swagger

## [3.14.0]

### Added

- Current API version to per-version openapi.json

## [3.13.0]

### Added

- Validation for path converters to make sure that impossible HTTP methods cannot be used
- Validation for both path and schema converters to make sure that they are used at some point. Otherwise, router generation will raise an error

## [3.12.1]

### Fixed

- `fastapi.Response` subclasses with non-null bodies and 500 response causing the response to not get returned
- `fastapi.Response` subclasses had invalid content length if migration affected it

## [3.12.0]

### Changed

- Rewritten header routing logic and structure to support the full feature set of FastAPI

## [3.11.1]

### Fixed

- Modules and enums from head versions not being detected and thus causing errors

## [3.11.0]

### Changed

- Header router is no longer reliant on the API version header -- now it simply takes the API version from the `VersionBundle.api_version_var`, thus making it easy for someone to extend header routing and set their own rules for how the default version is chosen

## [3.10.1]

### Fixed

- Previous version introduced a minor breaking change: if any old users depended on the pure `generate_versioned_routers` interface, their work would receive a minor yet simple breaking change.

## [3.10.0]

**Yanked** due to a minor breaking change that we fixed in 3.10.1.

### Added

- The new approach to internal schemas: instead of having them duplicate certain fields from `latest`, we introduced a new `HEAD` version -- the only one the user maintains by hand. All requests get migrated to `HEAD` and latest schemas are generated from `HEAD`. `cadwyn.structure.HeadVersion` was added to give us the ability to have migrations between `HEAD` and latest, thus eliminating the need for `InternalRepresentationOf` because all the used schemas are now the internal representations

### Changed

- `latest` is now named `head` because it no longer represents the newest version. Instead, it is the the `internally used` version and the version that is used for generating all other versions.
- the newest version is not aliased from `latest` anymore. Instead, it is generated like all the rest
- deprecated `InternalRepresentationOf` and the concept of `internal schemas` in favor of `HeadVersion` migrations

## [3.9.1]

### Fixed

- A broken link to docs in README.md

## [3.9.0]

### Added

- Support for getting openapi.json routes using API version headers instead of path query params

## [3.8.0]

### Added

- Discord status badge in README
- Logos to existing status badges in README
- An ability to specify multiple schemas when using `convert_request_to_next_version_for` and `convert_response_to_next_version_for` to be able to migrate multiple types of schemas using the same converter
- Redoc support

### Removed

- Dependency from verselect. Now it is included as a part of Cadwyn

### Fixed

- `h11._util.LocalProtocolError` when raising `HTTPException(status_code=500)`

## [3.7.1]

### Fixed

- Error message for changing path params of an endpoint in an incompatible manner which listed methods instead of path params

### Changed

- Deprecated `cadwyn generate-code-for-versioned-packages` and added `cadwyn codegen` instead. It doesn't require `template_package` argument anymore and does not have the `ignore_coverage_for_latest_aliases` argument as we plan to remove this feature in the future. So it only requires `version_bundle`.

## [3.7.0]

### Changed

- Deprecated `cadwyn generate-code-for-versioned-packages` and added `cadwyn codegen` instead. It doesn't require `template_package` argument anymore and does not have the `ignore_coverage_for_latest_aliases` argument as we plan to remove this feature in the future. So it only requires `version_bundle`.

## [3.6.6]

### Fixed

- When a class-based dependency from **fastapi** was used (anything security related), FastAPI had hardcoded `isinstance` checks for it which it used to enrich swagger with functionality. But when the dependencies were wrapped into our function wrappers, these checks stopped passing, thus breaking this functionality in swagger. Now we ignore all dependencies that FastAPI creates. This also introduces a hard-to-solve bug: if FastAPI's class-based security dependency was subclassed and then `__call__` was overridden with new dependencies that are versioned -- we will not migrate them from version to version. I hope this is an extremely rare use case though. In fact, such use case breaks Liskov Substitution Principle and doesn't make much sense because security classes already include `request` parameter which means that no extra dependencies or parameters are necessary.

## [3.6.5]

### Fixed

- When a class-based dependency was used, its dependant was incorrectly generated, causing all affected endpoints to completely stop functioning

## [3.6.4] <!-- Test release -->

## [3.6.3]

### Fixed

- A rare pydantic 2 bug that caused `BaseModel` annotations to be corrupted when new fields were added to the schema

## [3.6.2]

### Fixed

- Removed exception when creating `cadwyn.Cadwyn` without `latest_schemas_package` as it was a minor breaking change

## [3.6.0]

### Added

- Add `cadwyn.VersionBundle.migrate_response_body` that allows us to migrate response bodies outside of routing and FastAPI
- `latest_schemas_package` argument to `cadwyn.VersionBundle` to support the migration above

### Removed

### Changed

- We now raise a 5xx error (`cadwyn.exceptions.CadwynLatestRequestValidationError`) whenever a request migration caused our payload to be incompatible with latest request schemas
- Deprecated `cadwyn.main` and use `cadwyn.applications` instead
- Deprecated `latest_schemas_package` argument in `cadwyn.Cadwyn`

## [3.5.0]

### Fixed

- Previously, Cadwyn did not set the default status code for ResponseInfo

### Added

- HTTP status error handling in response converters using `convert_response_to_previous_version_for(...,  migrate_http_errors=True)`

## [3.4.4]

### Fixed

- Request and response converters were not applied when path params were present

## [3.4.3]

### Added

- `RouterPathParamsModifiedError` is now raised if `endpoint(...).had(path=...)` has different path params than the original route

## [3.4.2]

### Fixed

- Fix import aliases in nested `__init__.py` files generating incorrectly for latest version

## [3.4.1]

### Fixed

- If the endpoint specified a single non-pydantic (list/dict) body parameter, Cadwyn failed to serialize the body

## [3.4.0]

### Added

- `schema(...).validator(...).existed` and `schema(...).validator(...).didnt_exist` instructions for simplistic manipulation of validators
- Automatic deletion of validators when the fields they validate get deleted
- `schema(...).field(...).didnt_have` for unsetting field attributes
- Improved support for `typing.Annotated` in schemas
- Full preservation of original abstract syntax trees for all field values and annotations

### Fixed

- If the user wrote a wrong signature in a transformer decorated by `convert_request_to_next_version_for` or `convert_response_to_previous_version_for`, the text of the error suggested the wrong argument count and names

## [3.3.4]

### Fixed

- Added backwards compatibility for FastAPI < 0.106.0

## [3.3.3]

### Fixed

- Guaranteed that it is impossible to release cadwyn with the wrong pydantic dependency

## [3.3.2]

### Fixed

- Downgrade required version of verselect for backwards compatibility

## [3.3.1]

### Fixed

- Removed lazy migrations as they were producing incorrect results when there were no migrations but when there were schema changes
- Added compatibility with fastapi>=0.109.0

## [3.3.0]

### Fixed

- If a user used a FastAPI/Starlette `StreamingResponse` or `FileResponse`, we still tried to access its `body` attribute which caused an `AttributeError`

## [3.2.0]

### Added

- Sponsors section to README and docs, along with Monite as our main and only current sponsor ✨

## [3.1.3]

### Fixed

- Switched to `better-ast-comments` because `ast-comments` had no license listed on pypi (even though its actual license was MIT) which caused some dependency checking tools to report it as unlicensed

## [3.1.2]

### Changed

- Migrate from black to ruff-format

### Fixed

- A rare Pydantic 2 bug in internal body schema handling when it was applied too early, causing partially incomplete data to arrive to the handler

## [3.1.1]

### Fixed

- Previously we did not pass `dependency_overrides_provider`, `response_model_exclude_unset` `response_model_exclude_defaults`, and `response_model_exclude_none` to `fastapi` which could cause erroneous behaviour during serialization in rare cases.

## [3.1.0]

### Added

- `module(...).had(import_=...)` construct for adding imports in older versions
- Codegen plugin system that allows easily customizing code generation for any purpose. It also significantly simplifies the core code of code generation

## [3.0.2]

### Fixed

- If a user returned a FastAPI/Starlette `Response` with an empty body, we still tried to serialize it which caused an invalid response body

## [Unreleased]

## [3.0.0]

### Added

- Pydantic 2 support
- Expanded reference section to docs
- Contributor docs
- Expanded makefile commands

### Changed

- internal request representation is now done using an annotation
- `latest_schemas_module` was renamed to `latest_schemas_package` everywhere
- `api_version_var` in `VersionBundle` is now an optional argument instead of a required one

### Removed

- `cadwyn.internal_body_representation_of` because it is now done using an annotation

## [2.3.4]

### Fixed

- `schema(...).field(...).had(ge=...)` for union fields previously raised an `AttributeError` on code generation

## [2.3.3]

### Fixed

- Field ASTs not preserving the original structure when constrained fields were changed

### Added

- Support for synchronous endpoints

## [2.3.2]

### Fixed

- The bug where fields from parent schemas also appeared in child schemas

## [2.3.1]

### Changed

- Migrate from external verselect to stable verselect

## [2.3.0]

### Fixed

- Previously whenever we generated routes, we wrapped all endpoints and callbacks in decorators for every version which caused stacktraces to be unnecessarily huge. Now there is only one wrapper for all versions

### Added

- `cadwyn.Cadwyn` class similar to `fastapi.FastAPI` that provides header routing and encapsulates all information about versioned routes
- Migrated from `fastapi-header-routing` to `verselect`
- `cadwyn.routing.VERSION_HEADER_FORMAT` from `verselect.routing`

### Changed

- `*versions` argument in `cadwyn.VersionBundle` is now split into a required positional-only `latest_version` and `*other_versions` to make it possible to see an invalid versionless definition statically. Note that it is not a breaking change because the presence of at least one version was also implicitly required before and would produce a failure at runtime

### Removed

- `cadwyn.get_cadwyn_dependency` and `cadwyn.header` because it is fully replaced with `verselect`

## [2.2.0]

### Added

- Validation for the spelling of HTTP methods in `cadwyn.structure.endpoint`.

## [2.1.0]

### Added

- A prototype of AST-based code generation where we try to keep as much of the old field/annotation structure as possible

## [2.0.5]

### Fixed

- `UploadFile` and forms have previously caused exceptions on request migration

## [2.0.4]

### Fixed

- `ContextVar[datetime.date]` being incompatible with `VersionBundle`

## [2.0.3]

### Added

- A note into reference docs about the paths specification in CLI

### Fixed

- Custom body fields created by FastAPI caused an exception. Now they are ignored

## [2.0.2]

### Added

- A link to OpenAPI discussion on enum expansion into docs/recipes
- A link to intercom's API versioning article into docs/theory

## [2.0.1]

### Fixed

- `generate_versioned_routers` did not alter `APIRoute.dependant.call`, `APIRoute.response_field`, and `APIRoute.secure_cloned_response_field` before which caused these fields to represent latest version on all generated versions. However, this was only a bug if the routes were later added into the app/router by hand instead of using `inherit_routes` or `add_api_route`.

## [2.0.0]

### Changed

- `generate_versioned_routers` now accepts only one router instead of a sequence of routers to give us the ability to guarantee that the type of generated routers is the same as the type of the passed router.

## [1.4.0]

### Added

- Theory section to docs

## [1.3.0]

### Added

- Recipes documentation section
- `schema(...).field(...).had(name=...)` functionality to rename fields

### Changed

- Tutorial example structure in tests

## [1.2.0] - 2023-10-16

### Added

- `cadwyn.main._Cadwyn` experimental private class for automatically adding the header dependency and managing all objects related to versioning

### Removed

- `cadwyn.header_routing` which only had experimental private functions

### Fixed

- Route callbacks didn't get migrated to versions with their parent routes

## [1.1.0] - 2023-10-13

### Added

- `ignore_coverage_for_latest_aliases` argument to `generate_code_for_versioned_packages` which controls whether we add "a pragma: no cover" comment to the star imports in the generated version of the latest module. It is True by default.

## [1.0.3] - 2023-10-10

### Fixed

- Add back the approach where the first version being an alias to latest in codegen

## [1.0.2] - 2023-10-09

### Fixed

- Add current working dir to `sys.path` when running code generation through CLI
- Use `exclude_unset` when migrating the body of a request to make sure that users' `exclude_unset` logic gets preserved

## [1.0.1] - 2023-10-09

### Fixed

- Pass first argument in `typer.Argument` to prevent errors on older typer versions

## [1.0.0] - 2023-10-09

### Added

- Command-line interface capable of running code-generation and outputting version info
- Internal request schema which gives us all the functionality we could ever need to migrate request bodies forward without any complexity of the prior solution
- `_get_versioned_router` and experimental header routing with it (by @tikon93). Note that the interface for this feature will change in the future

### Changed

- Renamed `cadwyn.regenerate_dir_to_all_versions` to `cadwyn.generate_code_for_versioned_packages`
- Renamed `cadwyn.generate_all_router_versions` to `cadwyn.generate_versioned_routers`

### Removed

- `unions` directory and all logic around it (replaced by internal request schema)
- `FillablePrivateAttr` and all logic around it (replaced by internal request schema)
- `schema(...).property` constructor and all logic around it (replaced by internal request schema)
- Special-casing for code generation of package with latest version using star imports from latest (replaced by internal request schema)
