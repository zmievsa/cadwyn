# Changelog

All notable changes to this project will be documented in this file.
Please follow [the Keep a Changelog standard](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

## [9.3.0]

### Added

- Settings for the four changes of [Cadwyn 10 behavior](https://docs.cadwyn.dev/concepts/cadwyn_10_behavior/). All are off by default, and work alone or together:
    - `Cadwyn(serve_unchanged_routes_natively=True)`: FastAPI itself serves the requests and responses that no version change converts, so they behave exactly as in plain FastAPI, and their dependencies and validators run once. So they no longer fail with a 500 if a `before` validator of a request model reads a key that the model doesn't declare ([#682](https://github.com/zmievsa/cadwyn/issues/682)), or if an endpoint returns a model with a `Json[...]` field ([#653](https://github.com/zmievsa/cadwyn/issues/653)). Requests and responses that a version converts still can. Thanks to @juanjopolo25 and @AtirCoder for their original fixes in [#701](https://github.com/zmievsa/cadwyn/pull/701) and [#675](https://github.com/zmievsa/cadwyn/pull/675).
    - `Cadwyn(run_dependencies_only_once=True)`: every dependency runs once per request, in the same order as in FastAPI. The request migrations run right before the first dependency that takes a model or an enum that the version changes, or that declares a body that a migration, or a change of the endpoint's model, can make different. So the client gets the errors of the dependencies before it, such as a 401, before anything is migrated. A migration that changes a header, a cookie, or a query parameter that one of them has already read raises an error. If a dependency declares the same body as the endpoint, but as a model with more fields, and a version changes the request, the app refuses to start, because the dependency would only get the fields that the endpoint's model has. Declare the larger model in the endpoint too, and add it to the migrations by schema of the smaller one, or replace the smaller one there if no other endpoint declares it. See [Several models for the same body](https://docs.cadwyn.dev/concepts/cadwyn_10_behavior/#several-models-for-the-same-body). Turn on `pass_on_fields_with_aliases` together with it: otherwise, a dependency that declares a converted body only sees the defaults of the fields that their model writes to another key, while its first run used to get what the client has sent. See [Cadwyn 10 behavior](https://docs.cadwyn.dev/concepts/cadwyn_10_behavior/).
    - `Cadwyn(migrate_bodies_of_dependencies_by_schema=True)`: it makes no difference to migrations whether the endpoint or only a dependency declares the request body. `@convert_request_to_next_version_for(Model)` also runs for the routes where only a dependency declares `Model`, and all migrations of these routes get the validated body. Without it, Cadwyn silently skips the migrations by schema of these routes, or the app fails to start if no endpoint declares `Model`, and migrations by path get the body as the client has sent it. That error now names the setting.
    - `Cadwyn(pass_on_fields_with_aliases=True)`: endpoints get the fields of a converted request whose model writes them to another key than the ones that it reads, e.g. with `validation_alias` alone or a separate `serialization_alias`, also in nested models, lists, dicts, unions, typed dicts, and dataclasses, and `Json[...]` fields in the versions that don't change the body. Without it, they silently get their defaults, or the request fails if they are required. If the model allows extra keys and a client sends such an additional key, e.g. the name of a field that is only read from its alias, Cadwyn leaves it out, so clients can't set the field with it. `migrate_request()` has the same argument. Requests with a union body no longer fail with a 500 if the matching model has a `serialization_alias` ([#681](https://github.com/zmievsa/cadwyn/issues/681)). Thanks to @joseimsss for the original fix in [#690](https://github.com/zmievsa/cadwyn/pull/690). See [Fields with different keys](https://docs.cadwyn.dev/concepts/cadwyn_10_behavior/#fields-with-different-keys).
- `Cadwyn(decode_json_fields_once=True)`: endpoints get the same values of `Json[...]` fields as in FastAPI in more bodies of converted requests, instead of values that were decoded twice. It is off by default, works with and without the settings above, and is also an argument of `generate_versioned_routers()` and `migrate_request()`. It helps if a field is named `type`, `metadata`, `default`, or `expected` ([#677](https://github.com/zmievsa/cadwyn/issues/677), [#679](https://github.com/zmievsa/cadwyn/issues/679)), if a model refers to itself, has `defer_build=True`, or has a union next to settings such as `str_strip_whitespace=True`, if a version changes other fields of the body, if the body is a list or dict of models, such as `list[Event]`, if a dependency reads the same body as another type, such as a `dict`, and if a migration runs and the value is `null` or a string of at most one character, or moves to a field with another name. Together with `pass_on_fields_with_aliases`, it also helps if one field is read from the key that another one is written to. Without it, a JSON object or list gives a 500 in these cases, and `Json[Any]` gives `123` for the JSON string `"123"`. The warnings about fields that Cadwyn decodes twice name the setting if it helps. See [`Json[...]` fields](https://docs.cadwyn.dev/concepts/cadwyn_10_behavior/#json-fields).
    - **Upgrade note:** clients that encode strings twice to work around this, e.g. `json.dumps(json.dumps("123"))`, have to encode them once if you turn on the setting. Otherwise, the endpoint silently gets a string that is still encoded, e.g. `'"123"'` instead of `"123"`. Encoding them once gives a wrong value or a 500 without the setting, so change both at the same time. Migrations that encode the values with `json.dumps()` keep working.
- Cadwyn now warns at startup if it loses, or can lose, fields of a request body that the endpoint and its dependencies declare as different types, e.g. as `Order` and as `OrderWithCoupon`. It used to lose them without an error. It also warns if a dependency reads a field as another type that can reject the endpoint's value with a 500, e.g. as `str` instead of `UUID`. The same warning tells you if a dependency can get another value than in the newest version, e.g. because its `AliasChoices` have another order than the ones of the endpoint's model. It also warns about the fields that get lost because their model writes them to a key that it doesn't read, which `pass_on_fields_with_aliases=True` prevents, and about the ones that Cadwyn can't pass on at all, e.g. with `exclude=True`, or a `Json[...]` field that can have a string, if Cadwyn decodes it twice. `migrate_request()` warns about these fields too. The warning names the route, the types or fields, and what to do. See [Warnings about lost fields](https://docs.cadwyn.dev/concepts/cadwyn_10_behavior/#warnings-about-lost-fields).
- Cadwyn now warns at startup if a dependency in `Cadwyn(dependencies=[...])` can read another value from the request body than the endpoint in some version. These dependencies run before the request migrations, with your latest models. So if a version has another key for a field, a client can pass a check of such a dependency with one value, while the endpoint uses the value of the other key. The warning names the dependency, the field or the migration, and the routes. It only appears if a version changes something that the dependency reads, or has a migration that can change it. Nothing changes for requests. Check the body in the endpoint or in `VersionedAPIRouter(dependencies=[...])` instead, or turn on `run_dependencies_only_once`. See [Dependencies of the app](https://docs.cadwyn.dev/concepts/version_changes/#dependencies-of-the-app).
- Cadwyn now warns at startup if a route uses a `TypedDict`, a `NamedTuple`, a dataclass, or a `NewType` with a model or an enum that a version changes. Such a version uses the latest model there, without an error. Cadwyn 10 will refuse to start instead. See [Types that aren't versioned](https://docs.cadwyn.dev/concepts/schema_generation/#types-that-arent-versioned).
- Cadwyn now warns at startup if a versioned router has a `lifespan`, `on_startup`, or `on_shutdown`. These have never run, without an error. Cadwyn 10 will run them once per app. To run them now, pass them to `Cadwyn()` instead. See [Startup and shutdown](https://docs.cadwyn.dev/concepts/main_app/#startup-and-shutdown).
- Cadwyn now warns if a version change renames a field to the name of another field that the model has at that moment, e.g. `schema(User).field("full_name").had(name="name")` if `User` also declares `name`. The older version then silently loses the other field. Cadwyn 10 will raise an `InvalidGenerationInstructionError` instead. Rename or delete the other field first in the same version change. See [Change a field in the older version](https://docs.cadwyn.dev/concepts/schema_migrations/#change-a-field-in-the-older-version).

### Changed

- `response.body = None` in a response migration now sends no body if the endpoint has returned a `Response` object, such as a `JSONResponse`, as it already did for migrated errors. Cadwyn used to ignore it, so clients silently got the body that the migration wanted to remove. **This changes responses:** check the migrations that set the body to `None`, or that can leave it `None`, for endpoints that return `Response` objects. Other returned values still become `null`.
- Instructions and migrations without HTTP methods now raise an error instead of silently doing nothing: `endpoint("/users", []).didnt_exist`, `.existed`, and `.had()` raise a `RouterGenerationError` if no endpoint without methods has this path, and `convert_request_to_next_version_for("/users", [])` and `convert_response_to_previous_version_for("/users", [])` raise a `LintingError`. If you get one of them, pass the methods. Until now, the older versions had the endpoint of the newer ones, or requests and responses that no migration had converted, so check that clients of the older versions expect the change.
- `schema(Model).field("kind").existed_as(type=ClassVar[...])` now raises an `InvalidGenerationInstructionError` if `Model` itself already declares `kind` as a `ClassVar`. It used to replace the annotation and keep the old value, unless you also passed a new default. Overriding the `ClassVar` of a parent works as before.

### Fixed

- Changes that request migrations make to `request.query_params` now also reach list query params (e.g. `Annotated[list[str], Query()]`), the extra keys of query param models, and `request.query_params.getlist()` and `multi_items()` in endpoints and dependencies. These used to get the client's original values without an error, or a 500 when a migration renamed a param of a model with `extra="forbid"`. A value that a migration sets replaces all values of its key, and the keys that no migration changes keep all of theirs.
- Fields whose annotations quote only the names inside them, such as `Optional["Item"]`, `list["Item"]`, or `ForwardRef("Item")`, now use each API version's own models and enums, exactly like `"Optional[Item]"`. Before, older versions silently validated, serialized, and documented such fields with the latest models.
    - **Upgrade note:** if you have such fields and a version changes the models in them, requests, responses, and OpenAPI of the older versions change. Clients that kept sending the latest shape may get a 422, and a response may fail with a 500 if your migrations return the latest shape there. Before upgrading, search your models for quoted names inside annotations, and check that the older versions have migrations for these fields. OpenAPI no longer lists the latest and the older model next to each other, so names such as `app__models__Item__1` become `Item`.
    - Cadwyn now sees that models refer to each other through such names, so it can raise a `SchemaGenerationError` at startup where it can't copy them, e.g. if one has a `settings: Settings = Settings()` default. The error names the model and the field. See [Models that refer to each other](https://docs.cadwyn.dev/concepts/schema_generation/#models-that-refer-to-each-other). A model that only quotes its own name, such as `children: list["Category"]` in `Category`, works as before.
    - If the quoted text also has a generic with the model itself in its type args, such as `Optional["Union[Item, Page[Node]]"]` in `Node`, the models next to the generic use the API version's own models too. This also works if the generic comes from an alias, such as `NodePage = Page[Node]`, or is quoted once more inside the string. The generic itself is still [a known limitation](https://docs.cadwyn.dev/theory/design_decisions/).
    - A model that quotes its own name this way also uses the older version of itself after `schema(Model).had(name=...)`, and in the inherited fields that a subclass changes. Renaming it to something that is not a valid Python name, such as `"Old category"`, now raises a `SchemaGenerationError`; quote the whole annotation to keep such a name.
- Requests no longer fail with `CadwynHeadRequestValidationError` when a dependency of the app and one of the route or its routers read different body params, e.g. `Cadwyn(dependencies=[Depends(a)])` with `a(order: Order)` and a route with `Depends(b)` and `b(other: Order)`. FastAPI then expects each body under its param's name, but Cadwyn gave the whole body to `b` when it called it again for the latest version. A `b` whose model has only optional fields, or that takes a `dict`, silently got the defaults or the whole body instead of failing. An endpoint's own body param with an alias, e.g. `Body(alias="wire")`, had the same problem next to such an app dependency.
- Endpoints now also get what the client has sent instead of the value of a serializer, e.g. `"***"` for a password, if a dependency in `Cadwyn(dependencies=[...])` reads a body param of its own next to the one of the endpoint. Cadwyn 9.2.6 fixed this for all other routes, and [the same exceptions](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations) apply.
- `app.frontend()` no longer gives a 404 for every file. The frontends of the app and of unversioned routers now serve requests without a version, and the frontends of versioned routers serve requests of every version. Like in FastAPI, all other routes have a higher priority. See [the docs](https://docs.cadwyn.dev/concepts/main_app/#serving-a-frontend).
- FastAPI's OpenTelemetry spans, metrics, and exception logs now have the `http.route` of versioned routes and of the app's own routes, and spans are named after the route (`GET /users/{user_id}`), like in FastAPI. Before, only the routes of included unversioned routers had it, so metrics couldn't tell the other endpoints apart.
- `VersionChangeWithSideEffects.is_applied` now follows the order of the `VersionBundle` instead of comparing the versions as strings. With `api_version_format="string"` and versions such as `v10`, `v9`, `v1`, clients of `v9` silently got the side effects of `v10`, and clients of `v10` didn't get the ones of `v9`. If the current version isn't in such a bundle, `is_applied` raises a `CadwynError`, because nothing tells which versions are older. Nothing changes for dates.
- The exception handlers of the app now get an `HTTPException` of a versioned route as the endpoint raised it, like in FastAPI, unless a migration for it runs. Before, versioned routes gave them an exception with changed values: `detail` as if it was decoded from JSON, with lists instead of tuples, and lowercase header names. A `detail` that isn't JSON, for an exception handler that can encode it, became a 500, and an `HTTPException` with a 1xx, 2xx, or 3xx status didn't reach the exception handlers at all.
- If a migration changes an `HTTPException` to a successful response, the response now has `Content-Type: application/json`, and no body if the migration has set it to `None`. Before, it had no content type, and `None` kept the body of the error.
    - **Upgrade note:** if the migration sets the body to a string, clients now get it as JSON, e.g. `"gone"` with the quotes, unless it already is valid JSON. Set a content type such as `text/plain` to send the string as it is.
- A request migration that assigns `request.body` now emits a warning if the endpoint takes its form as separate `Form()` or `File()` parameters. This assignment never had an effect, because such migrations must change `request.form`, but nothing told so.
- An `async` endpoint with a decorator that is not `async` itself but uses `functools.wraps` no longer gives a 500 in every version. Cadwyn now awaits it, like FastAPI does. The same goes for a sync endpoint with a parameter named `func`.
- Request and response migrations now treat an empty alias such as `Field(serialization_alias="")` as an alias, like Pydantic does. Before, valid requests to a model that also has another validation alias failed with a `CadwynHeadRequestValidationError`, and a migration that set the name of a field with `alias=""` instead of its alias silently changed the field.
- Cadwyn now also closes the uploads that request migrations put into the `request.body` of an endpoint with a form model once the request is done, like the ones in `request.form`. Before, they stayed open.
- The same now applies to the uploads that request migrations put deeper into `request.body`, e.g. into the data of a nested model.
- Cadwyn's checks for older versions that would silently use the latest version of a model now also find models in fields with the names `metadata`, `default`, `default_factory`, and `expected`, and in tagged unions with these discriminator values. Cadwyn took these names for keys of Pydantic's core schemas. The affected models now cause the same `SchemaGenerationError` as models with other field names.
- When a request migration puts a list with one item into a field of a union of form models, and the field has an `AliasPath` next to a string in its `AliasChoices`, the endpoint now gets the list. Before, it silently got the item instead.
- Strings in a `JSONResponse` now reach clients as valid JSON with every JSON content type, such as `application/problem+json` and `application/json; charset=utf-8`. Clients of all versions got `not found` instead of `"not found"`, whether the endpoint has returned the string or a response migration has set it as `response.body`. A string from a migration that already is valid JSON, e.g. from `json.dumps()`, stays as it is.
    - **Upgrade note:** if clients rely on getting the text without quotes, use a content type such as `text/plain` with `PlainTextResponse`, or set `response.body` to `bytes` in a migration. Migrations that turn a JSON string into plain text by changing its content type to `text/plain` keep working. A `JSONResponse` that the endpoint itself returns with `text/plain` now has quotes, like in FastAPI.

### Documentation

- The docs now warn about endpoints that return a cached dataclass, tuple, deque, or an object of another class that isn't a Pydantic model: a response migration that changes it in place changes it for all later clients, also of the newest version. Return a Pydantic model, a list, a dict, or a `copy.deepcopy()`, or give `response.body` a new object in the migration. See [Objects that you return or raise several times](https://docs.cadwyn.dev/concepts/version_changes/#objects-that-you-return-or-raise-several-times).

## [9.2.6]

### Fixed

- **Security:** Clients can no longer set most of the fields that their API version hides, e.g. with `schema(User).field("is_admin").didnt_exist` in an older version or in `HeadVersion`. If a route had several body params, `Body(embed=True)`, or a body that only a dependency declares, Cadwyn passed the client's JSON or form on as it was. So any client could set `is_admin`, without an error or a warning. Now Cadwyn drops the keys of the fields that only newer versions or your latest models have. It does so in models, in their nested models, and in `Optional`, lists, and dicts of models. All other keys, names, and values stay as the client sent them. Routes with a single body param already ignored these fields.
    - **Upgrade notes** for these routes:
        - Request migrations and `await request.json()` no longer have the hidden keys, while `await request.body()` and `await request.form()` still have everything that the client sent. If you check signatures, use `await request.body()`: Cadwyn runs dependencies twice, and `request.json()` can differ in the second run.
        - If your latest model requires a field that a version hides, clients of that version now get a 500 even if they send it, as they always have on routes with a single body param. Set the field in a request migration, or add it to that version with `schema(...).field(...).existed_as(...)`.
        - If a version has a field under another name, e.g. with `schema(User).field("name").had(name="nick")`, Cadwyn drops the newer name too. Clients of that version that already send `name` instead of `nick` now get the default of the field.
    - **Clients can still set hidden fields** where Cadwyn can't tell for sure what a key means, and outside of bodies:
        - **Validators:** in models and fields with a `before`, `wrap`, or `plain` validator, and in everything nested in them. This includes models that inherit such a validator, e.g. from a base model of your whole app.
        - **Other types around the model:** in tuples, `Sequence`, `Json[...]`, and unions, with or without a discriminator, e.g. `User | Account`, `User | dict`, or `User | EmailStr`. Only unions of one model, list, or dict with `None`, `str`, `bool`, numbers, dates, times, and `UUID` are safe.
        - **Different types for the same data:** if the version has another model there, e.g. with `schema(Order).field("user").had(type=OldUser)`, or if another param reads the same data as a type that has the field, e.g. as a plain `dict`.
        - **Special aliases:** in the values of fields whose alias is or contains an `AliasPath`, and if the hidden field reads a value that the version reads for another field, through the same alias or an `AliasPath`.
        - **Any key is welcome or nothing is migrated:** in models with `extra="allow"`, and in models of `Query()`, `Header()`, and `Cookie()` params.
        - **Dataclasses and typed dicts:** in models inside dataclasses, `TypedDict`s, and `NamedTuple`s, on any route, also if it has a single body param. Cadwyn doesn't version these models at all.
    - **How to close these cases:** give the endpoint a separate model without the field, which always works. In most cases, you can also forbid extra keys in the version that hides the field, with `schema(User).had(config=ConfigDict(extra="forbid"))`. Clients then get a 422 for every key that the version doesn't know. But this doesn't help if
        - another member of the union accepts the same data, e.g. in `User | dict` or `User | Account`,
        - a `before` validator removes the keys that the version doesn't know,
        - the hidden field reads a value that the version reads for another field,
        - or the model is inside a dataclass, a `TypedDict`, or a `NamedTuple`, where the change of the config doesn't apply either.

        Don't use it for `Header()` models, which would reject every request because of its standard headers, or for models that you also return, unless a response migration removes the hidden field: responses with it would get a 500.
- **Security:** Serializers of request models no longer replace most of what the client has sent. Cadwyn dumps the body for the migrations, so with a `@field_serializer("password")` that returns `"***"`, the endpoint got `"***"` instead of the password in every version, and a login that compared or stored it accepted any password. Now the endpoint gets the value that the client sent, except for the cases below. Migrations still find `"***"` in `request.body`, and `migrate_request()` works the same way.
    - **Upgrade note:** if your data was written by such an endpoint, e.g. hashes of passwords, it may come from the serialized values, so reset it. Cadwyn puts the client's value back where it's certain that your latest model validates it exactly like the client's version, and if the migrations leave the serialized value as it is, move it to another key, or copy its dict. A value that a migration sets itself always wins. Where Cadwyn puts the client's value back, serializers also no longer lose precision or normalize it, e.g. with `value.strip().lower()`: use a validator for that.
    - **`CadwynHeadRequestValidationError`** still has the serialized values, so logs of it don't get the client's password. No serializer runs for extra keys, though. So if the model has `extra="allow"` and a client sends the same password under a second key that Cadwyn passes on, e.g. one that isn't a key of the field, `request.body` and the error still have it, as before. If Cadwyn has put back any values of the client, the error doesn't have the messages of your own validators, nor the ones of Pydantic that can quote a part of the value, e.g. of an invalid `UUID`. It only still has the value if a validator raises Pydantic's own `PydanticKnownError` with the value in it.
    - **These stay as they were, so the endpoint still gets the serialized value**, or fails with a 500 if your latest model rejects it:
        - **Different validation:** fields whose type, constraints, or validators differ between the versions, or whose models have different settings for validation, e.g. `str_strip_whitespace`. Also values that the validation has changed, e.g. from `"5"` to `5`, if their model or its container has a `before` or `wrap` validator, values that are the default of the field in the client's version but not in your latest model, and fields that have `coerce_numbers_to_str=True`, or the same constraint twice, after a validator.
        - **Migrations:** values that a migration has computed from a serialized one or rebuilt from JSON. If a request migration runs, also all serialized values that are `None`, a `bool`, an enum member, a small number, or shorter than two characters, because Python shares these objects. So Cadwyn can't tell whether the migration has set them.
        - **Where the value is:** Cadwyn puts values back in the fields of models, dataclasses, and named tuples, and in lists, tuples, sets, deques, and dicts. The serialized values stay everywhere else, e.g. in `TypedDict`s, in the keys of dicts, and in `Sequence[Password]`, `Iterable[Password]`, or `OrderedDict[str, Password]`, where `Password` is a `str` with a serializer. They also stay in fields with a `serialization_alias` that clients can't use, in items of a list or a dict in a union, e.g. `Union[list[Password], int]`, and in nested models and dicts for which a serializer returns another dict. If the serializer of a field or a model makes a whole list or dict, e.g. sorts it, Cadwyn only puts back all of it, so all of its values stay serialized if the versions validate any of them differently or if a migration changes any of them.
        - **Left out:** fields that a serializer leaves out or that have `exclude=True` get their default. If a model with `extra="allow"` has a field with an alias and a client sends the name of the field instead, the field gets its serialized default, e.g. `"***"`.

        If you hide passwords in dumps, `SecretStr` works everywhere.
- **Security:** Serializers that only run for JSON, e.g. `PlainSerializer(lambda _: "***", when_used="json")`, now also hide values in responses that have no response model or have `Any`, `dict[str, Any]`, or extra keys in it. Cadwyn sent the real values there in every version. This includes serializers that check `info.mode` and `json_encoders`.
    - **Upgrade note:** such responses now have what these serializers return, as in FastAPI. All other values keep their format, even if FastAPI would write them differently, e.g. a `Decimal` without a response model. Response migrations still get the real values, and `migrate_response()` returns the hidden ones where the body has no type. If a secret has been sent, e.g. a token, replace it. If such a serializer raises an exception, the request now fails, as in FastAPI, unless a migration removes the field. If the field is in a nested model, the migration has to remove the whole field of the outermost model that has the nested one in it.
    - **Check your response migrations:** clients get what the serializer returns if a migration leaves a value as it is, moves it, or copies its dict. They still get the real value if a migration computes a new one from it, e.g. `f"{name}:{token}"`; if it moves a `None`, a `bool`, an enum member, a small number, or a string of one character to another key; or if it rebuilds an object from JSON, e.g. with `json.loads()`, and also moves it, changes another value of it, or the object has values in it that JSON has no type for, e.g. a `datetime`, `Decimal`, or `UUID`. If a serializer for JSON removes or adds items, e.g. hides the deleted ones, and a migration changes that list or an item of it, clients get all of its items with their real values, as before. The same happens if a migration changes a list that such a serializer has sorted, and the values of its items don't tell them apart. If the serializer also changes the values that do, what the migration adds to an item can end up at another one. Cadwyn doesn't read iterators, so the objects in them, and everything else in the same field, keep their real values too. So do models with their own `model_dump()` that can't dump JSON, e.g. because it has no `mode` param.
    - **This stays as it was:** if the response model has `extra="allow"` and the field has a `serialization_alias` that the model doesn't read it from, e.g. `token: Masked = Field(serialization_alias="Token")`, clients still get the real value. This also happens if the endpoint returns an object of the response model itself. The value is hidden with `alias="Token"`, without `extra="allow"`, or if the serializer always runs.
- **Security:** Responses no longer have the fields of a subclass of the response model. If the response model had `extra="allow"` and the endpoint returned an object of a subclass, or of any other model or dataclass, clients of every version got its other fields too, e.g. `hashed_password`. Now they get the fields of the response model and its extra keys, as in FastAPI. This also applies to nested models and to the fields that `HeadVersion` hides.
    - **Upgrade note:** if clients need such a field, add it to the response model, or to the versions that have it with `schema(...).field(...).existed_as(...)`. Response migrations still get these fields, and the client gets the ones that they change or put under another key. Dictionaries that the endpoint returns keep all of their keys, and older versions still get the fields that only newer versions of the response model have.
- **Security:** An extra key in a request body no longer replaces the value of a field in a model with `extra="allow"`, except for the cases below. If the model can read the field from several keys, e.g. with `AliasChoices` or `populate_by_name`, a client could send two of them with different values. An access check in `Cadwyn(dependencies=[...])` got the value of the first one, and the endpoint got the value of the other one. Now such a request works as if the client had only sent the first key: once the client's version has read a field from one of its keys, Cadwyn leaves the other ones out. It also leaves out the key under which request migrations find the field, i.e. its `serialization_alias` or its name in that version, even if no version reads the field from there. This also applies to nested models and to `migrate_request()`.
    - **Upgrade notes:**
        - Request migrations and the `model_extra` of the endpoint's model no longer have these other keys, even if all of them have the same value. Everything else that the client sent stays. If the field can also be read from a part of another value, e.g. with `AliasPath("user", "account")`, only that part is left out. But if the path goes through a list or through an object of a typed extra key, e.g. a dataclass, the whole list or object is, and such an object even if it doesn't have that part.
        - If a field doesn't have its own name among its keys, e.g. with `AliasChoices("accountId", "id")`, clients that send several of its keys now get its default, or a 500 if it's required. Clients that send one key always have, because Cadwyn passes the field on under its name. Add the name to the keys to fix this for all clients, e.g. `AliasChoices("accountId", "id", "account")`. If the field has a `serialization_alias`, add that one instead of the name. If it has `exclude=True`, or a serializer leaves it out, no key helps.
        - If a `before` validator of a model adds another key of the same field, Cadwyn can't tell that key from one that the client sent, so it leaves it out too. If the field doesn't have its own name among its keys, it then gets its default, or the request fails with a 500, even if the client sent only one key. And if the validator converts a value, it can get its own result again in your latest model. Let the validator replace the key that it reads instead, and add the name of the field to the keys.
        - If a client sends the name of a field that isn't one of its keys instead of the field, e.g. `account` for `account: int = Field(default=0, alias="accountId")`, migrations and `model_extra` still have what it sent. Pydantic says that the field is set then, so Cadwyn goes by its value: if that isn't the default, the client has also sent the field, and Cadwyn leaves the key out. So Cadwyn also leaves it out if a validator replaces the default, e.g. with `validate_default=True`. And it keeps the key if the client has also sent the field with its default, or if the default comes from a `default_factory`. So if a migration moves `account` to `accountId`, the endpoint can still get the extra key then, and a check in `Cadwyn(dependencies=[...])` gets the value of the field. Don't move a key in a migration that no version reads.
    - **This stays as it was, so the other key can still win:**
        - **Different keys in the versions:** if the client's version reads the field from other keys than your latest model, or in another order, e.g. because of `schema(...).field(...).had(alias=...)`. Then Cadwyn passes on all of the keys. If the version has a model that your latest body doesn't have, e.g. because of `schema(...).field(...).had(type=OldUser)`, this applies if any model of the latest body reads one of these keys for a field with other keys or another order.
        - **Keys of other fields:** if the other key is also a key of another field.
        - **Where the model is:** in a body that is a list or dict itself, e.g. `list[Transfer]`, in iterators, e.g. in a field of the type `Iterable[Transfer]`, and where only a validator puts it, e.g. into an `Any` field.
        - **Typed dicts:** in a `TypedDict` that allows extra keys.
    - **Checks in `Cadwyn(dependencies=[...])`:** these always read the client's body with your latest models, so they can get another value than the endpoint if a field has another key in an older version. Put checks of the body into the endpoint, the route, or `VersionedAPIRouter(dependencies=[...])` instead. These also run with the migrated body. These run twice, first with the model of the client's version. So if a version has the field under another name, a check that reads the field fails with a 500 there, unless the dependency skips the first run, i.e. returns if [`current_dependency_solver`](https://docs.cadwyn.dev/concepts/version_changes/#dependency-re-execution-warning) is `"fastapi"`. Never do that in `Cadwyn(dependencies=[...])`, where it would turn the check off.

## [9.2.5]

### Fixed

- Migrations by path no longer run for the wrong route, or several times for one request, in processes that create many apps with the same `VersionBundle`, such as test suites. Cadwyn remembered the routes of these migrations by their `id()` and didn't forget the routes of apps that were already garbage collected, so a route of a newer app could get the same id and their migrations. This mostly affects 9.2.1 and newer: before 9.2.1, apps that had migrated a request body were never garbage collected.
- A migration by path with several methods, such as `convert_request_to_next_version_for("/users", ["POST", "PUT"])`, now runs once per request if one route has several of these methods (`api_route("/users", methods=["POST", "PUT"])`). Before, it ran once for each of them, so it could change the data twice.
- Migrations of an `HTTPException` no longer change the exception object. If an app raises the same object for every request, clients of the newer versions got the error of an older version after the first request with that version. The app's exception handlers now get a copy of the exception if a migration can run for it, and the same object as before otherwise. Only rely on this for objects of `HTTPException` itself. Raise a new object of any other class, including subclasses from libraries, for each request, because its cookies and other changes can otherwise still reach other clients.
- Migrations with `migrate_http_errors=True` can now add several headers with the same name to an `HTTPException`, such as two cookies with `response.set_cookie()`. Only the first one reached the client. Exceptions that Cadwyn can't copy, such as those that also inherit from `OSError`, still only get the first one.
- With Pydantic 2.14 and newer, requests no longer fail with `CadwynHeadRequestValidationError` if a model with `validate_by_alias=False` also sets `populate_by_name` and has a required field with a `validation_alias`. Pydantic validates such a model by alias anyway, and now Cadwyn expects that too. Responses with such a response model no longer fail with a `ResponseValidationError` either.
- The OpenAPI documents of every version now have the `externalDocs` from `Cadwyn(openapi_external_docs=...)`.
- The dashboards at `/docs` and `/redoc` now list string versions in the order of the `VersionBundle`, from the oldest version to the latest one, like dates. Before, they sorted them as strings, e.g. `v10` before `v9`.
- **Security:** Versioned endpoints now enforce the `max_body_size` that you set on a route, on a router, or in `include_router()`, and respond to larger bodies with a 413, like FastAPI. Cadwyn used to ignore it without an error and accept bodies of any size in every version. The `max_body_size` of `Cadwyn()` itself already worked. The limits of routers and of `include_router()` also apply to their mounts, hosts, and the routes that you add with `add_route()`.
- **Security:** Cadwyn no longer ignores `form_limits` of the app, of versioned routers, and of `include_router()`. Forms and uploads over these limits now get a 400 in every API version, in unversioned routes and routers, and in mounted FastAPI apps, like in FastAPI. Before, only the `form_limits` of the routes themselves and of unversioned routers worked, and the other forms got Starlette's default limits.
    - **Upgrade note:** if you set `max_body_size` or `form_limits` on anything of the above, requests over these limits pass today and will fail after the upgrade. Before upgrading, check that your limits fit the bodies, forms, and uploads that the clients of every API version send, and raise or remove the ones that are too low. If you set no limits, nothing changes.
- **Security:** Cadwyn now generates the OpenAPI document of each version once and keeps it, like FastAPI. Before, it generated the document again for each request to `/openapi.json`. This can take seconds in large apps and blocks the event loop, so a few clients that kept requesting the document could freeze the whole app. Cadwyn still generates the document again if you add or remove routes or change the settings of the app, such as `app.title`, and `openapi_customizer` still runs for each request. Like in FastAPI, a change to an existing route object, such as `route.tags.append(...)`, is only in the document if you make it before the first request for that document. The same goes for anything else that changes between requests, such as the output of a `json_schema_extra` function.
- **Security:** Migrations no longer change the `Response` object that an endpoint returns if it is of one of the classes below. If an endpoint returns the same object for several requests, such as a cached response, the cookies, headers, status code, and body changes that a migration gave to one client reached the clients after it, in every version. So one user could get the session cookie of another. Now migrations get a copy of the object, also as `ResponseInfo._response`, and its headers no longer keep the API version header of earlier responses either. If no migration reads the headers of the response or changes it, the client gets the object of the endpoint itself, as before.
    - **What is protected:** objects of `Response`, `JSONResponse`, `HTMLResponse`, `PlainTextResponse`, `RedirectResponse`, and `FileResponse` themselves. Return a new object of any other class, such as `StreamingResponse` and all subclasses, including those from libraries, for each request, because its cookies and other changes can otherwise still reach other clients. The same goes for tasks that a migration adds to the `BackgroundTasks` of a response: if the endpoint returns the same object again, they also run for later requests.
    - **Upgrade note:** if something else keeps the object that the endpoint returned, such as a background task that reads `response.status_code` or `response.headers`, it now sees them without the changes of the migrations.

## [9.2.4]

### Fixed

- `current_dependency_solver` is now `"fastapi"` in the first run of the dependencies, and in apps without Cadwyn, also if a versioned endpoint calls another app in the same process, e.g. with `httpx.ASGITransport` or by passing on its own scope. It was always `"cadwyn"` there, so the called app silently skipped whatever its dependencies only do for `"fastapi"`, such as checking a token. In a FastAPI app with the routers of `generate_versioned_routers()`, clients could cause the same by pipelining two requests on one connection to uvicorn.
- Routes no longer get a wrong version of a model for as long as the app lives if another thread asks Cadwyn for models of the same `VersionBundle` while the app starts, e.g. with `migrate_response_body()` or by starting a second app. Mostly generics used without type args, such as `Page` instead of `Page[Item]`, silently validated requests of older versions without the changes of these versions. The same could happen to the models that the other thread asked for.
- `generate_versioned_models()` returns the same models to every thread, also if several threads call it, `migrate_request()`, `migrate_response()`, or `migrate_response_body()` with a new `VersionBundle` at the same time. Each of them used to generate its own copies, so `migrate_request()` and `migrate_response()` could raise a `CadwynError` for an object of the right version. Now all of them get the copies of the thread that was the first to finish.
- Versioned endpoints can now return a `Response` whose body is not text, such as an image, a PDF, or compressed data. Before, every version responded with a 500 (`UnicodeDecodeError`). Response migrations get such a body as `bytes`, and can also set `response.body` to `bytes`. If no migration changes the body of a `Response`, clients now get exactly the bytes that the endpoint returned, except for the string of a `JSONResponse` whose content type isn't `application/json`, which they still get without the quotes. Before, Cadwyn decoded and encoded them, which changed e.g. the indentation of a custom `JSONResponse`, and some bodies with a charset such as `utf-16`.
- The OpenAPI document no longer lists the root paths of earlier requests in `servers`. An app that is reachable under several root paths, e.g. behind two proxies or mounted twice, gave clients servers that don't work for them, and made internal paths public. Cadwyn also no longer changes the list that you pass as `servers`. Now each document only has the root path of its own request, like in FastAPI.
- The links on `/docs` and `/redoc` now work for string versions with characters such as `+`, `&`, and `#`, e.g. `Version("2.0+build")`. They led to an empty page.
- A request that sends an API version is no longer answered by unversioned routes when it inherits the context variables of an earlier request that got `api_version_default_value`. If both had a route for the path, the client silently got the response of the unversioned one, or a 200 where there should be a 404. It happened to requests that clients pipeline on one connection to uvicorn, and to requests that an in-process client, such as `httpx.ASGITransport`, sends from one task.
- If Cadwyn fails to initialize the app after it has added the routes of some versions, it now removes them, because the next request initializes the app again. Before, every try added these routes once more, so an app that failed for every request kept growing, and an app that recovered had duplicate routes in `app.routes`.
- An app whose first requests arrive in several threads at once, e.g. on a server that runs an event loop per thread and sends no `lifespan` events, now adds the routes of its versions only once. Before, every thread added them again, so `app.routes` had duplicates and generating OpenAPI warned about duplicate operation ids.
- `endpoint(...).had(path=...)` now accepts paths with convertors, such as `/files/{file_path:path}`, for HTTP routes. It raised a `RouterPathParamsModifiedError` because it took `file_path:path` for the name of another path parameter.
- If `VersionBundle(...)` raises an error, its version changes can now be used in another `VersionBundle`. Before, some of them stayed bound to the invalid one, so the next bundle, such as in the next test or notebook cell, failed with "You tried to bind version change ... to two different versions".
- Cadwyn now closes all uploads of a request, including the ones that migrations have added, even if closing one of them raises an error or if `asyncio.Task.cancel()`, e.g. from an `asyncio.timeout()`, arrives meanwhile. Before, the uploads after it stayed open. The error or the cancellation is raised as before, but only after closing all of them.
- With Pydantic before 2.14, requests and responses of older API versions no longer fail with `TypeError: 'MockValSer' object cannot be converted to 'SchemaSerializer'` when a model with `defer_build=True` is the bound of the `TypeVar` of a generic used without type args, e.g. `Page` with `item: T` and `T = TypeVar("T", bound=Item)`, or is in a `SerializeAsAny` field. Pydantic can only serialize such values once it has built their class. Your code builds the latest `Item` when it uses it, but nothing built the copies that Cadwyn generates for the API versions. Now Cadwyn builds the copies of the models in such fields, and all others stay deferred.
- Generic models whose typed extra fields only use a type parameter in a `Callable`, such as `__pydantic_extra__: dict[str, Callable[[], T]]`, no longer fail with a `SchemaGenerationError` when a version changes the bound of `T`. Pydantic only checks that such values can be called, so nothing in them depends on the version.
- `cadwyn render` now names an import string without `:` in its error even if the string has curly braces. Before, it failed with a `KeyError` or a `ValueError`.

## [9.2.3]

### Fixed

- Setting callback routes with `endpoint(...).had(callbacks=...)` no longer changes the routes passed to Cadwyn. Older API versions now use their own copies of those callback routes ([#713](https://github.com/zmievsa/cadwyn/issues/713)).

## [9.2.2]

### Fixed

- On FastAPI 0.168.5, routes renamed with `endpoint(...).had(path=...)` could return 404 at the renamed path. Cadwyn now updates the route's compiled path when it renames the route.

## [9.2.1]

### Fixed

- Cadwyn no longer keeps every route that has migrated a request body, and the app of each, alive for the rest of the process. The results of its body checks were kept in module-level caches that held the routes' dependants and fields, and through their endpoints, the routes and apps. A process that builds many apps, such as a test suite that makes one per test, grew with every app and spent seconds in each garbage collection ([#706](https://github.com/zmievsa/cadwyn/issues/706)).

## [9.2.0]

### Changed

- Cadwyn now requires FastAPI 0.168.0 or newer. If this upgrades FastAPI in your project, its breaking changes may affect existing API versions too. See the [FastAPI release notes](https://fastapi.tiangolo.com/release-notes/).

- Cadwyn avoids copying and rebuilding response fields that route generation would discard. In @akash-algo1's [benchmark with 300 routes and 23 versions](https://github.com/zmievsa/cadwyn/pull/688), initialization took 7.6 seconds instead of 10.2.

### Fixed

- Type checkers now accept `Annotated[T, Depends(f)]` in the dependency lists of `Cadwyn()` and `endpoint(...).had()` ([#697](https://github.com/zmievsa/cadwyn/issues/697)).

- Cadwyn preserves the upload position when an older API version makes an extra dependency call through an override ([#696](https://github.com/zmievsa/cadwyn/issues/696)).
- With Pydantic before 2.14.3, the unresolved return annotation in [#324](https://github.com/zmievsa/cadwyn/issues/324) no longer causes an `ImportError` on the first request. Cadwyn now responds like FastAPI in that case. Thanks to @akash-algo1 for the original fix and optimization in [#688](https://github.com/zmievsa/cadwyn/pull/688).
- Cadwyn no longer rewinds a `bytes` upload for HEAD when an older API version calls a dependency more often and that extra call moves the file. This can happen when the versions declare the same number of dependencies but differ in their order, `use_cache` settings, or security scopes ([#695](https://github.com/zmievsa/cadwyn/issues/695), [#696](https://github.com/zmievsa/cadwyn/issues/696)). Thanks to @Beehtrix for the original security scope fix and regression test in [#698](https://github.com/zmievsa/cadwyn/pull/698).

## [9.1.0]

These are the changes since 9.0.0. The release candidate 9.1.0rc1 had all of them except the last two entries under Changed and the last entry under Fixed.

### Added

- `cadwyn` now installs `cadwyn-core` in the same version, a new package with Cadwyn's versioning that only needs Pydantic. Install it on its own to use versions, version changes, data migrations, and versioned models without FastAPI and Starlette, importing them from `cadwyn_core`; see [Without FastAPI](https://github.com/zmievsa/cadwyn/blob/main/docs/how_to/migrate_data_outside_of_routes.md#without-fastapi). `cadwyn` and `cadwyn_core` fail at import, naming both versions, if their versions differ or `cadwyn-core` is missing. Runtime annotation introspection, such as `typing.get_type_hints()`, works on everything in `cadwyn_core` with or without FastAPI and Starlette: its annotations name Starlette's classes when Starlette is installed, the classes of the objects that Cadwyn gives instead of them without it, and stand-ins for FastAPI's classes until `cadwyn` is imported ([#203](https://github.com/zmievsa/cadwyn/issues/203)).
- `migrate_request()` and `migrate_response()` migrate requests and responses outside of routes, e.g. for webhooks, messages in queues, or APIs that aren't built with FastAPI. They run the same migrations by schema as routes and do what routes do around them, take and return the body, the headers, the cookies, and the query params or the status code, and return them in the new `MigratedRequest` and `MigratedResponse`. They also migrate between two older versions with `to_version` and `from_version`. They run the migrations in the client's version, as routes do, and raise a `CadwynError` for model objects of other versions instead of migrating their data again. The new "Migrate data outside of routes" how-to guide shows how to move from `migrate_response_body()`, which works as before ([#203](https://github.com/zmievsa/cadwyn/issues/203)).

### Changed

- The errors that Cadwyn's versioning raises, such as `CadwynError`, `CadwynStructureError`, `SchemaGenerationError`, and `CadwynHeadRequestValidationError`, are now defined in `cadwyn_core.exceptions`. `cadwyn.exceptions` imports them, so they're the same classes, and `except` clauses keep working. Their `__module__` is now `cadwyn_core.exceptions`, which tracebacks show, and Cadwyn 9.0 can't unpickle the pickles of them that this version makes, e.g. during a rolling deploy. Cadwyn's private modules `cadwyn._utils` and `cadwyn._asts` moved to `cadwyn_core` too and keep working under their old names ([#203](https://github.com/zmievsa/cadwyn/issues/203)).
- Versions, version changes, the schema, enum, and endpoint instructions, and data migrations are now defined in `cadwyn_core.structure`. `cadwyn` and `cadwyn.structure` still export them, and every module and name of `cadwyn.structure` keeps working as the same objects. Their `__module__` is now `cadwyn_core.structure` or one of its modules, e.g. `cadwyn_core.structure.versions.VersionBundle`, which reprs and tracebacks show, and Cadwyn 9.0 can't unpickle the pickles of them that this version makes ([#203](https://github.com/zmievsa/cadwyn/issues/203)).
- The generation of versioned models, `generate_versioned_models()`, `SchemaGenerator`, `migrate_request()`, `migrate_response()`, and `migrate_response_body()` are now defined in `cadwyn_core.schema_generation`. `cadwyn.schema_generation` still exports them, `cadwyn` still exports the ones that it exported before, and every module and name of `cadwyn.schema_generation` keeps working as the same objects. Their `__module__` is now `cadwyn_core.schema_generation`, which reprs and tracebacks show, and Cadwyn 9.0 can't unpickle the pickles of them that this version makes ([#203](https://github.com/zmievsa/cadwyn/issues/203)).
- The docs now call request and response converters "data migrations", and name them "migrations by schema" and "migrations by path" everywhere.
- The docs now say HEAD where they meant the HEAD version rather than the latest version that clients see.
- The introduction to version changes no longer calls HEAD your latest version. Cadwyn generates every other version, including the latest, from HEAD.
- The "Migrate data outside of routes" guide now says what validating the older version first means for your own migration loop: without schema instructions, older requests have to fit HEAD's fields and validators. It also says which errors `migrate_request()` and `migrate_response()` raise, and that `CadwynHeadRequestValidationError` isn't a `ValueError`.
- The docs now say that `cadwyn-core` fails at import next to another version of `cadwyn`, 9.0 included, and that a project that requires both in different packages should require at least the same version of `cadwyn` as of `cadwyn-core`.
- `VersionBundle.version_values` is now part of the supported API.
- The documentation and the README were edited for clarity without changing what they say about Cadwyn.
- For contributors: `make check` no longer checks the links to external sites, which failed it at random, and no longer needs network access or Chrome for its link check. It still checks the links to files and headings in the docs. The new `make links` checks every link, including the external ones.

### Fixed

- `typing.get_type_hints()` works on `schema(...).field(...).had()` and `FieldChanges` instead of raising a `NameError`.
- `CadwynHeadRequestValidationError` can be unpickled, e.g. when a worker process raises it, instead of failing with a `TypeError`.
- The docs now say that `migrate_response_body()` takes plain data, because objects of the HEAD models can fail in it ([#651](https://github.com/zmievsa/cadwyn/issues/651)).
- The docs no longer claim that `migrate_response_body()` runs migrations by path. It runs only the migrations by schema of the model you pass.
- A plain `Response` whose content type is exactly `application/json` now reaches clients with the bytes that the endpoint returned, as it already did with parameters such as `application/json; charset=utf-8`. Cadwyn used to encode its body as a JSON string a second time, e.g. `"{\"a\": 1}"` instead of `{"a": 1}`, in every version, with or without migrations. Response migrations by path still get its body as text and can set it to text, which also reaches clients as it is. This fix was already released in 9.0.1 but not in 9.1.0rc1 ([#638](https://github.com/zmievsa/cadwyn/issues/638)). Thanks to @ununto for the first fix in [#650](https://github.com/zmievsa/cadwyn/pull/650), which this one builds on.

## [9.0.1]

### Fixed

- A plain `Response` whose content type is exactly `application/json` now reaches clients with the bytes that the endpoint returned, as it already did with parameters such as `application/json; charset=utf-8`. Cadwyn used to encode its body as a JSON string a second time, e.g. `"{\"a\": 1}"` instead of `{"a": 1}`, in every version, with or without migrations. Response migrations by path still get its body as text and can set it to text, which also reaches clients as it is ([#638](https://github.com/zmievsa/cadwyn/issues/638)). Thanks to @ununto for the first fix in [#650](https://github.com/zmievsa/cadwyn/pull/650), which this one builds on.

## [9.0.0]

### Breaking

- Cadwyn now requires Python 3.11 or newer. Upgrade Python, or stay on Cadwyn 8.x ([#548](https://github.com/zmievsa/cadwyn/pull/548)).
- Cadwyn now requires Pydantic 2.12.0 or newer. Upgrade Pydantic, or stay on Cadwyn 8.x ([#570](https://github.com/zmievsa/cadwyn/issues/570)).
- Removed `/changelog`, `generate_changelog()`, and `hidden()`. Remove their calls and the changelog arguments of `Cadwyn()`, keeping the instructions that you wrapped in `hidden()`; `changelog_url=None` and `include_changelog_url_in_schema=False` still work with a `DeprecationWarning` until 10.0 ([#487](https://github.com/zmievsa/cadwyn/issues/487)).
- Removed `Cadwyn(openapi_prefix=...)`. Set the root path on your server instead ([#488](https://github.com/zmievsa/cadwyn/issues/488)).
- Removed `Cadwyn(api_version_header_name=...)`. Pass the same value to `api_version_parameter_name` ([#550](https://github.com/zmievsa/cadwyn/pull/550)).
- Removed `Cadwyn.add_header_versioned_routers()`. Put the versions and their changes in a `VersionBundle`, then include the latest routers with `generate_and_include_versioned_routers()` ([#550](https://github.com/zmievsa/cadwyn/pull/550)).
- Removed `Version.version_changes`, `HeadVersion.version_changes`, and `VersionBundle.version_dates`. Use `changes` and `version_values` instead ([#550](https://github.com/zmievsa/cadwyn/pull/550)).
- API version headers whose names contain underscores, such as `api_version_parameter_name="api_version"`, are now validated and documented under that exact name. Invalid versions get a 422 instead of the latest version, and OpenAPI shows `api_version` instead of `api-version`, which Cadwyn never read, so regenerate clients that send `api-version` ([#630](https://github.com/zmievsa/cadwyn/pull/630)).
- With path versioning, Cadwyn now reads the API version only from the `{api_version}` parameter of the matched route, not from any URL segment that equals a version, such as a tenant ID. Values that aren't one of your versions get a 404 or a rejected WebSocket, and a URL that matches routes of several versions with `{api_version}` in different positions raises `CadwynError`, so check that clients send the version in its route position and keep that position the same across versions. `URLVersionManager` now takes `api_version_parameter_name` and `versioned_routers` instead of `possible_version_values` ([#622](https://github.com/zmievsa/cadwyn/pull/622)).
- `.had(alias=...)` and `.didnt_have("alias")` now also change the validation and serialization aliases that Pydantic derived from the old alias, so older versions use the documented key and reject data with only the old key. Add request and response migrations for the key, or remove the alias change to keep the old key (required in `HeadVersion`); see [alias migrations](https://docs.cadwyn.dev/concepts/schema_migrations/#change-a-field-in-the-older-version) ([#465](https://github.com/zmievsa/cadwyn/issues/465)).
- Request and response migrations by schema now also run for that schema as a union member (`Union[A, B]`, `Optional[A]`), in `Annotated`, and in named type aliases. A migration of the whole union replaces its members' migrations in the same version change. Remove path migrations that now duplicate them, return model objects from such endpoints, and pass `migrate_http_errors=False` to member migrations; see [data migrations](https://docs.cadwyn.dev/concepts/version_changes/#data-migrations) for the new errors ([#530](https://github.com/zmievsa/cadwyn/issues/530)).
- `list[Model]` and `dict[str, Model]` request bodies now keep extra keys, set fields, and aliased values in older versions, and run default factories for unset fields, when Cadwyn can be sure that it's right. Check code that uses `model_extra`, `exclude_unset`, or stateful factories, and set fields in a request migration if older clients need them; [known limitations](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations) lists the bodies that keep the old behavior ([#566](https://github.com/zmievsa/cadwyn/issues/566)).
- Computed fields of request bodies no longer reach `request.body` or the latest model as input. Compute such values in the migrations that need them, and stop reading them from `model_extra`; responses and models that override `model_dump()` keep their previous behavior ([#570](https://github.com/zmievsa/cadwyn/issues/570)).
- Cadwyn no longer parses request bodies as JSON when FastAPI reads them as bytes, e.g. without a `Content-Type` header, so migrations and body params may now get bytes or defaults. Send `Content-Type: application/json`, or set `strict_content_type=False` on the app, router, or route ([#531](https://github.com/zmievsa/cadwyn/issues/531)).
- When a request body with restored validation aliases fails the latest version's validation, Cadwyn no longer solves the latest dependencies a second time, and `CadwynHeadRequestValidationError` has the restored body's errors. Update handlers and tests that read these errors; to get a default that only a custom core schema supplies, delete the rejected value in a request migration ([#563](https://github.com/zmievsa/cadwyn/issues/563)).
- `migrate_response_body()` now restores validation aliases only when missing keys would certainly fail validation, as routes do, and a restored body that still fails reports its own errors. Set validation keys in response migrations for other cases, and update handlers and tests that check these errors ([#565](https://github.com/zmievsa/cadwyn/issues/565)).
- Response fields with different validation and serialization aliases, whose default comes only from a custom core schema, now keep their values in `migrate_response_body()`, and invalid values raise errors in routes too instead of becoming the default. To get the default, delete such values in a response migration or from `latest_body` ([#565](https://github.com/zmievsa/cadwyn/issues/565)).
- `Json[...]` fields in supported request bodies now get the string that the client sent, e.g. `Json[Any]` keeps `"123"` instead of giving `123`. Make clients encode such values once instead of twice; migrations that encode values with `json.dumps()` keep working, subject to [known limitations](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations) ([#538](https://github.com/zmievsa/cadwyn/issues/538)).
- A param or dependency named `body`, or named after the body's alias, no longer replaces the request body. Path migrations of affected endpoints with files, forms, or embedded bodies now get the client's body or `request.form`; replace uploads in a request migration, or read the dependency's value explicitly ([#526](https://github.com/zmievsa/cadwyn/issues/526)).
- On FastAPI 0.158.2+, dependencies and overrides next to an endpoint's form model now get their own form values instead of defaults or 500 errors, including when an optional form model is omitted. Remove workarounds; params that Cadwyn can't give the right value now raise `CadwynError`, so use distinct names or aliases, or read the form from `Request` (see [known limitations](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations)) ([#527](https://github.com/zmievsa/cadwyn/issues/527)).
- On FastAPI 0.158.2+, dependency form models keep unused `AliasChoices` keys as extras. Stop sending unused aliases when the model forbids extra fields, or allow extras if you need them ([#527](https://github.com/zmievsa/cadwyn/issues/527)).
- On FastAPI 0.158.2+, when a request omits an optional form model and other params read the form, those params now get the untouched form values and the keys that a request migration sets, as in plain FastAPI. The model gets the migrated body only if it has fields of the model. Remove lost-value workarounds; a migrated body that isn't a dict, or that has a dict or a nested collection as a value, raises `CadwynError` ([#529](https://github.com/zmievsa/cadwyn/issues/529)).
- On FastAPI 0.153.0+, supported unions of form models keep lists, sets, and tuples from validators or migrations instead of reducing them to one item. Accept the container or select its last item explicitly; [conflicting field shapes](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations) keep the old behavior before FastAPI 0.161.0 and raise `CadwynError` on newer versions ([#532](https://github.com/zmievsa/cadwyn/issues/532)).
- Plain enums and flags with `enum(...)` instructions now reach endpoints as latest members, including in `Iterable[...]` and `Generator[...]` fields, and older enums accept matching latest members. Compare union fields to members rather than raw values, use migrations if you relied on `_missing_` replacing known members, and use `isinstance(member, MyEnum)` to tell latest members apart ([#521](https://github.com/zmievsa/cadwyn/issues/521)).
- Versioned enums now keep aliases, `nonmember()` attributes, `@member` functions, definition order, and custom member attributes, and `had()` creates members as the class body does. Send member values, treat `@member` functions as members, and update OpenAPI snapshots; a custom `__new__` that can't recreate attributes from the member value now fails at startup, so compute such attributes from the value (see [Enum migrations](https://docs.cadwyn.dev/concepts/enum_migrations/#how-cadwyn-copies-enums)) ([#555](https://github.com/zmievsa/cadwyn/issues/555)).
- `enum(MyEnum).had(member=auto())` now uses the enum's `_generate_next_value_`. Pass explicit values to keep the old ones ([#554](https://github.com/zmievsa/cadwyn/issues/554)).
- When several params read a lazy `Iterable` or `Generator` request field, each now gets all of its items, as in plain FastAPI, instead of the items that the others haven't consumed. A param that reads such a body as another type (e.g. `body: dict = Body()`) now finds an iterable instead of an iterator at that field, so replace `next(value)` with `next(iter(value))` ([#633](https://github.com/zmievsa/cadwyn/pull/633)).
- Type parameters without type args, such as the `T` of a bare `Page` or `item: T` in a non-generic model, now validate and document their bounds, constraints, and defaults with each version's models and enums, so older versions reject latest-only shapes. Add request and response migrations for the outer model or the endpoint; where Cadwyn can't version such a fallback, it raises `SchemaGenerationError` at startup, so pass explicit type args there ([#584](https://github.com/zmievsa/cadwyn/issues/584)).
- In older versions, subclasses of bases supplied through `__mro_entries__` (e.g. `class Child(Alias())`) now inherit the versioned copies of their resolved bases, like explicit subclasses. Update their migrations for the older-version fields, and fix rename or deletion instructions that now fail at startup ([#588](https://github.com/zmievsa/cadwyn/issues/588)).
- Renaming a field now fails at startup when a base or a subclass would keep the old name next to the new one. Rename it in the declaring base and, in the same version, in the subclasses or other bases that keep it, or add the old field with `existed_as()` to keep both; see [inherited fields](https://docs.cadwyn.dev/concepts/schema_migrations/#fields-that-a-schema-inherits) ([#525](https://github.com/zmievsa/cadwyn/issues/525), [#581](https://github.com/zmievsa/cadwyn/issues/581)).
- `.didnt_exist` now fails at startup if the schema would still inherit that field from a base. Delete it from the base in the same version too ([#582](https://github.com/zmievsa/cadwyn/issues/582)).
- Container defaults and metadata keep their subclass types and attributes, and containers that Cadwyn can't copy safely raise `SchemaGenerationError`. Use plain containers for versioned classes or callables, and break cycles through factories (see [Defaults](https://docs.cadwyn.dev/concepts/schema_generation/#defaults)) ([#564](https://github.com/zmievsa/cadwyn/issues/564)).
- `cadwyn render` handles `NamedTuple`, `defaultdict`, and `Counter` defaults, and raises `CadwynRenderError` for defaults that it can't render faithfully. Use a named `Field(default_factory=...)` for them; nonfinite floats and complex numbers now render as executable `float(...)` and `complex(...)` calls ([#590](https://github.com/zmievsa/cadwyn/issues/590)).
- `had(...)` now rejects the current object itself even when it is unequal to itself, such as a shared `math.nan`. Remove the redundant instruction ([#541](https://github.com/zmievsa/cadwyn/issues/541)).
- The `InvalidGenerationInstructionError` for a `had(...)` that sets a field attribute to its current value now says `of "Model"` instead of `from "Model"`. Update tests that match the old wording ([#541](https://github.com/zmievsa/cadwyn/issues/541)).
- `schema(M).validator(M.check_a).didnt_exist` no longer removes another validator when `check_a` holds a function named like it, such as `check_b` in `check_a = field_validator("a")(check_b)`. It now removes `check_a`, or raises `CadwynStructureError` if the function backs several validators; then pass the attribute name, e.g. `schema(M).validator("check_a").didnt_exist` ([#133](https://github.com/zmievsa/cadwyn/issues/133)).

### Added

- FastAPI WebSocket routes now support `endpoint("/ws", ["WEBSOCKET"])` with `.existed`, `.didnt_exist`, and `.had(path=..., name=..., dependencies=...)` ([#67](https://github.com/zmievsa/cadwyn/issues/67)).
- Pass `openapi_customizer` to `Cadwyn()` to customize each generated OpenAPI document with its selected version, or `None` for the unversioned document. The callback must be synchronous and return the edited dict or a replacement dict ([#255](https://github.com/zmievsa/cadwyn/issues/255)).
- Remove a validator assigned as a model attribute, such as `check_x = field_validator("x")(func)`, with `schema(M).validator("check_x").didnt_exist` ([#133](https://github.com/zmievsa/cadwyn/issues/133)).
- Change a model's Pydantic config in older versions with `schema(Model).had(config=ConfigDict(...))`. It supports keys such as `extra`, `frozen`, `title`, and `validate_by_name` on models without subclasses; see [Change model configuration](https://docs.cadwyn.dev/concepts/schema_migrations/#change-model-configuration-in-the-older-version) ([#91](https://github.com/zmievsa/cadwyn/issues/91)).
- Pass `run_background_tasks_of_latest_version_dependencies=True` to `Cadwyn()` or `generate_versioned_routers()` to run tasks added during the latest dependency solve even when the endpoint has no `BackgroundTasks` param ([#568](https://github.com/zmievsa/cadwyn/issues/568)).
- Documented that responses are validated twice: a model object that an endpoint returns runs its validators and `model_post_init` again ([#592](https://github.com/zmievsa/cadwyn/issues/592)).

### Changed

- Type checkers now accept unions in `convert_request_to_next_version_for()` and `convert_response_to_previous_version_for()` ([#530](https://github.com/zmievsa/cadwyn/issues/530)).
- `had(...)` instructions now accept distinct values that compare equal, such as `True` and `1`, instead of rejecting real changes. Unknown objects are compared by identity (see [instruction comparisons](https://docs.cadwyn.dev/concepts/schema_migrations/#change-a-field-in-the-older-version)) ([#541](https://github.com/zmievsa/cadwyn/issues/541)).

### Deprecated

- Dropping the background tasks that dependencies add during the latest dependency solve, when the endpoint has no `BackgroundTasks` param, now warns once per route; 10.0 will run them. Pass `run_background_tasks_of_latest_version_dependencies=True` now, and add each task only when `current_dependency_solver == "fastapi"` to avoid duplicates; see [background tasks](https://docs.cadwyn.dev/concepts/version_changes/#background-tasks-added-by-dependencies) ([#568](https://github.com/zmievsa/cadwyn/issues/568)).

### Fixed

- `typing.get_type_hints()` no longer fails on `generate_versioned_routers()` ([#614](https://github.com/zmievsa/cadwyn/pull/614)).
- Generated WebSocket routes now pick the API version from the header, path, or a constant default with the same rules as HTTP requests, and reject missing or invalid versions before accepting the connection ([#67](https://github.com/zmievsa/cadwyn/issues/67)).
- Background tasks can now read `UploadFile` params: Cadwyn closes uploads after the response and its background tasks, including the uploads that migrations add, replace, or remove ([#561](https://github.com/zmievsa/cadwyn/pull/561)).
- Client disconnects no longer leave uploaded files open on unversioned routes or when a dependency fails before a versioned endpoint runs; see [upload cleanup](https://docs.cadwyn.dev/concepts/version_changes/#migration-of-non-body-attributes) ([#594](https://github.com/zmievsa/cadwyn/issues/594)).
- Plain enums and flags with `enum(...)` instructions now work in lazy `Iterable` and `Generator` request fields without consuming items early, with the same values as `list` fields ([#591](https://github.com/zmievsa/cadwyn/issues/591)).
- Unchanged members of enum copies now keep the attributes and slots set, overwritten, or deleted after construction, such as labels added after class creation or by a metaclass ([#589](https://github.com/zmievsa/cadwyn/issues/589)).
- Responses whose validation aliases are restored now run model validators once, avoiding duplicated side effects in routes and `migrate_response_body()` ([#565](https://github.com/zmievsa/cadwyn/issues/565)).
- Supported request and response bodies with versioned plain enums or flags no longer fail with a 500; omitted enum defaults work on FastAPI before 0.148 when that version has the member. See [known limitations](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations) for strict responses and unsupported containers ([#521](https://github.com/zmievsa/cadwyn/issues/521)).
- On FastAPI 0.153.0+, unions of form models no longer fail with a 500 for supported container fields; optional unions also receive their data on 0.161.0+ ([#532](https://github.com/zmievsa/cadwyn/issues/532)).
- Models with schema instructions no longer fail to copy annotations such as `Final[int]`, `TypeGuard`, `TypeIs`, or `ClassVar[Final[...]]` ([#576](https://github.com/zmievsa/cadwyn/issues/576)).
- Versioned mixin enums now support `vars()` and `__dict__`, and enums declaring `__slots__` no longer fail to copy ([#555](https://github.com/zmievsa/cadwyn/issues/555)).
- In supported request bodies with unchanged schemas, `Json[...]` fields accepting strings or string-enum members no longer fail with a 500 ([#538](https://github.com/zmievsa/cadwyn/issues/538)).

## [8.2.3]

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
- **Security:** With FastAPI 0.164.0 and newer, versioned endpoints now enforce the `max_body_size` that you set on a route, on a router, or in `include_router()`, and respond to larger bodies with a 413, like FastAPI. Cadwyn used to ignore it without an error and accept bodies of any size in every version. The `max_body_size` of `Cadwyn()` itself already worked. The limits of versioned routers and of `include_router()` still don't apply to their mounts and to the routes that you add with `add_route()`: set the limit in `Cadwyn()` for these.
- **Security:** With FastAPI 0.165.0 and newer, Cadwyn no longer ignores `form_limits` of the app, of versioned routers, and of `include_router()`. Forms and uploads over these limits now get a 400 in every API version, in unversioned routes and routers, and in FastAPI apps that you mount in the app, like in FastAPI. Before, only the `form_limits` of the routes themselves and of unversioned routers worked, and the other forms got Starlette's default limits.
    - **Upgrade note:** if you set `max_body_size` or `form_limits` on anything of the above, requests over these limits pass today and will fail after the upgrade. Before upgrading, check that your limits fit the bodies, forms, and uploads that the clients of every API version send, and raise or remove the ones that are too low. If you set no limits, nothing changes.

## [8.2.2]

### Fixed

- `current_dependency_solver` is now `"fastapi"` in the first run of the dependencies, and in apps without Cadwyn, also if a versioned endpoint calls another app in the same process, e.g. with `httpx.ASGITransport` or by passing on its own scope. It was always `"cadwyn"` there, so the called app silently skipped whatever its dependencies only do for `"fastapi"`, such as checking a token. In a FastAPI app with the routers of `generate_versioned_routers()`, clients could cause the same by pipelining two requests on one connection to uvicorn.

## [8.2.1]

### Fixed

- A plain `Response` whose content type is exactly `application/json` now reaches clients with the bytes that the endpoint returned, as it already did with parameters such as `application/json; charset=utf-8`. Cadwyn used to encode its body as a JSON string a second time, e.g. `"{\"a\": 1}"` instead of `{"a": 1}`, in every version, with or without migrations. Response migrations by path still get its body as text and can set it to text, which also reaches clients as it is ([#638](https://github.com/zmievsa/cadwyn/issues/638)). Thanks to @ununto for the first fix in [#650](https://github.com/zmievsa/cadwyn/pull/650), which this one builds on.

## [8.2.0]

### Possibly breaking

- With FastAPI 0.158.2 or newer, a form field of a dependency override that has the same name as the endpoint's form model param and accepts any value (e.g. `body: Any = Form()` next to `body: Annotated[MyModel, Form()]`) now gets its own value from the form instead of the whole form model, like in FastAPI itself (#496).

### Added

- The README and the documentation now link to the author's blog and X.
- Documented how Cadwyn works inside, for contributors, on the new "Architecture" page in the "Theory" section of the documentation (#202).
- [Design decisions and trade-offs](https://docs.cadwyn.dev/theory/design_decisions/) now lists more known limitations, more rules for changing Cadwyn, and how to check a change (#202).

### Fixed

- The `cadwyn` command can import modules from the current directory again, so `cadwyn render module data.schemas --app=main:app --version=...` works when run from the folder that contains `main.py` and `data/`. Before, it failed with `ModuleNotFoundError` unless it was run as `python -m cadwyn`. Cadwyn 1.0.2 had fixed this, but later versions stopped putting the current directory on `sys.path`.
- The how-to examples for changing schemas are now tested, which removed their unused imports and added the missing import of the version changes in the "Narrow the type" example.
- Fixed documentation examples that failed or did the opposite of what they described: reversed field renames in the data migration and rename-a-field examples, the `migrate_response_body()` call without its `versions` argument, swapped "adding" and "removing" enum member examples, a `VersionChangeWithSideEffects` example without `instructions_to_migrate_to_previous_version`, a `hidden()` example that changed path params (which Cadwyn rejects), a "remove a required field" recipe that left HEAD without the default it needs, and missing or wrong imports in several examples.
- The examples on the "Version changes", "Changelogs", and "Enum migrations" documentation pages are now tested. This fixed the example of migrating HTTP errors, which changed 400 to 404 instead of changing the latest 404 back to 400, the example of returning an internal representation, which unpacked an object as a dict, and missing imports in the `current_dependency_solver` example. The "Version changes" page also no longer suggests renaming an inherited field in each child schema instead of the parent, which keeps the old field next to the new one. The "Enum migrations" examples now show the enum they change (`class MyEnum(str, Enum)`).
- The code examples on the "Schema migrations", "API version parameter", "Schema generation", "Endpoint migrations", and "Main App" pages are now tested. Examples that could not run now work as written: they no longer import from hypothetical `versions` and `my_versions` modules or pass `...` to `Cadwyn()`, and the validator examples no longer have unused imports. The "Schema migrations" page now says to rename an inherited field in the schema that declares it, because renaming it in a subclass keeps the old field next to the new one. The `cadwyn render` examples on the "Schema generation" page now say to run them from the app's directory.
- Fixed documentation claims that contradicted Cadwyn's behavior: that Cadwyn only supports date-based versions, that `api_version_parameter_name` defaults to `"X-API-VERSION"`, that a schema can have both `default` and `default_factory`, that validators can reject values with `TypeError`, and references to the `data.vXXXX_XX_XX` packages that Cadwyn no longer generates.
- With FastAPI 0.158.2 or newer, endpoints with an optional form model (e.g. `body: Annotated[Optional[MyModel], Form()] = None`) no longer fail with a 500 error in every API version when the request has none of the model's form fields. Request migrations get `None` as the body, and the endpoint gets the param's default (#495).
- With FastAPI 0.158.2, endpoints that take a form model no longer fail with a 500 error, and endpoints that take an optional form model now get its form data instead of `None`. Cadwyn handled the way FastAPI looks up form models only from FastAPI 0.159.0, while FastAPI changed it in 0.158.2 (#495).
- With FastAPI 0.158.2 or newer, a form field or an embedded body param (`Body(embed=True)`) of a dependency override that has the same name as the endpoint's form model param (e.g. `body: Annotated[MyModel, Form()]` in the endpoint and `body: str = Form()` in the override) now gets its own value from the form model's data instead of the whole form model, like in FastAPI itself. If the data has no value for it, it gets its default. Before, this failed with a 500 error, or, if the param accepted the form model's data (e.g. `body: Any = Form()`), gave it the whole form model. Requests in which another param of an override takes the whole body, a required param has no value in the data, or the form has a value for a param that the form model of the request's API version doesn't have a field for (e.g. a field that only newer versions of the model have, or, for a union of form models, a field that only the members that the request doesn't match have), work as before (#496).
- With FastAPI 0.161.0 or newer, endpoints that take a union of form models (e.g. `body: Annotated[Union[ModelA, ModelB], Form()]`) no longer fail with a 500 error in every API version, including when the models have `set`, `frozenset`, or `tuple` fields. Endpoints that take an optional union of form models (e.g. `body: Annotated[Optional[Union[ModelA, ModelB]], Form()] = None`) now get the form data instead of `None`, and no longer fail with a 500 error when the request has none of the models' form fields. Request migrations of these endpoints get the form data of the model that the request matches as the body, or `None` if the request has no form data for the optional union. Requests whose body has a list, set, or tuple in a field that a model of the union takes a single value for (e.g. a field of type `Any` that a validator or a migration fills with a list, or a field that a model which allows extra fields doesn't have) behave as before, because FastAPI would give the field only one of the values.
- On Python 3.11 and newer, `enum(...)` instructions on a `Flag` or `IntFlag` enum no longer make every route and the OpenAPI return a 500 error. The enum of each version has the members of that version, combines them like a hand-written enum, and keeps the enum's boundary (#522).
- Request bodies, responses, and fields typed by a native `type` alias that refers to itself (Python 3.12+), directly or through other type aliases, no longer fail with a 500 error in every API version when the alias only contains builtin types, such as `type JSON = dict[str, JSON] | list[JSON] | str | int | None`, and other such aliases. Recursive type aliases that contain anything else, such as models, enums, other classes, forward refs, or `Annotated`, still can't be versioned: instead of a `RecursionError`, the first request now fails with a `SchemaGenerationError` that names the alias (#524).
- With FastAPI 0.158.2 or newer, when a request has none of the fields of an optional form model param without an alias (e.g. `body: Annotated[Optional[MyModel], Form()] = None`), or, with FastAPI 0.161.0 or newer, of an optional union of form models, a dict that a request migration sets as the body (e.g. `request.body = {"name": "x"}`) now reaches the endpoint, the dependencies that declare the same form model under the same param name, and the dependency overrides that declare the same form model. Before, they got `None`, or a 500 error for some unions. A body that the form model rejects now fails with a 500 error, as it does when the form supplies the model. Everything else behaves as before, including a dict with none of the form model's fields (e.g. `{}`), which gives the param its default, as FastAPI does for a form, a body that isn't a dict or that has a key named like the param (e.g. `{"body": {"name": "x"}}`), another form model or form field with the same name as the param, a param that gets the whole body (e.g. `payload: dict = Body()` in an override of a dependency that only the latest version has), a form field that isn't a form model (e.g. `x: str = Form("d")` in an override), a dependency that declares a form model under another param name, a key that another param reads next to a form model that allows or forbids extra fields, and, for a union, a body with values that FastAPI would change when it validates them as form data (e.g. an empty string, or a one-item list in an extra field) (#529).
- Request bodies with `Json[...]` fields (e.g. `data: Json[dict]`), including form models and nested models, no longer fail with a 500 error in the latest API version and in the older versions whose body models are the same as the latest version's. Request migrations still get the parsed values of these fields. If Cadwyn can't be sure that the latest version gets what the client has sent everywhere in the body, the request behaves as before. [Known limitations](https://docs.cadwyn.dev/theory/design_decisions/#known-limitations) lists these cases (#523).

## [8.1.1]

### Added

- The documentation now has a separate version for each Cadwyn release, with a version selector in the header. `latest` points to the newest release and `dev` to the `main` branch.

### Fixed

- When the app has a root path (e.g. `--root-path /prefix`, or a parent app with a root path that mounts the Cadwyn app), the version links on `/docs` and `/redoc` no longer repeat the root path (`/prefix/prefix/docs?version=...`) and lead to a 404 (#501).

## [8.1.0]

### Deprecated

- The deprecated changelog (`/changelog`, `generate_changelog()`, and `hidden()`) will be removed in 9.0.
- `.had(alias=...)` and `.didnt_have("alias")` now warn at startup (`FutureWarning`) when the field keeps the `validation_alias` or `serialization_alias` that Pydantic copied from its old alias, and so keeps its old key. Cadwyn 9.0 will change them too (#465).

### Added

- Documented Cadwyn's design decisions, accepted trade-offs, known limitations, and the rules for changing its behavior in [Design decisions and trade-offs](https://docs.cadwyn.dev/theory/design_decisions/) (#202).

### Fixed

- With FastAPI 0.159.0 or newer, endpoints that take a form model (e.g. `body: Annotated[MyModel, Form()]`) no longer fail with a 500 error in every API version.

## [8.0.0]

This release fixes many long-standing bugs, most of them reported by users. Most apps can upgrade without changes. It is a major release because some fixes change wrong behavior that apps or their clients may rely on. Before upgrading, check the **Breaking** entries and the **Upgrade note** below. In short:

- Cadwyn now requires Pydantic 2.11.5 or newer.
- Older API versions use their own versions of the models inside generic models such as `Page[Item]`.
- Older API versions of endpoints with postponed annotations validate request bodies with their own models.
- `schema(Child).field(...)` instructions for inherited fields no longer leak into parent and sibling models.
- `Annotated[T, Depends(f)]` dependencies use the versions of models and enums that the request's API version has, in the versions that change them.

### Added

- `schema(Model).had(description=...)` gives older versions of a model their own OpenAPI description (#168).
- Documented how to serve endpoints to requests without an API version, e.g. the OAuth2 token endpoint (#230).
- Documented how to use fastapi-pagination with Cadwyn (#191).
- Documented that request and response migrations only run for the schema that the route uses directly, not for that schema nested in other schemas.
- Documented that computed fields that return versioned models keep the latest versions of these models in older API versions.

### Changed

- **Breaking:** Cadwyn now requires Pydantic 2.11.5 or newer.
- **Breaking:** generic models such as `Page[Item]` now use the versioned copies of their type args in requests, responses, and OpenAPI (#416, #420). Older versions validate and serialize these args with their own models, so older clients that relied on the latest models inside generics may need converters for the generics: converters for `Item` don't run for the items of `Page[Item]`. The OpenAPI names of some generics change, and `migrate_response_body` no longer accepts instances of the latest models inside them. See [Generic models](https://docs.cadwyn.dev/concepts/schema_generation/#generic-models) for details.
- **Breaking:** `schema(Child).field(...).had(...)` and `.didnt_have(...)` for an inherited field now change it only in `Child` and its subclasses, not in its parent and siblings (#466). To keep the old behavior, give the instruction to the parent instead. If a parent renames such a field, the subclass's changes follow the new name only through single, non-generic inheritance. `cadwyn render` now renders each model's own attributes in each version. See [Fields that a schema inherits](https://docs.cadwyn.dev/concepts/schema_migrations/#fields-that-a-schema-inherits) for diamonds and generics.
- **Breaking:** dependencies declared as `Annotated[T, Depends(f)]`, `Annotated[T, Security(f)]`, or `Annotated[f, Depends()]` now use the version's own copy of `f` in the versions that change the models or enums its parameters validate (#467). Requests that relied on the latest dependency can now get a 422, and in these versions the dependency receives the version's copies of models and enums, so compare them by value rather than with `isinstance` or `is`. See [Versioned dependencies](https://docs.cadwyn.dev/concepts/version_changes/#versioned-dependencies).
- Self-referencing models that don't have, refer to, or pass on any instructions are no longer copied for every version: `generate_versioned_models(versions)[version][Category] is Category`.
- `app.dependency_overrides` is now FastAPI's plain attribute. Removed the undocumented `cadwyn.applications.FakeDependencyOverridesProvider` and the `Cadwyn.dependency_overrides` property.
- Type checkers now accept assigning an `APIRouter` to `app.router`, as in FastAPI. Cadwyn still needs its own router there, so don't replace it.

### Deprecated

- The `openapi_prefix` argument of `Cadwyn()`. FastAPI 0.145.0 removed it, so on FastAPI 0.145.0 and newer it now raises a clear `TypeError`, and on older FastAPI it emits a `DeprecationWarning`. Configure your server's root path instead.

### Fixed

- **Upgrade note:** older API versions of endpoints with postponed (`from __future__ import annotations`) or quoted request body annotations used the latest models since 6.0.1. Now they use their own models, as documented, so clients that kept sending the latest shape may get a 422.
- Fixed apps failing to start, or every request failing with a 500 (`RecursionError`), when models refer to themselves, e.g. `children: "list[Category]"` (#419). Where Cadwyn can't copy such models, it now raises a `SchemaGenerationError` that names them. See [Models that refer to each other](https://docs.cadwyn.dev/concepts/schema_generation/#models-that-refer-to-each-other).
- Fixed responses failing with a 500, and request bodies failing in non-head versions, when a required field validates a different key than it serializes to, e.g. `validation_alias` or `serialization_alias` (#260, #370). Bodies that worked before are unchanged.
- Fixed OpenAPI documenting the API version header as optional when `api_version_default_value` isn't set (#277).
- Fixed older API versions adding `"example": {}` to the OpenAPI of parameters declared with defaults such as `= Query()` (#417).
- Fixed `Cadwyn()` failing on FastAPI 0.145.0 and newer (#462).
- Fixed requests without a body failing with a 500 on FastAPI 0.151.0 and newer when the endpoint or its dependencies have embedded optional body params, a `None` default that their type rejects, or a quoted body annotation.
- Fixed apps served with `uvicorn module:app` returning a 500 for every request since 7.1.1.
- Fixed `Cadwyn(strict_content_type=False)` having no effect.
- Fixed uploaded files declared as `bytes`, in endpoints and dependencies, arriving empty in non-head versions. These versions now hold such uploads in memory twice per request. Dependencies that move an upload only when `current_dependency_solver` is `"fastapi"` may now see it moved back to its start; see [Dependency re-execution warning](https://docs.cadwyn.dev/concepts/version_changes/#dependency-re-execution-warning).
- Fixed embedded request bodies failing in non-head versions when the endpoint has a parameter named `body` or a body alias that matches another parameter's name.
- Fixed enums without enum instructions being copied for every version, which broke strict models.
- Fixed versioned dependencies:
    - `functools.partial` dependencies lost their annotations;
    - dependencies described only by `__signature__` lost their parameter types;
    - async generator dependencies didn't receive exceptions raised after `yield`;
    - `Depends(scope=...)` was lost;
    - `app.dependency_overrides` was ignored in older API versions for class instances, bound methods, and partials;
    - parameter defaults such as `= Query()` were shared between versions and apps.
- Fixed startup failures for:
    - `functools.lru_cache` dependencies with postponed annotations;
    - dependency annotations that use names imported under `TYPE_CHECKING` on Python 3.14;
    - dependency return annotations that only type checkers can evaluate (Cadwyn no longer versions them, like FastAPI).
- Fixed older API versions failing on models that use:
    - `typing.Self`;
    - annotations that can't be rebuilt, such as a bare `Callable` or `Unpack[Ts]`;
    - default factories without a signature;
    - names imported under `TYPE_CHECKING` on Python 3.14;
    - generic fields that parametrize generics with their own type parameters, e.g. `items: list[Wrapper[T]]`.
- Fixed `TypeError: unhashable type` in older API versions for unhashable request body or response model annotations.
- Fixed `schema(...).field(...).didnt_have(...)` having no effect on `title`, `description`, `examples`, and `deprecated` declared through `Annotated[..., Field(...)]`.
- Fixed `didnt_have("title")`, `didnt_have("min_length")`, and `didnt_have(...)` failing with `TypeError` on `Annotated` types with validators, `Len`, `Strict`, or `AllowInfNan`.
- Fixed `had(default=...)` and `had(default_factory=...)` failing with pydantic's `TypeError` at startup when they leave a field with both a default and a default factory. Cadwyn now raises `InvalidGenerationInstructionError`, and the instruction's value replaces the one from `Annotated[..., Field(...)]`.
- Fixed the deprecated `/changelog` failing with a 500 for self-referencing models, and on every call after the first one for instructions on inherited fields.
- Fixed type checking with Pydantic 2.14 and ty 0.0.86.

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

## [6.2.4]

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

## [6.2.3]

### Fixed

- `current_dependency_solver` is now `"fastapi"` in the first run of the dependencies, and in apps without Cadwyn, also if a versioned endpoint calls another app in the same process, e.g. with `httpx.ASGITransport` or by passing on its own scope. It was always `"cadwyn"` there, so the called app silently skipped whatever its dependencies only do for `"fastapi"`, such as checking a token. In a FastAPI app with the routers of `generate_versioned_routers()`, clients could cause the same by pipelining two requests on one connection to uvicorn.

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

## [5.6.4]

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

## [5.6.3]

### Fixed

- `current_dependency_solver` is now `"fastapi"` in the first run of the dependencies, and in apps without Cadwyn, also if a versioned endpoint calls another app in the same process, e.g. with `httpx.ASGITransport` or by passing on its own scope. It was always `"cadwyn"` there, so the called app silently skipped whatever its dependencies only do for `"fastapi"`, such as checking a token. In a FastAPI app with the routers of `generate_versioned_routers()`, clients could cause the same by pipelining two requests on one connection to uvicorn.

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

- `latest` is now named `head` because it no longer represents the newest version. Instead, it is the `internally used` version and the version that is used for generating all other versions.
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

## [8.1.0]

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
