# Contributing

Thanks for your interest in improving iceberg-schema-evolution. This page covers what you need to get a change merged.

## Before you start

- **Bugs and ideas:** open an [issue](https://github.com/marknorkin/iceberg-schema-evolution/issues/new/choose) first.
  For anything bigger than a small fix, agree on the approach in the issue before writing code.
- **Security problems:** never as a public issue or PR. Follow [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.11+, Java 17, [uv](https://github.com/astral-sh/uv) and, for E2E tests, Docker. The details are in
the README's [Development Setup](README.md#-development-setup).

```bash
uv sync --all-groups              # dev + test deps, default Spark line
uv run pre-commit install         # optional: ruff fix + format on every commit
```

## Checks before you open a PR

```bash
uv run ruff check . && uv run ruff format --check .
uv run task test                  # unit + integration, with the coverage gate
uv run task e2e                   # needs Docker; run it when you change apply, catalog or CLI code
uv run task contract              # needs Docker; run it when you change testsrc/.../contract or bump PyIceberg
```

To run a single test, pass `--no-cov`, or the run fails the coverage gate (`-n0` turns off parallel workers):

```bash
uv run pytest testsrc/iceberg_schema_evolution/plan/diff/test_table_diff.py::test_schema_drop_column --no-cov -n0
```

Warnings are errors in tests (`filterwarnings = error`). Add tests next to the code you change: `testsrc/` mirrors
`src/`. CI runs the same checks on every supported Spark line.

## Commit messages and PR titles

Releases are automated from [Conventional Commits](https://www.conventionalcommits.org) on `main`. PRs are
usually squash-merged, so **the PR title becomes the commit message**. Pick its type carefully:

| Type | Use for | Release |
|---|---|---|
| `feat:` | new user-visible behaviour | minor |
| `fix:` | a bug fix | patch |
| `feat!:` / `BREAKING CHANGE:` footer | an incompatible change | major (minor while on 0.x) |
| `docs:`, `test:`, `refactor:`, `ci:`, `chore:` | everything else | none |

Dependency changes have their own rules (`fix(deps):`, `feat(deps):`, `feat(deps)!:`, `chore(deps):`). See
[docs/versioning.md](docs/versioning.md).

## Rules every change must keep

This tool changes production catalogs, so a few behaviours are not negotiable:

- **Destructive changes stay opt-in.** `dry-run` shows proposed changes. Without `--allow-drops`, `apply` skips
  orphan tables and namespaces with a warning. It fails on column drops. Format upgrades require
  `--allow-format-upgrade`. Downgrades always fail.
- **The target is touched only through PyIceberg.** Spark only validates and builds the desired state locally.
- **Secrets never reach logs, plan files, reports or the environment of the local Spark JVM.** Everything printed to the console is treated as
  untrusted data.
- **Plans are diffs of what is declared.** Changes to plan semantics or the plan file format need a test and, for the
  format, a `PLAN_FILE_FORMAT_VERSION` bump.

The background is in [docs/architecture.md](docs/architecture.md) and [docs/security.md](docs/security.md).

## Changes to workflows and the Docker image

- Pin every action to a full commit SHA with a version comment: `uses: owner/repo@<sha> # vX.Y.Z`.
- Set `persist-credentials: false` on checkouts, and never put `${{ }}` inside `run:` (pass it through `env:`).
- [zizmor](https://docs.zizmor.sh) and actionlint must stay clean. `testsrc/iceberg_schema_evolution/test_workflows.py`
  checks more of these rules.
- Supported Spark, Python and Iceberg versions come from `SPARK_LINES` in
  `src/iceberg_schema_evolution/catalogs/local/config.py`. Change them there, not in workflows.

## License

By contributing, you agree that your contributions are licensed under the [Apache License 2.0](LICENSE), the
project's license.
