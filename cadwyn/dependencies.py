from starlette.requests import HTTPConnection

from cadwyn._internal.context_vars import (
    CURRENT_DEPENDENCY_SOLVER_OPTIONS,
    CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE,
    CURRENT_DEPENDENCY_SOLVER_VAR,
    DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE,
)
from cadwyn.exceptions import CadwynError


async def current_dependency_solver(
    # FastAPI doesn't accept `HTTPConnection | None`. It's None if it isn't FastAPI who calls us
    connection: HTTPConnection = None,  # ty: ignore[invalid-parameter-default]
) -> CURRENT_DEPENDENCY_SOLVER_OPTIONS:
    if connection is None:
        solver = CURRENT_DEPENDENCY_SOLVER_VAR.get("fastapi")
    elif hasattr(connection.scope.get("fastapi_inner_astack"), DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE):
        solver = "none"
    else:
        solver = getattr(connection, CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE, "fastapi")
    if solver == "none":
        # Either answer would make a dependency skip what it does in the other run
        raise CadwynError(
            "`current_dependency_solver()` tells the two runs of a dependency apart, but the dependencies of this "
            "request only run once, because of `run_dependencies_only_once=True` or "
            "`serve_unchanged_routes_natively=True`. Do in the dependency what it did in both runs together. If you "
            "only use `serve_unchanged_routes_natively`, you can also declare it as "
            "`Depends(current_dependency_solver)`: routes that do so still run their dependencies twice."
        )
    return solver
