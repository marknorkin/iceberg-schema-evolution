import json
import logging
import os
import re
import signal
import subprocess
import urllib.parse
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pyspark.java_gateway
from py4j.protocol import Py4JError
from pyiceberg.catalog import Catalog, load_catalog
from pyspark import SparkContext
from pyspark.errors import ParseException, PySparkException
from pyspark.sql import SparkSession

from iceberg_schema_evolution import termination
from iceberg_schema_evolution.catalogs.local.config import CONFIG, LocalRunDir, select_spark_line
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import (
    ICEBERG_PARTITION_TRANSFORMS,
    DisallowedDDLError,
)
from iceberg_schema_evolution.jars import JarError, cached_jars, resolve_local_jars
from iceberg_schema_evolution.models import (
    IcebergIdentifier,
    IcebergSupportedObjectType,
    hidden_properties_problem,
    qualified_name,
)

logger = logging.getLogger(__name__)


# A --spark-conf that sets this opts in to Ivy: Spark resolves those coordinates itself and nothing checks a hash.
IVY_PACKAGES_CONF = "spark.jars.packages"
# Ivy's repository settings: the documented mirror setup before the verified cache. Without the opt-in they would
# do nothing, so they are rejected rather than ignored.
IVY_REPOSITORY_CONFS = ("spark.jars.repositories", "spark.jars.ivySettings")
_PACKAGES_HINT = "python -m iceberg_schema_evolution.jars packages"


def _get_spark_jars_config(run_dir: LocalRunDir, overrides: dict[str, str] | None = None) -> dict[str, str]:
    """
    Which jars: the Iceberg runtime built for the installed pyspark's Spark line (an unsupported pyspark fails
    here, before any JVM starts). Where Spark gets them from:
    - SCHEMA_EVOLUTION_JARS_DIR set: the pre-downloaded jars in that dir (no download).
    - spark.jars.packages set through --spark-conf (opt-in): Spark's Ivy resolves those coordinates from Maven Central
      or the repository set with spark.jars.repositories / spark.jars.ivySettings. No sha256 is checked.
    - otherwise: the per-user cache (jars.cached_jars), sha256-checked on every run and filled on first use. The
      download runs here, in Python, before the JVM starts (so a termination signal stops it at once).
    """
    line = select_spark_line()
    logger.debug(f"Spark line {line.spark}: {line.runtime_jar.coordinate}")
    jars_dir = os.environ.get(CONFIG.spark.JARS_DIR_ENV)
    if jars_dir:
        paths = resolve_local_jars(Path(jars_dir), line.jars)
        logger.info(f"📦 Using pre-downloaded Spark jars from {jars_dir}")
    elif overrides and IVY_PACKAGES_CONF in overrides:
        _check_ivy_packages(overrides[IVY_PACKAGES_CONF], line)
        logger.info(f"📦 Resolving Spark jars through Ivy ({IVY_PACKAGES_CONF} set): their sha256 is not checked")
        # The cache stays where Ivy keeps it (~/.ivy2, the user's own), so that a warm cache saves the download.
        return {}
    else:
        ivy_only = sorted(key for key in IVY_REPOSITORY_CONFS if key in (overrides or {}))
        if ivy_only:
            raise JarError(
                f"--spark-conf {', '.join(ivy_only)} only applies when Spark's Ivy resolves the jars, and the tool "
                "now downloads them itself, sha256-verified. For a mirror, set MAVEN_REPO_URL (a login can go in the "
                "URL: https://user:token@host/path) and drop that setting. To keep Ivy (no hash is checked), also "
                f"pass --spark-conf {IVY_PACKAGES_CONF}=$({_PACKAGES_HINT})."
            )
        paths = cached_jars(line)
    return {
        "spark.jars": ",".join(str(p.resolve()) for p in paths),
        # spark-submit initialises Ivy settings even with no packages to resolve. It defaults to
        # $user.home/.ivy2, which is "?" for a UID without a passwd entry (e.g. OpenShift). Nothing is
        # downloaded, so the run's private dir serves, instead of a shared, predictable path under /tmp.
        "spark.jars.ivy": str(run_dir.ivy_dir),
    }


