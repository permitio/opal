# Agent guide

Instructions for coding agents working in this repository. [CONTRIBUTING.md](CONTRIBUTING.md) has
the full contributor guide.

## Commands

Python 3.14, managed by uv. Run every command from the repository root.

| Purpose | Command |
| --- | --- |
| Install the locked environment | `uv sync --locked` |
| Run the unit tests | `uv run --locked pytest` |
| Run the workflow script tests | `uv run --locked pytest -c .github/scripts/tests/pytest.ini .github/scripts/tests` |
| Lint and format | `uv run --locked ruff check` and `uv run --locked ruff format --check` |
| Type check | `uv run --locked ty check` |
| Spelling | `uv run --locked typos` |
| Lock check | `uv lock --check` |
| Every hook | `prek run --all-files` |

Install the hooks once with `prek install`. A change to a dependency in `pyproject.toml` or
`uv.lock` also regenerates the hashed exports in `docker/lock`, `docker/server-test` and
`app-tests/git-leak` through the prek hooks.

## Rules

- Do not edit `uv.lock` or the exported `requirements.txt` files by hand; change `pyproject.toml`
  and run `uv lock` and `prek run --all-files`.
- Keep the line length at 100 characters, and use absolute imports only.
- Fix every linter and type checker warning. Add an inline ignore only with a comment that says
  why the code cannot be fixed.
- Do not leave commented-out code in a change.
- Google-style docstrings on public APIs that are not trivial.
- Pin GitHub Actions to a full commit SHA with the version in a comment.
- Shell scripts start with `set -euo pipefail`.
- Do not commit secrets, keys or credentials. Use environment variables.
- Commit messages use the imperative mood, with a subject of 72 characters or fewer.
