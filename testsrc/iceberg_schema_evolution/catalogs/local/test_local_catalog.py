import os
import shutil
import uuid
from unittest import mock

import pytest

from iceberg_schema_evolution.catalogs.local.config import (
    CONFIG,
    SPARK_LINES,
    UnsupportedSparkError,
    select_spark_line,
)
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files.sql_parse import DisallowedDDLError
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files.yaml_to_sql_convertor import SQLTemplates
from iceberg_schema_evolution.catalogs.local.local_catalog import (
    _get_spark_proxy_config,
    apply_ddl_locally,
    apply_declared_ddl_locally,
    check_declared_ddl_with_spark,
    create_spark_session,
    load_local_catalog,
)
from iceberg_schema_evolution.jars import JarError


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
    run_id = f"test-{uuid.uuid4().hex}"
    try:
        catalog = load_local_catalog("local_uri_check", run_id)
        assert catalog.engine.url.query == {"timeout": "30"}
        assert catalog.list_namespaces() == []
    finally:
        shutil.rmtree(f"/tmp/iceberg_db/{run_id}", ignore_errors=True)
        shutil.rmtree(f"/tmp/iceberg_warehouse/{run_id}", ignore_errors=True)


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
        create_spark_session("cat", "run", spark_config_overrides={"spark.driver.host": "override-host"})

    applied = {c.args[0]: c.args[1] for c in builder.config.call_args_list}
    assert applied["spark.driver.bindAddress"] == "127.0.0.1"
    assert applied["spark.driver.host"] == "override-host"
    builder.getOrCreate.assert_called_once()


def _applied_spark_conf(env: dict[str, str]) -> dict[str, str]:
    builder = mock.MagicMock()
    builder.appName.return_value = builder
    builder.config.return_value = builder
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch("iceberg_schema_evolution.catalogs.local.local_catalog.SparkSession") as spark_cls,
    ):
        spark_cls.builder = builder
        create_spark_session("cat", "run")
    return {c.args[0]: c.args[1] for c in builder.config.call_args_list}


def test_create_spark_session_resolves_jars_through_ivy_by_default():
    applied = _applied_spark_conf({})
    assert applied["spark.jars.packages"] == select_spark_line().packages
    assert "spark.jars" not in applied


@pytest.mark.parametrize("line", SPARK_LINES, ids=lambda line: line.spark)
def test_create_spark_session_uses_the_runtime_of_the_installed_pyspark(line, monkeypatch):
    monkeypatch.setattr(
        "iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: f"{line.spark}.9"
    )
    applied = _applied_spark_conf({})
    assert applied["spark.jars.packages"].split(",")[0] == line.runtime_jar.coordinate


def test_create_spark_session_rejects_an_unsupported_pyspark_before_starting_spark(monkeypatch):
    monkeypatch.setattr("iceberg_schema_evolution.catalogs.local.config.installed_pyspark_version", lambda: "3.4.4")
    with pytest.raises(UnsupportedSparkError, match=r"pyspark 3\.4\.4 is not supported.*3\.5"):
        _applied_spark_conf({})


def test_create_spark_session_uses_jars_dir_without_ivy(tmp_path):
    for jar in select_spark_line().jars:
        (tmp_path / jar.file_name).write_bytes(b"jar")

    applied = _applied_spark_conf({CONFIG.spark.JARS_DIR_ENV: str(tmp_path)})

    assert "spark.jars.packages" not in applied
    assert os.path.isabs(applied["spark.jars.ivy"])
    expected = [str((tmp_path / j.file_name).resolve()) for j in select_spark_line().jars]
    assert applied["spark.jars"].split(",") == expected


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
        create_spark_session("cat", "run", spark_config_overrides={"spark.sql.variable.substitute": "true"})

    applied = {c.args[0]: c.args[1] for c in builder.config.call_args_list}
    assert applied["spark.sql.variable.substitute"] == "false"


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
        ("CREATE TABLE db.t (id INT) STORED AS PARQUET", "Hive SerDe"),
        ("CREATE EXTERNAL TABLE db.t (id INT) LOCATION 's3://b/t'", "EXTERNAL, LOCATION"),
        ("CREATE TABLE db.t (id INT DEFAULT 1) USING iceberg", "DEFAULT value on column id"),
        ("CREATE TABLE db.t (id INT GENERATED ALWAYS AS (1)) USING iceberg", "generated column id"),
        ("CREATE TABLE db.t (id INT); CREATE TABLE db.u (id INT)", "could not parse"),
        ("CREATE VIEW db.v AS SELECT 1", "as Create"),
    ],
)
def test_check_declared_ddl_with_spark_reports_what_it_found(spark_session, ddl, match):
    with pytest.raises(DisallowedDDLError, match=match):
        check_declared_ddl_with_spark(spark_session, ddl)