def _check_ivy_packages(packages: str, line) -> None:
    """
    The Ivy opt-in replaces the tool's jars, so it must name them: the Iceberg runtime of the installed line and
    SQLite JDBC, by group:artifact (any version: the opt-in is unverified anyway). Without them Spark would fail later
    with a ClassNotFoundException that doesn't say why.
    """
    named = {":".join(c.strip().split(":")[:2]) for c in packages.split(",") if c.strip()}
    missing = [jar.coordinate for jar in line.jars if f"{jar.group}:{jar.artifact}" not in named]
    if missing:
        raise JarError(
            f"--spark-conf {IVY_PACKAGES_CONF} replaces the tool's own jars, so it must include {', '.join(missing)}. "
            f"`{_PACKAGES_HINT}` prints them for Spark {line.spark}; add other packages after a comma."
        )


def _get_spark_proxy_config() -> dict[str, str]:
    """
    Detects system HTTP/HTTPS proxy settings and converts them
    into Java System Properties for Spark.

    Returns:
        A dictionary of Spark configurations to be merged into the SparkSession builder.
    """
    java_options = []

    # 1. Fetch Variables
    http_proxy = os.getenv("http_proxy") or os.getenv("HTTP_PROXY")
    https_proxy = os.getenv("https_proxy") or os.getenv("HTTPS_PROXY")
    no_proxy = os.getenv("no_proxy") or os.getenv("NO_PROXY")

    # 2. Helper to Parse Correctly
    def parse_proxy(proxy_url, default_port):
        if not proxy_url:
            return None, None

        # Ensure scheme exists, otherwise urlparse treats it as a path
        if "://" not in proxy_url:
            proxy_url = f"http://{proxy_url}"

        parsed = urllib.parse.urlparse(proxy_url)

        # Now .hostname and .port are guaranteed to work if the URL is valid
        host = parsed.hostname
        port = parsed.port or default_port
        return host, port

    # 3. Parse HTTP
    if http_proxy:
        host, port = parse_proxy(http_proxy, 80)
        if host:
            java_options.append(f"-Dhttp.proxyHost={host}")
            java_options.append(f"-Dhttp.proxyPort={port}")

    # 4. Parse HTTPS
    if https_proxy:
        host, port = parse_proxy(https_proxy, 443)
        if host:
            java_options.append(f"-Dhttps.proxyHost={host}")
            java_options.append(f"-Dhttps.proxyPort={port}")

    # 5. Handle No Proxy (Critical for connecting to Spark Driver/Localhost)
    if no_proxy:
        # Java uses pipe | delimiter, Linux uses comma ,
        clean_no_proxy = no_proxy.replace(",", "|")
        java_options.append(f'-Dhttp.nonProxyHosts="{clean_no_proxy}"')

    # 6. Return
    if not java_options:
        return {}

    java_options.append("-Divy.message.logger.level=4")
    joined_options = " ".join(java_options)

    # Use print or logging depending on your setup
    logger.info(f"🌍 Detected Proxy. Injecting: {joined_options}")

    return {"spark.driver.extraJavaOptions": joined_options, "spark.executor.extraJavaOptions": joined_options}


