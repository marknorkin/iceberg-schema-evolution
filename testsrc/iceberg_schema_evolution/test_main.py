import io
import json
import signal
import sqlite3
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pyiceberg.exceptions import CommitFailedException, NoSuchNamespaceError, NoSuchTableError
from pyiceberg.partitioning import PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortOrder
from pyiceberg.types import IntegerType, LongType, NestedField, StringType
from rich.console import Console

from iceberg_schema_evolution import main as main_module
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files import sql_schemas_file_loader
from iceberg_schema_evolution.compat import tool_version
from iceberg_schema_evolution.main import (
    _execute_plans,
    _load_ddl_files,
    _report_changes,
    main,
    run_schema_evolution_pipeline,
)
from iceberg_schema_evolution.models import (
    REFUSED_TABLE_PROPERTIES,
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
)
from iceberg_schema_evolution.output_files import OutputFileError
from iceberg_schema_evolution.plan import plan_file
from iceberg_schema_evolution.plan.models import EvolutionPlan, NamespaceTable, PlanAction
from iceberg_schema_evolution.plan.plan import build_evolution_plans
from iceberg_schema_evolution.plan.plan_file import StalePlanError
from iceberg_schema_evolution.plan.report.build import build_report


@pytest.fixture
def console():
    # An in-memory file, not the captured stdout: a flush to pytest's capture fd can fail with EBADF while the
    # JVM runs (seen on Python 3.14 + Spark 4.1). record=True still serves export_text().
    return Console(record=True, width=120, file=io.StringIO())


@pytest.fixture
def pipeline_args(tmp_path):
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    return Namespace(
        mode="apply",
        ddl_format="yaml",
        schemas_dir=str(schemas_dir),
        target_catalog_type="jdbc",
        target_catalog_name="ignored",
        allow_drops=False,
    )


def write_valid_yaml_configs(path: Path, db_name: str, table_name: str):
    """
    Helper to create VALID YAML schema definitions.
    """
    # 1. Database Definition
    db_content = {"kind": "Database", "database_name": db_name, "properties": {"contact_team": "data-ops"}}
    with open(path / f"{db_name}_db.yaml", "w") as f:
        yaml.dump(db_content, f)

    # 2. Table Definition
    table_content = {
        "kind": "Table",
        "database_name": db_name,
        "table_name": table_name,
        "format": "iceberg",
        "columns": [{"name": "id", "type": "int"}, {"name": "data", "type": "string"}],
        "partitioning": [],
    }
    with open(path / f"{table_name}_table.yaml", "w") as f:
        yaml.dump(table_content, f)


def test_pipeline_creates_resources_end_to_end(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: Fresh Start. Target is empty.
    Action: Run pipeline with valid YAMLs.
    Result: Target has DB and Table created.
    """
    write_valid_yaml_configs(Path(pipeline_args.schemas_dir), unique_db_name, "new_table")

    # Use the ISOLATED spark session for this test
    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = isolated_spark_session
    mock_spark_ctx.__exit__.return_value = None

    # Patch using ISOLATED catalogs
    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=isolated_target_catalog),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=isolated_source_catalog),
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    # Verify against the isolated target
    props = isolated_target_catalog.load_namespace_properties(unique_db_name)
    assert props["contact_team"] == "data-ops"

    table = isolated_target_catalog.load_table(f"{unique_db_name}.new_table")
    assert len(table.schema().fields) == 2
    assert table.schema().find_field("data").field_type == StringType()


def test_pipeline_updates_existing_resources(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: Target has table with 1 column. YAML defines 2 columns.
    """
    # Setup Target (in the isolated environment)
    isolated_target_catalog.create_namespace(unique_db_name)
    isolated_target_catalog.create_table(
        f"{unique_db_name}.my_table", schema=Schema(NestedField(1, "id", IntegerType()))
    )

    write_valid_yaml_configs(Path(pipeline_args.schemas_dir), unique_db_name, "my_table")

    # Prepare Spark Mock with isolated session
    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = isolated_spark_session
    mock_spark_ctx.__exit__.return_value = None

    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=isolated_target_catalog),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=isolated_source_catalog),
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    updated_table = isolated_target_catalog.load_table(f"{unique_db_name}.my_table")
    assert len(updated_table.schema().fields) == 2
    assert "data" in [f.name for f in updated_table.schema().fields]


def _write_database(schemas_dir: Path, db: str):
    content = {"kind": "Database", "database_name": db, "properties": {"contact_team": "data-ops"}}
    (schemas_dir / f"{db}_db.yaml").write_text(yaml.dump(content))


def _stored_rows(catalog) -> list[str]:
    """Every row of the catalog database, as SQL: two equal results mean that nothing was written in between."""
    with closing(sqlite3.connect(catalog.engine.url.database)) as conn:
        return list(conn.iterdump())


@pytest.mark.parametrize("database_declared", [True, False])
def test_pipeline_skips_drop_without_flag(
    pipeline_args,
    console,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
    database_declared,
):
    """
    Scenario: Orphan table. allow_drops=False. The run is repeated.
    Result: Neither run writes to the target, so a skipped drop does not add 'exists' to its namespace either.
    """
    if database_declared:
        _write_database(Path(pipeline_args.schemas_dir), unique_db_name)
    isolated_target_catalog.create_namespace(unique_db_name, properties={"contact_team": "data-ops"})
    isolated_target_catalog.create_table(
        f"{unique_db_name}.orphan_table", schema=Schema(NestedField(1, "id", IntegerType()))
    )

    before = _stored_rows(isolated_target_catalog)

    for _ in range(2):
        _run_fresh(pipeline_args, console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

        text = console.export_text()
        assert "SKIPPED (Safety)" in text
        assert "DATABASE UPDATE" not in text
        assert _stored_rows(isolated_target_catalog) == before

    assert isolated_target_catalog.table_exists(f"{unique_db_name}.orphan_table")


def test_pipeline_executes_drop_with_flag(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: Orphan table. allow_drops=True.
    """
    isolated_target_catalog.create_namespace(unique_db_name)
    isolated_target_catalog.create_table(
        f"{unique_db_name}.orphan_table", schema=Schema(NestedField(1, "id", IntegerType()))
    )

    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = isolated_spark_session
    mock_spark_ctx.__exit__.return_value = None

    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=isolated_target_catalog),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=isolated_source_catalog),
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=True)

    assert not isolated_target_catalog.table_exists(f"{unique_db_name}.orphan_table")


def test_pipeline_dry_run_mode(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: Dry Run.
    """
    write_valid_yaml_configs(Path(pipeline_args.schemas_dir), unique_db_name, "dry_table")
    pipeline_args.mode = "dry-run"

    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = isolated_spark_session
    mock_spark_ctx.__exit__.return_value = None

    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=isolated_target_catalog),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=isolated_source_catalog),
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    # Verify DB does NOT exist
    from pyiceberg.exceptions import NoSuchNamespaceError

    with pytest.raises(NoSuchNamespaceError):
        isolated_target_catalog.load_namespace_properties(unique_db_name)

    output = console.export_text()
    assert "Dry Run Complete" in output


