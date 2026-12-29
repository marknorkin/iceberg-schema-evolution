from unittest.mock import patch

from pyiceberg.schema import Schema
from pyiceberg.types import IntegerType, LongType, NestedField, StringType

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.catalogs.local.local_catalog import apply_ddl_locally
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.apply.table_apply import apply_diff_to_table
from iceberg_schema_evolution.plan.models import PlanAction
from iceberg_schema_evolution.plan.plan import build_evolution_plans


def build_loaded_ddls_from_catalog(catalog, db_name: str) -> LoadedDDLs:
    """
    Scans the 'Local' (Source) catalog and builds the LoadedDDLs object
    that the planner expects as input.
    """
    db_ident = IcebergIdentifier(None, db_name, None, IcebergSupportedObjectType.NAMESPACE)

    tables = []
    try:
        table_list = catalog.list_tables(db_name)
        for t_tuple in table_list:
            t_name = t_tuple[1]
            t_ident = IcebergIdentifier(None, db_name, t_name, IcebergSupportedObjectType.TABLE)
            tables.append(LoadedTable(identifier=t_ident, file_info=None))
    except Exception:
        pass

    loaded_db = LoadedDatabase(identifier=db_ident, file_info=None, tables=tables)
    return LoadedDDLs(databases={db_name: loaded_db})


def filter_plans_for_db(plans, db_name):
    """
    Since the Target Catalog is shared across tests (Session Scope),
    the planner will generate DROP plans for databases created by other tests.
    We filter those out to verify only the logic for the current test case.
    """
    return [p for p in plans if p.identifier.db == db_name]


def test_plan_create_full_stack(source_ice_catalog, target_ice_catalog, unique_db_name):
    """
    Scenario: Source has DB+Table. Target is empty.
    Result: Plans to CREATE both.
    """
    # given
    source_ice_catalog.create_namespace(unique_db_name)
    source_ice_catalog.create_table(f"{unique_db_name}.users", schema=Schema(NestedField(1, "id", IntegerType())))

    loaded_ddls = build_loaded_ddls_from_catalog(source_ice_catalog, unique_db_name)

    # when
    all_plans = build_evolution_plans(loaded_ddls, source_ice_catalog, target_ice_catalog)

    # Filter noise from other tests
    plans = filter_plans_for_db(all_plans, unique_db_name)

    # then
    assert len(plans) == 2

    # 1. DB Create
    db_plan = plans[0]
    assert db_plan.identifier.db == unique_db_name
    assert db_plan.action == PlanAction.CREATE

    # 2. Table Create
    tbl_plan = plans[1]
    assert tbl_plan.identifier.table == "users"
    assert tbl_plan.action == PlanAction.CREATE


def test_plan_update_detection(source_ice_catalog, target_ice_catalog, unique_db_name):
    """
    Scenario: Source and Target both have 'users'.
              Source adds a column 'email'.
    Result: Plan UPDATE for table.
    """
    # given
    schema_v1 = Schema(NestedField(1, "id", IntegerType()))

    source_ice_catalog.create_namespace(unique_db_name)
    target_ice_catalog.create_namespace(unique_db_name)

    source_ice_catalog.create_table(f"{unique_db_name}.users", schema=schema_v1)
    target_ice_catalog.create_table(f"{unique_db_name}.users", schema=schema_v1)

    # NOW: Source evolves
    with source_ice_catalog.load_table(f"{unique_db_name}.users").transaction() as txn:
        with txn.update_schema() as schema_txn:
            schema_txn.add_column("email", StringType())

    loaded_ddls = build_loaded_ddls_from_catalog(source_ice_catalog, unique_db_name)

    # when
    all_plans = build_evolution_plans(loaded_ddls, source_ice_catalog, target_ice_catalog)
    plans = filter_plans_for_db(all_plans, unique_db_name)

    # then
    assert len(plans) == 2

    # DB Plan (No change)
    assert plans[0].action == PlanAction.NO_OP

    # Table Plan (Update)
    tbl_plan = plans[1]
    assert tbl_plan.identifier.table == "users"
    assert tbl_plan.action == PlanAction.UPDATE
    assert tbl_plan.has_changes is True
    assert len(tbl_plan.table_diff.schema_diff.columns_to_add) == 1