def create_spark_session(
    catalog_name: str, run_dir: LocalRunDir, spark_config_overrides: dict[str, str] | None = None
) -> SparkSession:
    base_conf = {
        **_get_spark_jars_config(run_dir, spark_config_overrides),
        "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
        f"spark.sql.catalog.{catalog_name}": "org.apache.iceberg.spark.SparkCatalog",
        f"spark.sql.catalog.{catalog_name}.catalog-impl": "org.apache.iceberg.jdbc.JdbcCatalog",
        "spark.sql.defaultCatalog": catalog_name,
        f"spark.sql.catalog.{catalog_name}.uri": run_dir.spark_uri,
        f"spark.sql.catalog.{catalog_name}.warehouse": str(run_dir.warehouse),
        f"spark.sql.catalog.{catalog_name}.cache-enabled": "false",
        # The session is local-only: binding to the LAN IP breaks driver self-connections
        # (e.g. jar fetch from its own file server) on hosts with network filtering/VPNs.
        "spark.driver.bindAddress": "127.0.0.1",
        "spark.driver.host": "127.0.0.1",
        # Scratch space (block manager, shuffle, the jars Spark copies) in the run's private dir, not java.io.tmpdir.
        "spark.local.dir": str(run_dir.spark_local_dir),
        # A CLI has no use for the web UI, which would otherwise listen on port 4040 and show the run's SQL.
        "spark.ui.enabled": "false",
    }

    base_conf.update(_get_spark_proxy_config())

    # apply overrides (if any)
    if spark_config_overrides:
        base_conf.update(spark_config_overrides)

    # Set after the overrides so that no --spark-conf can turn it back on: with substitution, Spark expands ${...}
    # (including ${env:NAME} and ${system:prop}) anywhere in a statement, string literals included, before parsing,
    # so a schema file could copy the process environment into a comment or a property of the desired state.
    base_conf["spark.sql.variable.substitute"] = "false"

    _silence_query_context_loggers()

    builder = SparkSession.builder.appName("DesiredIcebergTargetSchemaParserApp")

    for key, value in base_conf.items():
        builder = builder.config(key, value)

    _forget_previous_local_dirs()
    session = None
    try:
        # A termination signal during the launch is acted on once it is done (see termination.deferred): cut short,
        # PySpark's launch would leave a half-started JVM running after the CLI has exited. Ctrl-C is not deferred (it
        # would wait out an Ivy download with the spark.jars.packages opt-in): if it cuts the launch short, the
        # half-started JVM is stopped.
        with _env_hidden_from_jvm(), termination.deferred(), _gateway_stopped_if_launch_interrupted():
            session = builder.getOrCreate()
    except BaseException:
        if session is not None:  # the launch finished, then the deferred signal arrived: stop what was started
            session.stop()
        raise
    return session


def _silence_query_context_loggers() -> None:
    """
    PySpark 4 writes the message and the whole statement of a failed query to stderr through two loggers of its own,
    which no handler of the tool sees. The tool reports these errors itself (_run_statement), without the statement.
    """
    try:
        from pyspark.logger import PySparkLogger
    except ImportError:  # Spark 3.5
        return
    for name in ("SQLQueryContextLogger", "DataFrameQueryContextLogger"):
        PySparkLogger.getLogger(name).setLevel(logging.CRITICAL + 1)


# How long a gateway process that never finished starting gets to exit on SIGTERM before it is killed. Short, so that
# a stop still fits in the grace period of whoever is stopping the CLI (docker stop: 10 s).
_GATEWAY_STOP_TIMEOUT_SECONDS = 3


@contextmanager
def _gateway_stopped_if_launch_interrupted() -> Generator[None, None, None]:
    """
    Stops the gateway JVM if starting the session fails or is interrupted (Ctrl-C) before PySpark took ownership of
    it. PySpark's launch_gateway removes the dir the JVM writes its connection info to in a finally block. A JVM that
    is still starting then fails to write it, after it has started py4j's (non-daemon) server thread and before it
    watches its stdin for the parent's exit, so it would outlive the CLI for good (reparented to PID 1). PySpark keeps
    the Popen object only once the launch has succeeded, so the processes it starts are recorded here (launch_gateway
    calls Popen through its module global).

    A Ctrl-C can land anywhere in Popen.__init__, which returns only once the child has exec'd. Each Popen object is
    recorded before it is constructed, and SIGINT is held back while it is (_sigint_deferred): one that arrives during
    the fork would otherwise run its handler before Popen stores the child's pid, losing the child. An object
    interrupted before the fork has no pid and is skipped.
    """
    launched: list[subprocess.Popen] = []
    # The module's own global (imported from subprocess), not part of its API: hence getattr/setattr.
    popen: type[subprocess.Popen] = getattr(pyspark.java_gateway, "Popen")

    class _RecordedPopen(popen):
        def __init__(self, *args, **kwargs):
            launched.append(self)
            with _sigint_deferred():
                super().__init__(*args, **kwargs)

    setattr(pyspark.java_gateway, "Popen", _RecordedPopen)
    try:
        yield
    except BaseException:
        gateway = SparkContext._gateway
        # A gateway object reads unknown attributes from the JVM: look in its own __dict__ only.
        owned = gateway.__dict__.get("proc") if gateway is not None else None
        interrupted: BaseException | None = None
        for proc in launched:
            if proc is not owned:
                try:
                    _stop_gateway_process(proc)
                except BaseException as e:  # another Ctrl-C: still stop the rest, then let it through
                    interrupted = interrupted or e
        if interrupted is not None:
            raise interrupted
        raise
    finally:
        setattr(pyspark.java_gateway, "Popen", popen)