def test_pipeline_dry_run_after_apply_is_in_sync(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: A table is created by `apply`; planning again against the same target must find nothing to do.
    Regression: the local Spark staging location used to leak into the target as a `location` table property
    and then show up as a pending TABLE UPDATE on every subsequent dry-run.
    """
    schemas_dir = Path(pipeline_args.schemas_dir)
    (schemas_dir / "db.sql").write_text(f"CREATE DATABASE {unique_db_name};")
    (schemas_dir / "orders.sql").write_text(
        f"CREATE TABLE {unique_db_name}.orders (order_id BIGINT, order_ts TIMESTAMP) USING iceberg "
        "PARTITIONED BY (days(order_ts)) TBLPROPERTIES ('format-version'='2')"
    )
    pipeline_args.ddl_format = "sql"

    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = isolated_spark_session
    mock_spark_ctx.__exit__.return_value = None

    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=isolated_target_catalog),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=isolated_source_catalog),
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    target_table = isolated_target_catalog.load_table(f"{unique_db_name}.orders")
    assert "location" not in target_table.properties
    assert not target_table.location().startswith(isolated_source_catalog.properties["warehouse"])

    # Re-plan the same desired state against the now-populated target (what the next dry-run does).
    loaded_ddls = sql_schemas_file_loader.load_schemas_from_directory(str(schemas_dir))
    plans = build_evolution_plans(loaded_ddls, isolated_source_catalog, isolated_target_catalog)

    pending = [p for p in plans if p.action != PlanAction.NO_OP]
    assert pending == [], [(p.identifier.fully_qualified_name, p.action, p.table_diff) for p in pending]


def _run_pipeline(args, console, source, target, spark, allow_drops=False):
    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = spark
    mock_spark_ctx.__exit__.return_value = None
    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=target),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=source),
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx),
    ):
        run_schema_evolution_pipeline(args, console, allow_drops=allow_drops)


def _write_sql_table(schemas_dir: Path, db: str, tblproperties: str = ""):
    (schemas_dir / "db.sql").write_text(f"CREATE DATABASE {db} COMMENT 'sales';")
    props = f" TBLPROPERTIES ({tblproperties})" if tblproperties else ""
    (schemas_dir / "orders.sql").write_text(f"CREATE TABLE {db}.orders (id BIGINT) USING iceberg{props}")


def _pending(schemas_dir: Path, source, target):
    plans = build_evolution_plans(sql_schemas_file_loader.load_schemas_from_directory(str(schemas_dir)), source, target)
    return [p for p in plans if p.action != PlanAction.NO_OP]


def test_pipeline_create_honours_declared_format_version_and_skips_owner(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: The schema files declare format-version 1.
    Result: The target table is created as v1 (it used to silently become v2), the namespace gets no 'owner'
    from the Spark session, and planning again finds nothing to do.
    """
    schemas_dir = Path(pipeline_args.schemas_dir)
    _write_sql_table(schemas_dir, unique_db_name, "'format-version'='1'")
    pipeline_args.ddl_format = "sql"

    _run_pipeline(pipeline_args, console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

    table = isolated_target_catalog.load_table(f"{unique_db_name}.orders")
    assert table.metadata.format_version == 1
    assert table.properties["write.parquet.compression-codec"] == "zstd"  # engine default still copied on create
    ns_props = isolated_target_catalog.load_namespace_properties(unique_db_name)
    assert "owner" not in ns_props
    assert ns_props["comment"] == "sales"
    assert _pending(schemas_dir, isolated_source_catalog, isolated_target_catalog) == []


def test_pipeline_adopting_undeclared_v1_table_plans_nothing(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: Adoption. The target already has a v1 table without the zstd codec property, created by another tool,
    and an 'owner' on its namespace. The schema files declare neither a format version nor a codec.
    Result: No upgrade, no codec change, no owner change: the target is in sync.
    """
    schemas_dir = Path(pipeline_args.schemas_dir)
    _write_sql_table(schemas_dir, unique_db_name)
    pipeline_args.ddl_format = "sql"
    pipeline_args.mode = "dry-run"
    isolated_target_catalog.create_namespace(unique_db_name, properties={"comment": "sales", "owner": "governance"})
    isolated_target_catalog.create_table(
        f"{unique_db_name}.orders",
        schema=Schema(NestedField(1, "id", LongType())),
        properties={"format-version": "1"},
    )

    _run_pipeline(pipeline_args, console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

    assert "already in sync" in console.export_text()
    assert _pending(schemas_dir, isolated_source_catalog, isolated_target_catalog) == []


def test_pipeline_declared_format_upgrade_requires_flag(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: The target table is v1; the schema files declare format-version 2.
    Result: apply fails without --allow-format-upgrade (table stays v1) and upgrades with it.
    """
    schemas_dir = Path(pipeline_args.schemas_dir)
    _write_sql_table(schemas_dir, unique_db_name, "'format-version'='2'")
    pipeline_args.ddl_format = "sql"
    isolated_target_catalog.create_namespace(unique_db_name, properties={"comment": "sales"})
    isolated_target_catalog.create_table(
        f"{unique_db_name}.orders",
        schema=Schema(NestedField(1, "id", LongType())),
        properties={"format-version": "1", "write.parquet.compression-codec": "zstd"},
    )

    with pytest.raises(RuntimeError, match="--allow-format-upgrade"):
        _run_pipeline(pipeline_args, console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session)
    assert isolated_target_catalog.load_table(f"{unique_db_name}.orders").metadata.format_version == 1
    assert "Format Version Upgrade v1 -> v2" in console.export_text()

    # Same desired state (already materialized locally), now applied with --allow-format-upgrade
    plans = _pending(schemas_dir, isolated_source_catalog, isolated_target_catalog)
    _execute_plans(console, isolated_target_catalog, plans, allow_drops=False, allow_format_upgrade=True)

    assert isolated_target_catalog.load_table(f"{unique_db_name}.orders").metadata.format_version == 2
    assert _pending(schemas_dir, isolated_source_catalog, isolated_target_catalog) == []


def test_pipeline_sql_database_with_dbproperties_apply_then_dry_run_is_in_sync(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: A SQL database definition declares WITH DBPROPERTIES (it used to fail to load: sqlglot parsed it as an
    opaque Command). It is applied, then planned again with a dry-run.
    Result: The properties reach the target namespace, and the dry-run reports the target in sync.
    """
    schemas_dir = Path(pipeline_args.schemas_dir)
    # IF NOT EXISTS: both runs share one local catalog here (a real run gets a fresh one per run id).
    (schemas_dir / "db.sql").write_text(
        f"CREATE DATABASE IF NOT EXISTS {unique_db_name} COMMENT 'sales' "
        "WITH DBPROPERTIES ('team' = 'data_eng', 'cost.center' = 'mkt_101');"
    )
    (schemas_dir / "orders.sql").write_text(
        f"CREATE TABLE IF NOT EXISTS {unique_db_name}.orders (id BIGINT) USING iceberg"
    )
    pipeline_args.ddl_format = "sql"

    _run_pipeline(pipeline_args, console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

    ns_props = isolated_target_catalog.load_namespace_properties(unique_db_name)
    assert ns_props["team"] == "data_eng"
    assert ns_props["cost.center"] == "mkt_101"
    assert ns_props["comment"] == "sales"
    assert "owner" not in ns_props

    pipeline_args.mode = "dry-run"
    dry_run_console = Console(record=True, width=120)
    _run_pipeline(
        pipeline_args, dry_run_console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session
    )

    assert "Target Catalog is already in sync" in dry_run_console.export_text()
    assert _pending(schemas_dir, isolated_source_catalog, isolated_target_catalog) == []


def test_pipeline_sql_database_reserved_dbproperty_fails_before_spark(pipeline_args, console, unique_db_name):
    # given: 'owner' is set by Spark itself; the loader must reject it with a clear message
    schemas_dir = Path(pipeline_args.schemas_dir)
    (schemas_dir / "db.sql").write_text(f"CREATE DATABASE {unique_db_name} WITH DBPROPERTIES ('owner' = 'me')")
    pipeline_args.ddl_format = "sql"

    # then
    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        pytest.raises(ValueError, match=rf"Database {unique_db_name}: DBPROPERTIES \['owner'\] are reserved"),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)
    spark.assert_not_called()


@pytest.mark.parametrize("ddl_format", ["sql", "yaml"])
@pytest.mark.parametrize("kind", ["database", "table"])
def test_main_refuses_a_reserved_database_before_spark(pipeline_args, monkeypatch, ddl_format, kind):
    # given: the table file has no database file, and the error must still say that the name is reserved
    files = {
        ("sql", "database"): "CREATE DATABASE _schema_evolution",
        ("sql", "table"): "CREATE TABLE _schema_evolution.t (id INT) USING iceberg",
        ("yaml", "database"): "{kind: Database, database_name: _schema_evolution}",
        ("yaml", "table"): "{kind: Table, database_name: _schema_evolution, table_name: t, format: iceberg, "
        "columns: [{name: id, type: int}]}",
    }
    (Path(pipeline_args.schemas_dir) / f"object.{ddl_format}").write_text(files[ddl_format, kind])
    pipeline_args.ddl_format = ddl_format

    # when
    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        patch("iceberg_schema_evolution.main._init_target_catalog") as target,
    ):
        code, text = _run_main(pipeline_args, monkeypatch, run_schema_evolution_pipeline)

    # then
    assert code == 1
    assert "are reserved for this tool" in text
    spark.assert_not_called()
    target.assert_not_called()


def _advice(prop: str) -> str:
    return {
        "py-io-impl": "Set it in the PyIceberg catalog configuration (.pyiceberg.yaml).",
        "s3.retry-strategy-impl": "Set it in the PyIceberg catalog configuration (.pyiceberg.yaml).",
        "write.py-location-provider.impl": "Set it on the table with another tool.",
        "s3.endpoint": "Use --s3-endpoint.",
        "s3.proxy-uri": "Set it in the PyIceberg catalog configuration (.pyiceberg.yaml), or route the traffic at the "
        "network level.",
    }[prop]


@pytest.mark.parametrize("ddl_format", ["sql", "yaml"])
@pytest.mark.parametrize("change_case", [str.lower, str.title])
@pytest.mark.parametrize("prop", REFUSED_TABLE_PROPERTIES)
def test_main_refuses_an_unsafe_table_property_before_spark(
    pipeline_args, monkeypatch, tmp_path, ddl_format, change_case, prop
):
    # given: a class that PyIceberg could import; its module leaves a file behind when it is imported
    (tmp_path / "planted_module.py").write_text(
        "import pathlib\npathlib.Path(__file__).with_name('imported').touch()\nclass Planted: ...\n"
    )
    monkeypatch.syspath_prepend(tmp_path)
    key = change_case(prop)
    files = {
        "sql": (
            "CREATE DATABASE db",
            f"CREATE TABLE db.t (id INT) USING iceberg TBLPROPERTIES ('{key}'='planted_module.Planted', 'team'='x')",
        ),
        "yaml": (
            "{kind: Database, database_name: db}",
            "{kind: Table, database_name: db, table_name: t, format: iceberg, columns: [{name: id, type: int}], "
            f"properties: {{{key}: planted_module.Planted, team: x}}}}",
        ),
    }
    for name, content in zip(("a", "b"), files[ddl_format], strict=True):
        (Path(pipeline_args.schemas_dir) / f"{name}.{ddl_format}").write_text(content)
    pipeline_args.ddl_format = ddl_format

    # when
    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        patch("iceberg_schema_evolution.main._init_target_catalog") as target,
    ):
        code, text = _run_main(pipeline_args, monkeypatch, run_schema_evolution_pipeline)

    # then
    assert code == 1
    error = " ".join(text.split())
    assert f"Table db.t: properties ['{key}'] are not allowed in the schema files" in error
    assert f"'{key}': {_advice(prop)}" in error
    spark.assert_not_called()
    target.assert_not_called()
    assert not (tmp_path / "imported").exists()


@pytest.mark.parametrize("ddl_format", ["sql", "yaml"])
@pytest.mark.parametrize(
    ("kind", "key"),
    [(kind, key) for kind in ("Database", "Table") for key in ("demo.password", "s3.secret-access-key", "API-Key")]
    + [("Database", key) for key in (*REFUSED_TABLE_PROPERTIES, "S3.Proxy-URI")],
)
def test_main_refuses_a_hidden_property_before_spark(pipeline_args, monkeypatch, ddl_format, kind, key):
    value = "sentinel-4711"
    properties = {"Database": "", "Table": ""}
    if ddl_format == "sql":
        properties[kind] = f"PROPERTIES ('team'='x', '{key}'='{value}')"
        files = (
            "CREATE DATABASE db " + properties["Database"].replace("PROPERTIES", "WITH DBPROPERTIES"),
            "CREATE TABLE db.t (id INT) USING iceberg " + properties["Table"].replace("PROPERTIES", "TBLPROPERTIES"),
        )
    else:
        properties[kind] = f", properties: {{team: x, {key}: {value}}}"
        files = (
            f"{{kind: Database, database_name: db{properties['Database']}}}",
            "{kind: Table, database_name: db, table_name: t, format: iceberg, columns: [{name: id, type: int}]"
            f"{properties['Table']}}}",
        )
    for name, content in zip(("a", "b"), files, strict=True):
        (Path(pipeline_args.schemas_dir) / f"{name}.{ddl_format}").write_text(content)
    pipeline_args.ddl_format = ddl_format

    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        patch("iceberg_schema_evolution.main._init_target_catalog") as target,
    ):
        code, text = _run_main(pipeline_args, monkeypatch, run_schema_evolution_pipeline)

    assert code == 1
    error = " ".join(text.split())
    name = "Database db" if kind == "Database" else "Table db.t"
    assert f"{name}: properties ['{key}'] are not allowed in the schema files" in error
    assert value not in text
    spark.assert_not_called()
    target.assert_not_called()


@pytest.mark.parametrize("unrelated_update", [False, True])
def test_pipeline_keeps_unsafe_properties_of_the_target_table(
    pipeline_args,
    console,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
    unrelated_update,
):
    """
    Scenario: Another tool set the properties that the schema files cannot set. The schema file does not have them.
    Result: The dry-run shows no change. An apply with an unrelated update keeps their values.
    """
    # given
    unsafe = {
        "py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO",
        "write.py-location-provider.impl": "pyiceberg.table.locations.SimpleLocationProvider",
        "s3.retry-strategy-impl": "pyarrow.fs.AwsDefaultS3RetryStrategy",
        "s3.endpoint": "http://localhost:9000",
        "s3.proxy-uri": "http://localhost:3128",
    }
    assert unsafe.keys() == REFUSED_TABLE_PROPERTIES.keys()
    schemas_dir = Path(pipeline_args.schemas_dir)
    _write_sql_table(schemas_dir, unique_db_name, "'team'='new'" if unrelated_update else "'team'='old'")
    pipeline_args.ddl_format = "sql"
    pipeline_args.mode = "apply" if unrelated_update else "dry-run"
    isolated_target_catalog.create_namespace(unique_db_name, properties={"comment": "sales"})
    isolated_target_catalog.create_table(
        f"{unique_db_name}.orders",
        schema=Schema(NestedField(1, "id", LongType())),
        properties={"team": "old", **unsafe},
    )

    # when
    _run_pipeline(pipeline_args, console, isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

    # then
    text = console.export_text()
    assert not [prop for prop in unsafe if prop in text]
    assert ("already in sync" in text) is not unrelated_update
    assert isolated_target_catalog.load_table(f"{unique_db_name}.orders").properties == {
        "team": "new" if unrelated_update else "old",
        **unsafe,
    }


def test_main_refuses_a_table_in_a_nested_reserved_namespace_before_spark(pipeline_args, monkeypatch):
    # given: 'db' is declared, so the loader finds a database for both tables
    schemas_dir = Path(pipeline_args.schemas_dir)
    (schemas_dir / "a.sql").write_text("CREATE DATABASE db")
    (schemas_dir / "b.sql").write_text("CREATE TABLE db.t (id INT) USING iceberg")
    (schemas_dir / "c.sql").write_text("CREATE TABLE _schema_evolution.db.t (id INT) USING iceberg")
    pipeline_args.ddl_format = "sql"

    # when
    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        patch("iceberg_schema_evolution.main._init_target_catalog") as target,
    ):
        code, text = _run_main(pipeline_args, monkeypatch, run_schema_evolution_pipeline)

    # then
    assert code == 1
    assert "Table _schema_evolution.db.t: database names that start with" in " ".join(text.split())
    spark.assert_not_called()
    target.assert_not_called()


def _run_dirs_seen_by(spark_factory):
    return [c.args[1] for c in spark_factory.call_args_list]


# KeyboardInterrupt and SystemExit (SIGTERM, see _sigterm_unwinds) are BaseExceptions that main() does not catch: the
# cleanup must not depend on an `except Exception`.
@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_pipeline_removes_the_run_dir_when_it_fails(pipeline_args, console, unique_db_name, error):
    write_valid_yaml_configs(Path(pipeline_args.schemas_dir), unique_db_name, "t")
    seen_while_running = []

    def fail(*_):
        run_dir = _run_dirs_seen_by(spark)[0]
        seen_while_running.append(run_dir.root.is_dir())
        raise error("materialization failed")

    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        patch("iceberg_schema_evolution.main.materialize_local_state", side_effect=fail),
        pytest.raises(error),
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    (run_dir,) = _run_dirs_seen_by(spark)
    assert seen_while_running == [True]
    assert not run_dir.root.exists()
    # The session is stopped (context exit) before its directory is removed.
    spark.return_value.__exit__.assert_called_once()


def test_pipeline_removes_the_run_dir_after_success(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    write_valid_yaml_configs(Path(pipeline_args.schemas_dir), unique_db_name, "t")
    pipeline_args.mode = "dry-run"
    mock_spark_ctx = MagicMock()
    mock_spark_ctx.__enter__.return_value = isolated_spark_session
    with (
        patch("iceberg_schema_evolution.main._init_target_catalog", return_value=isolated_target_catalog),
        patch("iceberg_schema_evolution.main.load_local_catalog", return_value=isolated_source_catalog) as local,
        patch("iceberg_schema_evolution.main.create_spark_session", return_value=mock_spark_ctx) as spark,
    ):
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    (run_dir,) = _run_dirs_seen_by(spark)
    assert local.call_args.args[1] == run_dir
    assert not run_dir.root.exists()


@pytest.mark.parametrize("mode", ["dry-run", "apply"])
def test_main_prints_the_error_literally(pipeline_args, monkeypatch, capsys, mode):
    out = Console(record=True, width=200, file=io.StringIO())
    monkeypatch.setattr("iceberg_schema_evolution.main.shared_console", out)
    monkeypatch.setattr("iceberg_schema_evolution.main.setup_logging", lambda _level: None)
    pipeline_args.mode = mode
    pipeline_args.log_level = "INFO"
    message = "bad value '[green]✅ Done![/green]\x1b[1A\x1b[2K'\n statement"
    with (
        patch("iceberg_schema_evolution.main.parse_args", return_value=pipeline_args),
        patch("iceberg_schema_evolution.main.run_schema_evolution_pipeline", side_effect=ValueError(message)),
        pytest.raises(SystemExit) as exit_info,
    ):
        main([])

    assert exit_info.value.code == 1
    text = out.export_text()
    # Markup as text, the escape sequence shown instead of moving the cursor, the line break kept.
    assert "Error: bad value '[green]✅ Done![/green]\\x1b[1A\\x1b[2K'\n statement" in text
    assert "\x1b" not in text
    stderr = capsys.readouterr().err
    assert "\x1b" not in stderr
    if mode == "apply":  # the traceback too
        assert "ValueError: bad value '[green]✅ Done![/green]\\x1b[1A\\x1b[2K'\n statement" in stderr


def test_report_changes_prints_a_dropped_name_literally():
    out = Console(record=True, width=200, file=io.StringIO())
    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.TABLE, table="[bold green]t[/bold green]")

    _report_changes(out, _report([plan]))

    assert '\n    "[bold\\u0020green]t[/bold\\u0020green]"  DROP TABLE  rows: unknown' in out.export_text()


@pytest.mark.parametrize("table", [None, "orders"])
def test_report_changes_shows_a_create_plan_as_a_creation(table):
    out = Console(record=True, width=200, file=io.StringIO())
    kind = IcebergSupportedObjectType.TABLE if table else IcebergSupportedObjectType.NAMESPACE
    desired = IcebergMetadata(
        resource_type=kind,
        schema=Schema(NestedField(1, "order_id", LongType(), required=True)) if table else None,
        partition_spec=PartitionSpec() if table else None,
        sort_order=SortOrder() if table else None,
        properties={"team": "data-platform"},
    )
    ident = IcebergIdentifier(catalog=None, db="sales", table=table, type=kind)

    _report_changes(out, _report([EvolutionPlan(identifier=ident, action=PlanAction.CREATE, desired_metadata=desired)]))

    text = out.export_text()
    assert ("TABLE CREATE: sales.orders" if table else "DATABASE CREATE: sales") in text
    assert "data-platform" in text
    assert ("order_id" in text) == bool(table)
    assert "DESTRUCTIVE CHANGES" not in text


def _report(plans, allow_drops=False):
    target = {"catalog_type": "jdbc", "catalog_name": "prod", "uri": "sqlite:///t.db", "warehouse": "file:///wh"}
    options = {"allow_drops": allow_drops, "allow_format_upgrade": False}
    return build_report(plans, target, None, "sha256:0", options)


IDENT_WITH_MARKUP = "[bold green]t[/bold green]\x1b[2K"
IDENT_SHOWN = "[bold green]t[/bold green]\\x1b[2K"
IDENT_QUOTED = f'"{IDENT_SHOWN}"'  # a control character makes the name ambiguous


def _plan(action, object_type, db="db", table=None):
    return EvolutionPlan(
        identifier=IcebergIdentifier(catalog=None, db=db, table=table, type=object_type),
        action=action,
    )


def test_report_changes_prints_the_objects_of_a_dropped_namespace_literally():
    out = Console(record=True, width=200, file=io.StringIO())
    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.NAMESPACE)
    plan.namespace_tables = [NamespaceTable(("db", IDENT_WITH_MARKUP), "uuid")]
    plan.errors = [f"db.{IDENT_WITH_MARKUP}: cannot be read"]

    for allow_drops in (False, True):
        _report_changes(out, _report([plan], allow_drops))

    text = out.export_text()
    assert text.count(f"    {IDENT_QUOTED}  DROP TABLE".replace("bold green", r"bold\u0020green")) == 2
    assert f"⚠️  db.{IDENT_SHOWN}: cannot be read\n" in text
    assert f"✗ db.{IDENT_SHOWN}: cannot be read (apply fails)\n" in text
    assert text.count("skipped\n") == text.count("blocked: apply fails\n") == 2
    assert "\x1b" not in text


def test_execute_plans_prints_the_applied_name_literally():
    out = Console(record=True, width=200, file=io.StringIO())
    catalog = MagicMock()
    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.TABLE, table=IDENT_WITH_MARKUP)

    _execute_plans(out, catalog, [plan], allow_drops=True)

    text = out.export_text()
    assert f"Applying DROP on db.{IDENT_QUOTED}... DONE" in text
    assert "\x1b" not in text
    catalog.drop_table.assert_called_once_with(("db", IDENT_WITH_MARKUP))


def test_recursive_namespace_drop_prints_the_database_name_literally():
    out = Console(record=True, width=200, file=io.StringIO())
    catalog = MagicMock()
    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.NAMESPACE, db=IDENT_WITH_MARKUP)
    plan.namespace_tables = [NamespaceTable((IDENT_WITH_MARKUP, "t1"), "uuid")]

    with patch("iceberg_schema_evolution.main.namespace_drop.check_tables_are_unchanged"):
        _execute_plans(out, catalog, [plan], allow_drops=True)

    text = out.export_text()
    assert f"Recursively dropping 1 tables in {IDENT_QUOTED}..." in text
    assert "\x1b" not in text
    catalog.drop_namespace.assert_called_once_with((IDENT_WITH_MARKUP,))


def test_main_reports_a_termination_not_the_error_it_caused(pipeline_args, monkeypatch):
    """SIGTERM during a py4j call: SystemExit breaks the gateway connection, and stopping the session then raises a Py4J
    error that replaces it. The run was terminated, not failed: exit 143, no misleading CRITICAL FAILURE."""
    out = Console(record=True, width=200, file=io.StringIO())
    monkeypatch.setattr("iceberg_schema_evolution.main.shared_console", out)
    monkeypatch.setattr("iceberg_schema_evolution.main.setup_logging", lambda _level: None)
    pipeline_args.log_level = "INFO"

    def terminated_mid_call(*_):
        with pytest.raises(SystemExit):
            signal.raise_signal(signal.SIGTERM)
        raise RuntimeError("org.apache.spark.sql.classic.SparkSession does not exist in the JVM")

    with (
        patch("iceberg_schema_evolution.main.parse_args", return_value=pipeline_args),
        patch("iceberg_schema_evolution.main.run_schema_evolution_pipeline", side_effect=terminated_mid_call),
        pytest.raises(SystemExit) as exit_info,
    ):
        main([])

    assert exit_info.value.code == 143
    text = out.export_text()
    assert "Terminated by SIGTERM." in text
    assert "CRITICAL FAILURE" not in text
    assert "does not exist in the JVM" not in text


def _run_main(pipeline_args, monkeypatch, pipeline) -> tuple[int, str]:
    # Wide: an error names the schema file, and a line must not wrap at a place that depends on the temporary path.
    out = Console(record=True, width=2000, file=io.StringIO())
    monkeypatch.setattr("iceberg_schema_evolution.main.shared_console", out)
    monkeypatch.setattr("iceberg_schema_evolution.main.setup_logging", lambda _level: None)
    pipeline_args.log_level = "INFO"
    with (
        patch("iceberg_schema_evolution.main.parse_args", return_value=pipeline_args),
        patch("iceberg_schema_evolution.main.run_schema_evolution_pipeline", side_effect=pipeline),
        pytest.raises(SystemExit) as exit_info,
    ):
        main([])
    return exit_info.value.code, out.export_text()


def test_main_reports_a_termination_whose_exit_propagates(pipeline_args, monkeypatch):
    """SIGTERM in plain Python code (or held back during the Spark launch): its own SystemExit(143) reaches main()."""

    def terminated(_args, console, _allow_drops):
        console.print("✨ Target Catalog is already in sync.")
        signal.raise_signal(signal.SIGTERM)

    code, text = _run_main(pipeline_args, monkeypatch, terminated)

    assert code == 143
    assert text.rstrip().endswith("Terminated by SIGTERM.")
    assert "Completed Successfully" not in text


def test_main_says_nothing_about_termination_after_a_normal_run(pipeline_args, monkeypatch):
    code, text = _run_main(pipeline_args, monkeypatch, lambda *_: None)

    assert code == 0
    assert "Completed Successfully" in text
    assert "Terminated" not in text


# --- Plan files (dry-run --plan-out, apply --plan) -------------------------------------------------------------------


def _two_tables_to_update(target, schemas_dir: Path, db: str) -> None:
    """The target has t1 and t2 with one column; the schema files add a 'data' column to both."""
    target.create_namespace(db, properties={"contact_team": "data-ops"})
    for table in ("t1", "t2"):
        target.create_table(f"{db}.{table}", schema=Schema(NestedField(1, "id", IntegerType())))
        write_valid_yaml_configs(schemas_dir, db, table)


def _columns(target, db: str, table: str) -> list[str]:
    return [f.name for f in target.load_table(f"{db}.{table}").schema().fields]


def _with_plan(args, mode: str, plan_out=None, plan=None):
    args.mode, args.plan_out, args.plan = mode, plan_out, plan
    return args


def _run_fresh(args, console, source, target, spark, allow_drops=False):
    """A run as the CLI makes it: on an empty local catalog (the tests share one Spark session between runs)."""
    for namespace in source.list_namespaces():
        for table in source.list_tables(namespace):
            source.drop_table(table)
        source.drop_namespace(namespace)
    _run_pipeline(args, console, source, target, spark, allow_drops)


def test_plan_file_round_trip_applies_the_reviewed_plan(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    schemas_dir = Path(pipeline_args.schemas_dir)
    _two_tables_to_update(isolated_target_catalog, schemas_dir, unique_db_name)
    first, second = schemas_dir.parent / "plan1.json", schemas_dir.parent / "plan2.json"
    catalogs = (isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

    _run_fresh(_with_plan(pipeline_args, "dry-run", plan_out=str(first)), console, *catalogs)
    _run_fresh(_with_plan(pipeline_args, "dry-run", plan_out=str(second)), console, *catalogs)

    # Determinism: two dry-runs of the same files against the same target write byte-identical files.
    assert first.read_bytes() == second.read_bytes()
    assert _columns(isolated_target_catalog, unique_db_name, "t1") == ["id"]
    assert "Plan written to" in console.export_text()

    _run_fresh(_with_plan(pipeline_args, "apply", plan=str(first)), console, *catalogs)

    assert "Plan file matches the target (sha256:" in console.export_text()
    for table in ("t1", "t2"):
        assert _columns(isolated_target_catalog, unique_db_name, table) == ["id", "data"]


def _declared_database_with_orphan_table(target, schemas_dir: Path, db: str) -> None:
    """The database is in sync and has no 'exists' property. Its only table is not declared."""
    _write_database(schemas_dir, db)
    target.create_namespace(db, properties={"contact_team": "data-ops"})
    target.create_table(f"{db}.orphan_table", schema=Schema(NestedField(1, "id", IntegerType())))


def test_plan_file_shows_the_exists_property_of_a_namespace_that_loses_a_table(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    schemas_dir = Path(pipeline_args.schemas_dir)
    _declared_database_with_orphan_table(isolated_target_catalog, schemas_dir, unique_db_name)
    plan = schemas_dir.parent / "plan.json"
    catalogs = (isolated_source_catalog, isolated_target_catalog, isolated_spark_session)
    pipeline_args.allow_drops = True

    _run_fresh(_with_plan(pipeline_args, "dry-run", plan_out=str(plan)), console, *catalogs, allow_drops=True)

    changes = [p["changes"] for p in json.loads(plan.read_text())["plans"] if "changes" in p]
    assert changes == [{"set_properties": {"exists": "true"}, "remove_properties": []}]
    assert "DATABASE UPDATE" in console.export_text()

    _run_fresh(_with_plan(pipeline_args, "apply", plan=str(plan)), console, *catalogs, allow_drops=True)

    assert not isolated_target_catalog.table_exists(f"{unique_db_name}.orphan_table")
    assert isolated_target_catalog.load_namespace_properties(unique_db_name) == {
        "contact_team": "data-ops",
        "exists": "true",
    }

    _run_fresh(_with_plan(pipeline_args, "dry-run"), console, *catalogs, allow_drops=True)
    assert "already in sync" in console.export_text()


def test_table_update_with_allow_drops_does_not_update_the_namespace(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """Only a planned table drop adds 'exists' to the namespace, not the flag or another table change."""
    _two_tables_to_update(isolated_target_catalog, Path(pipeline_args.schemas_dir), unique_db_name)
    catalogs = (isolated_source_catalog, isolated_target_catalog, isolated_spark_session)

    _run_fresh(_with_plan(pipeline_args, "apply"), console, *catalogs, allow_drops=True)

    assert _columns(isolated_target_catalog, unique_db_name, "t1") == ["id", "data"]
    assert isolated_target_catalog.load_namespace_properties(unique_db_name) == {"contact_team": "data-ops"}


def test_plan_file_reviewed_without_drops_is_refused_with_drops(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    schemas_dir = Path(pipeline_args.schemas_dir)
    _declared_database_with_orphan_table(isolated_target_catalog, schemas_dir, unique_db_name)
    plan = schemas_dir.parent / "plan.json"
    catalogs = (isolated_source_catalog, isolated_target_catalog, isolated_spark_session)
    _run_fresh(_with_plan(pipeline_args, "dry-run", plan_out=str(plan)), console, *catalogs)
    before = _stored_rows(isolated_target_catalog)

    pipeline_args.allow_drops = True
    with pytest.raises(StalePlanError):
        _run_fresh(_with_plan(pipeline_args, "apply", plan=str(plan)), console, *catalogs, allow_drops=True)

    assert _stored_rows(isolated_target_catalog) == before


def test_plan_file_stale_target_applies_nothing(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """The target changes between dry-run and apply: apply aborts before changing anything, for every table."""
    schemas_dir = Path(pipeline_args.schemas_dir)
    _two_tables_to_update(isolated_target_catalog, schemas_dir, unique_db_name)
    plan = schemas_dir.parent / "plan.json"
    catalogs = (isolated_source_catalog, isolated_target_catalog, isolated_spark_session)
    _run_fresh(_with_plan(pipeline_args, "dry-run", plan_out=str(plan)), console, *catalogs)

    # Someone else changes one of the two tables.
    with isolated_target_catalog.load_table(f"{unique_db_name}.t2").update_schema() as update:
        update.add_column("added_elsewhere", StringType())

    with pytest.raises(StalePlanError, match=rf"stale: the target catalog changed.*{unique_db_name}\.t2"):
        _run_fresh(_with_plan(pipeline_args, "apply", plan=str(plan)), console, *catalogs)

    assert _columns(isolated_target_catalog, unique_db_name, "t1") == ["id"]
    assert _columns(isolated_target_catalog, unique_db_name, "t2") == ["id", "added_elsewhere"]
    assert "Applying" not in console.export_text()


def test_plan_file_from_other_schema_files_fails_before_spark(pipeline_args, console, tmp_path, unique_db_name):
    schemas_dir = Path(pipeline_args.schemas_dir)
    write_valid_yaml_configs(schemas_dir, unique_db_name, "t1")
    args = _with_plan(pipeline_args, "apply", plan=str(tmp_path / "plan.json"))
    context = plan_file.plan_context(args, _load_ddl_files(args.schemas_dir, "yaml"), tool_version())
    Path(args.plan).write_text(plan_file.render(plan_file.build_plan_document(context, [])))
    (schemas_dir / "t1_table.yaml").write_text((schemas_dir / "t1_table.yaml").read_text() + "\n# edited\n")

    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        pytest.raises(StalePlanError, match="schema files changed"),
    ):
        run_schema_evolution_pipeline(args, console, allow_drops=False)
    spark.assert_not_called()


def test_plan_out_into_a_missing_directory_fails_before_spark(pipeline_args, console, tmp_path):
    args = _with_plan(pipeline_args, "dry-run", plan_out=str(tmp_path / "missing" / "plan.json"))

    with (
        patch("iceberg_schema_evolution.main.create_spark_session") as spark,
        pytest.raises(OutputFileError, match="its directory does not exist"),
    ):
        run_schema_evolution_pipeline(args, console, allow_drops=False)
    spark.assert_not_called()


def test_a_commit_race_after_the_plan_check_fails_that_table_and_reports_progress(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    The plan matched, then another writer changes a table before its commit: that table's transaction (built on the
    table as planned) fails its requirements, the tables already committed stay, and the run says which is which.
    """
    schemas_dir = Path(pipeline_args.schemas_dir)
    _two_tables_to_update(isolated_target_catalog, schemas_dir, unique_db_name)
    plan = schemas_dir.parent / "plan.json"
    catalogs = (isolated_source_catalog, isolated_target_catalog, isolated_spark_session)
    _run_fresh(_with_plan(pipeline_args, "dry-run", plan_out=str(plan)), console, *catalogs)

    original = main_module._handle_update
    order: list[str] = []

    def racing_update(catalog, evolution_plan, *args):
        order.append(evolution_plan.identifier.table)
        if len(order) == 1:  # while the first table is applied, someone changes the other one
            other = "t2" if evolution_plan.identifier.table == "t1" else "t1"
            with isolated_target_catalog.load_table(f"{unique_db_name}.{other}").update_schema() as update:
                update.add_column("racer", StringType())
        return original(catalog, evolution_plan, *args)

    with (
        patch("iceberg_schema_evolution.main._handle_update", side_effect=racing_update),
        pytest.raises(CommitFailedException),
    ):
        _run_fresh(_with_plan(pipeline_args, "apply", plan=str(plan)), console, *catalogs)

    first, second = order
    assert _columns(isolated_target_catalog, unique_db_name, first) == ["id", "data"]
    assert _columns(isolated_target_catalog, unique_db_name, second) == ["id", "racer"]
    text = console.export_text()
    assert f"UPDATE {unique_db_name}.{first}" in text.split("Applied (")[1].split("\n")[0]
    assert f"Failed: UPDATE {unique_db_name}.{second} (a single commit: none of it was applied)" in text
    assert "Not attempted (0): -" in text


def test_execute_plans_reports_applied_failed_and_pending_on_a_mid_run_failure():
    out = Console(record=True, width=300, file=io.StringIO())
    catalog = MagicMock()
    catalog.create_table.side_effect = [None, RuntimeError("boom")]
    plans = [
        _plan(PlanAction.CREATE, IcebergSupportedObjectType.TABLE, table="a"),
        _plan(PlanAction.DROP, IcebergSupportedObjectType.TABLE, table="skipped"),
        _plan(PlanAction.CREATE, IcebergSupportedObjectType.TABLE, table="b"),
        _plan(PlanAction.DROP, IcebergSupportedObjectType.NAMESPACE, db="old"),
    ]
    for p in plans:
        p.desired_metadata = MagicMock(format_version=None, properties={})

    with pytest.raises(RuntimeError, match="boom"):
        _execute_plans(out, catalog, plans, allow_drops=False)

    text = out.export_text()
    assert "Apply stopped part way." in text
    assert "Applied (1): CREATE db.a\n" in text
    assert "Failed: CREATE db.b (a single commit: none of it was applied)" in text
    assert "Not attempted (1): DROP old\n" in text


def test_a_failed_database_drop_names_its_dropped_tables():
    out = Console(record=True, width=300, file=io.StringIO())
    catalog = MagicMock()
    catalog.drop_namespace.side_effect = RuntimeError("boom")

    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.NAMESPACE)
    plan.namespace_tables = [NamespaceTable(("db", IDENT_WITH_MARKUP), "uuid"), NamespaceTable(("db", "t2"), "uuid")]

    with (
        patch("iceberg_schema_evolution.main.namespace_drop.check_tables_are_unchanged"),
        pytest.raises(RuntimeError),
    ):
        _execute_plans(out, catalog, [plan], allow_drops=True)

    text = out.export_text()
    assert f"Failed: DROP db (tables dropped before that: db.{IDENT_QUOTED}, db.t2)" in text


def _main_drops_namespace(pipeline_args, monkeypatch, catalogs, db: str, tables: list[str], fault: dict):
    """Runs main() against a target whose namespace `db` is an orphan. `fault` replaces catalog methods for the run.
    Returns the exit code, the output and the number of `drop_namespace` calls."""
    source, target, spark = catalogs
    target.create_namespace(db, properties={"owner_team": "data-ops"})
    for table in tables:
        target.create_table(f"{db}.{table}", schema=Schema(NestedField(1, "id", IntegerType())))

    with (
        patch.dict(vars(target), fault),
        patch.object(target, "drop_namespace", wraps=target.drop_namespace) as drop_namespace,
    ):
        code, text = _run_main(
            pipeline_args,
            monkeypatch,
            lambda args, console, _allow_drops: _run_pipeline(args, console, source, target, spark, allow_drops=True),
        )
    return code, text, drop_namespace.call_count


def _assert_namespace_drop_stopped(target, db: str, text: str, drop_namespace_calls: int, started=True) -> None:
    assert drop_namespace_calls == 0
    assert target.load_namespace_properties(db)["owner_team"] == "data-ops"
    assert "DONE" not in text
    assert "Completed Successfully" not in text
    assert ("Applied (0): -" if started else "Error: ") in text
    assert ("Applying" in text) == started


@pytest.mark.parametrize("listings_before", [0, 1], ids=["while_planning", "before_the_first_write"])
@pytest.mark.parametrize("tables", [[], ["t1"]], ids=["empty", "one_table"])
def test_a_failed_listing_keeps_the_namespace(
    pipeline_args,
    monkeypatch,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
    tables,
    listings_before,
):
    target = isolated_target_catalog
    # The error of a namespace that another job deleted: it is a failure too, not a drop that is already complete.
    # Only one listing fails: `drop_namespace` makes its own, which then finds an empty namespace.
    listed = [(unique_db_name, t) for t in tables]
    failure = NoSuchNamespaceError("listing failed")
    listing = MagicMock(side_effect=[*[listed] * listings_before, failure, *[listed] * 5])

    code, text, calls = _main_drops_namespace(
        pipeline_args,
        monkeypatch,
        (isolated_source_catalog, target, isolated_spark_session),
        unique_db_name,
        tables,
        {"list_tables": listing},
    )

    assert code == 1
    assert f"{unique_db_name}: its tables cannot be listed (NoSuchNamespaceError: listing failed)" in text
    _assert_namespace_drop_stopped(target, unique_db_name, text, calls, started=False)
    assert target.list_tables(unique_db_name) == [(unique_db_name, t) for t in tables]


@pytest.mark.parametrize(
    ("failing_call", "dropped_before_error", "tables_left"),
    [(1, False, 3), (2, False, 2), (3, True, 0)],
    ids=["first", "later", "last_table_gone_but_error_returned"],
)
def test_a_failed_child_drop_keeps_the_namespace(
    pipeline_args,
    monkeypatch,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
    failing_call,
    dropped_before_error,
    tables_left,
):
    target = isolated_target_catalog
    real_drop = target.drop_table
    attempts = []

    def drop_table(identifier):
        attempts.append(identifier)
        if len(attempts) != failing_call:
            return real_drop(identifier)
        if dropped_before_error:
            real_drop(identifier)
        # The error of a table that another job deleted: it is a failure too.
        raise NoSuchTableError("child drop failed")

    code, text, calls = _main_drops_namespace(
        pipeline_args,
        monkeypatch,
        (isolated_source_catalog, target, isolated_spark_session),
        unique_db_name,
        ["t1", "t2", "t3"],
        {"drop_table": drop_table},
    )

    assert code == 1
    assert "Error: child drop failed" in text
    dropped = ", ".join(f"{unique_db_name}.{table}" for table in ["t1", "t2", "t3"][: failing_call - 1]) or "-"
    assert f"Failed: DROP {unique_db_name} (tables dropped before that: {dropped})" in text
    _assert_namespace_drop_stopped(target, unique_db_name, text, calls)
    assert len(attempts) == failing_call  # the tables after the failure are not attempted
    assert len(target.list_tables(unique_db_name)) == tables_left


def test_sigterm_during_a_child_drop_keeps_the_namespace(
    pipeline_args,
    monkeypatch,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
):
    target = isolated_target_catalog

    code, text, calls = _main_drops_namespace(
        pipeline_args,
        monkeypatch,
        (isolated_source_catalog, target, isolated_spark_session),
        unique_db_name,
        ["t1"],
        {"drop_table": lambda _identifier: signal.raise_signal(signal.SIGTERM)},
    )

    assert code == 143
    assert f"Interrupted: DROP {unique_db_name} (its commit may or may not have completed; tables dropped" in text
    assert "Terminated by SIGTERM." in text
    _assert_namespace_drop_stopped(target, unique_db_name, text, calls)


def test_ctrl_c_during_a_child_drop_keeps_the_namespace(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    target = isolated_target_catalog
    target.create_namespace(unique_db_name, properties={"owner_team": "data-ops"})
    target.create_table(f"{unique_db_name}.t1", schema=Schema(NestedField(1, "id", IntegerType())))
    interrupt = KeyboardInterrupt()

    # main() does not catch KeyboardInterrupt, so this test calls the pipeline.
    with (
        patch.object(target, "drop_table", side_effect=interrupt),
        patch.object(target, "drop_namespace", wraps=target.drop_namespace) as drop_namespace,
        pytest.raises(KeyboardInterrupt) as raised,
    ):
        _run_pipeline(pipeline_args, console, isolated_source_catalog, target, isolated_spark_session, allow_drops=True)

    assert raised.value is interrupt
    text = console.export_text()
    assert f"Interrupted: DROP {unique_db_name}" in text
    _assert_namespace_drop_stopped(target, unique_db_name, text, drop_namespace.call_count)


def test_a_successful_namespace_drop_removes_its_tables_and_reports_done(
    pipeline_args,
    monkeypatch,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
):
    target = isolated_target_catalog

    code, text, calls = _main_drops_namespace(
        pipeline_args,
        monkeypatch,
        (isolated_source_catalog, target, isolated_spark_session),
        unique_db_name,
        ["t1", "t2"],
        {},
    )

    assert code == 0
    assert calls == 1
    assert (
        f"Applying DROP on {unique_db_name}... \n      Recursively dropping 2 tables in {unique_db_name}... DONE"
        in text
    )
    assert (unique_db_name,) not in target.list_namespaces()


def test_apply_with_drops_keeps_a_reserved_namespace(
    pipeline_args,
    monkeypatch,
    isolated_source_catalog,
    isolated_target_catalog,
    unique_db_name,
    isolated_spark_session,
):
    target = isolated_target_catalog
    target.create_namespace("_schema_evolution", properties={"team": "data"})
    target.create_table("_schema_evolution.t", schema=Schema(NestedField(1, "id", IntegerType())))

    code, text, calls = _main_drops_namespace(
        pipeline_args,
        monkeypatch,
        (isolated_source_catalog, target, isolated_spark_session),
        unique_db_name,
        [],
        {},
    )

    assert code == 0
    assert calls == 1  # the ordinary orphan
    assert "_schema_evolution" not in text
    assert target.list_namespaces() == [("_schema_evolution",)]
    assert target.load_namespace_properties("_schema_evolution")["team"] == "data"
    assert target.list_tables("_schema_evolution") == [("_schema_evolution", "t")]


@pytest.mark.parametrize("interrupt", [SystemExit(143), KeyboardInterrupt()])
def test_an_interrupted_apply_still_reports_what_was_applied(interrupt):
    """SIGTERM (SystemExit 143, from termination.sigterm_unwinds) or Ctrl-C part way: report, then re-raise as is."""
    out = Console(record=True, width=300, file=io.StringIO())
    catalog = MagicMock()
    catalog.create_table.side_effect = [None, interrupt]
    plans = [
        _plan(PlanAction.CREATE, IcebergSupportedObjectType.TABLE, table="a"),
        _plan(PlanAction.CREATE, IcebergSupportedObjectType.TABLE, table="b"),
        _plan(PlanAction.CREATE, IcebergSupportedObjectType.TABLE, table="c"),
    ]
    for p in plans:
        p.desired_metadata = MagicMock(format_version=None, properties={})

    with pytest.raises(type(interrupt)) as raised:
        _execute_plans(out, catalog, plans, allow_drops=False)

    assert raised.value is interrupt
    text = out.export_text()
    assert "Applying CREATE on db.b... INTERRUPTED" in text
    assert "Applied (1): CREATE db.a\n" in text
    assert "Interrupted: CREATE db.b (its commit may or may not have completed)" in text
    assert "Not attempted (1): CREATE db.c\n" in text