def test_plan_drop_orphan_table(source_ice_catalog, target_ice_catalog, unique_db_name):
    """
    Scenario: Source has 'users'.
              Target has 'users' AND 'deprecated_logs'.
    Result: Plan DROP for 'deprecated_logs'.
    """
    # given
    # Source: Just 'users'
    source_ice_catalog.create_namespace(unique_db_name)
    source_ice_catalog.create_table(f"{unique_db_name}.users", schema=Schema(NestedField(1, "id", IntegerType())))

    # Target: 'users' AND 'deprecated_logs'
    target_ice_catalog.create_namespace(unique_db_name)
    target_ice_catalog.create_table(f"{unique_db_name}.users", schema=Schema(NestedField(1, "id", IntegerType())))
    target_ice_catalog.create_table(
        f"{unique_db_name}.deprecated_logs", schema=Schema(NestedField(1, "log_id", StringType()))
    )

    loaded_ddls = build_loaded_ddls_from_catalog(source_ice_catalog, unique_db_name)

    # when
    all_plans = build_evolution_plans(loaded_ddls, source_ice_catalog, target_ice_catalog)
    plans = filter_plans_for_db(all_plans, unique_db_name)

    # then
    # 1 DB Plan + 2 Table Plans = 3
    assert len(plans) == 3

    # Find the drop plan
    drop_plan = next(p for p in plans if p.identifier.table == "deprecated_logs")

    assert drop_plan.action == PlanAction.DROP
    assert drop_plan.desired_metadata is None


_USER_EVENTS_COLUMNS = """
    event_id   STRING NOT NULL,
    event_time TIMESTAMP NOT NULL,
    user_id    BIGINT NOT NULL,
    category   STRING,
    device     STRUCT<os: STRING, version: STRING>"""


def _create_user_events(spark_session, catalog_name: str, db_name: str, columns: str) -> None:
    apply_ddl_locally(spark_session, f"CREATE DATABASE IF NOT EXISTS {catalog_name}.{db_name}")
    apply_ddl_locally(spark_session, f"DROP TABLE IF EXISTS {catalog_name}.{db_name}.user_events")
    apply_ddl_locally(
        spark_session,
        f"CREATE TABLE {catalog_name}.{db_name}.user_events ({columns}) USING iceberg "
        "PARTITIONED BY (days(event_time), bucket(16, user_id))",
    )


def _deploy_user_events_v1(spark_session, source_catalog, target_catalog, catalog_name: str, db_name: str) -> None:
    """The target as an earlier run created it: v1 materialized by Spark, then created through PyIceberg."""
    _create_user_events(spark_session, catalog_name, db_name, _USER_EVENTS_COLUMNS)
    v1 = source_catalog.load_table(f"{db_name}.user_events")
    target_catalog.create_namespace(db_name)
    target_catalog.create_table(f"{db_name}.user_events", schema=v1.schema(), partition_spec=v1.spec())


def _plan_and_apply_user_events(source_catalog, target_catalog, db_name: str):
    loaded_ddls = build_loaded_ddls_from_catalog(source_catalog, db_name)
    plans = filter_plans_for_db(build_evolution_plans(loaded_ddls, source_catalog, target_catalog), db_name)
    tbl_plan = plans[1]
    assert tbl_plan.identifier.table == "user_events"
    if tbl_plan.action == PlanAction.UPDATE:
        apply_diff_to_table(target_catalog.load_table(f"{db_name}.user_events"), tbl_plan.table_diff, allow_drops=False)
    return tbl_plan


