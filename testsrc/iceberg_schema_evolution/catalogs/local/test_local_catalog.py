import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pyspark.java_gateway
import pytest
from py4j.protocol import Py4JError

from iceberg_schema_evolution import termination
from iceberg_schema_evolution.catalogs.local.config import (
    CONFIG,
    SPARK_LINES,
    LocalRunDir,
    UnsupportedSparkError,
    local_run_dir,
    select_spark_line,
)
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import DisallowedDDLError
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_to_sql_convertor import SQLTemplates
from iceberg_schema_evolution.catalogs.local.local_catalog import (
    LocalStateError,
    _forget_previous_local_dirs,
    _gateway_stopped_if_launch_interrupted,
    _get_spark_proxy_config,
    apply_ddl_locally,
    apply_declared_ddl_locally,
    check_declared_ddl_with_spark,
    create_spark_session,
    load_local_catalog,
)
from iceberg_schema_evolution.jars import JarError
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType

# Mocked sessions never touch it.
RUN_DIR = LocalRunDir(Path("/nonexistent/iceberg-schema-evolution-test"))


def test_end_to_end_ddl_flow(spark_session, source_ice_catalog, source_test_catalog_name, unique_db_name):
    # given
    db_name = unique_db_name
    table_name = "test_table"

    create_db = f"CREATE DATABASE IF NOT EXISTS {source_test_catalog_name}.{db_name}"
    create_table = f"CREATE TABLE {source_test_catalog_name}.{db_name}.{table_name} (id INT, data STRING) USING iceberg"

    # when
    apply_ddl_locally(spark_session, create_db)
    apply_ddl_locally(spark_session, create_table)

    # then:
    identifier = f"{db_name}.{table_name}"
    assert source_ice_catalog.table_exists(identifier) is True


def test_load_local_catalog_uses_only_driver_arguments():
    # The real URI, not a patched catalog: SQLAlchemy warns (an error under pytest's filterwarnings) about any query
    # argument its pysqlite driver would silently ignore.
    with local_run_dir() as run_dir:
        catalog = load_local_catalog("local_uri_check", run_dir)
        assert catalog.engine.url.query == {"timeout": "30"}
        assert catalog.list_namespaces() == []
        assert Path(catalog.engine.url.database) == run_dir.sqlite_db


def test_no_proxy_environment():
    """Verify that an empty environment returns an empty config."""
    with mock.patch.dict(os.environ, {}, clear=True):
        config = _get_spark_proxy_config()
        assert config == {}


def test_http_proxy_standard():
    """Verify parsing of a standard http_proxy URL."""
    env_vars = {"http_proxy": "http://proxy.company.com:8080"}

    with mock.patch.dict(os.environ, env_vars, clear=True):
        config = _get_spark_proxy_config()

        driver_opts = config["spark.driver.extraJavaOptions"]
        assert "-Dhttp.proxyHost=proxy.company.com" in driver_opts
        assert "-Dhttp.proxyPort=8080" in driver_opts
        # Ensure Ivy debug is appended
        assert "-Divy.message.logger.level=4" in driver_opts


def test_https_proxy_standard():
    """Verify parsing of a standard https_proxy URL."""
    env_vars = {"HTTPS_PROXY": "http://secure-proxy.company.com:8443"}

    with mock.patch.dict(os.environ, env_vars, clear=True):
        config = _get_spark_proxy_config()

        driver_opts = config["spark.driver.extraJavaOptions"]
        assert "-Dhttps.proxyHost=secure-proxy.company.com" in driver_opts
        assert "-Dhttps.proxyPort=8443" in driver_opts


def test_proxy_without_scheme():
    """
    Edge Case: Verify it handles 'localhost:9000' without 'http://'.
    Python's urlparse acts differently if scheme is missing, so your logic handles this manually.
    """
    env_vars = {"http_proxy": "localhost:9000"}

    with mock.patch.dict(os.environ, env_vars, clear=True):
        config = _get_spark_proxy_config()

        driver_opts = config["spark.driver.extraJavaOptions"]
        assert "-Dhttp.proxyHost=localhost" in driver_opts
        assert "-Dhttp.proxyPort=9000" in driver_opts


def test_proxy_default_ports():
    """Verify it defaults to 80 for HTTP and 443 for HTTPS if ports are missing."""
    env_vars = {"http_proxy": "http://proxy.com", "https_proxy": "https://secure.com"}

    with mock.patch.dict(os.environ, env_vars, clear=True):
        config = _get_spark_proxy_config()
        opts = config["spark.driver.extraJavaOptions"]

        # HTTP Defaults
        assert "-Dhttp.proxyHost=proxy.com" in opts
        assert "-Dhttp.proxyPort=80" in opts

        # HTTPS Defaults
        assert "-Dhttps.proxyHost=secure.com" in opts
        assert "-Dhttps.proxyPort=443" in opts


def test_no_proxy_formatting():
    """
    Critical: Verify that comma-separated lists (Linux standard)
    are converted to pipe-separated lists (Java standard).
    """
    env_vars = {"http_proxy": "http://proxy.com:80", "no_proxy": "localhost,127.0.0.1,.local,artifactory.internal"}

    with mock.patch.dict(os.environ, env_vars, clear=True):
        config = _get_spark_proxy_config()
        opts = config["spark.driver.extraJavaOptions"]

        # Check for the replacement
        expected_noproxy = '-Dhttp.nonProxyHosts="localhost|127.0.0.1|.local|artifactory.internal"'
        assert expected_noproxy in opts


