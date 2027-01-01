"""Fields whose annotations quote only the names inside them, such as `list["Item"]` instead of `"list[Item]"`"""

import re
from typing import Annotated, Any, ForwardRef, Generic, Literal, Optional, TypeVar, Union

import pytest
from fastapi.testclient import TestClient
from pydantic import AfterValidator, BaseModel, Field, ValidationError, computed_field, create_model
from starlette.status import HTTP_200_OK, HTTP_422_UNPROCESSABLE_CONTENT

from cadwyn import Version, VersionBundle, VersionedAPIRouter, generate_versioned_models
from cadwyn.exceptions import SchemaGenerationError
from cadwyn_core.structure.schemas import schema
from tests.conftest import CreateVersionedApp, version_change

ValueT = TypeVar("ValueT")


class Page(BaseModel, Generic[ValueT]):
    items: list[ValueT] = []


class Box(BaseModel, Generic[ValueT]):
    value: ValueT


def check_items(value: Any) -> Any:
    return value


class OptionalHolder(BaseModel):
    value: Optional["Item"] = None


class ListHolder(BaseModel):
    value: list["Item"]


class DeepHolder(BaseModel):
    value: Optional[dict[str, list["Item"]]] = None


class UnionHolder(BaseModel):
    value: Union["Item", int]


class DiscriminatedHolder(BaseModel):
    value: Annotated[Union["Item", "OtherItem"], Field(discriminator="kind")]


class AnnotatedHolder(BaseModel):
    value: Annotated[list["Item"], AfterValidator(check_items), Field(min_length=1, alias="values")]


class NestedAnnotatedHolder(BaseModel):
    value: list[Annotated["Item", Field(description="An item")]]


class ForwardRefHolder(BaseModel):
    value: ForwardRef("Item")  # ty: ignore[invalid-type-form]


class PageHolder(BaseModel):
    value: Optional["Page[Item]"] = None


class ChildHolder(OptionalHolder):
    other: int = 1


class GenericHolder(BaseModel, Generic[ValueT]):
    value: Optional["Item"] = None
    arg: ValueT


class OverridingHolder(GenericHolder[int]):
    arg: list["Item"] = []  # ty: ignore[incompatible-attribute-override]


class HolderWithNestedClass(BaseModel):
    # Pydantic looks for the name in the class before the module
    class OtherItem(BaseModel):
        name: str

    value: Optional["OtherItem"] = None


class HolderOfRenamedNamespace(BaseModel):
    value: list["NameThatOnlyTheRebuildKnows"]  # noqa: F821 # ty: ignore[unresolved-reference]


CreatedHolder = create_model(
    "CreatedHolder",
    value=(Optional[ForwardRef("Item")], None),  # ty: ignore[invalid-type-form]
)


class Item(BaseModel):
    kind: Literal["item"] = "item"
    name: str


class OtherItem(BaseModel):
    kind: Literal["other"] = "other"
    name: str


HolderOfRenamedNamespace.model_rebuild(_types_namespace={"NameThatOnlyTheRebuildKnows": Item})


def short_name(model: type[BaseModel]) -> Any:
    return schema(model).field("name").had(max_length=3)


def get_old_models(*instructions: Any) -> Any:
    versions = VersionBundle(Version("2001-01-01", version_change(*instructions)), Version("2000-01-01"))
    return generate_versioned_models(versions)["2000-01-01"]


@pytest.mark.parametrize(
    ("model", "make_body"),
    [
        (OptionalHolder, lambda item: {"value": item}),
        (ListHolder, lambda item: {"value": [item]}),
        (DeepHolder, lambda item: {"value": {"a": [item]}}),
        (UnionHolder, lambda item: {"value": item}),
        (DiscriminatedHolder, lambda item: {"value": item | {"kind": "item"}}),
        (AnnotatedHolder, lambda item: {"values": [item]}),
        (NestedAnnotatedHolder, lambda item: {"value": [item]}),
        (ForwardRefHolder, lambda item: {"value": item}),
        (PageHolder, lambda item: {"value": {"items": [item]}}),
        (ChildHolder, lambda item: {"value": item}),
        (GenericHolder, lambda item: {"value": item, "arg": 1}),
        (GenericHolder[int], lambda item: {"value": item, "arg": 1}),
        (OverridingHolder, lambda item: {"arg": [item]}),
        (HolderOfRenamedNamespace, lambda item: {"value": [item]}),
        (CreatedHolder, lambda item: {"value": item}),
    ],
)
def test__generate_versioned_models__name_of_changed_model_quoted_inside_annotation__should_use_model_of_version(
    model: type[BaseModel], make_body: Any
):
    old_model = get_old_models(short_name(Item))[model]

    old_model.model_validate(make_body({"name": "abc"}))
    model.model_validate(make_body({"name": "long"}))
    with pytest.raises(ValidationError, match="at most 3 characters"):
        old_model.model_validate(make_body({"name": "long"}))