@contextmanager
def _sigint_deferred() -> Generator[None, None, None]:
    """
    Holds back SIGINT's handler (KeyboardInterrupt) until the block has finished, then delivers the signal to whatever
    handled it before. Python runs signal handlers in the main thread whichever thread the signal reached, so this
    holds with other threads alive. Signal masks and the child's signal state are untouched. Only the main thread can
    set a handler: elsewhere the block runs without it (and the main thread gets any Ctrl-C there).
    """
    received = []
    try:
        previous = signal.signal(signal.SIGINT, lambda signum, _frame: received.append(signum))
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if received:
            signal.raise_signal(signal.SIGINT)


def _stop_gateway_process(proc: subprocess.Popen) -> None:
    """
    SIGTERM first, so the JVM runs its shutdown hooks; SIGKILL if it hasn't exited by the timeout, or on any interrupt
    (a second Ctrl-C) once it is known to be running: the process is never left running. The object may be one whose
    construction was cut short: it has the attributes Popen sets before the fork, or none at all.
    """
    try:
        if getattr(proc, "pid", None) is None:  # never started
            return
        try:
            if proc.poll() is not None:
                return
            logger.debug(f"Stopping the Spark gateway process {proc.pid}, which did not finish starting")
            proc.terminate()
            proc.wait(timeout=_GATEWAY_STOP_TIMEOUT_SECONDS)
        except BaseException as e:
            proc.kill()  # nothing to do if poll() already reaped it
            proc.wait()  # after SIGKILL: at once
            if not isinstance(e, subprocess.TimeoutExpired):
                raise
    finally:
        if stdin := getattr(proc, "stdin", None):
            stdin.close()


def _forget_previous_local_dirs() -> None:
    """
    Spark caches the local root dirs (spark.local.dir) for the life of the JVM, not of the SparkContext. A second
    session in the same process (the tests, or the CLI's main() called in-process) would otherwise keep using the
    first run's spark.local.dir after that run removed it, recreating it with default permissions outside its own
    private run dir. Only needed when a JVM is already running and no context is active; a CLI run starts neither.
    """
    jvm = SparkContext._jvm
    if jvm is None or SparkContext._active_spark_context is not None:
        return
    # A Scala object member (public in Spark 3.5-4.1) with no static forwarder: reached through the module instance.
    getattr(getattr(jvm.org.apache.spark.util, "Utils$"), "MODULE$").clearLocalRootDirs()


# Credentials the tool reads but doesn't manage: PyArrow reads AWS_* (default credential chain) and libpq reads PG*
# (PGPASSWORD, PGPASSFILE, ...) lazily, so they stay in os.environ. MAVEN_REPO_URL may embed a mirror's login; the jars
# are downloaded in Python before the launch. The local Spark run needs none of them (SQLite and a local warehouse), so
# the JVM, which runs next to untrusted schema input, is started without them. The tool's own credential variables are
# already gone by then (cmd_arg_parse.scrub_secret_env).
_ENV_PREFIXES_HIDDEN_FROM_JVM = ("AWS_", "PG", "MAVEN_REPO_URL")


@contextmanager
def _env_hidden_from_jvm() -> Generator[None, None, None]:
    """
    Removes the credential env vars while the Spark JVM is launched, then restores them. PySpark copies os.environ
    once, when it starts the gateway, so the JVM never sees them.
    """
    hidden = {name: value for name, value in os.environ.items() if name.startswith(_ENV_PREFIXES_HIDDEN_FROM_JVM)}
    for name in hidden:
        del os.environ[name]
    try:
        yield
    finally:
        os.environ.update(hidden)


def apply_ddl_locally(spark: SparkSession, ddl_statement: str):
    """Apply a DDL statement in the given Spark session"""
    spark.sql(ddl_statement)


