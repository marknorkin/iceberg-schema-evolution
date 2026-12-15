import logging
import os
import tempfile
import urllib.parse
from pathlib import Path

from py4j.protocol import Py4JError
from pyiceberg.catalog import Catalog, load_catalog
from pyspark.errors import ParseException
from pyspark.sql import SparkSession

from iceberg_schema_evolution.catalogs.local.config import CONFIG, select_spark_line
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import DisallowedDDLError
from iceberg_schema_evolution.jars import resolve_local_jars

logger = logging.getLogger(__name__)


def _get_spark_jars_config() -> dict[str, str]:
    """
    Which jars: the Iceberg runtime built for the installed pyspark's Spark line (an unsupported pyspark fails
    here, before any JVM starts). Where Spark gets them from:
    - SCHEMA_EVOLUTION_JARS_DIR set: the pre-downloaded jars in that dir (no Ivy, no network).
    - otherwise: Ivy resolution of the Maven coordinates (repository configurable via
      spark.jars.repositories / spark.jars.ivySettings through --spark-conf).
    """
    line = select_spark_line()
    logger.debug(f"Spark line {line.spark}: {line.runtime_jar.coordinate}")
    jars_dir = os.environ.get(CONFIG.spark.JARS_DIR_ENV)
    if jars_dir:
        paths = resolve_local_jars(Path(jars_dir), line.jars)
        logger.info(f"📦 Using pre-downloaded Spark jars from {jars_dir}")
        return {
            "spark.jars": ",".join(str(p.resolve()) for p in paths),
            # spark-submit initialises Ivy settings even with no packages to resolve. It defaults to
            # $user.home/.ivy2, which is "?" for a UID without a passwd entry (e.g. OpenShift).
            "spark.jars.ivy": str(Path(tempfile.gettempdir()) / ".ivy2"),
        }
    return {"spark.jars.packages": line.packages}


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
    catalog_name: str, run_id: str, spark_config_overrides: dict[str, str] | None = None
) -> SparkSession:
    base_conf = {
        **_get_spark_jars_config(),
        "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
        f"spark.sql.catalog.{catalog_name}": "org.apache.iceberg.spark.SparkCatalog",
        f"spark.sql.catalog.{catalog_name}.catalog-impl": "org.apache.iceberg.jdbc.JdbcCatalog",
        "spark.sql.defaultCatalog": catalog_name,
        f"spark.sql.catalog.{catalog_name}.uri": CONFIG.local_ice_catalog.get_spark_uri(run_id),
        f"spark.sql.catalog.{catalog_name}.warehouse": CONFIG.local_ice_catalog.get_warehouse_path(run_id),
        f"spark.sql.catalog.{catalog_name}.cache-enabled": "false",
        # The session is local-only: binding to the LAN IP breaks driver self-connections
        # (e.g. jar fetch from its own file server) on hosts with network filtering/VPNs.
        "spark.driver.bindAddress": "127.0.0.1",
        "spark.driver.host": "127.0.0.1",
    }

    base_conf.update(_get_spark_proxy_config())

    # apply overrides (if any)
    if spark_config_overrides:
        base_conf.update(spark_config_overrides)

    # Set after the overrides so that no --spark-conf can turn it back on: with substitution, Spark expands ${...}
    # (including ${env:NAME} and ${system:prop}) anywhere in a statement, string literals included, before parsing,
    # so a schema file could copy the process environment into a comment or a property of the desired state.
    base_conf["spark.sql.variable.substitute"] = "false"

    builder = SparkSession.builder.appName("DesiredIcebergTargetSchemaParserApp")

    for key, value in base_conf.items():
        builder = builder.config(key, value)

    return builder.getOrCreate()


def apply_ddl_locally(spark: SparkSession, ddl_statement: str):
    """Apply a DDL statement in the given Spark session"""
    spark.sql(ddl_statement)


def apply_declared_ddl_locally(spark: SparkSession, ddl_statement: str):
    """Apply a DDL statement from a schema file, after checking how Spark itself reads it."""
    check_declared_ddl_with_spark(spark, ddl_statement)
    spark.sql(ddl_statement)


