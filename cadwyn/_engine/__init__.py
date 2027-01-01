"""How routes work with the settings of Cadwyn 10, e.g. `run_dependencies_only_once`.

FastAPI's own handler still serves every route. Cadwyn gives it other dependants:

* `_dependants` decides which dependencies run and when. It builds the trees that FastAPI solves
  before the request migrations, after them, and if the request is invalid.
* `_dependency_bodies` is only for `migrate_bodies_of_dependencies_by_schema`. For the bodies that only dependencies
  declare, it finds the param that decides what migrations get, and the migrations by schema.
* `_routes` decides what a version changes in a route and puts the handler together.
"""
