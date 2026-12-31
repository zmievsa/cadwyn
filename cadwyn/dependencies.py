from starlette.requests import HTTPConnection

from cadwyn._internal.context_vars import (
    CURRENT_DEPENDENCY_SOLVER_OPTIONS,
    CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE,
    CURRENT_DEPENDENCY_SOLVER_VAR,
)


async def current_dependency_solver(
    # FastAPI doesn't accept `HTTPConnection | None`. It's None if it isn't FastAPI who calls us
    connection: HTTPConnection = None,  # ty: ignore[invalid-parameter-default]
) -> CURRENT_DEPENDENCY_SOLVER_OPTIONS:
    if connection is None:
        return CURRENT_DEPENDENCY_SOLVER_VAR.get("fastapi")
    return getattr(connection, CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE, "fastapi")