def test_plan_top_level_add_beside_struct_column_plans_only_the_add(
    spark_session, source_ice_catalog, target_ice_catalog, source_test_catalog_name, unique_db_name
):
    """
    Scenario: The target has user_events with a STRUCT column; the schema file adds a top-level column.
              Spark numbers the struct's fields afresh (6, 7 -> 7, 8), so they differ from the target's.
    Result: Only the ADD is planned (no ALTER of the struct), it applies, and a re-plan is a NO_OP.
    """
    # given
    _deploy_user_events_v1(
        spark_session, source_ice_catalog, target_ice_catalog, source_test_catalog_name, unique_db_name
    )
    _create_user_events(
        spark_session, source_test_catalog_name, unique_db_name, _USER_EVENTS_COLUMNS + ",\n    country STRING"
    )
    local_device = source_ice_catalog.load_table(f"{unique_db_name}.user_events").schema().find_field("device")
    target_device = target_ice_catalog.load_table(f"{unique_db_name}.user_events").schema().find_field("device")
    assert local_device.field_type != target_device.field_type  # the ids differ: the bug's precondition

    # when
    tbl_plan = _plan_and_apply_user_events(source_ice_catalog, target_ice_catalog, unique_db_name)

    # then
    schema_diff = tbl_plan.table_diff.schema_diff
    assert tbl_plan.action == PlanAction.UPDATE
    assert [c.name for c in schema_diff.columns_to_add] == ["country"]
    assert schema_diff.columns_to_alter == []
    assert schema_diff.nested_columns_to_add == []
    assert schema_diff.columns_to_drop == []
    assert schema_diff.unsupported_changes == []
    assert tbl_plan.table_diff.partition_spec_changed is False

    target_schema = target_ice_catalog.load_table(f"{unique_db_name}.user_events").schema()
    assert target_schema.find_field("country").field_type == StringType()
    assert _plan_and_apply_user_events(source_ice_catalog, target_ice_catalog, unique_db_name).action == (
        PlanAction.NO_OP
    )


def test_plan_field_added_inside_struct_column_is_added_by_path(
    spark_session, source_ice_catalog, target_ice_catalog, source_test_catalog_name, unique_db_name
):
    """
    Scenario: The schema file adds a field to the STRUCT column (device.browser).
    Result: A nested ADD by path, applied with update_schema; a re-plan is a NO_OP.
    """
    # given
    _deploy_user_events_v1(
        spark_session, source_ice_catalog, target_ice_catalog, source_test_catalog_name, unique_db_name
    )
    _create_user_events(
        spark_session,
        source_test_catalog_name,
        unique_db_name,
        _USER_EVENTS_COLUMNS.replace("version: STRING>", "version: STRING, browser: STRING>"),
    )

    # when
    tbl_plan = _plan_and_apply_user_events(source_ice_catalog, target_ice_catalog, unique_db_name)

    # then
    schema_diff = tbl_plan.table_diff.schema_diff
    assert tbl_plan.action == PlanAction.UPDATE
    assert [path for path, _ in schema_diff.nested_columns_to_add] == [("device", "browser")]
    assert schema_diff.columns_to_add == []
    assert schema_diff.columns_to_alter == []

    target_schema = target_ice_catalog.load_table(f"{unique_db_name}.user_events").schema()
    assert target_schema.find_field("device.browser").field_type == StringType()
    assert _plan_and_apply_user_events(source_ice_catalog, target_ice_catalog, unique_db_name).action == (
        PlanAction.NO_OP
    )


