# Security model

This page explains what the tool trusts, what it protects against, and how to run it with the least access. It
describes the current release, except where the text says "planned". To report a vulnerability, see
[SECURITY.md](../SECURITY.md).

## How a run works

A run reads the schema files, builds the desired state in a local, throwaway Spark session (an embedded SQLite catalog
and a local warehouse), and reads the current state of the target catalog through PyIceberg. It then diffs the two.
`dry-run` prints the plan. `apply` commits it to the target through PyIceberg transactions. No SQL is ever sent to the
target, and Spark never connects to it. See [architecture.md](architecture.md) for the pipeline.

## Responsibilities

The tool compares schemas and applies approved changes. It is not a security control for the catalog, for PyIceberg or
for the CI system.

| Owner | Responsible for |
|---|---|
| This tool | A correct schema diff and plan. No drops without `--allow-drops`. `apply --plan` refuses a saved plan that no longer matches. None of its own credentials in logs, plan files or reports. Names and property values from the schema files and the target do appear there, except for [sensitive properties](#sensitive-properties). The tool finds these by their name, so do not store a secret in a table or namespace property. |
| The team that runs the tool | The choice of a catalog that it trusts. Permissions on the catalog and the tables. The approval of each saved plan: the tool cannot know who read it. Secrets, CI and network. PyIceberg upgrades. |
| PyIceberg and the catalog | The catalog protocol and login. Safe class loading. Storage credentials. The security of the catalog server. |

**Dropped namespaces.** The `dry-run` output lists the tables of each namespace to drop. With `--allow-drops`, the
saved plan also holds the exact name and the UUID of each table. Iceberg writes the UUID when it creates the table. Before
the first write, `apply` reads the tables again. If a table was added, removed or created again under the same name,
`apply` changes nothing and exits 1. Then `apply` drops only the listed tables. If another table appears during the
drop, that table and the namespace stay, and the run fails.

With `--allow-drops`, the tool refuses the drop if the namespace holds an object that it cannot identify. This is an
object that it cannot read as a table, or a table without a stored UUID. Format v1 does not require a UUID. A plain
`dry-run` shows the problem. `dry-run --plan-out` and `apply` exit 1, save no plan and change nothing.

The same refusal applies in four more cases, because PyIceberg would fail, change another object or delete too much:

- **A nested namespace.** PyIceberg drops the parent `legacy` while `legacy.sub` exists, and deletes the properties of
  `legacy`. The tool lists the nested namespaces while it plans, and again before the first write.
- **Whitespace at the start or the end of a namespace name.** PyIceberg removes it on a JDBC catalog. A drop of `"na "`
  would then delete the properties of `na`. The tool never gives PyIceberg such a name.
- **A backslash in a namespace name.** On Postgres, PyIceberg cannot list the nested namespaces of such a namespace. The
  tool refuses the drop on every database, also if there is no nested namespace.
- **An empty first part of a namespace name,** such as `.x`. PyIceberg cannot look it up.

If the catalog lists a table with a name outside the requested namespace, every run stops before the first write.

**Known limits.**

- **Hidden views.** On PyIceberg 0.12, the tool cannot see a view in a JDBC catalog. The view stays in the catalog, but
  the namespace loses its properties. On 0.10 and 0.11, PyIceberg lists the view as a table that it cannot read, so the
  tool refuses the drop. Do not drop a namespace with the tool if it can hold a view.
- **Concurrent replacement.** The catalog drops a table by its name. If another job replaces a listed table after the
  check before the first write, `apply` drops the new table. Stop the other jobs that write to the namespace first.
- **Single tables.** For a table that is dropped from a declared namespace, the saved plan holds its schema and
  properties, but not its UUID. So `apply --plan` does not detect a new table with the same name and the same metadata.
- **Nested namespaces.** The check for nested namespaces and the drop are separate calls. If another job creates
  `legacy.sub` after the check before the first write, `apply` can still delete the properties of `legacy`.

The tool uses only the public PyIceberg API. It does not work around a PyIceberg security defect with private methods,
because any PyIceberg release can change them. When PyIceberg releases a fix, upgrade to that release. An upgrade can
reduce a risk without removing it. [Accepted risks](#accepted-risks) lists the defects that are known today and what
stays after the fixes.

## Trust boundaries

| Input | Who controls it | How the tool treats it |
|---|---|---|
| Schema files (`--schemas-dir`) | whoever can change the repository that holds them | Code-like input: restricted and checked, but review it like code (below) |
| CLI arguments and environment | the operator / the CI job definition | Trusted |
| Target catalog (DB and object store) | the platform team | Trusted, also for the code that PyIceberg loads ([Accepted risks](#accepted-risks)); its names and values are shown as data |
| Spark jars | Maven Central or your mirror | sha256 verified on download, and on every run from the pip install's cache; not on the Ivy opt-in (below) |
| Local working directory | the OS user running the tool | Private to that user, removed after the run |
| Plan file (`--plan`) | whoever can write the file or the CI artifact | Untrusted: compared with the recomputed plan, never executed (below) |

### Schema files are code-like input

The schema files decide what gets created, changed and dropped in the target, and a local Spark JVM processes them on
the machine that holds the target credentials. Treat a change to them like a code change: review it before it reaches
a job with credentials.

The tool narrows what a schema file can do:

- **Declarations only.** Each SQL file holds exactly one `CREATE DATABASE`/`CREATE SCHEMA` or `CREATE TABLE`
  statement, with provider `iceberg` or none. Queries (`AS SELECT`), `LIKE`, `OPTIONS`, `TEMPORARY`, column defaults,
  function calls other than partition transforms, and `${` (Spark variable syntax) are rejected before Spark runs
  anything.
- **YAML is data.** It is parsed with `yaml.safe_load` and validated against a JSON Schema. Values are quoted and
  escaped when the SQL is generated, and the generated SQL goes through the same checks as a SQL file.
- **Second check in Spark.** Right before each statement runs, Spark's own parser checks it against an allow-list of
  what a declaration may contain, and anything it doesn't recognize is rejected. Variable substitution is off in the
  local session, and `--spark-conf` cannot turn it back on.
- **Reserved properties.** Properties the catalog or the run owns (such as `location` and `owner`) are rejected in
  the schema files.
- **Refused table properties.** Some table properties make PyIceberg import a Python class, or send storage requests
  to another host. These requests can contain a session token. The schema files cannot set these properties, in any
  letter case. The tool exits with code 1 before it reads the target. Use the alternative:

  | Property | Alternative |
  |---|---|
  | `py-io-impl`, `s3.retry-strategy-impl` | Set it for the target catalog in the PyIceberg configuration file, `.pyiceberg.yaml` |
  | `write.py-location-provider.impl` | Set it on the table with another tool |
  | `s3.endpoint` | Use `--s3-endpoint` (`S3_ENDPOINT` in Docker) |
  | `s3.proxy-uri` | Set it for the target catalog in `.pyiceberg.yaml`, or route the traffic at the network level. PyArrow ignores `HTTP_PROXY` and `HTTPS_PROXY` for storage requests |

  For the properties that you set in `.pyiceberg.yaml`:

  - PyIceberg looks for the file in the directory in `PYICEBERG_HOME`, then in the home directory, then in the current
    directory.
  - In Docker, mount the file and set `PYICEBERG_HOME` to its directory. This works for each UID that can read the
    file. With a UID other than the default one, PyIceberg can ignore a file in `/home/app` without a message.
  - Put the properties under `catalog:`, in the entry with the name from `--target-catalog-name`
    (`TARGET_CATALOG_NAME` in Docker).
  - Python must be able to import the class, for example through `PYTHONPATH`.

  If the target table already has one of these properties, PyIceberg still reads it
  ([Accepted risks](#accepted-risks)). The tool handles it as a [sensitive property](#sensitive-properties), because a
  proxy URL can contain a password. The schema files cannot set these properties on a database either. PyIceberg does not
  read them there, so there is no alternative to set.
- **Reserved database names.** Names that start with `_schema_evolution`, in any letter case, are reserved for the
  tool. A database or table file that uses one is rejected before Spark starts. This includes a longer SQL name
  such as `_schema_evolution.db.t`.
- **Ambiguous names.** A schema file cannot declare a nested namespace, or a database or a table with a dot in its name.
  The name of a database or a table cannot be empty. A database name cannot start or end with whitespace. The tool
  rejects such a file before Spark starts, and the error names the file.
  sqlglot and Spark can also read one name differently: sqlglot 28.5 reads two backslashes in a quoted name as one. The
  tool compares both readings before it runs a statement locally, and stops if they differ.
- **Target credentials kept out of the JVM's environment.** The tool's own credential variables are removed from the
  process environment once the arguments are parsed. `AWS_*` and `PG*` variables are hidden while the Spark JVM
  starts, so it never sees them. (They are restored afterwards for PyArrow and libpq, which run in the Python
  process.) Every other environment variable is inherited by the JVM, so don't run the tool with unrelated secrets in
  its environment (CI tokens, other cloud credentials). The Docker image sees only the variables passed with `-e`.
- **Local only.** The Spark driver binds to `127.0.0.1`, and the web UI is off unless you turn it on with
  `--spark-conf spark.ui.enabled=true`.

These checks are defense in depth, not a sandbox. The Spark JVM runs as the same OS user as the Python process that
holds the target credentials. Review the schema files anyway.

The approval gates still apply whatever the files say: table and database drops are skipped and column drops fail
without `--allow-drops`, format-version upgrades fail without `--allow-format-upgrade`, downgrades always fail, and
`information_schema` is never dropped. Databases whose names start with `_schema_evolution` are never planned or
dropped, also with `--allow-drops`. This is a rule of the tool, not of the catalog: anyone with write access to the
catalog can still change or drop them.

- **Errors do not quote the file.** If a file cannot be read, the error names the file, the kind of problem and, if it is
  known, the line and the column. It does not show the statement or a value, because these can hold a secret.

### Sensitive properties

A property of a table or a namespace is sensitive in two cases:

- **Its name says that it holds a secret.** The tool splits the name into words at `.`, `-` and `_`, and ignores letter
  case. One of the words is `password`, `passwd`, `secret`, `token`, `credential`, `credentials` or `apikey`. Or two words
  next to each other are `api key`, `access key` or `private key`. For example, `demo.password` and `s3.secret-access-key`
  are sensitive. `tokenizer.version` and `partition-key` are not.
- **It is one of the five refused properties** in [Schema files](#schema-files-are-code-like-input), such as
  `s3.proxy-uri`.

| Where | What the tool does |
|---|---|
| Schema files | It refuses the file before Spark starts. The error names the object and the property, not the value. |
| Update of a table or a namespace | It keeps the property on the target. The output shows only "N sensitive properties preserved (not shown)". A change to one of them does not make a saved plan stale. |
| Drop | The property goes with the object. The output shows only "N sensitive properties omitted from this report". |
| Create | See the limit below. |

Neither the name nor the value is in the plan file, the report or the logs. The tool also does not store a hash of them.
If PyIceberg, Spark or another library quotes a value that the tool has read, the tool replaces it in logs, warnings,
errors and tracebacks. Other messages of these libraries stay as they are.

**Limits.**

- **A new table can get a value that nobody reviewed.** The operator can set a sensitive property for all new tables, for
  example with `--spark-conf spark.sql.catalog.local_iceberg.table-default.s3.proxy-uri=...`. `apply` then sets it on each
  table that it creates. The plan file holds only the number of these properties. So the plan becomes stale if one is
  added or removed after the review. It does not become stale if only a name or a value changes. For example, if the
  dry-run job and the apply job set different proxy hosts, the new table gets the host of the apply job. Use the same
  settings in both jobs. The output of a create says this.
- **Spark configuration is visible on the computer.** Spark gets the values of `--spark-conf` as arguments of its Java
  process, so other processes can read them (`ps`). Spark can also write its configuration to its own logs, for example if
  you raise its log level. Do not put a secret in `--spark-conf`.
- **The tool cannot find each secret.** It does not find a secret in a property with an ordinary name, in a comment or in
  the name of an object. It cannot remove a value from text that a class of your own prints. It does not remove a value of
  fewer than four characters, or a word such as `true`, from the messages of a library.

### CLI arguments and environment

Arguments and environment variables are trusted. This includes `--spark-conf` / `SPARK_CONF` (which can change any
local Spark setting, including where jars come from) and `EXTRA_ARGS`. Set them in the job definition. Never take them
from pull request content, issue text or any other input an outsider controls.

### Target catalog

The tool trusts the target to report its own state correctly. Names and values read from the target or the schema
files are printed as data: Rich markup, emoji codes and control characters are shown literally, so a crafted name
can't restyle the plan or forge lines in it.

This trust has a consequence. PyIceberg also reads settings from the target, and some settings name Python classes. See
[Accepted risks](#accepted-risks).

### Spark jars (Maven / Ivy)

The local Spark session needs two jars: the Iceberg Spark runtime for the installed pyspark's line, and SQLite JDBC.
They run inside the local JVM. Their versions and sha256 hashes are pinned in `SPARK_LINES`
([`catalogs/local/config.py`](../src/iceberg_schema_evolution/catalogs/local/config.py)). Whether the hash is checked
depends on how the jars arrive:

| Mode | Where the jars come from | sha256 checked |
|---|---|---|
| Docker image | fetched with `python -m iceberg_schema_evolution.jars fetch` when the image is built | yes, at build time |
| pip / uv install (default) | downloaded on first use from Maven Central, or `MAVEN_REPO_URL` (a mirror), into a per-user cache: `$XDG_CACHE_HOME/iceberg-schema-evolution/jars/<line>` (default `~/.cache/...`) | **yes**: each download before it enters the cache, and every cached jar again at the start of every run |
| `SCHEMA_EVOLUTION_JARS_DIR` | a directory you filled with `jars fetch` or the release's `spark-jars-*.tar.gz` | by `jars fetch` only; check a release tarball yourself (below). At run time the tool only checks that the expected files are present |
| Ivy opt-in: `--spark-conf spark.jars.packages=...` | Spark's Ivy resolution from Maven Central or the repository set with `--spark-conf spark.jars.repositories` / `spark.jars.ivySettings` | **no** |

**The pip default.** The tool downloads the jars itself (Python's `urllib`, which honors `HTTP(S)_PROXY`/`NO_PROXY`
and `SSL_CERT_FILE`), checks each one against the pinned sha256 and only then renames it into the cache, so a partial
or wrong download never lands there. Each cache directory, from `iceberg-schema-evolution/` down, must be a real
directory (not a symlink) owned by the user running the tool, and is set to mode 0700. A jar that is a symlink, or
whose hash no longer matches, is downloaded again. Concurrent runs take a lock in the cache directory, so a cold
cache is downloaded once. After the first run, the tool works offline. Offline before the first run, it fails before
starting Spark, after one retry when the repository can't be reached at all (a few seconds; rate limiting and server
errors get the full retry budget), and says how to fill a directory on a connected host instead (next paragraph).
The mirror URL may embed a login (`https://user:token@host/path`); it is never printed, and the local Spark JVM is
started without `MAVEN_REPO_URL` in its environment. Ivy's repository settings (`spark.jars.repositories`,
`spark.jars.ivySettings`) don't apply to this download: passing one without the Ivy opt-in below fails at once, so a
mirror setup from an earlier release can't silently send requests to Maven Central. The hash is checked when the
run starts, and Spark reads the jars a moment later. In between, only the user running the tool (or root) can change
the cache directory: that is the same trust as for the tool's own installation.

**`SCHEMA_EVOLUTION_JARS_DIR`.** `jars fetch --dest DIR` checks every hash as it downloads. If you use the release's
`spark-jars-*.tar.gz` instead, nothing checks it for you. Check the unpacked jars against the hashes pinned in the
installed package: inside the jars directory, run `python -m iceberg_schema_evolution.jars list --spark-line X.Y |
sha256sum -c` (without `--spark-line`, `jars list` prints every line's jars, and the check fails on the ones a
single-line directory doesn't hold; on macOS, use `shasum -a 256 -c`). You can also check the tarball before unpacking it with
`sha256sum --ignore-missing -c SHA256SUMS` from the release, after checking the provenance of the tarball and
`SHA256SUMS` ([Verifying a release](#verifying-a-release)). Keep the jars directory writable only by you, because the
hashes are not checked again at run time. In the image, the jars directory belongs to root and the
tool runs as an unprivileged user.

**The Ivy opt-in is unverified.** Setting `spark.jars.packages` with `--spark-conf` hands jar resolution to Spark's
Ivy, as earlier releases did by default. The tool then downloads nothing and loads nothing of its own: Spark loads
whatever those coordinates resolve to, from whichever repository Ivy is configured with, through the user's Ivy
cache (`~/.ivy2`), and no hash is checked. The jars run inside the local JVM, next to the schema files and the
desired state. Use it only for a repository and an Ivy cache you trust as much as the tool itself, for example when
an `ivysettings.xml` is the only way to reach your mirror. The value replaces the tool's own jars, so it must name the
Iceberg Spark runtime of the installed line and SQLite JDBC (any version; the run fails at once otherwise).
`python -m iceberg_schema_evolution.jars packages` prints the pinned coordinates for the installed pyspark's line;
add other packages after a comma:
`--spark-conf spark.jars.packages=$(python -m iceberg_schema_evolution.jars packages)`.

When you build your own image with `--build-context jars=...`, the jars you supply are used as they are. Verify them
first: inside the directory, run `python -m iceberg_schema_evolution.jars list --spark-line X.Y | sha256sum -c`.

### Plan files are a guard, not instructions

`dry-run --plan-out FILE` writes the plan; `apply --plan FILE` applies only if the plan it recomputes is equal to it.
The design follows Terraform's saved plans, with one difference: Terraform applies the saved plan, and this tool
applies only its own recomputed one.

- **Nothing in the file is executed.** Apply plans from the schema files and the target exactly as without a plan
  file, renders that plan the same way, and compares. Every change comes from the recomputed plan. A tampered or
  forged file (the digest is a plain sha256, not a signature, so anyone who can edit the file can recompute it) can
  only make apply refuse. It can't make apply do anything the schema files and flags wouldn't do anyway.
- **Read as untrusted input.** At most 64 MiB, a regular file (no FIFO or device), strict UTF-8 JSON (no duplicate
  keys, no `NaN`), exactly the expected fields, the exact format version and tool version, and a digest that matches
  the content. All of this is checked before the schema files are loaded or Spark starts. Error messages quote values
  from the file only shortened and with control characters made visible.
- **All or nothing, then one transaction per table.** Any difference refuses the whole plan before the first change:
  other schema files (digest of every loaded file's path and bytes), another target, other flags, or any difference
  in the planned objects (`Saved plan is stale`). With `--allow-drops`, this includes the
  tables of a dropped namespace. For a single table to drop, the plan does not hold the table UUID
  ([Known limits](#responsibilities)). Then each table is committed in its own PyIceberg transaction,
  built on the table as it was read for the plan. Schema and partition changes fail to commit if the table's schema
  or spec changed since that read. Property-only and format-version changes assert only the table's identity
  (PyIceberg adds no other requirement for them), and namespace property updates have no compare-and-swap, so a
  concurrent write to those in the seconds between the check and the commit is not detected. There is one exception:
  if two applies set the same namespace property at the same moment, one of them can fail with a duplicate key error.
  This includes the `exists` property that the tool adds. None of the failed namespace update is applied. Run dry-run
  and apply again. The catalog has no
  transaction across tables: a failure part way leaves the earlier tables changed, and the run lists what was
  applied, what failed and what was not attempted (also when it is stopped by SIGTERM or Ctrl-C, e.g. a cancelled CI
  job; the object being committed at that moment may or may not have been changed).
- **No secrets, so no encryption.** The file holds the tool and format version, a digest of the schema files, the
  target's identity (catalog type and name; URI, warehouse and S3 endpoint reduced to scheme, host, port and path;
  region), the plan-relevant flags, and the plans (object names, table UUIDs, schemas, properties, partition
  specs). For a create, it also holds the number of [sensitive properties](#sensitive-properties), but not their names or
  values. It never holds
  DB users or passwords, S3 keys, URI query strings (libpq accepts `password=` there) or `--spark-conf`. The catalog
  URI is parsed with SQLAlchemy, as the catalog parses it, so an unencoded `/`, `?` or `#` in a password can't pass
  for the path; a reduced value that still contains `@` is written as `<unparseable>`. For the warehouse and S3
  endpoint everything up to the last `@` is dropped, so an `@` in their path also drops the bucket before it: two
  warehouses that differ only there look the same to the target check. That is accepted, because the syntax can't
  tell such a path from a password with an unencoded `/`. Like Terraform's plan files it
  is plain text. (OpenTofu encrypts plans because its plans can contain secrets.) Treat it like the schema files: it
  reveals your table layout and property values, not access to them.
- **Valid only for the version that wrote it.** A file from another tool version or plan format is refused. Run the
  dry-run again; there is no migration.

### Local working directory

All local state (the SQLite catalog, the local warehouse, Spark's scratch space) lives in one directory per run. It is
created with `tempfile.mkdtemp` (an unpredictable name under `$TMPDIR`, mode 0700, owned by the user running the tool)
and removed when the run ends, whether it succeeded, failed, or was stopped with Ctrl-C or SIGTERM. Only a SIGKILL
leaves it behind (`$TMPDIR/iceberg-schema-evolution-*`), and it can then be deleted.

The jar cache (`~/.cache/iceberg-schema-evolution/jars`, pip installs only; see above) and, with the Ivy opt-in,
Ivy's cache (`~/.ivy2`) are kept between runs on purpose.

## Accepted risks

These risks are outside the tool's responsibility ([Responsibilities](#responsibilities)). The tool does not detect or
block them. The status is from 2026-12-30, with PyIceberg 0.12.0 as the latest release.

| Target | Who can use the risk | What can happen |
|---|---|---|
| JDBC (current) | Anyone who can edit table properties in the target catalog. The schema files cannot set these properties ([Refused table properties](#schema-files-are-code-like-input)) | Some table properties name a Python class: `py-io-impl`, `write.py-location-provider.impl` and `s3.retry-strategy-impl`. PyIceberg imports the class and creates an object from it when it loads the table, writes to it or opens its files. The code runs in the `dry-run` or `apply` job, next to the job's credentials. Table properties such as `s3.endpoint` and `s3.proxy-uri` can also send the storage requests of `apply` to another host. These requests can contain a session token. |
| REST (planned, not released) | Someone who controls the catalog server | The server's settings can name Python classes in the same way. The server can also change the catalog address or the login address, and so receive the job's secret at another host. |

A class can run only if Python can import it in the tool's environment. The address change in the REST row does not need
a class.

**Status of the PyIceberg fixes** (issues [3931](https://github.com/apache/iceberg-python/issues/3931) and
[3932](https://github.com/apache/iceberg-python/issues/3932)):

- [PR 5104](https://github.com/apache/iceberg-python/pull/5104) makes PyIceberg check the type of a class before it
  creates an object. It covers the three class properties in the JDBC row. It is merged, but no release contains it. It
  replaces [PR 3951](https://github.com/apache/iceberg-python/pull/3951), which was closed without a merge. PR 5104 does
  not check `auth.impl`, which names a class for the login to a REST catalog. A REST server can set `auth.impl` in its
  configuration response.
- [PR 3956](https://github.com/apache/iceberg-python/pull/3956) gives the catalog configuration priority over table
  properties when PyIceberg opens files. It is merged, but no release contains it. The tool does not set these class
  names for the target, so this PR alone does not remove the JDBC risk. PR 3956 stops a table property from
  replacing `s3.endpoint`, which the tool sets. It does not stop `s3.proxy-uri`, which the tool does not set.
- Neither PR stops a REST server from changing the catalog address or the login address. That part of the REST risk
  stays after both fixes.
- After both fixes, a REST server can still name any class or function that Python can import, through `auth.impl`.
- After both fixes, PyIceberg still imports the module that one of the three class properties names, and it still runs a
  class of the correct type. Continue to limit who can change table properties in the target catalog.

**What the team that runs the tool can do:**

- Connect only to a catalog that you trust as much as the deploy job.
- Limit who can change table properties in the target catalog. Review each change to the schema files before a job with
  credentials uses it.
- Give each job only the access that it needs ([Least privilege](#least-privilege)), and use short-lived credentials.
- Limit the outbound network of the job to the hosts that it needs: the catalog, the object store, the login server
  (REST) and the other hosts in [Least privilege](#least-privilege).
- Upgrade PyIceberg when a release contains the fixes.

## Least privilege

Give each mode only the access it needs. `dry-run` only reads from the target. Use separate credentials for the two
modes, so the credentials a dry-run job holds can't change anything.

| | `dry-run` | `apply` |
|---|---|---|
| Catalog DB | `SELECT` on the PyIceberg catalog tables (`iceberg_tables`, `iceberg_namespace_properties`) | `SELECT`, `INSERT`, `UPDATE`, `DELETE` on the same tables |
| Object store | read objects under the warehouse | read and write objects under the warehouse |

Notes:

- The catalog tables must already exist for a read-only role. PyIceberg checks for them whenever it opens the
  catalog, in dry-run too, and tries to create missing ones, which needs `CREATE` on the schema. So against an empty
  catalog DB even a read-only dry-run fails. Create the catalog tables once before the first dry-run (with a role
  that has `CREATE`, or have a DBA do it), then keep `CREATE` away from both roles.
- Drops remove catalog entries only. The tool never deletes table data or metadata files, so it needs no delete
  permission on the object store. One exception: PyIceberg removes old metadata files after a commit if a table sets
  `write.metadata.delete-after-commit.enabled=true`.
- The local Spark session needs no access to the target at all. It uses SQLite and a local directory.
- The Docker image needs no network at run time except the catalog DB and the object store (plus the instance
  metadata service or STS, if you use the default AWS credential chain). A pip install also reaches
  Maven Central (or your mirror) on first use, to fill its jar cache, unless `SCHEMA_EVOLUTION_JARS_DIR` is set.

## Credentials

| Credential | How to pass it |
|---|---|
| Catalog DB user / password | `DB_USER`, `DB_PASSWORD`, or `DB_USER_FILE`, `DB_PASSWORD_FILE` (path of a file holding the value) |
| S3 keys | `S3_ACCESS_KEY`, `S3_SECRET_KEY` (`MINIO_*` aliases), or their `*_FILE` variants; or neither, to use the default AWS credential chain |

- **Keep secrets off the command line.** Arguments are visible to every process on the host (`ps`) and end up in
  shell history and CI logs. The `--db-user`, `--db-password`, `--s3-access-key` and `--s3-secret-key` flags still
  exist, but don't use them for secrets. The Docker entrypoint passes secrets to the CLI through the environment only,
  and `EXTRA_ARGS` is not a place for secrets.
- **`*_FILE`** reads the value from a file (Docker / Kubernetes secrets; one trailing newline is stripped). Setting
  both `NAME` and `NAME_FILE` is an error.
- **Short-lived cloud credentials.** Leave both S3 keys unset and PyArrow uses the default AWS credential chain:
  environment, shared config, instance profile, IRSA / web identity. Prefer this to static keys where you can. S3 keys
  are set both or neither.
- **Catalog URI.** PyIceberg reads the DB credentials only from the URI, so the tool merges `DB_USER` / `DB_PASSWORD`
  into it. Keep the URI itself free of credentials, so it can be stored as a plain, non-secret variable. A URI that
  already holds different credentials is rejected. Without `DB_USER` / `DB_PASSWORD`, the URI is used as is, so
  libpq's `PGPASSWORD` and `~/.pgpass` work too.
- **What is never printed.** The merged URI and the catalog properties are not logged, error messages about
  credentials don't include them, and `--help` does not show credential values from the environment.
- **Proxies.** `http_proxy` / `https_proxy` are passed to the JVM as host and port only. The proxy variables
  themselves stay in the environment the JVM inherits, so prefer a proxy that doesn't need credentials in its URL.

## Running it in CI

[`examples/github-actions/deploy-schemas.yaml`](../examples/github-actions/deploy-schemas.yaml) is a reference
workflow: a dry-run job, then an apply job behind a GitHub Environment with required reviewers.

- **No secrets for untrusted changes.** Never run the tool with target credentials on pull requests from forks or
  other untrusted authors. On GitHub, don't use `pull_request_target` (or any trigger that exposes secrets) to check
  out and run a pull request's schema files. A dry-run is not harmless here: it processes the proposed schema files
  next to the credentials it is given.
- **Read-only credentials for dry-run.** Give the dry-run job its own environment with read-only credentials (see
  [Least privilege](#least-privilege)). Keep the write credentials in the environment of the apply job only.
- **Restrict where the write credentials go.** Limit the apply environment's deployment branches to your default
  branch (or release branches), so only reviewed and merged schema files ever run with write access.
- **Review the report, then approve the apply.** The approver should read the full report before approving the
  gated apply. The example workflow publishes it as an artifact, and the job summary holds a link to it. If the workflow
  cannot publish the report, it stops before the approval gate. Leave `--allow-drops` and `--allow-format-upgrade` off by default and set them only for the run that
  needs them.
- **Apply the reviewed plan.** Without a plan file, `apply` recomputes the plan when it runs: if the target changed
  after the review, it does something other than what was reviewed. The example passes the dry-run's plan file to the
  apply job as an artifact (`PLAN_OUT`, then `PLAN`), so the apply refuses and changes nothing unless the plan is
  still the reviewed one ([Plan files](#plan-files-are-a-guard-not-instructions)). The plan does
  not record every change. For example, for a single table to drop, it does not hold the table UUID. So `apply` can drop a
  new table with the same name and the same metadata ([Known limits](#responsibilities)). The dry-run job
  gives the plan digest to the apply job as a job output. The apply job stops if the plan artifact has another digest. Both jobs pass the same flags (they are part of the plan) and
  run on the same commit (one workflow run).
- **A direct apply needs no review.** Only the example workflow requires a saved plan. A direct `apply --allow-drops`
  drops tables, databases and columns without one. A later release will require a reviewed plan for drops. Until then,
  use the example workflow, or give the write credentials only to a job that passes `--plan`.
- **Who can read a run can read the report.** The report and the plan file hold the names, schemas and ordinary
  properties of your tables.
- **Pin the image** to an exact version (`X.Y.Z` or `X.Y.Z-sparkA.B`), not `latest`.

## Verifying a release

Releases after 0.1.6 are signed in the release workflow ([`release.yaml`](../.github/workflows/release.yaml)) with
short-lived Sigstore certificates bound to this repository. No long-lived signing keys exist. Earlier releases carry
none of the attestations below.

| What | Attestation | Check it with |
|---|---|---|
| Wheel and sdist on PyPI | PEP 740 publish attestation (Trusted Publishing identity) | PyPI's file page, `pypi-attestations`, or `gh attestation verify` |
| Wheel, sdist, `spark-jars-*.tar.gz` and `SHA256SUMS` on the GitHub Release | SLSA build provenance | `gh attestation verify` |
| Docker images (`ghcr.io/marknorkin/iceberg-schema-evolution`, every tag) | SLSA build provenance, stored on GitHub and pushed next to the image | `gh attestation verify oci://...` |

`gh attestation verify` checks the signature, that the file's (or image's) digest is the one that was signed, and
which repository and workflow signed it. `--signer-workflow` pins the workflow as well:

```bash
REPO=marknorkin/iceberg-schema-evolution
WORKFLOW=$REPO/.github/workflows/release.yaml

# A Docker image (any tag of it: the attestation is bound to the digest the tag points to)
gh attestation verify oci://ghcr.io/$REPO:X.Y.Z-spark4.1 --repo $REPO --signer-workflow $WORKFLOW

# Release assets
gh release download vX.Y.Z --repo $REPO --dir release
gh attestation verify release/spark-jars-vX.Y.Z-spark4.1.tar.gz --repo $REPO --signer-workflow $WORKFLOW
gh attestation verify release/SHA256SUMS --repo $REPO --signer-workflow $WORKFLOW
(cd release && sha256sum --ignore-missing -c SHA256SUMS)   # every other asset, through the attested SHA256SUMS

# The wheel pip installs is the same file as the release's
pip download iceberg-schema-evolution==X.Y.Z --no-deps --dest wheel
gh attestation verify wheel/*.whl --repo $REPO --signer-workflow $WORKFLOW
```

**PyPI provenance.** On a file's page on pypi.org (*Download files*, then the file), the *Provenance* section shows the
publisher: this repository, `release.yaml` and the `pypi` environment. To check it from the command line, with
[`pypi-attestations`](https://github.com/pypi/pypi-attestations):

```bash
pypi-attestations verify pypi --repository https://github.com/marknorkin/iceberg-schema-evolution \
  pypi:iceberg_schema_evolution-X.Y.Z-py3-none-any.whl
```

The raw provenance is served by PyPI's Integrity API:
`https://pypi.org/integrity/iceberg-schema-evolution/X.Y.Z/<filename>/provenance`.

**Release immutability.** Release assets are uploaded to a draft before the release is published, and are never
replaced. With GitHub's Immutable Releases enabled on the repository, a published release's tag and assets can't be
changed, and GitHub adds its own release attestation, which `gh release verify vX.Y.Z --repo $REPO` and
`gh release verify-asset vX.Y.Z <file> --repo $REPO` check.

The images also carry BuildKit's own provenance and SBOM (`docker buildx imagetools inspect --format
'{{json .Provenance}}' <image>`). Those are unsigned; the GitHub attestation above is the signed one.

## Image vulnerability scanning

The images are built on `python:<ver>-slim-trixie` (Debian 13, the current stable release) with a Temurin 17 JRE. The
build runs `apt-get upgrade`, which upgrades the base image's own packages and installs none, so each image carries
every Debian security fix published when it was built. It ships no pip, and its Python packages come only from
`uv.lock`. Every image is scanned with [Trivy](https://trivy.dev) for vulnerabilities rated CRITICAL or HIGH that have
a fixed version:

| When | What | Where the results go |
|---|---|---|
| Every PR and release build (`docker` job in [`ci.yaml`](../.github/workflows/ci.yaml)) | each Spark line's image, as built | job summary and a `trivy-sparkA.B` artifact |
| Daily ([`image-scan.yaml`](../.github/workflows/image-scan.yaml)) | the published `sparkA.B` tags (the default line's is `latest`), amd64 and arm64 | Security → Code scanning (category `trivy-image-sparkA.B-<arch>`), and the `image-cves` issue |

**What fails, and what is only reported** ([`.github/trivy-gate.rego`](../.github/trivy-gate.rego)):

| Finding in | PR | Release | Daily scan of the published images |
|---|---|---|---|
| a Python package | fails | fails | fails |
| a Debian package | reported | reported | opens or updates the `image-cves` issue |
| a Java archive (jar) | reported | reported | reported (code scanning) |

- **Python packages** are fixed in this repo: bump `uv.lock` (Dependabot does that weekly) and release.
- **Debian packages never block a PR or a release.** A build already has every Debian fix there is, so a finding left
  in it is one Debian hasn't fixed yet; blocking would only keep users on an older image with the same findings. Once
  a published image falls behind (Debian fixed something after it was built), the daily scan opens or comments on
  the `image-cves` issue. The fix is a patch release: any `fix:` merge, or
  `fix(deps): rebuild images for Debian security updates`. The first daily scan that finds none closes the issue.
  Published tags are never rebuilt in place, since `X.Y.Z-sparkA.B` must not move and its attestations are bound to its
  digest.
- **Jars** are reported and never fail. These are the jars bundled in pyspark (Hadoop, Jackson, Netty and others) and
  the shaded dependencies of the Iceberg runtime. Their versions come with the pyspark and Iceberg releases pinned in
  `SPARK_LINES`, and most findings are in code the tool never reaches. Spark runs in local mode on 127.0.0.1 with the
  UI off, it parses only the reviewed schema files and the files the same run wrote, it never talks to the target,
  and no cluster services (ZooKeeper, Hive metastore, Kerberos, Kubernetes) start. A fix comes with a newer pyspark or
  Iceberg runtime.

**What the scan doesn't see.** Trivy has two blind spots in these images:

- **The Temurin JRE** in `/opt/java/openjdk`. Trivy doesn't identify it as a package, so Java's quarterly security
  fixes never show up as findings. They reach the images because `JAVA_IMAGE` (`eclipse-temurin:17-jre`) is a
  floating tag that every release pulls again. The release that follows a Temurin update ships it.
- **Native libraries bundled in wheels.** For example psycopg2-binary, which opens the TLS connection to the catalog
  DB, ships its own `libpq`, `libssl` and an EL8 OpenSSL 1.1.1 (pulled in by its Kerberos libraries) under
  `psycopg2_binary.libs/`. Trivy reads the wheel's auditwheel SBOM, but those components produce no findings. Updates
  come with the wheel, through `uv.lock`.

**Triage.** [`.github/trivyignore`](../.github/trivyignore) lists the jar findings that have been looked at. Each block
has a `#` reason, and every ID has an `exp:` date, after which Trivy reports it again. For a new jar finding, check
whether the vulnerable code is reachable in a local Spark session, as described above. If it isn't, add the ID under
the matching reason, or under a new one if none fits. If it is, treat it as a vulnerability in this tool
([SECURITY.md](../SECURITY.md)). A Python finding that can't be fixed yet, because no allowed version has the fix, can
be listed the same way, with a short expiry.

**The scanner itself.** Trivy is installed by [`.github/actions/setup-trivy`](../.github/actions/setup-trivy/action.yaml):
a release binary pinned by version and sha256 for each runner architecture, downloaded from GitHub and checked before
it runs. The `aquasecurity/trivy-action` and `setup-trivy` actions aren't used (their tags were hijacked in March
2026, [GHSA-69fq-xp46-6x23](https://github.com/aquasecurity/trivy/security/advisories/GHSA-69fq-xp46-6x23)). Before a
bump, verify the release's signature, as the action's description explains.

To scan an image you run yourself (pin it by digest):

```bash
trivy image --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed \
  ghcr.io/marknorkin/iceberg-schema-evolution:X.Y.Z-spark4.1
```
