# Repository Guidelines

## Project Structure

The CLI compares local SQL or YAML schemas with an Apache Iceberg catalog.
Start in `src/iceberg_schema_evolution/main.py` to trace the workflow.

- `cli/` parses arguments. `catalogs/local/` loads schema files and validates them with Spark.
- `plan/diff/` computes changes, `plan/dry_run/` displays them, and `plan/apply/` updates the target through PyIceberg.
- `src/resources/schemas_sql/` and `src/resources/schemas_yaml/` contain example schemas.
- `testsrc/iceberg_schema_evolution/` mirrors the package. Reuse Spark and SQLite fixtures from `conftest.py`.

## Development and Build Commands

Use Python 3.11, Java 17, and `uv`. Run commands from the repository root.

- `uv sync --all-groups` installs application, development, and test dependencies. Add one Spark extra, such as `--extra spark35`, to test another supported line.
- `uv run iceberg-schema-evolution --help` lists CLI options. Use `--version` to check the installed stack.
- `uv build` creates the wheel and source distribution in `dist/`.

## Coding Style and Naming

Use four spaces for Python and two for YAML, JSON, and Markdown. Keep Python lines within 120 characters.
Use `snake_case` for modules and functions, `PascalCase` for classes, and `UPPER_SNAKE_CASE` for constants.
Import from `iceberg_schema_evolution` and annotate function signatures.

Run `uv run ruff check .` to lint and `uv run ruff format .` to format. The pre-commit hooks also apply Ruff fixes.

## Testing Guidelines

Name pytest files `test_<module>.py` and functions `test_<behavior>`. Mark end-to-end cases with `@pytest.mark.e2e`.

- `uv run task test` runs unit and integration tests on two workers with a 90.50% coverage minimum.
- `uv run task e2e` runs serially with a 60% minimum. Start Docker first for PostgreSQL and S3Mock.
- `uv run pytest testsrc/iceberg_schema_evolution/plan/test_plan.py -n0 --no-cov` runs one file without the suite-wide coverage check.

## Commits and Pull Requests

Use Conventional Commits with an optional scope. For example, `fix(jars): retry failed downloads` triggers a patch release. Use `feat:` for features and `!` for breaking changes. See [versioning](docs/versioning.md) for dependency changes.

Open a PR against `main`. Describe the behavior change, link related issues when applicable, and list tests run. For planning changes, include representative `dry-run` output with credentials removed. Wait for the required `ci-ok` check before merging.
