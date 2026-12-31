# Contributing to MauriceNino/backup

## Quick Start

The project uses [uv](https://github.com/astral-sh/uv) for dependency management and project orchestration.
[restic](https://restic.net) is needed for the integration tests (`uv run pytest -m integration`), which make real
backups to a temporary repository.

1.  **Fork and Clone** the repository.
2.  **Install dependencies** (the `dev` group is included by default):
    ```bash
    uv sync
    ```
3.  **Create a branch**:
    ```bash
    git checkout -b feat/your-feature-name
    # OR
    git checkout -b fix/your-bug-fix
    ```

## Development Workflow

CI runs all of the following, so run them before opening a PR.

### Linting and Formatting
We use [Ruff](https://github.com/astral-sh/ruff) for both linting and formatting.

- **Check for linting errors**:
  ```bash
  uv run ruff check .
  ```
- **Automatically fix linting errors and format code**:
  ```bash
  uv run ruff check --fix .
  uv run ruff format .
  ```

### Type Checking
We use [Pyright](https://github.com/microsoft/pyright) in strict mode.

- **Run type check**:
  ```bash
  uv run pyright
  ```

### Testing
We use [pytest](https://docs.pytest.org/) for our test suite. Tests marked `integration` need Docker and restic and are skipped by
default.

- **Run all unit tests**:
  ```bash
  uv run pytest
  ```
- **Run specific tests**:
  ```bash
  uv run pytest tests/test_resolve.py
  ```
- **Run the integration tests** (restic has to be on the `PATH`, and the image has to be built):
  ```bash
  docker build -t backup:dev .
  uv run pytest -m integration
  ```
  They start a Compose stack (Postgres and a REST server) and check every example in
  `examples/`. `BACKUP_IMAGE` picks another image.

### Docs
The documentation site in `docs/` is built with [Fumadocs](https://fumadocs.dev).

- **Run the site locally**:
  ```bash
  cd docs && npm install && npm run dev
  ```
- **Lint, check the formatting and the types**:
  ```bash
  cd docs && npm run test
  ```
- **Check that no link or anchor is broken** (needs a build first, CI does this too):
  ```bash
  cd docs && npm run build && npm run test:links
  ```

## Commit Message Guidelines

We follow the [Conventional Commits](https://www.conventionalcommits.org/) specification. The release notes are
generated from the commit messages, grouped by type.

### Format

`<type>(<scope>): <description>`, e.g. `feat(hooks): add a timeout option to hook commands`

### Types

- `feat`: A new feature (listed under Features)
- `fix`: A bug fix (Bug Fixes)
- `perf`: A performance improvement (Performance)
- `docs`: Documentation only changes (Documentation)
- `refactor`: A code change that neither fixes a bug nor adds a feature (Maintenance)
- `style`: Formatting and other changes that don't affect the meaning of the code (Maintenance)
- `test`: Adding missing tests or correcting existing tests (Maintenance)
- `build`: Changes to the Dockerfile, dependencies or packaging (Maintenance)
- `ci`: Changes to the GitHub Actions workflows and scripts (Maintenance)
- `chore`: Anything else that users don't notice, like tooling or contributor docs (Maintenance)

Commits with other types aren't listed in the release notes.

### Write for users

The commit messages become the release notes: every `feat`, `fix`, `perf` and `docs` subject is listed as it is, so write
it for someone who runs the image, not for a reviewer. Describe the feature or fix, not the code behind it, especially for
`feat` commits: `feat: add per-location schedules` rather than `feat: add schedule field to LocationConfig`. Keep it
a normal commit message, short and in the imperative.

### Breaking changes

Anything that can break an existing setup is a breaking change: a renamed or removed label, config key or CLI option, a
changed default, a different volume layout or a dropped platform. Mark it with `!` after the type and add a
`BREAKING CHANGE:` footer that says what changed and what users have to do. The footer is shown under the commit in the
release notes, which list breaking changes first, and it calls for a major version.

```
feat(labels)!: rename backup.keep to backup.retention

The old name didn't say what is kept.

BREAKING CHANGE: The backup.keep label is now backup.retention. Rename it in your
compose files; the old label is ignored and the default retention applies.
```

The body above the footer isn't part of the release notes.

## Releases (maintainers)

Releases follow [Semantic Versioning](https://semver.org) and are made by pushing a tag, nothing is released on its own.
The version comes from the tag (via `hatch-vcs`), so there is nothing to bump in the code. Tag the commit on `main` and
push the tag: `git tag v1.2.3 && git push origin v1.2.3`. Use a `-` suffix (`v1.3.0-rc.1`) for a prerelease, which gets
no `latest` tag and no shorter version tags.

The pipeline then builds the image for `linux/amd64` and `linux/arm64` as `1.2.3` (plus `1.2`, `1` and `latest`), on
GitHub Container Registry and Docker Hub, and creates a GitHub release with notes grouped from the commits since the
previous release. The docs site is only deployed for stable releases, so it always matches `latest`.

Every push to `main` is built as `edge` and `sha-<commit>`, which never touches `latest`.

### Updating restic and rclone

Both are pinned in the `Dockerfile` with the SHA-256 checksums of their release assets for `amd64` and `arm64`. To
update one, change the version and both checksums (from `SHA256SUMS` on the release page of the project) together.

## Project Structure

- `src/backup/`: Core Python source code.
  - `config/`: Reading and merging the configuration: value types, keys, labels, YAML and environment, resolving a job.
  - `docker/`: Everything that talks to Docker. The rest of the code only sees the plain `Target` and `Mount` types of
    `targets.py`, so it doesn't depend on Docker.
  - `mounts.py`, `helper.py`: Matching the mounts of a container to the ones of the backup container, or reading the
    data in a helper container that has the mounts of the container. `helper.py` is the command line and the payload
    of that helper (no Docker in it), the Docker calls are in `docker/client.py`.
  - `jobs.py`, `render.py`, `cli.py`: Building the jobs, printing them, and the `backup` command.
  - `run.py`, `hooks.py`, `restic.py`, `commands.py`: One run of a job, its hooks, restic as a subprocess, and running
    commands. Commands in containers come in as a function, so these don't import the Docker module.
  - `snapshots.py`, `cli_data.py`: Choosing a snapshot, and the commands that list and restore.
  - `restore/`: Planning a restore (`plan.py`), restoring into a directory or through a helper container (`run.py`), and
    replacing the live data in place (`swap.py`). No Docker in here.
  - `ownership.py`: The owner and mode of a file: from the disk, from restic, from a tag, and applied to the disk.
  - `stdin.py`, `containers.py`, `cli_helpers.py`: What a stdin backup runs, stopping and starting containers with crash
    recovery, and the hidden `backup _exec`, `_sqlite`, `_owner` and `_helper` commands that restic and the runs start to
    stream the data, and the `_entry` and `_apply_restore` ones that run inside a helper container.
  - `notify.py`: What is sent after a run (Apprise notifications, pings), with nothing in the core depending on Apprise
    or HTTP.
  - `scheduler.py`, `locks.py`, `state.py`, `healthcheck.py`: When tasks are due, who may use a location right now (runs
    share it, prune and check need it alone), what is remembered between runs, and the health.
- `tests/`: Test suite using `pytest`.
- `examples/`: Docker Compose examples, one per feature or stack. The integration tests check that each one is valid.
- `docs/`: Documentation site (built with Next.js/Fumadocs).

## Pull Request Process

1.  **Sync your fork**: Ensure your fork is up-to-date with the `main` branch.
2.  **Verify your changes**: Run linting, type checking, and tests before submitting.
3.  **Submit the PR**: Describe the change and link any related issues.