def apply_declared_ddl_locally(
    spark: SparkSession, ddl_statement: str, declared: tuple[IcebergIdentifier, Path] | None = None
):
    """
    Apply a DDL statement from a schema file, after checking how Spark itself reads it.
    declared: the name that the loader read, and the file. Spark must read the same name.
    """
    where = f"{_kind_and_name(declared[0])} (in {declared[1]}): " if declared else ""
    try:
        name = check_declared_ddl_with_spark(spark, ddl_statement)
    except DisallowedDDLError as e:
        raise DisallowedDDLError(f"{where}{e}") from None
    if declared is not None:
        _check_same_name(name, *declared)
    try:
        spark.sql(ddl_statement)
    except (PySparkException, Py4JError) as e:
        raise LocalStateError(
            f"{where}Spark could not create the object locally: {_spark_error_category(e)}. Check the names of the "
            "partition columns and the values of the properties."
        ) from None


class LocalStateError(Exception):
    """Spark refused a declaration that passed the checks."""


def _kind_and_name(identifier: IcebergIdentifier) -> str:
    kind = "Database" if identifier.type is IcebergSupportedObjectType.NAMESPACE else "Table"
    return f"{kind} {identifier.fully_qualified_name}"


def _spark_error_category(error: Exception) -> str:
    """The error condition (or the type) and the position. The message can quote the statement or a property value."""
    get_condition = getattr(error, "getCondition", None) or getattr(error, "getErrorClass", None)
    category = (get_condition() if get_condition else None) or type(error).__name__
    position = re.search(r"\(line (\d+), pos(?:ition)? (\d+)\)", str(error))
    return f"{category} at line {position[1]}, position {position[2]}" if position else category


# The check below is an allow-list over Spark's parsed plan, like sql_parse's over sqlglot's: every class and field it
# meets must be one it knows to be declarative, so a clause or field a later Spark release adds is rejected until it is
# reviewed, instead of passing unexamined. Probed on Spark 3.5, 4.0 and 4.1.
_LOGICAL_PLANS = "org.apache.spark.sql.catalyst.plans.logical."
_CREATE_TABLE = _LOGICAL_PLANS + "CreateTable"
_CREATE_NAMESPACE = _LOGICAL_PLANS + "CreateNamespace"

# Fields of the plan nodes. `children` and `nodePatterns` are derived (lazy) values, not parsed input; `columns`
# (ColumnDefinition) exists from Spark 4.0, before which the columns are the StructFields of `tableSchema`.
_CREATE_TABLE_FIELDS = frozenset(
    {"name", "columns", "tableSchema", "partitioning", "tableSpec", "ignoreIfExists", "children", "nodePatterns"}
)
_CREATE_NAMESPACE_FIELDS = frozenset({"name", "ifNotExists", "properties", "children", "nodePatterns"})

# Fields of a column: allowed as they are, or (expressions) allowed only when empty.
_COLUMN_FIELDS = frozenset({"name", "dataType", "nullable", "comment", "metadata"})
_COLUMN_EXPRESSION_FIELDS = {
    "defaultValue": "a DEFAULT value on column {}",
    "generationExpression": "a generated column {}",
    "identityColumnSpec": "an identity column {}",
}
# Column (and struct field) metadata: only a comment. Spark 3.5 keeps defaults and generation expressions here, and
# Spark 4.x the collation of a nested string.
_COLUMN_METADATA_KEYS = frozenset({"comment"})
_KNOWN_METADATA_KEYS = {
    "CURRENT_DEFAULT": "a DEFAULT value on column {}",
    "EXISTS_DEFAULT": "a DEFAULT value on column {}",
    "GENERATION_EXPRESSION": "a generated column {}",
    "__COLLATIONS": "a collation on column {}",
}

# Partition transforms: the same Iceberg transform names as the sqlglot check (Spark keeps the name as written), over
# column references and literal parameters.
_TRANSFORM_ARGUMENTS = frozenset({"FieldReference", "LiteralValue"})


def _check_same_name(spark_name: tuple[str, ...], identifier: IcebergIdentifier, file: Path) -> None:
    """The plan uses the loader's name. If Spark creates another one, a declared table looks like an orphan."""
    declared = (identifier.catalog, *identifier.path) if identifier.catalog else identifier.path
    if spark_name != declared:
        raise DisallowedDDLError(
            f"{_kind_and_name(identifier)} (in {file}): Spark reads the name as "
            f"{qualified_name(spark_name)}. The two readings can differ for a name with a backslash. Use another "
            "name, or upgrade sqlglot."
        )


