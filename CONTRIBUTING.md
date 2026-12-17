# Contributing

Bug reports and pull requests are welcome.

## Setup

The project uses [uv](https://docs.astral.sh/uv/).

```console
uv sync                          # create .venv with the package and dev tools
uv run pre-commit install        # optional: run ruff and mypy on every commit
```

## Checks

A pull request needs all of these to pass:

```console
uv run ruff check .              # lint
uv run ruff format --check .     # formatting
uv run mypy                      # types, strict on all of src
uv run pytest --cov --cov-report=term   # the suite; fails below 95% coverage
uv lock --check                  # uv.lock matches pyproject.toml
```

Coverage is measured with branch coverage on, and the 95% floor applies to
the combined line and branch figure coverage.py reports.

Ruff does both lint and formatting. Don't add black or isort.

To test another supported Python or dependency version, sync a separate
environment and pin the dependency in it:

```console
UV_PROJECT_ENVIRONMENT=/tmp/notion-core-py311 uv sync --frozen --python 3.11
uv pip install --python /tmp/notion-core-py311/bin/python "httpx==0.28.1"
/tmp/notion-core-py311/bin/python -m pytest
```

To check the built package rather than the source tree, build it, install
the wheel into a fresh environment outside the repository, and run the smoke
test from there:

```console
uv build
uv venv /tmp/notion-core-smoke
uv pip install --python /tmp/notion-core-smoke dist/notion_core-*.whl
cd /tmp && /tmp/notion-core-smoke/bin/python /path/to/notion-core/scripts/smoke_test.py
```

## Tests never reach the network

The socket entry points (`connect`, `connect_ex`, `create_connection`,
`getaddrinfo`) are replaced with refusals twice: for the whole process when
the `tests` package is imported, before anything imports `notion_core`, and
per test by an autouse fixture in `tests/conftest.py` that fails the test on
any attempt. A test that starts a fresh interpreter imports `tests` first so
the guard is in place there too, and `scripts/smoke_test.py` installs the
same guard before its imports. This is a safety net for Python code, not a
sandbox. Don't add tests that need a real token or the real API.

## Conventions

- Internal modules start with `_` and may change without notice.
- Absolute imports at module top. An inline import needs `# noqa: PLC0415`
  and a reason.
- No exception message or log line may contain the token or Notion's error
  message text. Don't add global logging filters or change other libraries'
  logger levels.
- Nothing in code, tests, docs or commit messages names a real workspace,
  host or customer, or uses a real Notion ID. Made-up credentials in tests
  are assembled from parts so secret scanners do not flag them.
- A user-visible change gets a line in `CHANGELOG.md`.
