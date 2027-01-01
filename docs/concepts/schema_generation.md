# Schema generation

Cadwyn generates versioned schemas and everything related to them from the HEAD version at runtime, so no code is actually generated. These versioned schemas are automatically used in requests to and responses from [versioned API routes](./main_app.md#main-app).

## Rendering schemas

If you have many versions and schemas, it is hard to know what validators, fields, and other attributes each schema has in a specific version. To see them, you can **render** the generated Pydantic models and enums as code using the command-line interface.

Note that `cadwyn render` does not guarantee rendering correct schemas. It provides a close enough approximation for manual validation, but it is not yet ready for production code generation. For example, it doesn't handle schema renaming in a class's `__bases__` yet.

### Rendering a module

Here's a way to render the entire module with the schemas:

```bash
{! ./docs_src/concepts/schema_generation/block003.sh !}
```
<!-- TODO: Add an option to use a callable instead of a variable -->
This command prints to stdout how the schemas would look in version 2024-05-26 if they were written by hand rather than generated at runtime by Cadwyn. This command takes the schemas from `data/schemas.py` module and knows what the schemas would look based on the version changes from `Cadwyn` app instance named `app` and located in `main.py`. Run it from the directory that contains `main.py` and `data/`: `cadwyn` imports the modules from there.

### Rendering a single model

Here's a way to render a single Pydantic model or enum with the schemas:

```bash
{! ./docs_src/concepts/schema_generation/block004.sh !}
```

This command prints to stdout how the `UserCreateRequest` schema would look in version 2024-05-26 if it was written by hand rather than generated at runtime by Cadwyn. This command takes the `UserCreateRequest` schema from `data/schemas.py` module and knows what the schema would look based on the version changes from `Cadwyn` app instance named `app` and located in `main.py`.

The rendered fields are the ones that the schema has in that version. When a schema has instructions for a field that it inherits, it is rendered with its own version of that field, and its parents and siblings are rendered with theirs (see [Fields that a schema inherits](./schema_migrations.md#fields-that-a-schema-inherits)).

Rendering supports named tuples defined with `NamedTuple` or `collections.namedtuple`, `defaultdict` (with a type, a named Python function, or `None` as its factory), and `Counter` defaults. Their subclasses render like other container subclasses. Nested builtin containers retain references such as `None` and types instead of quoting them as strings. As with other references in rendered models, make the referenced classes and functions available when executing the output.

When a version changes a model's config, `cadwyn render` renders the model's whole `model_config`. It renders functions by name, so they must have that name in the model's module, and copies lambdas from their source. A lambda that has defaults, captures variables, or uses names that mean something else in the model's module raises `CadwynRenderError`. Use a named function for it instead.

Recursive containers and shared builtin or standard-library mutable containers raise `CadwynRenderError`, as do `OrderedDict` and `Counter` defaults with extra instance attributes, unsupported `defaultdict` factories (such as lambdas or callable instances), subclasses whose representations lose their type by printing a builtin container literal, subclasses whose constructors don't keep the items they are given (such as `Counter` subclasses, which count them), and sets or mappings whose distinct items or keys have identical representations. Other container subclasses render through their own constructor and `__repr__`, so these must reproduce the value. Use `Field(default_factory=...)` with a named function that creates the whole value for these defaults.

Nonfinite floats and complex numbers use executable expressions such as `float('inf')` and `complex(float('nan'), 0.0)`.

## Generating schemas without FastAPI

Cadwyn can generate versioned schemas from its version changes even without FastAPI:

```python
{! ./docs_src/concepts/schema_generation/block001.py !}
```

Cadwyn generates a copy of every model for every version, except for the enums without enum instructions and the models that refer to themselves (directly or through other models, e.g. `children: "list[Category]"`) when neither they nor the models they refer to have instructions in any version (including `HeadVersion`) and they are not parents of models with versioned copies. Cadwyn uses such enums and models as they are: `schema_generators["2025-11-16"][Category] is Category`. Cadwyn makes this decision when it first needs a model, so the models defined after that (e.g. new subclasses) do not change it.

### Bases supplied through `__mro_entries__`

A model whose bases come from an object's `__mro_entries__` hook (e.g. `class Child(Alias())`, where `Alias()` gives `Parent`) inherits from the versioned copies of the bases that Python resolved when it created the class, just like `class Child(Parent)` does. So the schema instructions of `Parent` and of the models in its fields, and the [checks for inherited fields](./schema_migrations.md#fields-that-a-schema-inherits), apply to it in older versions too. Cadwyn doesn't call the hooks again. Typing aliases such as `Generic[T]` or `Mixin[int]` also have `__mro_entries__`, but Cadwyn resolves them as before, so they don't count as such hooks. An `Annotated[Parent, ...]` base gives `Parent`, so it inherits from the versioned copy of `Parent` too.

### Generic models

Parametrized generic models such as `Page[Item]` use the versioned copies of their type args in every version. For example, take the app from [issue #416](https://github.com/zmievsa/cadwyn/issues/416):

```python
{! ./docs_src/concepts/schema_generation/block002.py !}
```

Version 2000-01-01 uses the old `Item` with its `name` field inside `Page[Item]`, generic subclasses such as `PageWithTotal[Item]`, `class ItemPage(Page[Item])`, `class Items(RootModel[list[Item]])`, and nested generics such as `Page[Page[Item]]`, and its OpenAPI has one `Item` schema.

Only the generics whose type args refer to models or enums that have schema or enum instructions in any version, including `HeadVersion`, are affected. All other generics keep their type args, their OpenAPI names, and their behavior. Cadwyn 7 kept the HEAD versions of the type args in every version, so apps that have such generics change when they upgrade:

* Older versions validate and serialize the args with their old models, so clients of older versions that relied on the HEAD models inside generics may get validation errors. Migrations for `Item` do not run for the items of `Page[Item]`, so add migrations for the generics too where older clients need them, e.g. `convert_response_to_previous_version_for(Page[Item])` and `convert_request_to_next_version_for(Page[Item])` that rename `full_name` to `name` and back in every item.
* Changes from `HeadVersion` also apply to these args in every version, including the latest one.
* The OpenAPI names of these generics can change in every version because their quoted type args are evaluated, e.g. `Page[list["Item"]]` is named `Page_list_Item__` instead of `Page_list_str__`.
* `migrate_response_body` rejects instances of the HEAD models inside these generics, e.g. `Page[Item](...)` or `{"items": [Item(...)]}` for `Page[Item]`, with a `ValidationError` in every version, including the latest one, as it already does for other versioned models nested in the response model. Pass plain data, such as the result of `model_dump()`, instead.
* The models in these args are copied for every version like other versioned models, so the ones that cannot be copied (e.g. with an `Annotated` validator that holds a `threading.Lock`, which cannot be deep-copied) fail even if no route uses them directly.
* Instructions for a specific parametrization, such as `schema(Pair[str, int])`, also apply where pydantic builds that parametrization in a field of another generic, such as `pair: Pair[T, int]` in `Box[T]` used as `Box[str]` ([issue #420](https://github.com/zmievsa/cadwyn/issues/420)). Cadwyn 7 kept `Pair[str, int]` without its instructions there in older versions of `Box[str]`. Now request bodies with `Box[str]` need the same request migrations as `Pair[str, int]` itself. Fields keep their previous behavior when `Box`, its bases, or `Box[str]` have instructions of their own, when pydantic refers to the parametrization recursively inside itself, or when such parametrizations refer to each other.
* Instructions for a field that a model inherits from a generic base through its type args keep the field's type in older versions. For example, `schema(Ints).field("root").had(description=...)` for `class Ints(RootModel[list[int]])`, or `schema(StrIntPair).field("second").had(...)` for `class StrIntPair(Pair[str, int])`. In Cadwyn 7, such a field became the bare type var (`~RootModelRootType`, `~U`) in older versions, so they accepted any value for it, and invalid input failed with a 500 instead of a 422. Now the field behaves in older versions like any other field of its type, so requests that only worked because it accepted anything can change:
    * its validators and coercion run in the older version as well as in the HEAD one, as for other fields, so validators that are not idempotent, e.g. `AfterValidator(lambda v: v + 1)` in the type args, apply more than once;
    * serializers that change its value, e.g. `PlainSerializer(lambda v: f"{v:,}", return_type=str)`, also change `request.body` in the older version's request migrations. The HEAD version still gets the value that the client sent if it validates the field in the same way, unless a migration changes it;
    * models in its type args validate their older shape, e.g. after `schema(Item).field("n").had(name="old_n")` the older version requires `old_n`;
    * request migrations run after the older version validates the field, so they no longer see values that its type rejects.
    * as for other fields, `had()` does not change the constraints that the field's type declares through `Annotated[..., Field(...)]`, e.g. in its type arg or in the annotation of the parent that defines it. So on Pydantic 2.12 and newer, `.had(ge=5)` for a field whose type carries `Annotated[int, Field(ge=0)]` no longer applies, and older versions accept values such as `1` that they rejected before.

Generic models used without type args, such as `Page` in the example above, validate the fields that use a type parameter against its bound, constraints, or default. Cadwyn uses each version's models and enums there, so older versions validate and document their own shape and reject the latest one when it differs ([issue #584](https://github.com/zmievsa/cadwyn/issues/584)). The same applies to the parameters that partially parametrized generics and type aliases leave unfilled, and to TypeVars in the fields of models that are not generic, such as `item: T` in `class Plain(BaseModel)`. Fully parametrized models such as `Page[Item]` use their type args instead. The names of the models, including their OpenAPI names, stay the same in every version.

Add request and response migrations for the outer model, or for the endpoint's path, wherever the nested data needs migrating; migrations for the nested model do not run automatically.

Quoted bounds resolve in the namespace of the model that uses the parameter, or in the module of the type alias. Bounds, constraints, and defaults that refer back to the model that uses them keep the existing behavior of models that refer to themselves. Cadwyn raises `SchemaGenerationError` at startup when it cannot resolve or safely version them. That includes a partially parametrized generic, such as `Pair[int, T]`, whose typed extra fields (`__pydantic_extra__`) use a type parameter whose bound, constraints, or default change, because Pydantic versions differ in how they substitute parameters there (see [Known limitations](../theory/design_decisions.md#known-limitations)). Use explicit type args, or a concrete annotation such as `__pydantic_extra__: dict[str, Item]`, instead.

Some type args keep their HEAD models:

* the args that lead back to the generic itself, e.g. `subcategories: Page["Category"]` within `Category` (see [Models that refer to each other](#models-that-refer-to-each-other));
* the args whose models refer to names that are not defined yet when Cadwyn first needs the generic;
* quoted args, such as `Page["Item"]`, whose models are not defined in the module of the generic.

### Computed fields that return models

Pydantic resolves the return types of computed fields on its own, so Cadwyn cannot version them: in every version, a computed field that returns a versioned model (a model with instructions, or one that refers to such models) keeps the HEAD version of that model. In older versions, this has two consequences:

* The computed field serializes the data that it returns with the HEAD model. If it returns the versioned data of the model, e.g. `self.items[0]` in `def best(self) -> Item`, the fields that the older version renamed or changed are left out or appear in their HEAD shape.
* OpenAPI describes the computed field with the HEAD model too.

If older versions need the older shape of such data, expose it as a regular field instead of a computed field, e.g. `best: Item` filled in by a validator or by the endpoint. Cadwyn versions regular fields and migrates their data like any other.

### Types that aren't versioned

Cadwyn doesn't copy a `TypedDict`, a `NamedTuple`, a dataclass, or a `NewType`, so the models and enums in it stay the HEAD ones in every version:

```python
class Basket(TypedDict):
    items: list[Item]
```

If a route uses `Basket`, and a version changes `Item`, this version still validates and documents the latest `Item` there. Cadwyn raises a `FutureWarning` about it at startup, and Cadwyn 10 will refuse to start. There are two ways out:

* Make `Basket` a Pydantic model.
* Make it generic, and pass the model as a type arg, e.g. `class Basket(TypedDict, Generic[ItemT])` with `items: list[ItemT]`, used as `Basket[Item]`. Cadwyn versions the type args.

Use the model itself instead of a `NewType` of it, and a tuple, such as `tuple[Item, int]`, or a Pydantic model instead of a `NamedTuple`.

### Defaults

Every version gets its own copies of the lists, tuples, and dicts in the defaults of fields and of the params of endpoints and dependencies. Plain lists, tuples, and dicts get rebuilt, so where they hold a model class, an enum class, or a function, e.g. `default=[Item]`, the copy holds the version's own `Item`. Any other subclass of `list`, `tuple`, or `dict` (e.g. a `NamedTuple`, an `OrderedDict`, a `defaultdict`, or your own class), and any list, tuple, or dict that contains itself, gets its own `copy.deepcopy()` in every version, with its type and attributes, as Pydantic copies mutable defaults. Cadwyn can't rebuild such a container with the version's copies, so it raises a `SchemaGenerationError` if the container holds a model class (every version has its own copies of all models), an enum class with instructions, a function or another callable (except the ones from FastAPI, Pydantic, and Starlette, and the ones without an inspectable signature), or a type that contains one of them (e.g. `list[Item]` or `Annotated[int, Item]`), or if `deepcopy` fails. The same applies to the other attributes of fields, such as `examples` and `json_schema_extra`, and to the metadata of `Annotated`. Cadwyn doesn't look into any other objects in defaults, so they keep the HEAD classes (see [Known limitations](../theory/design_decisions.md#known-limitations)).

A default factory whose defaults contain a container leading back to that factory cannot be copied and raises `SchemaGenerationError`; break that reference cycle.

### Models that refer to each other

Models can refer to themselves, directly or through other models, e.g. `children: "list[Category]"` or `Author.books: list[Book]` with `Book.author: Author`. When such models need versioning, Cadwyn copies all of them together, and their copies refer to each other. So if `Category` had a `title` field instead of `name` in an older version, that version uses `title` at every depth of the tree.

Quoting only the names inside an annotation, e.g. `books: list["Book"]`, works the same as quoting all of it, except for a model that quotes its own name, e.g. `children: list["Category"]` in `Category`. Its copy keeps the quoted name, which Pydantic resolves to the copy itself. So the restrictions below don't apply to a model that refers only to itself this way. If a version renames such a model, the new name must be a valid Python name.

[Parametrized generic models](#generic-models) such as `Page[Category]` use these copies as their type args when the models with instructions or the routes of the version refer to such models. Otherwise, e.g. when such models only need versioning because they refer to a model with instructions and only `migrate_response_body` uses them directly, the type args of generics keep the HEAD models, as they always did. If a model with instructions refers to such models only through the type args of a generic, while a route uses them directly, Cadwyn raises a `SchemaGenerationError` instead of using both the HEAD and the older versions of them in one version.

Cadwyn raises a `SchemaGenerationError` when it generates the versions if it cannot copy such models:

* when they refer to each other in places that need the classes themselves rather than annotations, e.g. in default factories, in the metadata of `Annotated`, in type aliases, or in the type args of generics that are not from `typing` or `collections.abc`;
* when their copies, or the other copies of the version that use them, would still use the HEAD versions of such models, which Cadwyn cannot version there: e.g. in the return types of computed fields and serializers, in generic fields whose type args lead back to the generic itself, such as `children: Page["Category"]` in a `Category` that also refers to itself in another way, or in a generic that keeps the HEAD models next to a field that uses their copies, such as `category: Category` along with `related: Page[Category]` when only `migrate_response_body` uses them;
* when a field of such a model that uses models that need versioning, or a field of another model that uses such models, has a default that contains an instance of the HEAD version of a model that needs versioning (e.g. `settings: Settings = Settings()`, also within other models and containers), or a default factory that Cadwyn cannot verify. Cadwyn only accepts `list`, `dict`, `set`, `tuple`, and `frozenset`, the classes of the models themselves (e.g. `Field(default_factory=Settings)`, which Cadwyn versions), pydantic's constructors of the models that do not need versioning (e.g. `Unchanged.model_construct`), and `functools.partial` of these with arguments that pass the same check. The defaults of all other fields are used as Cadwyn always did, except that their values must not contain the HEAD versions of such models (e.g. `raw: dict = {"category": Category(...)}`). Enum members are serialized by their values so they are used as Cadwyn always did;
* when their annotations, or the annotations of the functions that they use, refer to names that are not defined yet.

Some other things to keep in mind about such models:

* Cadwyn cannot see the HEAD models that validators create, e.g. `AfterValidator(lambda value: Settings())`. As with all other models, their older versions keep such HEAD models.
* Their copies are built when Cadwyn generates them, even if they use `defer_build=True`.
* Their hooks that Pydantic calls while it builds them, such as `__pydantic_init_subclass__`, must not ask Cadwyn for their own versioned copies (e.g. through `migrate_response_body`): Cadwyn raises a `CadwynError` if they do.
* The schema hooks of any model (e.g. `__get_pydantic_core_schema__`) must not ask Cadwyn for versioned models while another thread generates the versioned copies of such models: Pydantic 2.14 holds its lock while it runs these hooks, and Cadwyn rebuilds such copies while it holds its own lock.