def check_declared_ddl_with_spark(spark: SparkSession, ddl_statement: str) -> tuple[str, ...]:
    """
    Parses the statement with the session's own parser, which does not execute anything, and raises
    DisallowedDDLError unless it is a plain CREATE DATABASE or a CREATE TABLE of an Iceberg table: provider iceberg or
    none, no OPTIONS, SerDe, EXTERNAL, LOCATION, constraints or collations, columns without defaults, generated or
    identity values, and Iceberg partition transforms only. Returns every part of the name, as Spark reads it.

    The loaders already check every statement with sqlglot (sql_parse), which gives precise error messages. This check
    is the authoritative one, because Spark executes the text, and it does not rely on sqlglot: it accepts only what it
    recognizes in Spark's own plan.
    """
    try:
        plan = spark._jsparkSession.sessionState().sqlParser().parsePlan(ddl_statement)
    except ParseException as e:
        raise DisallowedDDLError(f"Spark could not parse the statement: {_spark_error_category(e)}.") from None

    plan_class = plan.getClass().getName()
    try:
        if plan_class == _CREATE_TABLE:
            problems = _create_table_problems(plan)
            name = plan.name().nameParts()
        elif plan_class == _CREATE_NAMESPACE:
            problems = _unknown_fields(plan, _CREATE_NAMESPACE_FIELDS, "CREATE DATABASE")
            if hidden := _hidden_properties_problem(plan, IcebergSupportedObjectType.NAMESPACE):
                problems.append(hidden)
            name = plan.name().multipartIdentifier()
        else:
            plan_name = plan.getClass().getSimpleName()
            raise DisallowedDDLError(f"Spark reads this statement as {plan_name}, not as a declaration.")
        name_parts = tuple(name.apply(i) for i in range(name.size()))
    except Py4JError as e:
        # A plan this check cannot read (for example a Spark API change) is rejected, never waved through.
        raise DisallowedDDLError(
            f"Spark's plan for this statement could not be checked ({type(e).__name__})."
        ) from None

    if problems:
        raise DisallowedDDLError(f"Spark reads this statement with {', '.join(problems).removesuffix('.')}.")
    return name_parts


def _declared_fields(java_object) -> set[str]:
    """The fields of a Scala case class instance, by name (compiler-generated ones contain a $)."""
    return {f.getName() for f in java_object.getClass().getDeclaredFields() if "$" not in f.getName()}


def _unknown_fields(java_object, allowed: frozenset[str], what: str) -> list[str]:
    return [f"an unrecognized {what} field '{name}'" for name in sorted(_declared_fields(java_object) - allowed)]


def _create_table_problems(plan) -> list[str]:
    fields = _declared_fields(plan)
    problems = _unknown_fields(plan, _CREATE_TABLE_FIELDS, "CREATE TABLE")
    problems += _table_spec_problems(plan.tableSpec())
    columns = plan.columns() if "columns" in fields else plan.tableSchema()
    for i in range(columns.size()):
        problems += _column_problems(columns.apply(i))
    problems += _partitioning_problems(plan.partitioning())
    return list(dict.fromkeys(problems))


def _hidden_properties_problem(owner, object_type: IcebergSupportedObjectType) -> str | None:
    """
    The loaders refuse these properties before Spark starts. This check also covers an escape in a key (like
    '\\u0070y-io-impl'), which Spark decodes and an older sqlglot does not.
    """
    iterator = owner.properties().keysIterator()
    keys = []
    while iterator.hasNext():
        keys.append(iterator.next())
    problem = hidden_properties_problem(object_type, keys)
    return f"refused properties: {problem}" if problem else None


