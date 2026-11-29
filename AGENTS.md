# AGENTS.md

Setup, checks and the project layout are in [CONTRIBUTING.md](CONTRIBUTING.md). Before committing, run
`uv run ruff format .`, `uv run ruff check .`, `uv run pyright` and `uv run pytest`, and for docs changes
`npm run test` in `docs/`.

Ask the maintainer before changing anything users see: labels, config keys, CLI commands and defaults.

## Commits

Follow the commit guidelines in [CONTRIBUTING.md](CONTRIBUTING.md#commit-message-guidelines). The commit messages are the
release notes, so write each subject for the users of the image, and mark breaking changes with `!` and a
`BREAKING CHANGE:` footer.

## Code

- Keep the core (config, restic, hooks, scheduling) free of Docker assumptions. Everything that talks to Docker lives in
  its own module, so running without Docker could be added later.
- Keep the dependencies small. Add one together with the feature that needs it, and say why in the commit.
- Secrets never go into logs, `backup config` output, notifications or command lines (restic gets them through its
  environment).

## Docs

- Change the docs in the same commit as the code they describe, not in a separate docs commit.
- American English (`color`, not `colour`).
- Present the tool as a general Docker backup tool and lead with generic examples (a web app and a database). Minecraft
  is one example stack among several.
- Hints and warnings are Fumadocs `<Callout>` components, not GitHub-style `> [!TIP]` blocks, which render as raw
  text.
- Markdown is wrapped at 120 characters by oxfmt: run `npx oxfmt` in `docs/` on the files you touched.

## Examples

Keep each example under `examples/` small and focused on one setup or feature. Add a new example rather than growing an
existing one. Don't set `container_name` in Compose files, and spell out every label: no example relies on labels
shipped in an image.