def test_plan_removed_column_comments_are_removed_from_the_target(
    spark_session, source_ice_catalog, target_ice_catalog, source_test_catalog_name, unique_db_name
):
    """
    Scenario: The schema file removes comments: of top-level and nested columns, alone and together with a type or
              nullability change. One comment stays.
    Result: The apply removes these comments only, and a re-plan is a NO_OP.
    """
    # given
    _create_user_events(
        spark_session,
        source_test_catalog_name,
        unique_db_name,
        """
        event_time TIMESTAMP NOT NULL COMMENT 'kept',
        user_id    BIGINT NOT NULL,
        category   STRING COMMENT 'old',
        clicks     INT COMMENT 'old',
        event_id   STRING NOT NULL COMMENT 'old',
        score      INT NOT NULL COMMENT 'old',
        device     STRUCT<os: STRING COMMENT 'old', cores: INT NOT NULL COMMENT 'old'> COMMENT 'old',
        items      ARRAY<STRUCT<qty: INT COMMENT 'old'>> COMMENT 'old',
        geo        MAP<STRING, STRUCT<lat: STRING COMMENT 'old'>> COMMENT 'old'""",
    )
    v1 = source_ice_catalog.load_table(f"{unique_db_name}.user_events")
    target_ice_catalog.create_namespace(unique_db_name)
    target_ice_catalog.create_table(f"{unique_db_name}.user_events", schema=v1.schema(), partition_spec=v1.spec())
    _create_user_events(
        spark_session,
        source_test_catalog_name,
        unique_db_name,
        """
        event_time TIMESTAMP NOT NULL COMMENT 'kept',
        user_id    BIGINT NOT NULL,
        category   STRING,
        clicks     BIGINT,
        event_id   STRING,
        score      BIGINT,
        device     STRUCT<os: STRING, cores: BIGINT>,
        items      ARRAY<STRUCT<qty: BIGINT>>,
        geo        MAP<STRING, STRUCT<lat: STRING>>""",
    )

    # when
    tbl_plan = _plan_and_apply_user_events(source_ice_catalog, target_ice_catalog, unique_db_name)

    # then
    assert tbl_plan.action == PlanAction.UPDATE
    changed = [
        *("category", "clicks", "event_id", "score", "device", "device.os", "device.cores"),
        *("items", "items.element.qty", "geo", "geo.value.lat"),
    ]
    assert {c["column"] for c in tbl_plan.table_diff.schema_diff.columns_to_alter if "doc" in c} == set(changed)

    target_schema = target_ice_catalog.load_table(f"{unique_db_name}.user_events").schema()
    assert {name: target_schema.find_field(name).doc for name in changed if target_schema.find_field(name).doc} == {}
    assert target_schema.find_field("event_time").doc == "kept"
    for name in ("clicks", "score", "device.cores", "items.element.qty"):
        assert target_schema.find_field(name).field_type == LongType()
    for name in ("event_id", "score", "device.cores"):
        assert target_schema.find_field(name).required is False
    assert _plan_and_apply_user_events(source_ice_catalog, target_ice_catalog, unique_db_name).action == (
        PlanAction.NO_OP
    )


def test_plan_never_contains_a_reserved_namespace(isolated_source_catalog, isolated_target_catalog, unique_db_name):
    """
    Scenario: The target has namespaces with the reserved prefix (with and without a table) and an ordinary orphan.
    Result: Only the orphan is planned, and nothing is read from the reserved namespaces.
    """
    # given
    target = isolated_target_catalog
    reserved = ["_schema_evolution", "_schema_evolution_lock", "_Schema_Evolution_X"]
    for db in [*reserved, unique_db_name]:
        target.create_namespace(db, properties={"team": "data"})
    target.create_table("_schema_evolution.t", schema=Schema(NestedField(1, "id", IntegerType())))

    # when
    with patch.object(
        target, "load_namespace_properties", wraps=target.load_namespace_properties
    ) as load_namespace_properties:
        plans = build_evolution_plans(LoadedDDLs(databases={}), isolated_source_catalog, target)

    # then
    assert {(ns,) for ns in reserved} <= set(target.list_namespaces())
    assert [(p.action, p.identifier.db, p.identifier.table) for p in plans] == [(PlanAction.DROP, unique_db_name, None)]
    assert load_namespace_properties.call_count == 1
