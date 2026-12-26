from contextvars import ContextVar
from typing import Literal

DEFAULT_API_VERSION_VAR: "ContextVar[str | None]" = ContextVar("cadwyn_default_api_version")
CURRENT_DEPENDENCY_SOLVER_OPTIONS = Literal["cadwyn", "fastapi"]
# A request can start in the context of another one, e.g. if an endpoint calls another app in the same process. So its
# dependencies get the solver from its scope, and only code that calls `current_dependency_solver()` itself uses this
CURRENT_DEPENDENCY_SOLVER_VAR: ContextVar[CURRENT_DEPENDENCY_SOLVER_OPTIONS] = ContextVar(
    "cadwyn_dependencies_current_dependency_solver"
)
CURRENT_DEPENDENCY_SOLVER_SCOPE_KEY = "cadwyn.current_dependency_solver"