def test__generate_versioned_models__quoted_name_of_class_nested_in_model__should_use_nested_class():
    old_models = get_old_models(short_name(HolderWithNestedClass.OtherItem))

    old_models[HolderWithNestedClass].model_validate({"value": {"name": "abc"}})
    with pytest.raises(ValidationError, match="at most 3 characters"):
        old_models[HolderWithNestedClass].model_validate({"value": {"name": "long"}})


def test__schema_field_had__field_with_quoted_name__should_change_it_and_use_model_of_version():
    old_models = get_old_models(short_name(Item), schema(ListHolder).field("value").had(max_length=1))

    old_models[ListHolder].model_validate({"value": [{"name": "abc"}]})
    with pytest.raises(ValidationError, match="at most 3 characters"):
        old_models[ListHolder].model_validate({"value": [{"name": "long"}]})
    with pytest.raises(ValidationError, match="at most 1 item"):
        old_models[ListHolder].model_validate({"value": [{"name": "abc"}, {"name": "abc"}]})


# Reference cycles


class Author(BaseModel):
    name: str
    books: list["Book"] = []


class Book(BaseModel):
    title: str
    author: Optional["Author"] = None


class AuthorWithDefault(BaseModel):
    favorite: Item = Item(name="a")
    books: list["BookOfAuthorWithDefault"] = []


class BookOfAuthorWithDefault(BaseModel):
    author: Optional["AuthorWithDefault"] = None


def test__router_generation__models_refer_to_each_other_by_quoted_names__should_use_models_of_version_at_every_depth(
    create_versioned_app: CreateVersionedApp,
):
    router = VersionedAPIRouter()

    @router.post("/authors", response_model=Author)
    async def create_author(author: Author) -> Any:
        return author

    app = create_versioned_app(version_change(short_name(Author)), router=router)
    latest_client = TestClient(app, headers={app.router.api_version_parameter_name: "2001-01-01"})
    old_client = TestClient(app, headers={app.router.api_version_parameter_name: "2000-01-01"})

    def make_body(name: str) -> dict[str, Any]:
        return {"name": "abc", "books": [{"title": "Long title", "author": {"name": name, "books": []}}]}

    assert old_client.post("/authors", json=make_body("abc")).json() == make_body("abc")
    assert old_client.post("/authors", json=make_body("long")).status_code == HTTP_422_UNPROCESSABLE_CONTENT
    assert latest_client.post("/authors", json=make_body("long")).json() == make_body("long")
    schemas = {
        version: old_client.get(f"/openapi.json?version={version}").json()["components"]["schemas"]
        for version in ("2001-01-01", "2000-01-01")
    }
    assert schemas["2001-01-01"].keys() == schemas["2000-01-01"].keys()


def test__generate_versioned_models__models_with_unsafe_default_refer_to_each_other_by_quoted_names__should_raise():
    """Like with fully quoted annotations. Cadwyn used to silently keep the latest models in their fields."""
    with pytest.raises(SchemaGenerationError, match="default of the field 'favorite' of AuthorWithDefault"):
        get_old_models(short_name(Item))[AuthorWithDefault]


# Models that refer to themselves. Pydantic resolves their quoted names to their copies, so these always worked,
# including the models that Cadwyn cannot copy as a reference cycle


class Node(BaseModel):
    item: Optional["Item"] = None
    children: list["Node"] = []


class ChildNode(Node):
    pass


class NodeInUnion(BaseModel):
    children: list["Union[NodeInUnion, Item]"] = []


class NodeWithDefault(BaseModel):
    item: Item = Item(name="a")
    children: list["NodeWithDefault"] = []


class NodeWithDefaultFactory(BaseModel):
    item: Item = Field(default_factory=lambda: Item(name="a"))
    children: list["NodeWithDefaultFactory"] = []


