from cadwyn import (
    Cadwyn,
    RequestInfo,
    Version,
    VersionBundle,
    VersionChange,
    VersionedAPIRouter,
    convert_request_to_next_version_for,
    schema,
)
from pydantic import BaseModel

router = VersionedAPIRouter()


class Item(BaseModel):
    units: int


@router.post("/items")
async def create_item(item: Item) -> int:
    return item.units


class RenameCountToUnits(VersionChange):
    description = "`count` is now called `units`"
    instructions_to_migrate_to_previous_version = (
        schema(Item).field("units").had(name="count"),
    )

    @convert_request_to_next_version_for(Item)
    def rename_count(request: RequestInfo):
        request.body["units"] = request.body.pop("count")


versions = VersionBundle(
    Version("2025-01-01", RenameCountToUnits),
    Version("2024-01-01"),
)
app = Cadwyn(
    versions=versions,
    serve_unchanged_routes_natively=True,
    run_dependencies_only_once=True,
    migrate_bodies_of_dependencies_by_schema=True,
    pass_on_fields_with_aliases=True,
)
app.generate_and_include_versioned_routers(router)
