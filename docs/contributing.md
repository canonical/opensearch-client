# Contributing

## Changelog

Pull requests that change `src/` must update `CHANGELOG.md` to be merged into
`main`.

## How-to: release

Open a pull request on `main` that:

1. Renames `## Unreleased` in `CHANGELOG.md` to `## <version> - <YYYY-MM-DD>`
   and adds a new, empty `## Unreleased` above it.
1. Sets `version` in `pyproject.toml` to the new version.

Once the PR is merged, CI tags the commit on `main` as `v<version>`.

A pull request may also add `CHANGELOG.md` sections for past releases, up to the
version on `main`.

## How-to: set up a development environment

All development, test and CI dependencies are locked in `uv.lock`, including
transitive dependencies. `uv sync` and tox install the exact versions and file
hashes in the lock, so local runs and CI get the same packages.

You need `uv` 0.13.4 or newer.

Set up a local environment with the package and all development tools:

```sh
uv sync
```

By default, `uv sync` installs the `dev` group, which includes every other group
in `pyproject.toml`.

To install a single dependency group instead, for example only the lint tools:

```sh
uv sync --only-group lint
```

To install the package with one group, for example to run the unit tests:

```sh
uv sync --no-default-groups --group unit
```

Without `--no-default-groups`, uv also installs the `dev` group.

`uv sync` creates the virtual environment in `.venv`. Activate it with
`source .venv/bin/activate`, or `source .venv/bin/activate.fish` in fish. Run
`deactivate` to leave it. You can also run a command in it without activating,
for example `uv run pytest`.

Run the checks the same way CI does:

```sh
tox
```

## How-to: change dependencies

1. Edit `pyproject.toml`, or use `uv add`.
1. Run `uv lock`.
1. Commit `pyproject.toml` and `uv.lock` together.

CI fails if `uv.lock` does not match `pyproject.toml`. Do not edit `uv.lock` by
hand. Renovate opens a pull request each week to refresh the lock.

## How-to: take a new dependency release sooner

`uv` does not lock any release that is less than seven days old (`exclude-newer`
in `pyproject.toml`). This gives time for a bad or malicious release to be found
and pulled before we use it.

To take an urgent fix sooner:

1. Add `exclude-newer-package = { <package> = false }` under `[tool.uv]`.
1. Run `uv lock --upgrade-package <package>`.
1. Once the release is more than seven days old, remove the exemption and run
   `uv lock`. Only the exemption should change in `uv.lock`, not any package
   versions.