class NodeWithComputedField(BaseModel):
    item: Optional["Item"] = None
    children: list["NodeWithComputedField"] = []

    @computed_field
    @property
    def last_item(self) -> Optional[Item]:
        raise NotImplementedError


class NodeWithPage(BaseModel):
    item: Optional["Item"] = None
    children: Optional["Page[NodeWithPage]"] = None


class NodeWithBoxInUnion(BaseModel):
    children: Optional["Union[Item, Box[NodeWithBoxInUnion]]"] = None


class NodeWithBoxInDict(BaseModel):
    children: Optional["dict[str, list[Item] | Box[list[NodeWithBoxInDict]]]"] = None


class NodeWithTwiceQuotedBox(BaseModel):
    children: Optional["Union[Item, 'Box[NodeWithTwiceQuotedBox]', Literal['a', 'a NodeWithTwiceQuotedBox']]"] = None


class NodeWithBoxFromAlias(BaseModel):
    children: Optional["Union[Item, BoxOfNode, NodeWithBoxFromAlias]"]


BoxOfNode = Box[NodeWithBoxFromAlias]
NodeWithBoxFromAlias.model_rebuild(force=True)


class GenericNode(BaseModel, Generic[ValueT]):
    item: Optional["Item"] = None
    children: list["GenericNode[ValueT]"] = []


class NodeOfUnrebuiltNamespace(BaseModel):
    item: Optional["NameThatOnlyTheRebuildKnows"] = None  # noqa: F821 # ty: ignore[unresolved-reference]
    children: list["Union[NodeOfUnrebuiltNamespace, NameThatOnlyTheRebuildKnows]"] = []  # noqa: F821 # ty: ignore[unresolved-reference]


NodeOfUnrebuiltNamespace.model_rebuild(_types_namespace={"NameThatOnlyTheRebuildKnows": Item})


@pytest.mark.parametrize(
    "model",
    [
        Node,
        ChildNode,
        NodeWithDefault,
        NodeWithDefaultFactory,
        NodeWithComputedField,
        GenericNode,
        GenericNode[int],
        NodeOfUnrebuiltNamespace,
    ],
)
def test__generate_versioned_models__model_refers_to_itself_by_quoted_name__should_use_model_of_version_at_every_depth(
    model: type[BaseModel],
):
    old_model = get_old_models(short_name(Item))[model]

    old_model.model_validate({"children": [{"children": [{"item": {"name": "abc"}}]}]})
    for body in ({"item": {"name": "long"}}, {"children": [{"children": [{"item": {"name": "long"}}]}]}):
        model.model_validate(body)
        with pytest.raises(ValidationError, match="at most 3 characters"):
            old_model.model_validate(body)


def test__generate_versioned_models__quoted_union_of_model_with_changed_one__should_use_both_models_of_version():
    old_model = get_old_models(short_name(Item))[NodeInUnion]

    old_model.model_validate({"children": [{"children": [{"name": "abc"}]}]})
    node = old_model.model_validate({"children": [{"children": [{"name": "long"}]}, {"name": "long"}]})
    # The old Item rejects the long name, so only the node, which ignores extra keys, accepts it
    assert [type(child) for child in node.children] == [old_model, old_model]
    assert [type(child) for child in node.children[0].children] == [old_model]


def test__generate_versioned_models__quoted_generic_with_model_itself_in_args__should_use_model_of_version():
    old_model = get_old_models(short_name(Item))[NodeWithPage]

    old_model.model_validate({"children": {"items": [{"item": {"name": "abc"}}]}})
    with pytest.raises(ValidationError, match="at most 3 characters"):
        old_model.model_validate({"children": {"items": [{"item": {"name": "long"}}]}})


@pytest.mark.parametrize(
    ("model", "make_children"),
    [
        (NodeWithBoxInUnion, lambda item: item),
        (NodeWithBoxInUnion, lambda item: {"value": {"children": item}}),
        (NodeWithBoxInDict, lambda item: {"a": [item]}),
        (NodeWithBoxInDict, lambda item: {"a": {"value": [{"children": {"a": [item]}}]}}),
        (NodeWithTwiceQuotedBox, lambda item: item),
        (NodeWithTwiceQuotedBox, lambda item: {"value": {"children": item}}),
        (NodeWithBoxFromAlias, lambda item: item),
        (NodeWithBoxFromAlias, lambda item: {"children": item}),
    ],
)
def test__generate_versioned_models__changed_model_quoted_next_to_generic_of_model_itself__should_use_model_of_version(
    model: type[BaseModel], make_children: Any
):
    old_model = get_old_models(schema(Item).field("name").had(type=int))[model]

    for name, valid_model, other_model in (("a", model, old_model), (1, old_model, model)):
        valid_model.model_validate({"children": make_children({"name": name})})
        with pytest.raises(ValidationError, match="name\n  Input should be a valid"):
            other_model.model_validate({"children": make_children({"name": name})})


