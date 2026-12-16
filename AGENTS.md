# AGENTS.md

This file provides guidance to AI coding agents (Claude Code reads it through `CLAUDE.md`, Codex reads it directly) when working with code in this repository.

## What this is

A declarative schema-evolution CLI for Apache Iceberg (Terraform-style): local SQL or YAML definitions are the desired state, and the tool diffs them against a target catalog (currently JDBC only: Postgres/SQLite + S3/MinIO) and either prints the plan (`dry-run`) or applies it (`apply`). Entry point: `iceberg-schema-evolution` → `iceberg_schema_evolution.main:main`.

## Environment

- Python 3.11 (`.python-version`), managed with `uv`. Supported: >=3.11; CI tests each Spark line's lowest and highest Python (up to 3.14).
- **Support matrix: `SPARK_LINES` in `catalogs/local/config.py` is the single source of truth** (policy: `docs/versioning.md`). One `SparkLine` per Spark minor Iceberg maintains (3.5, 4.0, 4.1; last = default): Iceberg runtime version, Scala, sha256, pyspark range, tested Pythons. pyproject has a matching extra per line (`spark35`, `spark40`, `spark41`, declared as `[tool.uv] conflicts`, so `uv.lock` holds one resolution per line) and a base `pyspark` range spanning all lines; `test_config.py` fails if they drift. `compat.py` derives the CI matrix, image list, `--version`, `compatibility.json` and release notes from it (`python -m iceberg_schema_evolution.compat matrix|images|manifest|notes`; `matrix`/`images` are stdlib-only).
- Java 17 is required at runtime and in tests (PySpark). `.sdkmanrc` pins `java=17.0.21.0+9-tem`.
- Spark jars are pinned by version **and sha256** per line in `SPARK_LINES` (`iceberg-spark-runtime-<line>_<scala>`, plus the shared `SQLITE_JDBC_JAR`). Bump both fields together; get the hash from `shasum -a 256` of the jar downloaded from Maven Central. All jars are leaves (no transitive deps), so no Maven/Gradle is needed. The line is picked at run time from the installed pyspark (`select_spark_line`; an unsupported pyspark raises `UnsupportedSparkError` before the JVM starts). `local_catalog._get_spark_jars_config` chooses where Spark gets them:
  - `SCHEMA_EVOLUTION_JARS_DIR` set: `spark.jars` from that dir (no Ivy, no network). Missing jars raise `JarError`. This is the Docker image's mode.
  - otherwise: `spark.jars.packages` resolved through Ivy on first session (needs network or a warm Ivy cache; mirrors via `--spark-conf spark.jars.repositories=...`).
  - `python -m iceberg_schema_evolution.jars fetch --dest DIR [--spark-line X.Y] [--repo URL]` downloads and verifies them (default: the installed pyspark's line; `MAVEN_REPO_URL` env as fallback repo). `jars list` prints every line's jars.
- Proxy env vars (`http_proxy`/`https_proxy`/`no_proxy`) are translated into JVM options in `local_catalog._get_spark_proxy_config`.
- PyIceberg cannot write v3 metadata (0.10–0.12): `MAX_TARGET_FORMAT_VERSION = 2` in `models.py`. `--max-format-version N` (`MAX_FORMAT_VERSION` in Docker) additionally caps what a CREATE (local version) or a declared upgrade may write (`plan._check_readers_support_format_version`).
- `--spark-conf KEY=VALUE` (repeatable; `SPARK_CONF` newline-separated in the Docker entrypoint) is merged into the local Spark session config.
- Docker is required only for E2E tests (testcontainers: Postgres + `adobe/s3mock` as the S3-compatible store; MinIO images are no longer freely pullable).

## Commands

```bash
uv sync --all-groups                 # dev + test deps, default Spark line
uv sync --all-groups --extra spark35 # another Spark line (never two extras at once: they conflict)
uv run iceberg-schema-evolution --version   # installed stack and whether it is supported
uv run ruff check .                  # lint (CI runs this; rules E,F,I,UP; line length 120)
uv run ruff format .                 # format (pre-commit runs ruff --fix + ruff format)
uv run task test                     # unit + integration, excludes e2e; runs with -n2 (xdist)
uv run task e2e                      # e2e only, serial (-n0), needs Docker
uv run pytest testsrc/iceberg_schema_evolution/plan/diff/test_table_diff.py::test_name -n0 --no-cov
```

Pytest notes (all from `pyproject.toml` `addopts`):
- Coverage is always on, and `fail_under = 90.50` applies to `task test`. When running a single test, pass `--no-cov` or the run fails on coverage. `task e2e` lowers the threshold to 60.
- `filterwarnings = error`: a new warning category that isn't ignored fails tests.
- `--import-mode=importlib`. Tests import via the full package path `iceberg_schema_evolution....`.
- `conftest.py` forces every `@pytest.mark.e2e` test into one xdist group so they run serially.

## Pipeline architecture

`main.run_schema_evolution_pipeline` runs these stages in order:

1. **Load files** (`catalogs/local/file_loader/`): `sql_schema_files` or `yaml_schema_files`, chosen by `--ddl-format`. Each loader walks `--schemas-dir` recursively in two passes: databases first, then tables. A table whose database has no definition file raises an error. The directory layout doesn't matter; object identity comes from file content (the SQL is parsed with sqlglot; YAML uses `kind`/`database_name`/`table_name`). YAML is checked against the JSON Schemas in `yaml_schema_definitions/`. Result: `LoadedDDLs` → `LoadedDatabase` → `LoadedTable`.
2. **Materialize the desired state locally** (`schemas_local_materializer.py`, `local_catalog.py`): starts a local PySpark session (web UI off unless `--spark-conf spark.ui.enabled=true`) with an Iceberg JdbcCatalog backed by SQLite, then executes every DDL there. All local state (SQLite DB, warehouse, `spark.local.dir`, the Ivy settings dir in jars-dir mode) lives in one private per-run dir (`config.local_run_dir`: `tempfile.mkdtemp`, 0700), removed when the run ends, failed or not (`termination.sigterm_unwinds` turns SIGTERM into `SystemExit(143)` so that path unwinds too; the Spark launch runs inside `termination.deferred()`, as a launch cut short orphans the gateway JVM; an error after the signal is reported as a termination, exit 143). The Ivy download cache stays in `~/.ivy2`. YAML is first turned into Spark SQL by `yaml_to_sql_convertor` (Jinja templates). Spark acts as the validator: if Spark can't create the object, the run fails before the target is touched.
3. **Read both sides through PyIceberg**: `load_local_catalog` opens the same SQLite catalog as a PyIceberg `sql` catalog; `target_catalog.py` builds the target catalog from the CLI args. `common_catalog_functions.extract_full_metadata` normalizes either side into an `IcebergMetadata`.
4. **Plan** (`plan/plan.py`, `plan/diff/`): `build_evolution_plans` returns a list of `EvolutionPlan` (`CREATE`/`UPDATE`/`DROP`/`NO_OP`). Databases and tables that exist in the target but not locally become `DROP` plans. `table_diff` covers schema (add/drop/rename/type/nullability), properties, partition spec and sort order; `db_diff` covers namespace properties.
5. **Report / apply**: `plan/dry_run/diff_print.py` renders the diffs with Rich. In `apply` mode, `main._execute_plans` dispatches each plan: creates go through catalog calls, updates through `plan/apply/table_apply.py` / `db_apply.py`, which use PyIceberg transactions (no SQL is sent to the target).

Every name and value printed to the console (plan, error line, traceback) is data: interpolate it with `display.as_markup_text` (control characters shown as `\x1b`-style escapes, then Rich markup escaped). The log handler has markup off, plain tracebacks, and a formatter that makes control characters visible; the shared console has `emoji=False`. Spark is used only for local validation and building the desired state. Every read or write against the target goes through PyIceberg.

## Safety semantics (keep these when changing apply logic)

- A table or database dropped from the local files is an orphan. Without `--allow-drops` it is skipped with a warning and the run exits 0. Namespace drops first drop the tables inside, recursively.
- A column removed from a table's definition is a schema violation. Without `--allow-drops` the apply fails (exit 1).
- Sort-order evolution is not supported: sort order is set only when a table is created.
- `information_schema` is never planned for a drop.
- PyIceberg's `sql` catalog reads only the URI, so `--db-user`/`--db-password` are merged into it (`target_catalog.merge_credentials_into_uri`; different credentials already in the URI are an error). The merged URI and the catalog props hold secrets: never log them. S3 keys are optional (both or neither; neither = default AWS credential chain). The local Spark JVM never gets credentials: `main` drops the tool's own credential env vars after parsing (`scrub_secret_env`), and `create_spark_session` hides `AWS_*`/`PG*` while the JVM launches (`_env_hidden_from_jvm`), restoring them for PyArrow and libpq.
- Format-version upgrades (declared `'format-version'` higher than the target's) fail without `--allow-format-upgrade`; downgrades always fail. The upgrade is the first update in the table's single PyIceberg transaction.
- "Diff only what is declared": the format version and engine defaults (`ENGINE_DEFAULT_TABLE_PROPERTIES`) are compared only when the schema file sets them (`LoadedTable.declared_properties`, applied in `plan._as_declared`); CREATE still copies everything the local run produced. Catalog/run-owned keys (`CATALOG_MANAGED_TABLE_PROPERTIES`, `CATALOG_MANAGED_NAMESPACE_PROPERTIES` in `models.py`) are never diffed or written, and are rejected in the schema files.

## Tests

`testsrc/` mirrors `src/`. Integration tests (such as `plan/test_integration_plan.py`) use real SQLite-backed source and target catalogs plus a Spark session, built from the helpers in `conftest.py`. `test_e2e_cli.py` runs the full CLI against Postgres + MinIO containers. Sample schemas live in `src/resources/schemas_sql/` and `src/resources/schemas_yaml/`.

## Implementer and reviewer agents

When the user asks you to act as the implementer or the reviewer, read `.claude/agents/implementer.md` or `.claude/agents/reviewer.md` and follow it (Claude Code: `claude --agent implementer`). Those `.md` files are the source; `.codex/agents/*.toml` are generated by `.github/scripts/sync_agents.py` (`test_agents.py` fails on drift or orphans). `scripts/agent_workflow.py` (stdlib only) holds each run's state in `code-review/<work name>.state.json` in the main checkout (gitignored, written only by the tool, under a lock) next to the human record `code-review/<work name>.md`, and makes every gate decision: the Claude hook (`.claude/settings.json`, `onFailure: block`), the Codex hook (`.codex/hooks.json`) and the git-level pre-push hook (`wf install-hooks`; it checks every ref of a push) all call it. The implementer is the main session (it must ask the user questions), is bound to one run, works in `.worktrees/<work name>`, and starts a fresh reviewer subagent per round (1, 2, final); each request is an attempt with its own id that a reviewer claims once. Publishing goes only through `wf push` and `wf open-pr` and needs an approved final review of the exact commit, under the confirmed requirements (section 1 digest), plus passing required checks of both roles. Details: `docs/agents/README.md`.

## Release & deployment

- Versioning uses python-semantic-release with conventional commits on `main`: `feat:` → minor, `fix:` → patch, `BREAKING CHANGE` → major (`major_on_zero = false`). Other prefixes don't trigger a release.
- Releases are tag-only (`semantic-release version --no-commit --no-changelog`): CI never commits to `main`, which a ruleset protects (PR + `ci-ok` check; CI has no bypass, the repo admin can bypass only when merging a PR). The version comes from the git tag at build time (hatch-vcs, `dynamic = ["version"]`); the release job fails if the wheel's version isn't the tag's. Builds without `.git` are 0.0.0 unless `SETUPTOOLS_SCM_PRETEND_VERSION` (Docker: `--build-arg VERSION`) is set. There is no CHANGELOG.md: the GitHub Release notes are the changelog.
- Dependency bumps are conventional commits too (`docs/versioning.md`): upstream patch `fix(deps):`, new line/Python/wider range `feat(deps):`, dropped line/Python or new default line `feat(deps)!:`. `chore(deps):` never releases. Prereleases come from `alpha/*`/`beta/*` branches (`X.Y.Z-beta.N`, PyPI `X.Y.ZbN`).
- `.github/workflows/release.yaml` **builds the wheel once** and ships it: to PyPI (Trusted Publishing/OIDC, `pypi` environment) and into one multi-arch GHCR image per Spark line (`--build-context dist=./dist`, `SPARK_LINE`/`PYTHON_IMAGE` build args). Tags: `X.Y.Z-sparkA.B`, `X.Y-sparkA.B`, `sparkA.B` per line; `X.Y.Z`, `X.Y`, `latest` (stable only) for the default line; `flavor: latest=false` so `latest` never lands on every line. The release job fetches the jars once per line (`--build-context jars=./jars/spark<line>`) and attaches `spark-jars-<tag>-spark<line>.tar.gz`, `compatibility.json` + `SHA256SUMS`, and appends `compat notes` to the release notes. Registries can be redirected with repo variables (`PYPI_PUBLISH_URL`, `IMAGE_REGISTRY`, `IMAGE_NAME`, `RUNNER`). `ci.yaml` (lint; `audit`; a `jars` job per line that fills the Actions cache the others only restore, via `.github/actions/spark-jars-cache`; tests per line × lowest/locked; e2e and docker build per line, plus the Dockerfile's `jars-fetch` stage once) runs on PRs and is reused by the release workflow (`workflow_call`). `upstream-canary.yaml` runs weekly (`.github/scripts/upstream_report.py`, which also flags a newer sqlite-jdbc, + tests on uncapped pyiceberg/sqlglot + `dependency-audit.yaml`) and maintains one `upstream-canary` issue. `dependency-audit.yaml` (reusable; pip-audit over `uv export` per Spark line, `--no-dev` and `--all-groups`) is also a `ci.yaml` job inside `ci-ok`: on PRs it audits only when `uv.lock` changed and fails on any advisory; in releases it always audits and fails only on runtime (`--no-dev`) advisories.
- `Dockerfile`: the `dist` and `jars` stages are overridable named contexts (the from-source wheel takes `--build-arg VERSION`, as the context has no `.git`). Without them it builds the wheel from source and fetches the jars, so plain `docker build .` works and local changes do show up in the image. Dependencies are installed from `uv.lock` with hashes (`uv export --extra spark<line>`), not re-resolved; every dependency needs a wheel for the line's image Python on amd64 and arm64 (no compiler in the image). Java is Temurin 17 copied from `eclipse-temurin:17-jre` (`/opt/java/openjdk`, arch-neutral). No apt at all. Mirrors come in only as BuildKit secrets (`pypi_index_url`, `maven_repo_url`); base images as ARGs (`PYTHON_IMAGE`, `JAVA_IMAGE`, `UV_IMAGE`).
- Runtime image: needs no network except the catalog DB and the object store. `SPARK_LOCAL_IP=127.0.0.1`. Arbitrary UIDs work because the entrypoint appends a passwd entry (`/etc/passwd` is group-0 writable, like Spark's own K8S image); without it the JVM login fails.
- `docker-entrypoint.sh` builds the CLI command from env vars (`MODE`, `DDL_FORMAT`, `ALLOW_DROPS`, `ALLOW_FORMAT_UPGRADE`, `MAX_FORMAT_VERSION`, `SCHEMAS_DIR`, `JDBC_URI`, `S3_*`, `DB_*`, `SPARK_CONF`, `EXTRA_ARGS`, `SCHEMAS_GIT_SHA`). Secrets (`DB_USER`, `DB_PASSWORD`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` and their `*_FILE` variants) never go on the command line: the CLI reads them from the environment (`cmd_arg_parse.SECRET_ENV_FALLBACKS`). `EXTRA_ARGS` is split with `read -ra` (no globbing). Arguments passed to `docker run` skip env validation: if the first one starts with `-` they are forwarded to the CLI (`docker run <image> --help`), otherwise they are exec'd as a command (`docker run <image> bash`). Schemas are mounted at `/schemas`.
- `examples/github-actions/deploy-schemas.yaml` is a reference consumer workflow (dry-run, then apply behind an environment gate). Consumer-specific deploy workflows don't belong in this repo.
