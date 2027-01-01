# Cadwyn 10 behavior

Cadwyn 10 serves requests differently, in four independent ways. In 9.3 all of them are off, and you turn each of them on with its own setting of `Cadwyn()`. In 10.0 all of them are on, and you can turn them off with the same settings. Cadwyn 11 will remove the old behavior and the settings.

| Setting | What changes |
| --- | --- |
| `serve_unchanged_routes_natively` | FastAPI itself serves the routes that your versions don't change |
| `run_dependencies_only_once` | Each dependency runs once per request instead of twice |
| `migrate_bodies_of_dependencies_by_schema` | Migrations treat a body that only dependencies declare as if the endpoint declared it |
| `pass_on_fields_with_aliases` | Your endpoints get the fields of a converted request that have [different keys for validation and serialization](#fields-with-different-keys) |

```python
{! ./docs_src/concepts/cadwyn_10_behavior/block001.py [ln:25-45] !}
```

You write migrations the same way as before: `request.body` and `response.body` have the names and the values that clients send and get.

If you call `generate_versioned_routers()` yourself, pass the settings to it. We recommend turning on all of them together. The rest of this page assumes that you did.

One more setting, `decode_json_fields_once`, isn't one of the four and is also off by default. It gives your endpoints the right values of [`Json[...]` fields](#json-fields), but some clients may have to change first.

!!! warning "Turn on `pass_on_fields_with_aliases` together with `run_dependencies_only_once`"

    Without `run_dependencies_only_once`, a dependency that declares the body first gets what the client has sent, and then the converted request. With it, it only gets the converted one. So if its model has fields with [different keys for validation and serialization](#fields-with-different-keys), it only sees their defaults, and a check of such a field passes without having seen the value. `pass_on_fields_with_aliases` passes these fields on.

## Which routes are unchanged

For each version, Cadwyn checks every route's request and response separately. A request or a response is **changed** in a version if any newer version:

* has a migration for it, even a migration that does nothing
* has a `schema()` or `enum()` instruction for a model or an enum that it uses, at any depth, including in the parameters of dependencies
* gives the route other `dependencies=[...]` (this changes the request) or another `response_model` (this changes the response) with `endpoint().had()`

Otherwise, it's unchanged, and FastAPI handles it exactly like in an app without Cadwyn: your models validate the request once, your endpoint gets them, and your response model serializes the response once. The newest version is always unchanged, unless `HeadVersion` has changes.

The rest of the page is about the changed ones.

## What happens to a changed request

1. FastAPI handles the request like an app of the client's version would: it validates the body and the parameters, and runs the dependencies in the order in which you declared them, up to the first one that [needs the migrated request](#dependencies-that-need-the-migrated-request). If a dependency raises an error, the client gets it. If something is invalid, the client gets a 422, unless [one of the remaining dependencies raises an error](#dependencies-of-invalid-requests) first. In both cases, your endpoint doesn't run.
2. Your request migrations run, from the client's version to the newest one.
3. The remaining dependencies run, in the same order.
4. Your HEAD models validate the migrated body, and your endpoint gets it, the migrated headers, cookies, and query parameters, and the results of all dependencies.

Each dependency runs once in total, and always in FastAPI's order. So, compared to a plain FastAPI app:

* **The dependencies before the migrations get the request that the client sent.** The ones after them get the migrated headers, cookies, and query parameters. `await request.body()` returns the client's bytes in both, so a dependency can check their signature.
* **Your validators run twice**: on the client's version of the model, and on your HEAD model. A validator that changes its own output, such as `value + 1`, gives a wrong value to older versions. It must return its own output unchanged when it gets it again.

### Dependencies that need the migrated request

The migrations run right before the first dependency that needs them, or right before the endpoint if none does. A dependency needs them if:

* one of its own parameters has a model or an enum that the version changes. It then gets your HEAD model, so its code only has to know that one
* one of its own parameters reads the body or the form, and the request has a migration, because the migration can change every part of it
* one of its own parameters reads the body that the endpoint declares, and the version changes the endpoint's model. So a check of a field that the version hides sees what your endpoint gets, and not what the client has sent for it. This doesn't apply to a model that has no fields in common with the endpoint's one
* only HEAD has it, because `endpoint().had(dependencies=[...])` gives the version other ones

FastAPI runs what a dependency depends on before the dependency itself, so that also runs before the migrations, unless it needs them too.

Your dependencies keep their order in every version, so one can rely on what an earlier one has put into `request.state` or the `Response`.

A dependency that takes the `Request` and reads the body itself, with `await request.body()`, `.json()`, or `.form()`, doesn't need the migrated request, and always gets what the client has sent. A check of a webhook's signature needs exactly that, because the sender has signed those bytes and not the migrated ones:

```python
async def check_signature(
    request: Request, x_signature: Annotated[str, Header()]
) -> None:
    expected = hmac.new(
        SECRET, await request.body(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected.encode(), x_signature.encode()):
        raise HTTPException(401)


async def audit(event: Event) -> None:
    logger.info("Received %s", event.kind)
```

`check_signature` always gets the client's bytes. `audit` declares the body as a parameter, so it gets the migrated one. If a dependency needs the migrated body, declare it.

**Declare your authorization dependencies first.** The migrations, and the dependencies before it, have already run when a later one denies a valid request. An authorization dependency that takes the model can't stop your migrations either: take what it needs from the path or from the headers instead.

### Dependencies of invalid requests

FastAPI runs a dependency if its own parameters, and the ones of the dependencies that it depends on, are valid, even if something else in the request is invalid. Cadwyn does too, in every version. So if a query parameter of your endpoint is missing, an authorization dependency that reads the body still answers with its 403 instead of a 422.

If one of these dependencies [needs the migrated request](#dependencies-that-need-the-migrated-request), your migrations run for the invalid request too. They can find that something is missing there, which they could rely on in a valid request. So if a migration raises any error, or changes [what a dependency has read](#migrations-that-change-what-a-dependency-has-read), the client doesn't get that error, but the 422. If your HEAD models reject what a dependency would read, it doesn't run.

The dependencies that need the migrated request, and the ones that depend on them, don't run if a migration has raised an error, or if the body itself is invalid for the endpoint or for any dependency. The others still do. The dependencies that only HEAD has never run for an invalid request.

### Migrations that change what a dependency has read

Suppose that a dependency reads the `x-tenant` header, and a migration sets `x-tenant` from the `x-team` header that older clients send. The dependency has run before the migration, so it has read nothing. Your endpoint would work with one tenant, and the dependency would have checked another one.

So if a migration changes, adds, or removes a header, a cookie, or a query parameter that a dependency has read, Cadwyn raises an error that names both, and the client gets a **500**. This includes what dependencies read from `request.headers`, `request.cookies`, and `request.query_params`. Changing the ones that no dependency has read is fine. A dependency that runs after the migrations gets the migrated value, so there is no error for it. Cadwyn doesn't see [some reads by C code](../theory/design_decisions.md#known-limitations).

To fix it, make the dependency read what all clients send, and don't change it in the migration:

```python
async def get_tenant(
    x_tenant: Annotated[str | None, Header()] = None,
    x_team: Annotated[str | None, Header()] = None,
) -> str | None:
    return x_tenant or x_team
```

### Mistakes in migrations

A 422 always means that the client's request is invalid for the client's version. If that request is valid, but your HEAD models reject it after the migrations, the mistake is in your version changes, so Cadwyn raises `CadwynHeadRequestValidationError` and the client gets a **500**.

For example, if a version renames a field with `schema(Item).field("units").had(name="count")` and you don't write a request migration, nothing moves `count` to `units`. Requests to the older version then get a 500 if `units` is required. If it has a default, your endpoint gets the default. Cadwyn never renames the data for you.

### `current_dependency_solver`

Because dependencies run once, `current_dependency_solver` has nothing to tell them. Cadwyn raises an error if one still uses it. Remove it, and do in the dependency what it did in both runs.

## Bodies that only dependencies declare

Often, the endpoint doesn't declare the body itself, but gets it from a dependency:

```python
async def get_order(order: Order) -> Order:
    return order


@router.post("/orders")
async def create_order(order: Annotated[Order, Depends(get_order)]) -> int:
    ...
```

With `migrate_bodies_of_dependencies_by_schema`, this makes no difference to your migrations: they get what they would get if the endpoint declared `order: Order` itself. So:

* **Migrations by schema**, such as `@convert_request_to_next_version_for(Order)`, also run for this route.
* **All migrations of this route, by schema and by path, get the validated body in `request.body`**, also if it's a form.

It doesn't matter where the dependency is: in the endpoint, in another dependency, or in the `dependencies=[...]` of the route or of a router. Only the [dependencies of the app](#app-dependencies) are different. What matters is that `Order` is the whole body for FastAPI. If the route has other body parameters with other names, or `Body(embed=True)`, then the body is a dict of these parameters, so migrate it [by path](./version_changes.md#path-based-migration-specification). The body parameters that only the app or the routers around your versioned router declare don't change what migrations get for a body that the endpoint declares: only the endpoint's own body.

Some details:

* Cadwyn validates the body once more for your migrations, so the validators of these models run three times instead of twice.
* If dependencies declare the body as [different models](#several-models-for-the-same-body), migrations by path get the JSON that the client has sent, and the app refuses to start if a migration by schema would run.
* If a version has no body, because only newer versions have the dependency, a migration by schema only runs if an earlier migration has made a body.
* Within a version change, migrations by schema run before migrations by path, as for all routes.

### Turning it on

Without the setting, migrations by schema only run for routes whose endpoint declares the model itself, and the app doesn't start if there are none. Migrations by path get the JSON that the client has sent, and a form is in `request.form`. So before you turn it on, look at the migrations by path of these routes:

* **Did you write one because the migration by schema didn't run?** Both would now migrate the same body. If they are in the same version change, the app refuses to start and tells you which one to remove. If they are in different ones, Cadwyn can't know that they do the same, so both run.
* **Does it need the JSON as the client has sent it?** It now gets the validated values: `5` instead of `"5"`, no keys that the model doesn't know, and each field by its main alias. The fields of a form model are in `request.body`, and `request.form` is `None`.

### App dependencies

`Cadwyn(dependencies=[...])` is special. Versions don't have their own copies of these dependencies, so clients of every version have to send the body of the HEAD version to them. If nothing else declares the body, there is nothing to migrate, and no migrations by schema run for it. Migrations by path do, and get the HEAD version's body. If older versions need a body of their own, declare it in a router's dependency instead.

If an endpoint declares the body too, the app's dependencies can read other values than the endpoint. See [Dependencies of the app](./version_changes.md#dependencies-of-the-app).

## Several models for the same body

The endpoint and its dependencies can declare the same body as different models:

```python
class OrderWithCoupon(Order):
    coupon: str | None = None


async def check_coupon(order: OrderWithCoupon) -> None:
    ...


@router.post("/orders", dependencies=[Depends(check_coupon)])
async def create_order(order: Order) -> int:
    ...
```

Your migrations have a single `request.body`, and the HEAD endpoint and dependencies all read what is in it after the migrations. If the endpoint declares the body, its own model decides what that is, as in Cadwyn 9. So if the route has a single JSON body, clients can't use the model of a dependency to set a field that their version hides, or to get around a validator of their version.

But then `check_coupon` loses the coupon as soon as a migration runs for the route, or a version changes `Order`. With `run_dependencies_only_once`, the app refuses to start in this case. Declare the larger model in the endpoint too, and in the [migrations by schema](./version_changes.md#data-migrations) of the smaller one, which wouldn't run for this route otherwise. If no other endpoint declares `Order`, replace it there, because Cadwyn doesn't allow migrations for a model that no endpoint uses:

```python
@router.post("/orders", dependencies=[Depends(check_coupon)])
async def create_order(order: OrderWithCoupon) -> int:
    ...


class RenameCountToQuantity(VersionChange):
    ...

    @convert_request_to_next_version_for(Order, OrderWithCoupon)
    def rename_count(request: RequestInfo):
        request.body["quantity"] = request.body.pop("count")
```

A dependency can also declare only the fields that it needs, such as `class OrderOwner(BaseModel): owner_id: str`. It loses nothing if the endpoint's model has these fields with the same names and types. If its model has no fields in common with the endpoint's one, it only loses them if a migration runs. If a dependency declares a `dict`, it doesn't get the keys that the endpoint's model doesn't have, if migrations run for the route.

Cadwyn compares the names that the fields have in the JSON, also in nested models, in lists and dicts of models, and in root models. The models don't have to inherit from each other. If it can't tell whether a dependency loses something, it only [warns](#warnings-about-lost-fields).

With `migrate_bodies_of_dependencies_by_schema`, only the migrations by schema of the endpoint's model run if it has one. If only dependencies declare the body, as different models, the app refuses to start if a migration by schema would run for one of them.

### Warnings about lost fields

Cadwyn warns at startup if a parameter can lose fields that the client has sent, once per route. The warning names the route and what gets lost. You get it if:

* `run_dependencies_only_once` is off, and a dependency declares a field that the endpoint's model doesn't have, like `check_coupon` above. The dependency loses it in its second run. Declare its model in the endpoint too.
* A dependency can get another value than the client has sent for its field: the value of another one of its `AliasChoices`, the value of another field, or, in a list or dict, the default of the endpoint's model. Declare the body as the same type everywhere.
* The version has another name for a field that a dependency reads, or doesn't have it, and the endpoint's model has it. The dependency only gets it if a migration sets it. Ignore the warning if one does.
* A dependency reads a field as another type that can reject the value of the endpoint's model with a 500, e.g. as `str` or `str | None` instead of `UUID`. Declare the same type for the field.
* Cadwyn can't tell whether one type has everything that the others read. That's the case for unions of different models, for a `dict`, a dataclass, or usually a `TypedDict` next to a model, for a dependency's model with `extra="allow"`, and for fields with `AliasChoices`, `AliasPath`, a separate `serialization_alias`, or `exclude=True`. Declare the body as the same type everywhere.
* A model has a field that Cadwyn can't pass on. See below.

There is no warning if nothing converts the request and the parameters all get what the client has sent. Cadwyn doesn't see the fields that [only a dependency override declares](../theory/design_decisions.md#known-limitations).

### Fields with different keys

```python
class Order(BaseModel):
    coupon: str | None = Field(default=None, validation_alias="couponCode")
```

Cadwyn validates a converted request as the version's `Order`, dumps it for your migrations, and validates the dump as the HEAD one. The dump has `coupon`, but `Order` only looks for `couponCode`. So, with `pass_on_fields_with_aliases`, Cadwyn also lets the HEAD `Order` find the field under `coupon`. This works for every field that is dumped to a key that it isn't read from: with `validation_alias`, `AliasChoices`, `AliasPath`, or a `serialization_alias` of your latest model, also in nested models, lists, dicts, unions, typed dicts, and dataclasses. Your migrations see the same keys as before, and can set either key. If they set both, the field gets the one that the model reads itself. If only an older version has a `serialization_alias`, e.g. with `schema(Order).field("total").had(serialization_alias="sum")`, rename the key in a request migration: `if "sum" in request.body: request.body["total"] = request.body.pop("sum")`. Otherwise, `total` gets its default, without a warning. Clients can't use the additional keys: if the model has `extra="allow"` and a client sends `coupon`, it doesn't set the field, and Cadwyn leaves it out of the extra keys.

Without the setting, such an optional field gets its default, and a required one often fails. Cadwyn warns at startup about the ones that get lost without an error.

`migrate_request()` does the same as routes, and has the same argument. Pass the value that your app has.

Cadwyn can't pass these on, and warns at startup too:

* Fields with `exclude=True`. Don't use it in models for requests.
* Fields that share a key with another field of the model, e.g. because one of them is dumped to an alias of the other one. Give each of them a `serialization_alias` of its own.
* Types of a `Union` that share the keys of their dumps, such as `Cat.name` read from `catName` and `Dog.name` read from `dogName`. A dog can become a cat. Use a `discriminator`.
* Such fields in models with an `__init__` of their own.
* Such fields that are or have `Json[...]` fields, if Cadwyn [can't encode their values as JSON again](../theory/design_decisions.md#known-limitations), e.g. in a tuple of models, in a version that changes the body, or if a dependency reads the same body as a `dict`. If [`decode_json_fields_once`](#json-fields) helps, the warning names it.
* Strings in the other `Json[...]` fields of such bodies, e.g. in `Json[Any]` or `Json[str]`. The latest model decodes them once more, so the client's `"123"` becomes `123`. If you can't avoid it, encode them in a request migration with `json.dumps()`. Cadwyn can't see that you do, so it still warns. Other values, e.g. of `Json[dict]`, return a 500 instead, and there's no warning.
* The extra keys of models with `extra="allow"` in a tuple, or in a list or dict that Cadwyn [can't turn into the client's data](../theory/design_decisions.md#known-limitations). Declare the body as a `RootModel`.
* Such fields of a body whose core schema Cadwyn can't process. Pydantic doesn't build such schemas, but your own `__get_pydantic_core_schema__` could.

### `Json[...]` fields

```python
class Event(BaseModel):
    type: str
    data: Json[Any]
```

Cadwyn validates a converted request as the version's `Event`, which decodes `data`, and your migrations see the decoded value. The HEAD `Event` decodes `data` itself, so Cadwyn has to encode the value again for it. By default, it only does that for some models, and not for this one. Then the HEAD `Event` decodes the value twice: a JSON object or list returns a 500, and the JSON string `"123"` becomes the number `123`.

With `decode_json_fields_once=True`, your endpoints also get the same values as in FastAPI:

* if a field is named `type`, `metadata`, `default`, or `expected`
* in models that refer to themselves, at any depth
* in models with unions and settings such as `str_strip_whitespace=True`, and in models with `defer_build=True`
* in versions that change other fields of the body
* in lists and dicts of models, such as `list[Event]`, also if the value is a string
* if a migration runs and the value is `null`, an empty string, or a string of one character, such as `"5"`
* if a migration moves a string to another `Json[...]` field of the same type, e.g. because the version has another name for the field
* if a dependency reads the same body as another type, such as a `dict`. In this field, it then gets a JSON string, like the client has sent
* together with `pass_on_fields_with_aliases`, in models with [different keys](#fields-with-different-keys), also if one field is read from the key that another one is dumped to

`migrate_request()` has the same argument.

!!! warning "Clients have to encode strings once"

    Some clients may encode strings twice to work around this, e.g. `json.dumps(json.dumps("123"))` for `"123"`. With the setting, your endpoint silently gets a string that is still encoded: `'"123"'` instead of `"123"`. Encoding it once gives a wrong value or a 500 without the setting, so change these clients at the same time as you turn it on. Migrations that encode the values with `json.dumps()` keep working.

Cadwyn still can't encode the values of some bodies, e.g. of models with validators or in a tuple of models. See [Known limitations](../theory/design_decisions.md#known-limitations). It warns at startup if the endpoint can silently get a wrong value.

### What the warnings miss

A warning can be about a field that never gets lost, e.g. because your converter sets the key that the model reads. Cadwyn can't warn about everything: see [Known limitations](../theory/design_decisions.md#known-limitations).

## Errors at startup

Some routes can't work with the new behavior, so the app refuses to start and names the route and the version:

* The endpoint is a generator that streams its response, and a version changes it. Cadwyn can't migrate streams. Return a `StreamingResponse` instead.
* A dependency declares `current_dependency_solver`, and `run_dependencies_only_once` is on.
* A migration by schema would run because of `migrate_bodies_of_dependencies_by_schema`, but the same version change also migrates the route by path.
* The endpoint and its dependencies declare [several models for the same body](#several-models-for-the-same-body), and a dependency would lose fields, or only dependencies declare them and a migration by schema would run.

Cadwyn 10 will also refuse to start if a route uses a [type that isn't versioned](./schema_generation.md#types-that-arent-versioned) with a model that a version changes. Cadwyn 9 only warns about it, with any settings.

The same goes for a version change that [renames a field to the name of another one](./schema_migrations.md#change-a-field-in-the-older-version) that the model still has. Cadwyn 10 will also run the [startup and shutdown hooks of versioned routers](./main_app.md#startup-and-shutdown), which Cadwyn 9 only warns about.

[Known limitations](../theory/design_decisions.md#known-limitations) has the rarer cases.
