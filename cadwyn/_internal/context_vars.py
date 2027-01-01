from contextvars import ContextVar
from typing import Literal

DEFAULT_API_VERSION_VAR: "ContextVar[str | None]" = ContextVar("cadwyn_default_api_version")
CURRENT_DEPENDENCY_SOLVER_OPTIONS = Literal["cadwyn", "fastapi"]
# A request can start in the context of another one, e.g. if an endpoint calls another app in the same process. So its
# dependencies get the solver from the `Request`, and only direct calls of `current_dependency_solver()` use this.
# "none" means that dependencies only run once, so neither of the two runs is there to tell
CURRENT_DEPENDENCY_SOLVER_VAR: ContextVar[CURRENT_DEPENDENCY_SOLVER_OPTIONS | Literal["none"]] = ContextVar(
    "cadwyn_dependencies_current_dependency_solver"
)
# It's not in the scope because apps can pass that on to each other. Each of them makes its own `Request` for it
CURRENT_DEPENDENCY_SOLVER_REQUEST_ATTRIBUTE = "_cadwyn_current_dependency_solver"
# "none" is about the whole run of a route, for which a custom `APIRoute` can make another `Request`. So it's in
# the `AsyncExitStack`, which FastAPI makes each time it runs a route, even if another app has passed on its scope
DEPENDENCIES_RUN_ONCE_EXIT_STACK_ATTRIBUTE = "_cadwyn_dependencies_run_once"