def test_full_configuration_structure():
    """Verify the dictionary structure and that keys match Spark expectations."""
    env_vars = {"http_proxy": "http://10.0.0.1:3128"}

    with mock.patch.dict(os.environ, env_vars, clear=True):
        config = _get_spark_proxy_config()

        # Must return both driver and executor options
        assert "spark.driver.extraJavaOptions" in config
        assert "spark.executor.extraJavaOptions" in config

        # They should be identical
        assert config["spark.driver.extraJavaOptions"] == config["spark.executor.extraJavaOptions"]

        # Check full string composition
        expected_str = "-Dhttp.proxyHost=10.0.0.1 -Dhttp.proxyPort=3128 -Divy.message.logger.level=4"
        assert config["spark.driver.extraJavaOptions"] == expected_str


def test_create_spark_session_binds_driver_to_loopback():
    """The local session must not bind to the LAN IP; overrides still take precedence."""
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder

    with (
        mock.patch.dict(os.environ, {}, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", RUN_DIR, spark_config_overrides={"spark.driver.host": "override-host"})

    applied = {c.args[0]: c.args[1] for c in builder.config.call_args_list}
    assert applied["spark.driver.bindAddress"] == "127.0.0.1"
    assert applied["spark.driver.host"] == "override-host"
    builder.getOrCreate.assert_called_once()


CACHE_DIR = Path("/home/u/.cache/iceberg-schema-evolution/jars")


@pytest.fixture(autouse=True)
def cached_jars(monkeypatch):
    """
    The default jars source, without the network: the fake returns the line's jars as if they were cached (jars.py's
    tests cover the cache itself). Session-scoped Spark fixtures are set up before this one, with the real cache.
    """
    calls = []

    def fake(line):
        calls.append(line)
        return [CACHE_DIR / line.spark / jar.file_name for jar in line.jars]

    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.local_catalog.cached_jars", fake)
    return calls


def _applied_spark_conf(env: dict[str, str]) -> dict[str, str]:
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", RUN_DIR)
    return {c.args[0]: c.args[1] for c in builder.config.call_args_list}


def test_create_spark_session_loads_verified_jars_from_the_user_cache_by_default(cached_jars):
    line = select_spark_line()
    applied = _applied_spark_conf({})

    assert cached_jars == [line]
    expected = [str((CACHE_DIR / line.spark / jar.file_name).resolve()) for jar in line.jars]
    assert applied["spark.jars"].split(",") == expected
    assert "spark.jars.packages" not in applied
    assert applied["spark.jars.ivy"] == str(RUN_DIR.ivy_dir)  # nothing for Ivy to resolve: no ~/.ivy2


def test_create_spark_session_resolves_through_ivy_only_when_asked(cached_jars):
    packages = select_spark_line().packages
    applied = _applied_with_overrides({"spark.jars.packages": packages})

    assert cached_jars == []  # nothing downloaded or loaded besides what Ivy resolves
    assert applied["spark.jars.packages"] == packages
    assert "spark.jars" not in applied
    assert "spark.jars.ivy" not in applied  # Ivy keeps its own cache (~/.ivy2)


@pytest.mark.parametrize("key", ["spark.jars.repositories", "spark.jars.ivySettings"])
def test_ivy_repository_settings_without_the_opt_in_fail_at_once(key, cached_jars):
    """The pre-cache mirror setup would be ignored and the run would reach Maven Central: say so instead."""
    with pytest.raises(JarError, match=rf"{key} only applies when Spark's Ivy resolves.*MAVEN_REPO_URL.*jars packages"):
        _applied_with_overrides({key: "https://nexus.example.com/maven"})
    assert cached_jars == []


def test_ivy_repository_settings_are_fine_with_the_opt_in_or_a_jars_dir(tmp_path, monkeypatch):
    mirror = {"spark.jars.repositories": "https://nexus.example.com/maven"}
    applied = _applied_with_overrides({**mirror, "spark.jars.packages": select_spark_line().packages})
    assert applied["spark.jars.repositories"] == mirror["spark.jars.repositories"]

    for jar in select_spark_line().jars:
        (tmp_path / jar.file_name).write_bytes(b"jar")
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    with (
        mock.patch.dict(os.environ, {CONFIG.spark.JARS_DIR_ENV: str(tmp_path)}, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", RUN_DIR, spark_config_overrides=mirror)  # nothing to resolve: harmless


def test_ivy_packages_without_the_tools_jars_fail_at_once(cached_jars):
    line = select_spark_line()
    runtime, sqlite = (jar.coordinate for jar in line.jars)
    with pytest.raises(JarError, match=re.escape(f"must include {runtime}, {sqlite}.")):
        _applied_with_overrides({"spark.jars.packages": "org.slf4j:slf4j-api:2.0.16"})
    with pytest.raises(JarError, match=re.escape(f"must include {sqlite}. ") + ".*jars packages"):
        _applied_with_overrides({"spark.jars.packages": runtime})
    assert cached_jars == []


def test_ivy_packages_may_add_packages_and_choose_versions():
    line = select_spark_line()
    runtime, sqlite = line.jars
    packages = f"org.slf4j:slf4j-api:2.0.16, {runtime.group}:{runtime.artifact}:9.9.9 ,{sqlite.coordinate}"
    assert _applied_with_overrides({"spark.jars.packages": packages})["spark.jars.packages"] == packages


def test_create_spark_session_fails_before_the_launch_when_the_cache_cannot_be_filled(monkeypatch):
    def offline(line):
        raise JarError("Failed to download: offline")

    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.local_catalog.cached_jars", offline)
    builder = mock.MagicMock()
    with (
        mock.patch.dict(os.environ, {}, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        with pytest.raises(JarError, match="offline"):
            create_spark_session("cat", RUN_DIR)
    builder.getOrCreate.assert_not_called()


@pytest.mark.parametrize("line", SPARK_LINES, ids=lambda line: line.spark)
def test_create_spark_session_uses_the_runtime_of_the_installed_pyspark(line, monkeypatch):
    monkeypatch.setattr(
        "iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: f"{line.spark}.9"
    )
    applied = _applied_spark_conf({})
    assert Path(applied["spark.jars"].split(",")[0]).name == line.runtime_jar.file_name


def test_create_spark_session_rejects_an_unsupported_pyspark_before_starting_spark(monkeypatch):
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: "3.4.4")
    with pytest.raises(UnsupportedSparkError, match=r"pyspark 3\.4\.4 is not supported.*3\.5"):
        _applied_spark_conf({})


def test_create_spark_session_uses_jars_dir_without_ivy_or_the_cache(tmp_path, cached_jars):
    for jar in select_spark_line().jars:
        (tmp_path / jar.file_name).write_bytes(b"jar")

    applied = _applied_spark_conf({CONFIG.spark.JARS_DIR_ENV: str(tmp_path)})

    assert "spark.jars.packages" not in applied
    assert applied["spark.jars.ivy"] == str(RUN_DIR.ivy_dir)
    expected = [str((tmp_path / j.file_name).resolve()) for j in select_spark_line().jars]
    assert applied["spark.jars"].split(",") == expected
    assert cached_jars == []


def test_create_spark_session_fails_fast_when_jars_dir_is_incomplete(tmp_path):
    with pytest.raises(JarError, match=select_spark_line().runtime_jar.file_name):
        _applied_spark_conf({CONFIG.spark.JARS_DIR_ENV: str(tmp_path)})


def test_create_spark_session_turns_off_variable_substitution_even_against_overrides():
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    with (
        mock.patch.dict(os.environ, {}, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", RUN_DIR, spark_config_overrides={"spark.sql.variable.substitute": "true"})

    applied = {c.args[0]: c.args[1] for c in builder.config.call_args_list}
    assert applied["spark.sql.variable.substitute"] == "false"


def _applied_with_overrides(overrides: dict[str, str]) -> dict[str, str]:
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    with (
        mock.patch.dict(os.environ, {}, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", RUN_DIR, spark_config_overrides=overrides)
    return {c.args[0]: c.args[1] for c in builder.config.call_args_list}


def test_create_spark_session_keeps_all_local_state_in_the_run_dir():
    applied = _applied_spark_conf({})

    assert applied["spark.sql.catalog.cat.uri"] == RUN_DIR.spark_uri
    assert RUN_DIR.spark_uri.startswith(f"jdbc:sqlite:{RUN_DIR.sqlite_db}?")
    assert applied["spark.sql.catalog.cat.warehouse"] == str(RUN_DIR.warehouse)
    assert applied["spark.local.dir"] == str(RUN_DIR.spark_local_dir)
    for key in ("spark.sql.catalog.cat.warehouse", "spark.local.dir"):
        assert Path(applied[key]).is_relative_to(RUN_DIR.root)


def test_create_spark_session_disables_the_ui_unless_overridden():
    assert _applied_spark_conf({})["spark.ui.enabled"] == "false"
    # A user who wants the UI (e.g. to debug a slow run) can still turn it on.
    assert _applied_with_overrides({"spark.ui.enabled": "true"})["spark.ui.enabled"] == "true"


def test_local_spark_session_runs_without_a_ui(spark_session):
    assert spark_session.conf.get("spark.ui.enabled") == "false"
    assert spark_session.sparkContext.uiWebUrl is None


def test_local_spark_session_keeps_variable_references_literal(spark_session, source_test_catalog_name, unique_db_name):
    """
    Spark expands ${env:...} / ${system:...} before parsing when substitution is on, string literals included. The
    loaders reject such text, so this goes straight to Spark: if substitution were on, the stored values would be the
    JVM's PATH and java.version.
    """
    # given
    db = f"{source_test_catalog_name}.{unique_db_name}"
    apply_declared_ddl_locally(spark_session, f"CREATE DATABASE {db} COMMENT '${{env:PATH}}'")
    sql_ddl = (
        f"CREATE TABLE {db}.from_sql (id BIGINT COMMENT '${{env:PATH}}') USING iceberg "
        f"COMMENT '${{system:java.version}}' TBLPROPERTIES ('k' = '${{env:PATH}}')"
    )
    yaml_ddl = SQLTemplates.TABLE_DDL_TEMPLATE.render(  # the YAML rendering, without convert()'s checks
        database_name=unique_db_name,  # the session's default catalog is the source catalog
        table_name="from_yaml",
        columns=[{"name": "id", "type": "bigint", "comment": "${env:PATH}"}],
        comment="${system:java.version}",
        properties={"k": "${env:PATH}"},
    )

    # when
    apply_declared_ddl_locally(spark_session, sql_ddl)
    apply_declared_ddl_locally(spark_session, yaml_ddl)

    # then
    db_rows = {r[0]: r[1] for r in spark_session.sql(f"DESCRIBE DATABASE EXTENDED {db}").collect()}
    assert db_rows["Comment"] == "${env:PATH}"
    for table in ("from_sql", "from_yaml"):
        assert spark_session.table(f"{db}.{table}").schema["id"].metadata["comment"] == "${env:PATH}"
        rows = {r[0]: r[1] for r in spark_session.sql(f"DESCRIBE TABLE EXTENDED {db}.{table}").collect()}
        assert rows["Comment"] == "${system:java.version}"
        assert spark_session.sql(f"SHOW TBLPROPERTIES {db}.{table} ('k')").collect()[0][1] == "${env:PATH}"
    assert spark_session.conf.get("spark.sql.variable.substitute") == "false"


@pytest.mark.parametrize("object_type", IcebergSupportedObjectType)
def test_apply_declared_ddl_locally_refuses_a_name_that_spark_reads_differently(
    spark_session, source_test_catalog_name, unique_db_name, object_type
):
    is_table = object_type is IcebergSupportedObjectType.TABLE
    name = f"{source_test_catalog_name}.{unique_db_name}" + (".t" if is_table else "")
    ddl = f"CREATE TABLE {name} (id INT) USING iceberg" if is_table else f"CREATE DATABASE {name}"
    read_by_loader = IcebergIdentifier(source_test_catalog_name, "other", "t" if is_table else None, object_type)

    with pytest.raises(DisallowedDDLError, match=rf"\(in wrong\.sql\): Spark reads the name as {name}\."):
        apply_declared_ddl_locally(spark_session, ddl, (read_by_loader, Path("wrong.sql")))

    assert not spark_session.catalog.databaseExists(f"{source_test_catalog_name}.{unique_db_name}")


def test_apply_declared_ddl_locally_does_not_run_rejected_statements(spark_session, source_test_catalog_name):
    # given: a statement Spark would execute as a query
    ddl = f"CREATE TABLE {source_test_catalog_name}.no_such_db.t USING iceberg AS SELECT 1 AS id"

    # then: rejected from the parsed plan, before anything runs
    with pytest.raises(DisallowedDDLError, match="CreateTableAsSelect"):
        apply_declared_ddl_locally(spark_session, ddl)


@pytest.mark.parametrize(
    ("ddl", "match"),
    [
        ("CREATE TABLE db.t (id INT) USING iceberg OPTIONS ('k' = 'v')", "OPTIONS"),
        ("CREATE TABLE db.t (id INT) USING parquet", "provider parquet"),
        (
            "CREATE TABLE db.t (id INT) USING iceberg TBLPROPERTIES ('team'='x', 'S3.\\u0065ndpoint'='http://h')",
            r"refused properties: properties \['S3\.endpoint'\] are not allowed .* 'S3\.endpoint': Use --s3-endpoint\.",
        ),
        (
            "CREATE TABLE db.t (id INT) USING iceberg TBLPROPERTIES ('demo.\\u0070assword'='sentinel')",
            r"refused properties: properties \['demo\.password'\] are not allowed",
        ),
        (
            "CREATE DATABASE db WITH DBPROPERTIES ('demo.\\u0070assword'='sentinel')",
            r"refused properties: properties \['demo\.password'\] are not allowed",
        ),
        (
            "CREATE DATABASE db WITH DBPROPERTIES ('s3.proxy\\u002duri'='sentinel')",
            r"refused properties: properties \['s3\.proxy-uri'\] are not allowed .* does not read them from a database",
        ),
        ("CREATE TABLE db.t (id INT) STORED AS PARQUET", "Hive SerDe"),
        ("CREATE EXTERNAL TABLE db.t (id INT) LOCATION 's3://b/t'", "EXTERNAL, LOCATION"),
        ("CREATE TABLE db.t (id INT DEFAULT 1) USING iceberg", "DEFAULT value on column id"),
        ("CREATE TABLE db.t (id INT GENERATED ALWAYS AS (1)) USING iceberg", "generated column id"),
        ("CREATE TABLE db.t (id INT); CREATE TABLE db.u (id INT)", "could not parse"),
        ("CREATE VIEW db.v AS SELECT 1", "as Create"),
        # Spark 4.1 parses constraints, 4.x collations and CLUSTER BY into a CreateTable; older lines cannot parse them
        ("CREATE TABLE db.t (id INT, CONSTRAINT c CHECK (id > 0)) USING iceberg", "table constraints|could not parse"),
        ("CREATE TABLE db.t (id INT PRIMARY KEY) USING iceberg", "table constraints|could not parse"),
        ("CREATE TABLE db.t (s STRING COLLATE UTF8_LCASE) USING iceberg", "collation on column s|could not parse"),
        ("CREATE TABLE db.t (s STRUCT<x: STRING COLLATE UTF8_LCASE>) USING iceberg", "collation on column s|could not"),
        (
            "CREATE TABLE db.t (s ARRAY<STRING COLLATE UNICODE_CI>) USING iceberg",
            "collation on column s|could not parse",
        ),
        (
            "CREATE TABLE db.t (m MAP<STRING, STRING COLLATE UNICODE_CI>) USING iceberg",
            "collation on column m|could not",
        ),
        (
            "CREATE TABLE db.t (s STRING) USING iceberg DEFAULT COLLATION UTF8_LCASE",
            "DEFAULT COLLATION|could not parse",
        ),
        ("CREATE TABLE db.t (id INT) USING iceberg CLUSTER BY (id)", r"transform cluster_by|could not parse"),
        ("CREATE TABLE db.t (id INT) USING iceberg PARTITIONED BY (java_method('a', 'b'))", "transform java_method"),
        ("CREATE TABLE db.t (id INT) USING iceberg PARTITIONED BY (truncate(4, 2))", "transform truncate"),
    ],
)
def test_check_declared_ddl_with_spark_reports_what_it_found(spark_session, ddl, match):
    with pytest.raises(DisallowedDDLError, match=match):
        check_declared_ddl_with_spark(spark_session, ddl)


# --- The Spark check fails closed: fakes stand in for Spark's plan objects -------------------------------------------


class _FakeClass:
    def __init__(self, name: str, fields: list[str]):
        self._name, self._fields = name, fields

    def getName(self):
        return self._name

    def getSimpleName(self):
        return self._name.rsplit(".", 1)[-1]

    def getDeclaredFields(self):
        return [mock.Mock(**{"getName.return_value": f}) for f in self._fields]


class _FakeSeq:
    def __init__(self, items):
        self._items = items

    def size(self):
        return len(self._items)

    def apply(self, i):
        return self._items[i]

    def isEmpty(self):
        return not self._items


def _empty_option():
    return mock.Mock(**{"nonEmpty.return_value": False})


def _fake_create_table(spec_fields: list[str], column) -> mock.Mock:
    spec = mock.Mock()
    spec.getClass.return_value = _FakeClass("UnresolvedTableSpec", spec_fields)
    for option in ("provider", "serde", "location", "collation"):
        getattr(spec, option).return_value = _empty_option()
    spec.external.return_value = False
    spec.properties.return_value.keysIterator.return_value.hasNext.return_value = False
    spec.optionExpression.return_value.options.return_value = _FakeSeq([])
    spec.constraints.return_value = _FakeSeq([])

    plan = mock.Mock()
    plan.getClass.return_value = _FakeClass(
        "org.apache.spark.sql.catalyst.plans.logical.CreateTable",
        ["name", "columns", "tableSchema", "partitioning", "tableSpec", "ignoreIfExists"],
    )
    plan.name.return_value.nameParts.return_value = _FakeSeq(["db", "t"])
    plan.tableSpec.return_value = spec
    plan.columns.return_value = _FakeSeq([column])
    plan.partitioning.return_value = _FakeSeq([])
    return plan


def _fake_column(**overrides) -> mock.Mock:
    column = mock.Mock()
    column.name.return_value = "id"
    column.getClass.return_value = _FakeClass(
        "ColumnDefinition",
        ["name", "dataType", "nullable", "comment", "metadata", "defaultValue", "generationExpression"],
    )
    column.defaultValue.return_value = _empty_option()
    column.generationExpression.return_value = _empty_option()
    column.metadata.return_value.json.return_value = "{}"
    column.dataType.return_value.json.return_value = '"integer"'
    column.dataType.return_value.sql.return_value = "INT"
    for name, value in overrides.items():
        setattr(column, name, value)
    return column


def _spark_parsing_to(plan) -> mock.Mock:
    spark = mock.Mock()
    spark._jsparkSession.sessionState.return_value.sqlParser.return_value.parsePlan.return_value = plan
    return spark


def test_spark_check_accepts_a_fake_plan_with_only_known_fields():
    plan = _fake_create_table(["properties", "provider", "comment", "location", "external"], _fake_column())
    check_declared_ddl_with_spark(_spark_parsing_to(plan), "CREATE TABLE t (id INT)")


def test_spark_check_rejects_an_unknown_table_spec_field():
    # e.g. a clause a later Spark release adds to the table spec: rejected until a rule for it is written
    plan = _fake_create_table(["properties", "provider", "newClause"], _fake_column())
    with pytest.raises(DisallowedDDLError, match="unrecognized table spec field 'newClause'"):
        check_declared_ddl_with_spark(_spark_parsing_to(plan), "CREATE TABLE t (id INT)")


def test_spark_check_rejects_an_unknown_column_field():
    column = _fake_column()
    column.getClass.return_value = _FakeClass("ColumnDefinition", ["name", "dataType", "defaultExpression"])
    with pytest.raises(DisallowedDDLError, match="unrecognized column field 'defaultExpression' on column id"):
        check_declared_ddl_with_spark(_spark_parsing_to(_fake_create_table([], column)), "CREATE TABLE t (id INT)")


def test_spark_check_fails_closed_when_an_accessor_fails():
    # a renamed or broken accessor rejects the statement instead of skipping the rule
    broken = mock.Mock(side_effect=Py4JError("Method defaultValue([]) does not exist"))
    plan = _fake_create_table([], _fake_column(defaultValue=broken))
    with pytest.raises(DisallowedDDLError, match="could not be checked"):
        check_declared_ddl_with_spark(_spark_parsing_to(plan), "CREATE TABLE t (id INT)")


def test_spark_check_rejects_an_unknown_plan_class_with_the_same_simple_name():
    plan = _fake_create_table([], _fake_column())
    plan.getClass.return_value = _FakeClass("org.example.CreateTable", [])
    with pytest.raises(DisallowedDDLError, match="as CreateTable, not as a declaration"):
        check_declared_ddl_with_spark(_spark_parsing_to(plan), "CREATE TABLE t (id INT)")


def test_spark_check_finds_a_collation_that_only_the_sql_form_shows():
    # Spark 4.0.0: a top-level collated string serializes to JSON as plain "string"
    column = _fake_column()
    column.dataType.return_value.json.return_value = '"string"'
    column.dataType.return_value.sql.return_value = "STRING COLLATE UTF8_LCASE"
    with pytest.raises(DisallowedDDLError, match="a collation on column id"):
        check_declared_ddl_with_spark(_spark_parsing_to(_fake_create_table([], column)), "CREATE TABLE t (id STRING)")


_CREDENTIAL_ENV = {
    "AWS_ACCESS_KEY_ID": "a",
    "AWS_SECRET_ACCESS_KEY": "b",
    "AWS_SESSION_TOKEN": "c",
    "AWS_ROLE_ARN": "arn:aws:iam::1:role/r",
    "AWS_WEB_IDENTITY_TOKEN_FILE": "/var/run/token",
    "PGPASSWORD": "pg",
    "PGPASSFILE": "/home/u/.pgpass",
    "MAVEN_REPO_URL": "https://user:token@nexus.example.com/maven",
}


@pytest.mark.parametrize("launch_fails", [False, True], ids=["launched", "launch-failed"])
def test_create_spark_session_starts_the_jvm_without_credential_env(launch_fails):
    """PySpark copies os.environ when it starts the JVM: AWS_* and PG* must be absent then, and back afterwards."""
    seen_at_launch = {}

    def get_or_create():
        seen_at_launch.update(os.environ)
        if launch_fails:
            raise RuntimeError("JVM failed to start")
        return mock.sentinel.session

    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    builder.getOrCreate.side_effect = get_or_create
    env = {**_CREDENTIAL_ENV, "PATH": "/bin", "JAVA_HOME": "/opt/java"}
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        if launch_fails:
            with pytest.raises(RuntimeError):
                create_spark_session("cat", RUN_DIR)
        else:
            assert create_spark_session("cat", RUN_DIR) is mock.sentinel.session
        after = dict(os.environ)

    assert seen_at_launch == {"PATH": "/bin", "JAVA_HOME": "/opt/java"}
    assert after == env


_TWO_SESSIONS_SCRIPT = """
import json, sys
from pathlib import Path
from iceberg_schema_evolution.catalogs.local.config import LocalRunDir
from iceberg_schema_evolution.catalogs.local.local_catalog import create_spark_session

base, result = Path(sys.argv[1]), []
for name in ("first", "second"):
    run_dir = LocalRunDir(base / name)
    run_dir.root.mkdir(mode=0o700)
    with create_spark_session("cat", run_dir, {"spark.sql.catalog.cat.uri": f"jdbc:sqlite:{base / name}.db"}) as spark:
        utils = getattr(getattr(spark._jvm.org.apache.spark.util, "Utils$"), "MODULE$")
        dirs = list(utils.getOrCreateLocalRootDirs(spark.sparkContext._jsc.sc().conf()))
        result.append({"dirs": dirs, "ui": spark.conf.get("spark.ui.enabled"), "url": spark.sparkContext.uiWebUrl})
print("RESULT " + json.dumps(result))
"""


def test_a_later_session_in_the_same_jvm_uses_its_own_run_dir(tmp_path):
    """
    Spark caches spark.local.dir per JVM: each session must use the dir of its own run, not the first one's (which
    that run has removed). A separate process, as this worker's JVM already has an active session.
    """
    # Same lock as conftest's session helper: Spark sessions start one at a time.
    with open(Path(tempfile.gettempdir()) / "iceberg-schema-evolution-spark-start.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.run(
            [sys.executable, "-c", _TWO_SESSIONS_SCRIPT, str(tmp_path)], capture_output=True, text=True, timeout=300
        )
    assert proc.returncode == 0, proc.stderr[-4000:]
    (line,) = [x for x in proc.stdout.splitlines() if x.startswith("RESULT ")]
    first, second = json.loads(line.removeprefix("RESULT "))

    assert [Path(d).parent for d in first["dirs"]] == [tmp_path / "first" / "spark-local"]
    assert [Path(d).parent for d in second["dirs"]] == [tmp_path / "second" / "spark-local"]
    assert first["ui"] == second["ui"] == "false"
    assert first["url"] is None and second["url"] is None


def test_forget_previous_local_dirs_only_without_an_active_context(monkeypatch):
    jvm = mock.MagicMock()
    module = "iceberg_schema_evolution.catalogs.local.local_catalog.SparkContext"
    clear = getattr(getattr(jvm.org.apache.spark.util, "Utils$"), "MODULE$").clearLocalRootDirs

    monkeypatch.setattr(f"{module}._jvm", None)
    _forget_previous_local_dirs()  # no JVM yet: nothing to do

    monkeypatch.setattr(f"{module}._jvm", jvm)
    monkeypatch.setattr(f"{module}._active_spark_context", mock.sentinel.active)
    _forget_previous_local_dirs()
    clear.assert_not_called()  # getOrCreate will return the active session, whose dirs are its own

    monkeypatch.setattr(f"{module}._active_spark_context", None)
    _forget_previous_local_dirs()
    clear.assert_called_once_with()


def test_create_spark_session_finishes_the_launch_then_stops_on_sigterm():
    """A SIGTERM during getOrCreate is acted on after it: the session that was started is stopped, then SystemExit."""
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    session = mock.MagicMock()

    def launch():
        signal.raise_signal(signal.SIGTERM)  # arrives mid-launch
        return session  # the launch still completes

    builder.getOrCreate.side_effect = launch
    with (
        mock.patch.dict(os.environ, {}, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
        termination.sigterm_unwinds(),
        pytest.raises(SystemExit) as exit_info,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", RUN_DIR)

    assert exit_info.value.code == 143
    session.stop.assert_called_once_with()


_SIGTERM_DURING_LAUNCH_SCRIPT = """
import os, signal, sys
from pathlib import Path
import pyspark.java_gateway
from iceberg_schema_evolution import termination
from iceberg_schema_evolution.catalogs.local.config import LocalRunDir
from iceberg_schema_evolution.catalogs.local.local_catalog import create_spark_session

popen = pyspark.java_gateway.Popen

class SignalledRightAfterSpawn(popen):
    # SIGTERM lands just as the gateway JVM has been spawned: the window in which an unwinding launch orphans it.
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        print(f"SPAWNED {self.pid}", flush=True)
        os.kill(os.getpid(), signal.SIGTERM)

pyspark.java_gateway.Popen = SignalledRightAfterSpawn
run_dir = LocalRunDir(Path(sys.argv[1]))
with termination.sigterm_unwinds():
    create_spark_session("cat", run_dir, {"spark.sql.catalog.cat.uri": f"jdbc:sqlite:{run_dir.root}/c.db"})
print("NOT TERMINATED", flush=True)
"""


def _processes_mentioning(text: str) -> list[str]:
    ps = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True)
    return [line for line in ps.stdout.splitlines() if text in line]


def test_sigterm_during_the_gateway_launch_leaves_no_jvm_behind(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    out, err = tmp_path / "stdout", tmp_path / "stderr"
    # Files, not pipes: an orphaned JVM inherits them and would hold a pipe open, hanging the test instead of failing.
    with (
        open(Path(tempfile.gettempdir()) / "iceberg-schema-evolution-spark-start.lock", "w") as lock,
        open(out, "w") as stdout,
        open(err, "w") as stderr,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        returncode = subprocess.run(
            [sys.executable, "-c", _SIGTERM_DURING_LAUNCH_SCRIPT, str(run_dir)],
            stdout=stdout,
            stderr=stderr,
            timeout=300,
        ).returncode
    assert "SPAWNED" in out.read_text(), err.read_text()[-4000:]
    assert "NOT TERMINATED" not in out.read_text()
    assert returncode == 143, err.read_text()[-4000:]

    # The JVM's command line carries the run dir (spark.local.dir): none may outlive the CLI. A JVM whose launch was
    # finished exits within seconds of its parent; an orphaned one never does.
    deadline = time.monotonic() + 30
    while (left := _processes_mentioning(str(run_dir))) and time.monotonic() < deadline:
        time.sleep(1)
    for line in left:  # don't leak a JVM from a failed test
        os.kill(int(line.split()[0]), signal.SIGKILL)
    assert left == []


def _sleeper(*statements: str) -> subprocess.Popen:
    """A stand-in for the gateway process, started the way launch_gateway starts it."""
    code = "; ".join(["import signal, sys, time", *statements, "print('up', flush=True)", "time.sleep(60)"])
    proc = getattr(pyspark.java_gateway, "Popen")(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    assert proc.stdout.readline() == b"up\n"  # its signal handlers are in place
    proc.stdout.close()
    return proc


def _reap(processes: list[subprocess.Popen]) -> None:
    for proc in processes:
        proc.kill()
        proc.wait()
        proc.stdin.close()


@pytest.fixture
def no_gateway(monkeypatch):
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.local_catalog.SparkContext._gateway", None)


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), SystemExit(130), RuntimeError("JVM failed to start")])
def test_an_interrupted_launch_stops_the_gateway_process(interruption, no_gateway):
    popen = getattr(pyspark.java_gateway, "Popen")
    launched = []

    with pytest.raises(type(interruption)), _gateway_stopped_if_launch_interrupted():
        launched.append(_sleeper())
        raise interruption

    (proc,) = launched
    assert proc.returncode == -signal.SIGTERM  # stopped and reaped
    assert proc.stdin.closed
    assert getattr(pyspark.java_gateway, "Popen") is popen


def test_an_interrupted_launch_kills_a_gateway_process_that_ignores_sigterm(no_gateway, monkeypatch):
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.local_catalog._GATEWAY_STOP_TIMEOUT_SECONDS", 0.5)
    launched = []

    with pytest.raises(KeyboardInterrupt), _gateway_stopped_if_launch_interrupted():
        launched.append(_sleeper("signal.signal(signal.SIGTERM, signal.SIG_IGN)"))
        raise KeyboardInterrupt

    assert launched[0].returncode == -signal.SIGKILL


def test_a_second_interrupt_while_stopping_still_stops_every_gateway_process(no_gateway):
    """A second Ctrl-C during the wait for the first process: it is killed, and the next one is still stopped."""
    launched = []

    with pytest.raises(KeyboardInterrupt, match="second"), _gateway_stopped_if_launch_interrupted():
        first = _sleeper("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
        wait = first.wait

        def interrupted_wait(timeout=None):
            if timeout is not None:
                raise KeyboardInterrupt("second")
            return wait()

        first.wait = interrupted_wait
        launched += [first, _sleeper()]
        raise KeyboardInterrupt("first")

    assert [proc.returncode for proc in launched] == [-signal.SIGKILL, -signal.SIGTERM]
    assert all(proc.stdin.closed for proc in launched)


def test_a_failure_after_the_launch_keeps_the_gateway_pyspark_owns(monkeypatch):
    """Once launch_gateway has returned, the JVM is PySpark's (it exits when this process does): leave it running."""
    launched = []
    try:
        with pytest.raises(RuntimeError), _gateway_stopped_if_launch_interrupted():
            launched.append(_sleeper())
            monkeypatch.setattr(
                "iceberg_schema_evolution.catalogs.local.local_catalog.SparkContext._gateway",
                SimpleNamespace(proc=launched[0]),
            )
            raise RuntimeError("SparkContext failed after the gateway started")
        assert launched[0].poll() is None
    finally:
        _reap(launched)


def test_a_successful_launch_leaves_the_gateway_running(no_gateway):
    popen = getattr(pyspark.java_gateway, "Popen")
    launched = []
    try:
        with _gateway_stopped_if_launch_interrupted():
            launched.append(_sleeper())
        assert launched[0].poll() is None
        assert getattr(pyspark.java_gateway, "Popen") is popen
    finally:
        _reap(launched)


def test_a_second_interrupt_before_the_wait_still_kills_the_gateway_process(no_gateway):
    """A second Ctrl-C can land before the wait too (here: in terminate): the process is killed, never left running."""
    launched = []

    with pytest.raises(KeyboardInterrupt, match="second"), _gateway_stopped_if_launch_interrupted():
        proc = _sleeper("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
        proc.terminate = mock.Mock(side_effect=KeyboardInterrupt("second"))
        launched.append(proc)
        raise KeyboardInterrupt("first")

    assert launched[0].returncode == -signal.SIGKILL


def test_a_popen_interrupted_after_the_fork_is_still_stopped(no_gateway, monkeypatch):
    """Popen.__init__ returns only once the child has exec'd: an interrupt inside it must not lose the child."""
    started = []

    class InterruptedAfterFork(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)
            raise KeyboardInterrupt

    monkeypatch.setattr(pyspark.java_gateway, "Popen", InterruptedAfterFork)
    with pytest.raises(KeyboardInterrupt), _gateway_stopped_if_launch_interrupted():
        getattr(pyspark.java_gateway, "Popen")(
            [sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.PIPE
        )

    (proc,) = started
    assert proc.returncode == -signal.SIGTERM
    assert getattr(pyspark.java_gateway, "Popen") is InterruptedAfterFork


@pytest.mark.parametrize("threads", ["single", "threaded"])
def test_a_ctrl_c_during_the_fork_does_not_lose_the_child(threads, no_gateway, monkeypatch):
    """
    A SIGINT that arrives while the fork call runs: CPython runs the Python handler as the call returns, before Popen
    stores the pid. With another thread alive, the C-level signal may be taken there, but the handler runs here.
    """
    forked = []
    fork_exec = subprocess._fork_exec

    def fork_exec_then_ctrl_c(*args, **kwargs):
        pid = fork_exec(*args, **kwargs)
        forked.append(pid)
        os.kill(os.getpid(), signal.SIGINT)
        return pid

    monkeypatch.setattr(subprocess, "_fork_exec", fork_exec_then_ctrl_c)
    other = threading.Event()
    if threads == "threaded":
        threading.Thread(target=other.wait, daemon=True).start()
    try:
        with pytest.raises(KeyboardInterrupt), _gateway_stopped_if_launch_interrupted():
            getattr(pyspark.java_gateway, "Popen")(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.PIPE,
                preexec_fn=lambda: None,  # as launch_gateway: Popen forks (fork_exec), never posix_spawn
            )
        (pid,) = forked
        assert not _alive(pid), "the child of the interrupted fork was left running"
    finally:
        other.set()
        for pid in forked:
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return os.waitpid(pid, os.WNOHANG) == (0, 0)  # still running, not a zombie of ours
    except (ProcessLookupError, ChildProcessError):  # gone, or (pid reused) not ours
        return False


def test_a_popen_interrupted_before_the_fork_is_skipped(no_gateway, monkeypatch):
    class InterruptedBeforeFork(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            raise KeyboardInterrupt  # no attribute set yet, not even pid

    monkeypatch.setattr(pyspark.java_gateway, "Popen", InterruptedBeforeFork)
    with pytest.raises(KeyboardInterrupt), _gateway_stopped_if_launch_interrupted():
        getattr(pyspark.java_gateway, "Popen")([sys.executable, "-c", "pass"])


_CTRL_C_DURING_LAUNCH_SCRIPT = """
import os, signal, sys
from pathlib import Path
import pyspark.java_gateway
from iceberg_schema_evolution import termination
from iceberg_schema_evolution.catalogs.local.config import LocalRunDir
from iceberg_schema_evolution.catalogs.local.local_catalog import create_spark_session

popen = pyspark.java_gateway.Popen

class InterruptedRightAfterSpawn(popen):
    # Ctrl-C lands just as the gateway JVM has been spawned: the window in which an unwinding launch orphans it.
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        print(f"SPAWNED {self.pid}", flush=True)
        os.kill(os.getpid(), signal.SIGINT)

pyspark.java_gateway.Popen = InterruptedRightAfterSpawn
run_dir = LocalRunDir(Path(sys.argv[1]))
try:
    with termination.sigterm_unwinds():
        create_spark_session("cat", run_dir, {"spark.sql.catalog.cat.uri": f"jdbc:sqlite:{run_dir.root}/c.db"})
except KeyboardInterrupt:
    print("INTERRUPTED", flush=True)
"""


def test_ctrl_c_during_the_gateway_launch_leaves_no_jvm_behind(tmp_path):
    """
    The real launch: Ctrl-C is not deferred like SIGTERM, so KeyboardInterrupt unwinds through PySpark's launch, which
    removes the half-started JVM's connection-info dir. Left running, that JVM never exits (reparented to PID 1).
    """
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    out, err = tmp_path / "stdout", tmp_path / "stderr"
    # Files, not pipes: an orphaned JVM inherits them and would hold a pipe open, hanging the test instead of failing.
    with (
        open(Path(tempfile.gettempdir()) / "iceberg-schema-evolution-spark-start.lock", "w") as lock,
        open(out, "w") as stdout,
        open(err, "w") as stderr,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.run(
            [sys.executable, "-c", _CTRL_C_DURING_LAUNCH_SCRIPT, str(run_dir)],
            stdout=stdout,
            stderr=stderr,
            timeout=300,
        )
    assert "SPAWNED" in out.read_text(), err.read_text()[-4000:]
    assert "INTERRUPTED" in out.read_text(), err.read_text()[-4000:]

    # The JVM's command line carries the run dir (spark.local.dir), so no other process can match. Interrupted before
    # spark-class exec'd the JVM, the launcher helper bash started finishes on its own within moments; an orphaned
    # JVM never does.
    deadline = time.monotonic() + 30
    while (left := _processes_mentioning(str(run_dir))) and time.monotonic() < deadline:
        time.sleep(1)
    for line in left:  # don't leak a JVM from a failed test
        os.kill(int(line.split()[0]), signal.SIGKILL)
    assert left == []


@pytest.mark.parametrize(
    ("ddl", "category"),
    [
        ("CREATE TABLE {db}.t (id INT) USING iceberg TBLPROPERTIES ('format-version'='sentinel4711')", "[A-Z]"),
        ("CREATE TABLE {db}.t (id INT) USING iceberg PARTITIONED BY (sentinel4711)", "[A-Z]"),
        ("CREATE TABLE {db}.t (id INT, id INT COMMENT 'sentinel4711') USING iceberg", "[A-Z]"),
        ("CREATE TABLE {db}.t (id INT COMMENT 'sentinel4711'", "Spark could not parse|could not be parsed|PARSE"),
    ],
)
def test_an_error_of_spark_names_the_object_and_quotes_nothing(
    spark_session, unique_db_name, capfd, caplog, ddl, category
):
    identifier = IcebergIdentifier(None, unique_db_name, "t", IcebergSupportedObjectType.TABLE)
    spark_session.sql(f"CREATE DATABASE {unique_db_name}")
    capfd.readouterr()

    with caplog.at_level("DEBUG"), pytest.raises((LocalStateError, DisallowedDDLError)) as error:
        apply_declared_ddl_locally(spark_session, ddl.format(db=unique_db_name), (identifier, Path("schemas/t.sql")))

    assert re.search(category, str(error.value))
    assert f"Table {unique_db_name}.t (in schemas/t.sql): " in str(error.value)
    output = capfd.readouterr()
    text = "".join(traceback.format_exception(error.value)) + output.out + output.err + caplog.text
    assert "sentinel4711" not in text
