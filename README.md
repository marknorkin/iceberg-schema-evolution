# Iceberg Schema Evolution

[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/marknorkin/iceberg-schema-evolution/badge)](https://scorecard.dev/viewer/?uri=github.com/marknorkin/iceberg-schema-evolution)

A declarative schema evolution tool for Apache Iceberg tables. This utility automates the synchronization of a target Iceberg catalog with a set of local schema definitions (SQL or YAML). It is designed for CI/CD pipelines to safely apply schema changes (DDLs) to production data lakes.

## 🚀 Features

* **Declarative Schema Management:** Define your desired state in local files (YAML or SQL).
* **Dry-Run Capability:** Preview changes with a rich visual diff before applying them.
* **Reviewed Plans:** `dry-run --plan-out` saves the plan; `apply --plan` applies it only if it is still exactly what was reviewed, and otherwise changes nothing ([details and limits](#6-apply-exactly-the-reviewed-plan-plan-files)).
* **Destructive Changes First:** The output starts with each drop and what happens to it. `dry-run --report-out` writes the full report in Markdown for a reviewer ([details](#7-write-a-report-for-the-reviewer)).
* **Safety First:** Prevents destructive operations (like `DROP TABLE` or `DROP COLUMN`) unless explicitly allowed.
* **Multi-Catalog Support:** Works with JDBC catalogs (Postgres, SQLite) backed by S3/MinIO.
* **Local Spark Validation:** Uses a local PySpark session to parse and validate the syntax of all SQL/YAML definitions before applying any changes, ensuring errors are caught early.
* **Declarations only:** Schema files may only declare Iceberg databases and tables. Each statement must be a single `CREATE DATABASE`/`CREATE SCHEMA` or `CREATE TABLE` (provider `iceberg` or none). Queries (`AS SELECT`), `LIKE`, `OPTIONS`, `TEMPORARY`, column defaults and function calls other than partition transforms are rejected before Spark runs anything, and so is `${` (Spark variable syntax). YAML values are quoted and escaped, and the generated SQL goes through the same check. Each statement is checked again with Spark's own parser right before it runs, and the local Spark session has variable substitution turned off.
* **Transactional Execution:** Leverages the PyIceberg library to apply schema updates directly to the target catalog using native, ACID-compliant transactions.

## 🛠️ Supported Operations

The tool calculates the difference between your local definitions and the target catalog. Below is the support matrix for specific resources:

### Database (Namespace) Operations

| Feature | Create | Update | Drop | Notes |
| :--- | :---: | :---: | :---: | :--- |
| **Database** | ✅ | — | ✅ | Drops require `--allow-drops` flag. A drop also removes the tables that the plan lists for the database (see Safety below). Names that start with `_schema_evolution` (in any letter case) are reserved for the tool: it never drops these databases, and it rejects them in the schema files. See [Object names](#object-names) for the names that the schema files cannot use. |
| **Properties** | ✅ | ✅ | ✅ | Can add, update, or remove DB properties (incl. `location`, `comment`). `owner` and `exists` are reserved: set by Spark / the catalog, never diffed, rejected in the schema files. The plan can show `exists = true` for a database that loses a property or a table: the JDBC catalog lists a database only while it has a property or a table, so the tool adds `exists` to keep it listed. |

### Table Operations

| Feature | Create | Update | Drop | Notes                                                                                         |
| :--- | :---: | :---: | :---: |:----------------------------------------------------------------------------------------------|
| **Table** | ✅ | — | ✅ | Drops require `--allow-drops` flag.                                                           |
| **Columns** | ✅ | ✅ | ✅ | Supports add, drop (Requires `--allow-drops`), rename, type promotion, & nullability changes. Fields inside `STRUCT`s (also in `ARRAY` elements and `MAP` values) are compared by name and evolved the same way, by path (e.g. `device.browser`). Changing a column's kind (`STRUCT` to `STRING`, `ARRAY` to `MAP`) or a map's key fails. |
| **Partitioning**| ✅ | ✅ | — | Partition specs can be evolved (e.g., changing from `days` to `months`).                      |
| **Properties** | ✅ | ✅ | ✅ | Table properties (e.g., `write.format.default`) can be managed. Engine defaults the local Spark run adds (`write.parquet.compression-codec`) are copied on create but diffed only when declared, so adopting an existing table never changes its codec. `py-io-impl`, `s3.retry-strategy-impl`, `write.py-location-provider.impl`, `s3.endpoint` and `s3.proxy-uri` (in any letter case) are reserved: they can load Python code or redirect storage requests. A property whose name says that it holds a secret, such as `demo.password`, is reserved too. Both rules also apply to databases. The schema files cannot set these properties, the tool never changes them on the target, and the output shows only their number. See [Sensitive properties](docs/security.md#sensitive-properties) for the rule and [Schema files](docs/security.md#schema-files-are-code-like-input) for the alternatives. |
| **Format version** | ✅ | ✅ | — | Diffed **only when declared** (`'format-version'` in `TBLPROPERTIES` / YAML `properties`). Upgrades require `--allow-format-upgrade`; downgrades fail. Max v2 (PyIceberg). |
| **Sort Order** | ❌ | ❌ | — | Not declarable: Spark's `CREATE TABLE` has no sort-order clause, so the YAML `sort_order` key is rejected. |
| **Location** | ❌ | ❌ | — | Table-level `LOCATION` and the reserved `location`/`owner` properties are rejected at load time. Tables are created under their database's location: set `LOCATION` on the database instead. |

## 🛡️ Safety & Data Protection

This tool distinguishes between **cleaning up resources** and **destroying data**:

1.  **Orphaned Resources (Tables/Databases):**
    If a table exists in the Target Catalog but is removed from your local YAML, the tool treats it as an "Orphan."
  * **Without `--allow-drops`:** The tool **Skips** the drop and logs a warning. The run is considered successful (Exit 0).
  * **With `--allow-drops`:** The table is permanently deleted.
  * **Databases:** The dry-run lists the tables of each database to drop. `apply` drops only the listed tables. If a table is added, removed or replaced before the first change, `apply` changes nothing and exits 1. It also refuses the drop if the database holds an object that the tool cannot identify, for example a table whose metadata file is missing. A database that contains a nested namespace is also not dropped.
  * **Known limits:** On PyIceberg 0.12, the tool cannot see a view, so the view stays but the database loses its properties. The tool also cannot detect a table that another job replaces while `apply` runs. Do not drop a database with the tool if it can hold a view, and stop other jobs that write to it first. See [docs/security.md](docs/security.md#responsibilities).

  * <a id="object-names"></a>**Object names:** A JDBC catalog stores a database name as one string, so some names can mean two objects. The tool refuses these names and never guesses:
    * The schema files cannot declare a nested namespace, or a database or a table with a dot in its name. The name of a database or a table cannot be empty. A database name cannot start or end with whitespace. If a file breaks one of these rules, the run exits 1 before Spark starts. In SQL, the only accepted prefix before the database name is `local_iceberg`. Two SQL files cannot declare the same database.
    * If the target catalog contains a database whose name starts or ends with whitespace, `apply --allow-drops` and `dry-run --plan-out --allow-drops` change nothing and exit 1. Without `--allow-drops`, the tool skips that database with a warning. The same rule applies to a database that is not declared, if it contains a nested namespace, if its name contains a backslash, or if the first part of its name is empty.
    * The output and the plan file show an ambiguous part of a name in double quotes, and double each double quote and backslash in it. For example, `na."me.orders"` is the table `me.orders` in the database `na`.

2.  **Destructive Changes (Column Drops):**
    If a column exists in the Target Table but is removed from your local YAML, the tool treats it as a **Schema Violation**.
  * **Without `--allow-drops`:** The tool **Fails immediately** (Exit 1). It refuses to apply the new schema because doing so would **render the data in that column inaccessible** to current queries.
  * **With `--allow-drops`:** The column is removed from the current schema.
    * *Note:* In Iceberg, this is a metadata operation. The physical data remains in historical snapshots until they expire (Garbage Collection), but the column will appear missing or empty in the current version.

3.  **Format Version Upgrades:**
    If the schema files declare a higher `format-version` than the target table has, the plan shows an upgrade.
  * **Without `--allow-format-upgrade`:** The tool **Fails** (Exit 1). An upgrade rewrites no data, but it cannot be undone, and engines that only support the old version can no longer read the table.
  * **With `--allow-format-upgrade`:** The upgrade is committed in the **same transaction** as the table's other changes, applied first so they follow the new version's rules.
  * A declared version **lower** than the target's always fails: Iceberg tables cannot be downgraded. A table whose files don't declare `format-version` is never upgraded.

**Stopping a run:** on SIGTERM (`docker stop`, Kubernetes, `timeout`, a cancelled CI job) the tool prints
`Terminated by SIGTERM.`, stops its local Spark session, removes its private working directory and exits with code
143. Tables already committed keep their changes (see Atomicity below). A SIGTERM that arrives while Spark is starting
takes effect once it has started, about a second later. (On a pip install's first run, the jar download comes before
that and stops at once.) With the `spark.jars.packages` Ivy opt-in and an empty Ivy cache, though, starting includes
downloading the Spark jars. If a short grace period runs out first and the tool is killed (SIGKILL), its working
directory (`$TMPDIR/iceberg-schema-evolution-*`, readable only by you) is left behind and can be deleted.

**Security:** schema files are processed next to the target credentials, so treat them like code. For the trust
boundaries, the read-only and read-write access each mode needs, credential handling and safe CI setup, see
[docs/security.md](docs/security.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

**Atomicity:** all changes to one table (schema, properties, partitioning, format version) are committed as one new metadata file with a compare-and-swap on the catalog pointer: all of them or none, and a concurrent commit makes the run fail instead of overwriting it. A run is **not** atomic across tables (the JDBC catalog has no multi-table transaction): if a later table fails, earlier tables keep their changes. The run then lists what was applied, what failed and what was not attempted, and exits 1; fix the cause and run again, and the new plan holds only what is still missing.

## 📥 Installation

The tool is published in two forms built from the **same wheel**. Each release supports every Spark line Apache
Iceberg maintains (today **3.5, 4.0, 4.1**; 4.1 is the default). Pick the line your platform runs, so your DDL is
validated by the same Spark version:

```bash
# Docker image: Python, Temurin 17 and the Spark jars inside; no network access needed at runtime
docker pull ghcr.io/OWNER/REPO:X.Y.Z-spark3.5     # or -spark4.0, -spark4.1; plain X.Y.Z = the default line

# Python package (needs Java 17 on the machine; Temurin recommended), in its own environment
uv tool install "iceberg-schema-evolution[spark35]==X.Y.Z"        # or pipx install ...
# ...or into an environment that already has pyspark: pip keeps it and picks a compatible release
pip install iceberg-schema-evolution -c platform-constraints.txt

iceberg-schema-evolution --version   # the installed Python/PySpark/PyIceberg stack and whether it is supported
```

On first use, the pip install downloads two pinned Spark jars from Maven Central (the Iceberg runtime for the
installed pyspark's line and SQLite JDBC), checks their SHA-256 and keeps them in
`~/.cache/iceberg-schema-evolution/jars/` (or under `$XDG_CACHE_HOME`); every later run checks them again and needs no
network for them. The Docker image already contains them. For offline setups and mirrors, see
[Corporate & air-gapped networks](#-corporate--air-gapped-networks).

**Which version should I use?** Image tags, pip extras, the support matrix of each release, table format
compatibility (`--max-format-version`) and how new Python/Spark/PyIceberg versions are added:
[docs/versioning.md](docs/versioning.md).

## 💻 Development Setup

### Prerequisites

* **Python:** 3.11 (`.python-version`); CI also tests up to 3.14 (see [docs/versioning.md](docs/versioning.md))
* **Java:** 17. [SDKMAN!](https://sdkman.io) users: `sdk env install` uses the Temurin build pinned in `.sdkmanrc`.
* **Docker:** required for E2E tests and for building the image.
* **Package manager:** [uv](https://github.com/astral-sh/uv)

### Environment Setup

1.  **Clone the repository:**
    ```bash
    git clone <your-repo-url>
    cd iceberg-schema-evolution
    ```

2.  **Install dependencies:**
    ```bash
    uv sync --all-groups                  # app + test + dev tools, default Spark line
    uv sync --all-groups --extra spark35  # the same on another Spark line (spark35, spark40, spark41)
    ```

3.  **Verify installation:**
    ```bash
    uv run iceberg-schema-evolution --help
    ```

## 🧪 Running Tests

This project uses `pytest` and `taskipy` to manage test suites. We distinguish between fast Unit/Integration tests and slow End-to-End (E2E) tests.

### 1. Fast Tests (Unit & Integration)
Runs all tests *except* those marked as E2E. These run in parallel (`-n2`) and enforce high code coverage (91%).

```bash
uv run task test
```

### 2. End-to-End Tests (E2E)
Runs strictly the E2E scenarios. These spin up real Docker containers (Postgres, and Adobe S3Mock as the S3-compatible object store). They run **sequentially** (`-n0`) to prevent resource contention.

```bash
# Ensure Docker is running first!
uv run task e2e
```

### 3. All Tests
Run the entire suite.

```bash
uv run pytest
```

## ⚙️ Usage

The tool operates in two modes: `dry-run` (default) and `apply`.

### Basic Command Structure

```bash
iceberg-schema-evolution \
  --schemas-dir <PATH> \
  --target-catalog-name <NAME> \
  --mode <dry-run|apply> \
  [CATALOG_TYPE] [CATALOG_ARGS...]
```

### Examples

#### 1. Dry Run (Preview Changes)
Preview changes for a JDBC catalog backed by Postgres and MinIO. Pass credentials through the environment, not as
flags: command-line arguments are visible to every process on the host (`ps`) and end up in shell history.

```bash
export DB_USER=admin
export DB_PASSWORD_FILE=/run/secrets/db_password       # or DB_PASSWORD=...
export S3_ACCESS_KEY_FILE=/run/secrets/s3_access_key   # or S3_ACCESS_KEY=...
export S3_SECRET_KEY_FILE=/run/secrets/s3_secret_key   # or S3_SECRET_KEY=...

iceberg-schema-evolution \
  --schemas-dir ./my_schemas \
  --target-catalog-name prod_catalog \
  --mode dry-run \
  jdbc \
  --uri postgresql+psycopg2://localhost:5432/iceberg_db \
  --warehouse s3://my-datalake/warehouse \
  --s3-endpoint http://minio:9000
```

Credentials:

| Setting | Environment variable | Notes |
|---|---|---|
| Catalog DB user / password | `DB_USER`, `DB_PASSWORD` | Merged into `--uri`, which should hold no credentials itself (a URI with different ones is rejected). Unset: the URI is used as is, so `PGPASSWORD` and `~/.pgpass` also work. |
| S3 keys | `S3_ACCESS_KEY`, `S3_SECRET_KEY` (`MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY` still work) | Leave both unset to use the default AWS credential chain (env, shared config, instance profile, IRSA / web identity). |

Every variable also has a `*_FILE` variant holding the path of a file with the value (Docker / Kubernetes secret
files; one trailing newline is stripped). Setting both `NAME` and `NAME_FILE` is an error. The `--db-user`,
`--db-password`, `--s3-access-key` and `--s3-secret-key` flags still exist and take precedence, but avoid them for
secrets.

#### 2. Apply Changes
Execute the changes against the target.

```bash
iceberg-schema-evolution \
  --schemas-dir ./my_schemas \
  --mode apply \
  ... (same args as above)
```

#### 3. Allow Drops
By default, the tool **skips** dropping databases and tables found in the target but missing locally, and it fails if a
column is missing locally. To force removal (first read the limits for databases
in Safety above):

```bash
iceberg-schema-evolution ... --mode apply --allow-drops jdbc ...
```

**Caution:** this command drops the objects without a review. The tool does not require a saved plan for a drop yet. A
later release will. Until then, use a plan file, as in example 6 and in the example workflow.

#### 4. Allow Format Upgrades
To let a declared `'format-version'` upgrade existing tables (irreversible; see Safety above):

```bash
iceberg-schema-evolution ... --mode apply --allow-format-upgrade jdbc ...
```

In Docker: `-e ALLOW_FORMAT_UPGRADE=true`.

#### 5. Cap the Table Format Version
If some engines reading the target only support older table formats, state the highest version they read. Planning
fails if a table would be created or upgraded above it:

```bash
iceberg-schema-evolution ... --max-format-version 1 jdbc ...
```

In Docker: `-e MAX_FORMAT_VERSION=1`.

#### 6. Apply Exactly the Reviewed Plan (Plan Files)
Without a plan file, `apply` plans again when it runs, so what it does can differ from the dry-run someone reviewed
(the target or the files may have changed in between). Save the plan with the dry-run, and give it to the apply:

```bash
iceberg-schema-evolution ... --mode dry-run --plan-out plan.json jdbc ...   # review the output
iceberg-schema-evolution ... --mode apply   --plan     plan.json jdbc ...   # same schema files, target and flags
```

`apply --plan` still recomputes the plan, and it applies the recomputed plan only if it equals the saved one. A plan
file is a guard, not a script: the tool never executes anything from it. Before any change, apply refuses and
changes **nothing** if the schema files or the target's databases and tables changed since the dry-run (`Saved plan is
stale`; with `--allow-drops`, this includes the tables inside a database to drop), if the plan was made for another
target catalog (catalog name, URI, warehouse, S3 endpoint or region) or with other flags (`--ddl-format`,
`--allow-drops`, `--allow-format-upgrade`, `--max-format-version`), or if another tool version wrote it (no migration;
run the dry-run again). After that check each table is
committed in its own transaction, whose commit fails if that table's schema or partition spec changed in the
meantime. The plan does not record every change. For example, for a single table to drop, it does not hold the
table UUID. So `apply` can drop a new table with the same name and the same metadata
([Known limits](docs/security.md#responsibilities)).

The file is plain JSON with sorted keys and a `sha256:` digest of its content. Two dry-runs of the same state write
the same bytes. It holds no credentials (the catalog URI keeps only scheme, host, port and path; DB users, keys and
`--spark-conf` are left out), so it can be stored as a CI artifact and shown to reviewers. It does hold your table
and column names and property values, except for [sensitive properties](docs/security.md#sensitive-properties). In Docker: `-e PLAN_OUT=/plan/plan.json` for the dry-run, `-e
PLAN=/plan/plan.json` for the apply, with a directory mounted at `/plan`.

#### 7. Write a Report for the Reviewer
`--report-out` writes the full report of a dry-run as a Markdown file. It shows the same facts as the terminal:

```bash
iceberg-schema-evolution ... --mode dry-run --plan-out plan.json --report-out report.md jdbc ...
```

If the plan holds a destructive change, the output starts with it:

```text
DESTRUCTIVE CHANGES: 3 (0 permitted, 2 skipped, 1 violation)
Catalog: prod (jdbc)
Target: postgresql+psycopg2://db.internal:5432/warehouse
Warehouse: s3://my-datalake/warehouse
Schemas commit: 4f2c9e1
Plan digest: sha256:9b1d...

NOT APPLIED: DROPS OF NAMESPACES, TABLES AND COLUMNS (--allow-drops is not set)
  archive  DROP NAMESPACE  no tables and no views are visible; skipped
  sales  namespace
    old_orders  DROP TABLE  rows: 1,204,332, last snapshot: 2026-03-02; skipped
    orders  table
      legacy_code  DROP COLUMN  string; violation: apply fails
```

The number counts each namespace, table and column to drop. Each one has one of these states:

| State | Meaning |
|---|---|
| permitted | `--allow-drops` is set, so `apply` can drop it. It does not mean that a person approved the drop. |
| skipped | A table or a database without `--allow-drops`. `apply` leaves it in place. |
| violation | A column without `--allow-drops`. `apply` fails. |
| blocked | `--allow-drops` is set, but the tool cannot drop the database safely. `apply` fails, and the report shows the reason. |

* Two more groups show the changes that can break readers or writers, and the settings that `apply` removes. The number
  does not count them.
* The full details of each create and update follow. The report is never shortened, so it can be large.
* The row count and the snapshot date are only in the report. New data in a table does not make a saved plan stale.
* The "Schemas commit" comes from the environment variable `SCHEMAS_GIT_SHA`.
* If a dry-run fails, it does not replace an earlier plan file or report. Do not use the earlier files for an approval.

In Docker: `-e REPORT_OUT=/plan/report.md`.

#### 8. Upgrade to the Release with the Report
The release that adds `--report-out` has three changes that can stop a pipeline. Before you upgrade:

1. Search your schema files for [sensitive properties](docs/security.md#sensitive-properties), on tables and on databases.
2. Move each secret to a secret store, and remove the property from the file. If the value is not a secret, use another
   name for the property.
3. Remove `py-io-impl`, `s3.retry-strategy-impl`, `write.py-location-provider.impl`, `s3.endpoint` and `s3.proxy-uri`
   from the database definitions. They have no effect there. (Table definitions could not hold them before.)

After you upgrade:

1. Run a new dry-run for each saved plan. The tool refuses a plan file from an earlier version.
2. If a script reads the terminal output, update it. The text for drops is different: `DROP DETECTED` is gone. Read the
   plan file instead if you can.

What changes for existing catalogs: the tool no longer manages a sensitive property on the target. It keeps the property,
also if you remove it from the schema files. To change or remove it, use another tool.

### Docker

The image builds the same command from environment variables (see `docker-entrypoint.sh` for the full list):

```bash
docker run --rm -t \
  -v "$(pwd)/my_schemas:/schemas:ro" \
  -e MODE=dry-run \
  -e TARGET_CATALOG_NAME=prod_catalog \
  -e JDBC_URI=postgresql+psycopg2://db.example.com:5432/iceberg_db \
  -e WAREHOUSE=s3://my-datalake/warehouse \
  -e S3_ENDPOINT=https://s3.example.com \
  -e DB_USER -e DB_PASSWORD -e S3_ACCESS_KEY -e S3_SECRET_KEY \
  ghcr.io/OWNER/REPO:X.Y.Z
```

`-e NAME` without a value copies the variable from your shell, so the secret stays off the `docker run` command line.
The entrypoint passes secrets to the CLI through the environment only. With Docker or Kubernetes secrets, mount them
as files and set `DB_PASSWORD_FILE=/run/secrets/...` (and so on) instead. To use the default AWS credential chain
instead of static S3 keys, forward it into the container: e.g. `-e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY
-e AWS_SESSION_TOKEN -e AWS_REGION` after `aws-actions/configure-aws-credentials`, or mount a web-identity token
and forward `-e AWS_ROLE_ARN -e AWS_WEB_IDENTITY_TOKEN_FILE` (set to the token's path inside the container).

Arguments that start with `-` go straight to the CLI (`docker run <image> --help`). `EXTRA_ARGS` is split on
whitespace (no quoting, no globbing); don't put secrets in it.

## 📦 CI/CD Integration

* **Deploying schemas from your own repository:** see
  [`examples/github-actions/deploy-schemas.yaml`](examples/github-actions/deploy-schemas.yaml). A dry-run job
  saves the plan and publishes the full report as artifacts, and its job summary links to the report. An apply job runs
  behind a GitHub Environment approval gate. It stops if the plan artifact is not the reviewed one, and it applies the
  plan only if it is still current (plan files, above).
* **Other CI systems** (GitLab CI, Jenkins, Argo, K8S Jobs): run the Docker image with the environment
  variables above. It needs no Java, Maven or PyPI access at runtime.

## 🏢 Corporate & air-gapped networks

Every external dependency can be redirected to a mirror or removed:

| What | Default | Mirror / offline option |
|---|---|---|
| HTTP(S) proxy | none | `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` are used for the jar download on a pip install's first run, and passed through to Spark's JVM |
| Spark jars (pip install) | Maven Central, at first run, SHA-256-verified into `~/.cache/iceberg-schema-evolution/jars/` | `export MAVEN_REPO_URL=https://nexus.example.com/maven` (a login can go in the URL: `https://user:token@host/path`) |
| Spark jars, fully offline | | `python -m iceberg_schema_evolution.jars fetch --dest ./jars [--spark-line 3.5] [--repo URL]` on a connected host (or download `spark-jars-<tag>-spark<line>.tar.gz` from the GitHub Release), copy it over, then `export SCHEMA_EVOLUTION_JARS_DIR=./jars`. The jars depend on the Spark line: fetch again after switching pyspark lines |
| Python packages | PyPI | the usual `PIP_INDEX_URL` / `UV_DEFAULT_INDEX` |
| Docker image | `ghcr.io` | mirror it into your registry, or build your own (next section) |
| Custom CA | system trust store | Python (including the jar download): `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`; JVM: import into the Java truststore |

The jars are pinned by version and SHA-256 per Spark line (`SPARK_LINES`) in
[`catalogs/local/config.py`](src/iceberg_schema_evolution/catalogs/local/config.py). The fetch helper
checks each download against its SHA-256, and a pip install checks its cached jars again on every run. A 404 is retried
twice with a random query parameter that gets past a CDN's cached answer (Maven Central's CDN has answered 404 for a
jar that exists); other client errors are not retried. With
`SCHEMA_EVOLUTION_JARS_DIR`, a missing jar fails fast with a clear error, but the hashes are not checked again at run
time, so keep that directory writable only by you. Resolving the jars through Spark's Ivy instead is an explicit
opt-in that checks no hash: `--spark-conf spark.jars.packages=$(python -m iceberg_schema_evolution.jars packages)`
(the value must include those two jars), plus `spark.jars.repositories` or `spark.jars.ivySettings` for a mirror.
Upgrading from a release that used Ivy by default: replace a `spark.jars.repositories` mirror with `MAVEN_REPO_URL`
(the run fails at once with a message if you don't); see
[docs/security.md](docs/security.md#spark-jars-maven--ivy).
`python -m iceberg_schema_evolution.jars list` prints them in `SHA256SUMS` format.

### Building your own image

```bash
docker build -t schema-evolution:local .            # from source, default Spark line: needs PyPI, Maven Central, deb.debian.org
docker build --build-arg SPARK_LINE=3.5 --build-arg PYTHON_IMAGE=python:3.11-slim-trixie -t schema-evolution:spark3.5 .
```

Mirrors are passed as BuildKit **secrets**, so URLs and credentials never land in a layer or in the image history.
Base images can be pointed at your registry:

```bash
docker build \
  --secret id=pypi_index_url,src=./pypi_index_url \
  --secret id=maven_repo_url,src=./maven_repo_url \
  --build-arg PYTHON_IMAGE=registry.example.com/python:3.11-slim-trixie \
  --build-arg JAVA_IMAGE=registry.example.com/eclipse-temurin:17-jre \
  --build-arg UV_IMAGE=registry.example.com/astral-sh/uv:0.13.10 \
  -t schema-evolution:local .
```

The build also runs `apt-get upgrade` to pick up Debian security fixes newer than the base image. It uses the base
image's own apt sources, so a `PYTHON_IMAGE` from your registry whose sources name your Debian mirror needs no
access to deb.debian.org.

To use a published wheel or jars your security team has vetted instead of building them, pass them as named contexts:

```bash
pip download iceberg-schema-evolution==X.Y.Z --no-deps -d ./dist
docker buildx build --build-context dist=./dist --build-context jars=./approved-jars \
  --build-arg SPARK_LINE=3.5 -t schema-evolution:X.Y.Z-spark3.5 .
```

### Container user

Use the default user of the image, UID 1000, if you can. The directory for a plan file or a report must then be writable by UID 1000,
or by a group that you add with `--group-add`.
With `readOnlyRootFilesystem`, use UID 1000 and mount a writable `emptyDir` at `/tmp`.

Spark needs an entry in `/etc/passwd` for the UID of the container. For another UID, the entrypoint adds the entry, but
only group 0 can write that file.

**Caution:** a process with group 0 can also add a root user to `/etc/passwd` and use `su` to become root in the
container. Block privilege escalation when you add group 0:

* Docker: `docker run --user "$(id -u):$(id -g)" --group-add 0 --security-opt no-new-privileges ...`
* Kubernetes: set `supplementalGroups: [0]` for the pod and `allowPrivilegeEscalation: false` for the container.
* OpenShift: arbitrary UIDs already have group 0 as their primary group. Set `allowPrivilegeEscalation: false`.

To use another UID without group 0, mount a read-only passwd file that has an entry for the UID:
`-v "$PWD/passwd:/etc/passwd:ro"`.

## 📁 Project Structure

* `src/`: Application source code.
* `testsrc/`: Test suite (mirrors source structure).
* `pyproject.toml`: Build configuration, dependencies, pytest settings and task scripts.

## 🤝 Contributing

See [CONTRIBUTING.md](https://github.com/marknorkin/iceberg-schema-evolution/blob/main/CONTRIBUTING.md) for development checks, commit conventions and project rules.

## 🚀 Releases

Releases are automated with [python-semantic-release](https://python-semantic-release.readthedocs.io) and conventional
commits on `main` (prereleases from `alpha/*` and `beta/*` branches):

| Commit message contains | Bump |
|---|---|
| `feat:` | minor |
| `fix:` | patch |
| `BREAKING CHANGE` | major (minor while on 0.x) |
| anything else | no release |

Dependency changes follow the same rules; [docs/versioning.md](docs/versioning.md) says which bump each one is.

[`release.yaml`](.github/workflows/release.yaml) builds the wheel once. It publishes that wheel to PyPI (Trusted Publishing,
with no stored tokens) and bakes it into one multi-arch image per Spark line on GHCR, each with its SHA-256-verified
Spark jars. It attaches a jars bundle per line, `compatibility.json` and `SHA256SUMS` to the GitHub Release, and adds a
compatibility table to the release notes.

## 🔒 Security

Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md). The security model is in
[docs/security.md](docs/security.md).
Release files and images carry signed build provenance, and the PyPI files PEP 740 attestations:
[how to verify them](docs/security.md#verifying-a-release).

## 📄 License

[Apache License 2.0](LICENSE)
