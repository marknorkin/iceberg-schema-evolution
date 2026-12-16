import io
import signal
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, LongType, NestedField, StringType
from rich.console import Console

from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files import sql_schemas_file_loader
from iceberg_schema_evolution.main import (
    _execute_plans,
    _report_changes,
    main,
    run_schema_evolution_pipeline,
)
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.plan import build_evolution_plans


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


def test_pipeline_skips_drop_without_flag(
    pipeline_args, console, isolated_source_catalog, isolated_target_catalog, unique_db_name, isolated_spark_session
):
    """
    Scenario: Orphan table. allow_drops=False.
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
        run_schema_evolution_pipeline(pipeline_args, console, allow_drops=False)

    assert isolated_target_catalog.table_exists(f"{unique_db_name}.orphan_table")
    assert "SKIPPED (Safety)" in console.export_text()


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
    plan = MagicMock(action=PlanAction.DROP)
    plan.identifier.fully_qualified_name = "db.[bold green]t[/bold green]"

    _report_changes(out, [plan])

    assert "DROP DETECTED: db.[bold green]t[/bold green]" in out.export_text()


IDENT_WITH_MARKUP = "[bold green]t[/bold green]\x1b[2K"
IDENT_SHOWN = "[bold green]t[/bold green]\\x1b[2K"


def _plan(action, object_type, db="db", table=None):
    return EvolutionPlan(
        identifier=IcebergIdentifier(catalog=None, db=db, table=table, type=object_type),
        action=action,
    )


def test_execute_plans_prints_the_applied_name_literally():
    out = Console(record=True, width=200, file=io.StringIO())
    catalog = MagicMock()
    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.TABLE, table=IDENT_WITH_MARKUP)

    _execute_plans(out, catalog, [plan], allow_drops=True)

    text = out.export_text()
    assert f"Applying DROP on db.{IDENT_SHOWN}... DONE" in text
    assert "\x1b" not in text
    catalog.drop_table.assert_called_once_with(f"db.{IDENT_WITH_MARKUP}")


def test_recursive_namespace_drop_prints_the_database_name_literally():
    out = Console(record=True, width=200, file=io.StringIO())
    catalog = MagicMock()
    catalog.list_tables.return_value = [("x", "t1")]
    plan = _plan(PlanAction.DROP, IcebergSupportedObjectType.NAMESPACE, db=IDENT_WITH_MARKUP)

    _execute_plans(out, catalog, [plan], allow_drops=True)

    text = out.export_text()
    assert f"Recursively dropping 1 tables in {IDENT_SHOWN}..." in text
    assert "\x1b" not in text
    catalog.drop_namespace.assert_called_once_with(IDENT_WITH_MARKUP)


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
    out = Console(record=True, width=200, file=io.StringIO())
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
