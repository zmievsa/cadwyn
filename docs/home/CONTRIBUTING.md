# Contribution Guide

## Setting up the environment

* The minimum supported version is Python 3.11. It is recommended to manage multiple Python versions on your system with [uv](https://docs.astral.sh/uv/)
* Running the full local check suite also requires Node.js and npm for link validation
* Run `make` to see the available developer commands

1. Install [uv](https://docs.astral.sh/uv/)
2. Run `make install` to install the project and developer tools
3. Run `make hooks` to install the [prek](https://prek.j178.dev/) git hooks
4. Run `make check` to verify that the local CI-equivalent checks pass

The repository has two packages that are released together in the same
version: `cadwyn` at its root and `cadwyn-core` in `cadwyn-core/`, which holds
Cadwyn's versioning without FastAPI. They form a uv workspace, so `make install`
installs both from the repository.

`make install` uses uv to create the project environment with every development
and optional dependency, including prek, tox, and the `tox-uv` plugin. The Makefile
runs these tools with `uv run`, so you don't need to install them globally.

Skip `make hooks` if you already manage hooks with Git's `core.hooksPath`
setting. You can still run every hook manually with `make lint`.

## Code contributions

### Workflow

1. [Fork](https://github.com/zmievsa/cadwyn/fork) the [Cadwyn repository](https://github.com/zmievsa/cadwyn)
2. Clone your fork locally with git
3. [Set up the environment](#setting-up-the-environment)
4. Make your changes
5. Commit your changes to git
6. Push the changes
7. Open a [pull request](https://docs.github.com/en/pull-requests). Give the pull request a descriptive title indicating what was changed

## Guidelines for writing code

* Before changing Cadwyn's behavior, read [Design decisions and trade-offs](../theory/design_decisions.md). It lists what Cadwyn has already accepted, what it deliberately doesn't do, and when a change counts as breaking
* To find your way around the code, read [Architecture](../theory/architecture.md). It describes how Cadwyn generates the models and routes of every version and what happens during a request
* Code should be [Pythonic and zen](https://peps.python.org/pep-0020/)
* All code should be fully [typed](https://peps.python.org/pep-0484/). This is enforced via [ruff](https://github.com/astral-sh/ruff) and [ty](https://github.com/astral-sh/ty)
  * When complex types are required, use [type aliases](https://docs.python.org/3/library/typing.html#type-aliases)
  * If something cannot be typed correctly due to the limitations of the type checkers, use [typing.cast](https://docs.python.org/3/library/typing.html#typing.cast) to resolve the issue. However, use `typing.cast` only as a last resort, after exhausting all other options of [type narrowing](https://mypy.readthedocs.io/en/stable/type_narrowing.html), such as [isinstance()](https://docs.python.org/3/library/functions.html#isinstance) checks and [type guards](https://docs.python.org/3/library/typing.html#typing.TypeGuard)
  * Use `ty: ignore` once you have verified that the line is correct, but ty has issues with it
* If you are adding or modifying existing code, make sure that it's fully tested. 100% test coverage is mandatory, and will be checked on the PR using [Github Actions](https://github.com/features/actions)
* When adding a new public interface, make sure you have included it in the concept documentation located in `docs/concepts/`. If applicable, add or modify examples in the docs related to the new functionality

### Writing and running tests

Tests are contained within the `tests` directory, and follow roughly the same
directory structure as the `cadwyn` module. Place each test according to the
public interface it exercises. If a test has no natural location in that
structure, check whether it is testing an internal implementation detail that
would be better covered through a public interface.

Keep tests atomic. Separate distinct positive and negative scenarios, and use
parametrization when the same behavior needs to be checked with several inputs.

While editing, use `make focus` to run selected tests and check their files
with prek and ty. Give `TESTS` one or more test files or pytest node IDs.
Use `FILES` for other Python files you want prek and ty to check.
Both lists are space-separated, so use pytest directly for IDs containing spaces.

```sh
make focus TESTS=tests/test_type_hints.py FILES=cadwyn-core/cadwyn_core/_stand_ins.py
make focus TESTS=tests/test_cli.py::test__render_module
```

You can also run each tool separately.

```sh
uv run pytest tests/test_moved_modules.py
uv run ty check tests/test_moved_modules.py
uv run prek run --files tests/test_moved_modules.py
```

Passing a file path or node ID to pytest avoids collecting the whole suite.
Using `-k` alone still collects every test before filtering them.
For a small selection, start with one process. With `pytest -n`, each
worker has to collect the tests before it can run any of them.
If several people or agents share a machine, run focused checks in each worktree
and run the full suite once on the combined changes.

`make check` runs up to two tox environments at a time. Use
`make check TOX_PARALLEL=1` to run them one at a time or
`make check TOX_PARALLEL=auto` to let tox choose based on the CPU count.
It runs the supported Python test matrix, tutorial tests, the tests
of `cadwyn-core` installed on its own (`uv run tox -e standalone`), coverage, prek
linting, documentation build, link validation, and package build checks.
Each supported Python test environment runs ty before its tests. Tox sets
`RAYON_NUM_THREADS` to two by default. Set it in your shell to change how
many threads ty uses.

The link validation in `make check` covers only relative links to files and
links to headings, so it needs no network access and passes or fails the same
way every time. External sites throttle, block headless browsers, and time out
at random. Run `make links` to check every link, including the links to
external sites. The Documentation workflow checks them too: on pull requests
in the lines that changed, and on `main` in every file.

Use `make lint` to run the prek hooks on all files.

Name tests using the `what`, `when`, `expected` convention:

`test__{what}__{when}__{expected}`

`what` is the function or public interface under test, `when` describes the
conditions in which it is exercised, and `expected` states the observable
result. Prefer concrete outcomes such as `should_return_404` or
`should_raise_router_generation_error` over generic suffixes such as `error`,
`ok`, or numbered variants. A test name should let a reader understand a
failure without first opening its implementation.

### Running type checkers

We use [ty](https://github.com/astral-sh/ty) to enforce type safety.
It runs before the test suite on every supported Python version. You can run it
against your active project environment with:

`uv run ty check`

## Project documentation

The documentation is located in the `/docs` directory and uses
[Markdown](https://www.markdownguide.org/).

### Docs theme and appearance

We welcome contributions that improve the appearance and usability of the docs. We use [mkdocs-material](https://squidfunk.github.io/mkdocs-material/). If you wish to contribute to the docs style, setup, or static site generation, consult the theme docs first.

### Running the docs locally

Run `make docs` to build the site in strict mode and check local links.
It runs just the `docs` and `links` environments from `make check`.

After improving the docs, serve the documentation with `uv run mkdocs serve`.

### Writing and editing docs

We welcome contributions that improve the content of the docs. Feel free to add examples, clarify text, restructure the docs, etc., but make sure to follow these guidelines:

* Write text in idiomatic, simple English
* Opt for [Oxford commas](https://en.wikipedia.org/wiki/Serial_comma) when listing a series of terms
* Keep examples simple and self contained
* Provide links where applicable