# Logical plans a schema file may produce. Everything else (CreateTableAsSelect, ReplaceTable, CreateTableLikeCommand,
# CreateTempViewUsing, views, functions, ...) is rejected.
_DECLARATIVE_PLANS = frozenset({"CreateTable", "CreateNamespace"})


def check_declared_ddl_with_spark(spark: SparkSession, ddl_statement: str) -> None:
    """
    Parses the statement with the session's own parser, which does not execute anything, and raises
    DisallowedDDLError unless it is a plain CREATE DATABASE or a CREATE TABLE of an Iceberg table without options,
    column defaults or generated columns.

    The loaders already check every statement with sqlglot (sql_parse), which gives precise error messages; this is the
    authoritative check, because it is Spark that executes the text: a difference between the two parsers cannot let
    anything else through.
    """
    try:
        plan = spark._jsparkSession.sessionState().sqlParser().parsePlan(ddl_statement)
    except ParseException as e:
        raise DisallowedDDLError(f"Spark could not parse the statement: {str(e).strip().splitlines()[0]}") from e

    plan_name = plan.getClass().getSimpleName()
    if plan_name not in _DECLARATIVE_PLANS:
        raise DisallowedDDLError(f"Spark reads this statement as {plan_name}, not as a declaration:\n {ddl_statement}")
    if plan_name == "CreateTable":
        _check_spark_create_table(plan, ddl_statement)


def _check_spark_create_table(plan, ddl_statement: str) -> None:
    spec = plan.tableSpec()
    provider = spec.provider()
    problems = []
    if provider.nonEmpty() and provider.get().lower() != "iceberg":
        problems.append(f"provider {provider.get()}")
    if spec.serde().nonEmpty():
        problems.append("a Hive SerDe/storage format")
    if not spec.optionExpression().options().isEmpty():
        problems.append("OPTIONS")
    if spec.external():
        problems.append("EXTERNAL")
    if spec.location().nonEmpty():
        problems.append("LOCATION")

    problems.extend(_column_problems(plan))

    if problems:
        raise DisallowedDDLError(f"Spark reads this CREATE TABLE with {', '.join(problems)}:\n {ddl_statement}")


# Column metadata keys that carry an expression: Spark 3.5 keeps defaults and generation expressions here.
_EXPRESSION_METADATA_KEYS = {
    "CURRENT_DEFAULT": "a DEFAULT value on column {}",
    "EXISTS_DEFAULT": "a DEFAULT value on column {}",
    "GENERATION_EXPRESSION": "a generated column {}",
}


def _column_problems(plan) -> list[str]:
    problems = []
    try:
        columns = plan.columns()  # Spark 4.x: ColumnDefinition, with these clauses as fields
    except Py4JError:
        columns = plan.tableSchema()  # Spark 3.5: StructField, with these clauses in the field metadata
    for i in range(columns.size()):
        column = columns.apply(i)
        name = column.name()
        if _optional_nonempty(column, "defaultValue"):
            problems.append(f"a DEFAULT value on column {name}")
        if _optional_nonempty(column, "generationExpression"):
            problems.append(f"a generated column {name}")
        if _optional_nonempty(column, "identityColumnSpec"):
            problems.append(f"an identity column {name}")
        metadata = column.metadata()
        problems.extend(what.format(name) for key, what in _EXPRESSION_METADATA_KEYS.items() if metadata.contains(key))
    return list(dict.fromkeys(problems))


def _optional_nonempty(java_object, method: str) -> bool:
    """`java_object.method()` is a non-empty Scala Option; False when this Spark version has no such method."""
    try:
        return bool(getattr(java_object, method)().nonEmpty())
    except Py4JError:
        return False


def load_local_catalog(catalog_name: str, run_id: str, config_overrides: dict[str, str] | None = None) -> Catalog:
    """
    Loads a local Iceberg catalog using PyIceberg.
    Allows injecting config_overrides for testing.
    """
    props = {
        "type": "sql",
        "uri": CONFIG.local_ice_catalog.get_pyiceberg_uri(run_id),
        "warehouse": CONFIG.local_ice_catalog.get_warehouse_path(run_id),
        "py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO",
    }

    if config_overrides:
        props.update(config_overrides)

    return load_catalog(catalog_name, **props)