def test__schema_had_name__generic_refers_to_itself_by_quoted_name__should_follow_new_name():
    old_models = get_old_models(short_name(Item), schema(GenericNode).had(name="OldNode"))

    for model in (GenericNode, GenericNode[int]):
        old_models[model].model_validate({"children": [{"item": {"name": "abc"}}]})
        with pytest.raises(ValidationError, match="at most 3 characters"):
            old_models[model].model_validate({"children": [{"item": {"name": "long"}}]})


@pytest.mark.parametrize("model", [Node, ChildNode])
def test__schema_had_name__model_refers_to_itself_by_quoted_name__should_follow_new_name(
    model: type[BaseModel], create_versioned_app: CreateVersionedApp
):
    router = VersionedAPIRouter()

    @router.post("/nodes")
    async def create_node(node: model) -> dict[str, bool]:  # ty: ignore[invalid-type-form]
        return {"ok": True}

    app = create_versioned_app(version_change(short_name(Item), schema(Node).had(name="OldNode")), router=router)
    old_client = TestClient(app, headers={app.router.api_version_parameter_name: "2000-01-01"})

    assert old_client.post("/nodes", json={"children": [{"item": {"name": "abc"}}]}).status_code == HTTP_200_OK
    assert (
        old_client.post("/nodes", json={"children": [{"item": {"name": "long"}}]}).status_code
        == HTTP_422_UNPROCESSABLE_CONTENT
    )
    schemas = old_client.get("/openapi.json?version=2000-01-01").json()["components"]["schemas"]
    assert "OldNode" in schemas
    assert "Node" not in schemas


def test__schema_had_name__new_name_of_model_quoting_itself_is_not_an_identifier__should_raise():
    with pytest.raises(SchemaGenerationError, match=re.escape('Cadwyn cannot rename Node to "Old node"')):
        get_old_models(schema(Node).had(name="Old node"))


def test__schema_field_had__subclass_changed_inherited_field_with_quoted_name_of_parent__should_use_parent_of_version():
    old_models = get_old_models(short_name(Item), schema(ChildNode).field("children").had(description="Old"))

    assert old_models[ChildNode].model_fields["children"].annotation == list[old_models[Node]]  # ty: ignore[invalid-type-form]
    with pytest.raises(ValidationError, match="at most 3 characters"):
        old_models[ChildNode].model_validate({"children": [{"item": {"name": "long"}}]})


def test__schema_field_had_name__parent_renamed_field_with_its_quoted_name__should_use_parent_of_version_in_subclass():
    versions = VersionBundle(
        Version("2002-01-01", version_change(schema(ChildNode).field("children").had(description="Old"))),
        Version(
            "2001-01-01",
            version_change(
                short_name(Item),
                schema(Node).field("children").had(name="kids"),
                schema(ChildNode).field("children").didnt_exist,
            ),
        ),
        Version("2000-01-01"),
    )
    old_models = generate_versioned_models(versions)["2000-01-01"]

    assert old_models[ChildNode].model_fields["kids"].description == "Old"
    assert old_models[ChildNode].model_fields["kids"].annotation == list[old_models[Node]]  # ty: ignore[invalid-type-form]


def test__schema_field_had__inherited_field_quotes_parent_named_like_older_class__should_use_parent():
    class Shape(BaseModel):
        other: int = 0

    older_class = Shape  # Pydantic only has a weak reference to it, so it must stay alive

    class Shape(BaseModel):
        children: list["Shape"] = []
        size: int = 0

    class Square(Shape):
        pass

    old_models = get_old_models(schema(Square).field("children").had(description="Old"))

    square = old_models[Square].model_validate({"children": [{"size": 5}]})
    assert [type(child) for child in square.children] == [old_models[Shape]]
    assert square.model_dump() == {"children": [{"children": [], "size": 5}], "size": 0}
    assert older_class is not Shape