def _table_spec_problems(spec) -> list[str]:
    """Every field of the table spec has a rule; a field without one is rejected."""

    def provider():
        value = spec.provider()
        return f"provider {value.get()}" if value.nonEmpty() and value.get().lower() != "iceberg" else None

    rules = {
        "properties": lambda: _hidden_properties_problem(spec, IcebergSupportedObjectType.TABLE),
        "comment": lambda: None,
        "provider": provider,
        "serde": lambda: "a Hive SerDe/storage format" if spec.serde().nonEmpty() else None,
        "optionExpression": lambda: "OPTIONS" if not spec.optionExpression().options().isEmpty() else None,
        "external": lambda: "EXTERNAL" if spec.external() else None,
        "location": lambda: "LOCATION" if spec.location().nonEmpty() else None,
        "collation": lambda: "a DEFAULT COLLATION" if spec.collation().nonEmpty() else None,
        "constraints": lambda: (
            "table constraints (CHECK, PRIMARY KEY, ...)" if not spec.constraints().isEmpty() else None
        ),
    }
    fields = _declared_fields(spec)
    problems = [problem for name, rule in rules.items() if name in fields and (problem := rule())]
    return problems + [f"an unrecognized table spec field '{name}'" for name in sorted(fields - rules.keys())]


def _column_problems(column) -> list[str]:
    name = column.name()
    column_class = column.getClass().getSimpleName()
    if column_class not in ("ColumnDefinition", "StructField"):
        return [f"an unrecognized column type {column_class} for column {name}"]

    fields = _declared_fields(column)
    problems = [
        what.format(name)
        for field, what in _COLUMN_EXPRESSION_FIELDS.items()
        # Called directly: if the accessor fails, the Py4JError rejects the statement instead of skipping the rule.
        if field in fields and getattr(column, field)().nonEmpty()
    ]
    problems += [
        f"an unrecognized column field '{field}' on column {name}"
        for field in sorted(fields - _COLUMN_FIELDS - _COLUMN_EXPRESSION_FIELDS.keys())
    ]
    problems += _metadata_problems(json.loads(column.metadata().json()), name)
    data_type = column.dataType()
    problems += _data_type_problems(json.loads(data_type.json()), name)
    # Spark 4.0.0 writes a top-level collated string to JSON as plain "string"; its SQL form keeps the COLLATE clause.
    # (A false positive, such as a quoted field name containing " COLLATE ", only rejects a harmless file.)
    if " COLLATE " in data_type.sql():
        problems.append(f"a collation on column {name}")
    return list(dict.fromkeys(problems))


def _metadata_problems(metadata: dict, column: str) -> list[str]:
    return [
        _KNOWN_METADATA_KEYS.get(key, f"column metadata {key!r} on column {{}}").format(column)
        for key in sorted(metadata.keys() - _COLUMN_METADATA_KEYS)
    ]


def _data_type_problems(data_type, column: str) -> list[str]:
    """Walks a data type's JSON form: nested struct fields' metadata, and collations (`string collate X`)."""
    problems = []
    if isinstance(data_type, str):
        if "collate" in data_type.lower():
            problems.append(f"a collation on column {column}")
    elif isinstance(data_type, dict):
        for field in data_type.get("fields", []):
            problems += _metadata_problems(field.get("metadata", {}), column)
            problems += _data_type_problems(field.get("type"), column)
        for key in ("elementType", "keyType", "valueType"):
            if key in data_type:
                problems += _data_type_problems(data_type[key], column)
    return problems


def _partitioning_problems(partitioning) -> list[str]:
    problems = []
    for i in range(partitioning.size()):
        transform = partitioning.apply(i)
        name = transform.name()
        arguments = [a.getClass().getSimpleName() for a in transform.arguments()]
        if (
            name.lower() not in ICEBERG_PARTITION_TRANSFORMS  # Spark keeps the name as written: BUCKET, Days, ...
            or not set(arguments) <= _TRANSFORM_ARGUMENTS
            or "FieldReference" not in arguments
        ):
            problems.append(f"the partition transform {name}({', '.join(arguments)})")
    return problems


def load_local_catalog(
    catalog_name: str, run_dir: LocalRunDir, config_overrides: dict[str, str] | None = None
) -> Catalog:
    """
    Loads a local Iceberg catalog using PyIceberg.
    Allows injecting config_overrides for testing.
    """
    props = {
        "type": "sql",
        "uri": run_dir.pyiceberg_uri,
        "warehouse": str(run_dir.warehouse),
        "py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO",
    }

    if config_overrides:
        props.update(config_overrides)

    return load_catalog(catalog_name, **props)
