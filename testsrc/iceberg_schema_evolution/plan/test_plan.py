from unittest.mock import MagicMock, patch

import pytest
from pyiceberg.catalog import Catalog
from pyiceberg.exceptions import NoSuchTableError

from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import (
    LoadedDatabase,
    LoadedDDLs,
    LoadedTable,
)
from iceberg_schema_evolution.models import IcebergIdentifier, IcebergMetadata, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.diff.table_diff import SchemaDiff, TableDiff
from iceberg_schema_evolution.plan.models import PlanAction
from iceberg_schema_evolution.plan.plan import _as_declared, build_evolution_plans


@pytest.fixture
def mock_local_catalog():
    return MagicMock(spec=Catalog)


@pytest.fixture
def mock_target_catalog():
    return MagicMock(spec=Catalog)


@pytest.fixture
def empty_metadata():
    return IcebergMetadata(resource_type=IcebergSupportedObjectType.NAMESPACE, schema=None, properties={})


def create_loaded_ddls(db_name="db1", table_names=["t1"]) -> LoadedDDLs:
    """Helper to create the 'Loaded' YAML structure."""
    db_ident = IcebergIdentifier(None, db_name, None, IcebergSupportedObjectType.NAMESPACE)
    tables = []
    for t in table_names:
        t_ident = IcebergIdentifier(None, db_name, t, IcebergSupportedObjectType.TABLE)
        tables.append(LoadedTable(identifier=t_ident, file_info=None))

    db = LoadedDatabase(identifier=db_ident, file_info=None, tables=tables)
    return LoadedDDLs(databases={db_name: db})


@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
@patch("iceberg_schema_evolution.plan.plan.calculate_database_diff")
@patch("iceberg_schema_evolution.plan.plan.calculate_table_diff")
def test_plan_create_new_database_and_table(
    mock_table_diff, mock_db_diff, mock_extract, mock_local_catalog, mock_target_catalog, empty_metadata
):
    """
    Scenario: Target is empty. Local has DB 'marketing' and Table 'users'.
    Expected: Plan CREATE for DB, Plan CREATE for Table.
    """
    # given
    loaded_ddls = create_loaded_ddls("marketing", ["users"])

    # Mock Target: No namespaces
    mock_target_catalog.list_namespaces.return_value = []

    # Mock Extract: Always returns some metadata
    mock_extract.return_value = empty_metadata

    # Mock Table Existence: the planner loads the target table itself (and keeps it for the apply)
    mock_target_catalog.load_table.side_effect = NoSuchTableError("Missing")

    # when
    plans = build_evolution_plans(loaded_ddls, mock_local_catalog, mock_target_catalog)

    # then
    assert len(plans) == 2
    assert plans[0].action == PlanAction.CREATE
    assert plans[1].action == PlanAction.CREATE


@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
@patch("iceberg_schema_evolution.plan.plan.calculate_database_diff")
@patch("iceberg_schema_evolution.plan.plan.calculate_table_diff")
def test_plan_update_database_no_op_table(
    mock_tbl_diff, mock_db_diff, mock_extract, mock_local_catalog, mock_target_catalog, empty_metadata
):
    """
    Scenario: DB exists but properties changed. Table exists and matches exactly.
    Expected: Plan UPDATE for DB, Plan NO_OP for Table.
    """
    # given
    loaded_ddls = create_loaded_ddls("marketing", ["users"])

    # Target has DB and Table
    mock_target_catalog.list_namespaces.return_value = [("marketing",)]
    mock_target_catalog.list_tables.return_value = [("marketing", "users")]

    mock_extract.return_value = empty_metadata

    # DB Diff says YES changes
    mock_db_diff.return_value.has_changes = True

    # Table Diff says NO changes
    mock_tbl_diff.return_value = TableDiff()

    # when
    plans = build_evolution_plans(loaded_ddls, mock_local_catalog, mock_target_catalog)

    # then
    assert len(plans) == 2
    assert plans[0].action == PlanAction.UPDATE
    assert plans[1].action == PlanAction.NO_OP


@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
def test_plan_drop_database(mock_extract, mock_local_catalog, mock_target_catalog, empty_metadata):
    """
    Scenario: Target has 'old_db'. Local has nothing.
    Expected: Plan DROP for 'old_db'.
    """
    # given
    loaded_ddls = LoadedDDLs(databases={})  # Empty local state

    mock_target_catalog.list_namespaces.return_value = [("old_db",)]
    mock_extract.return_value = empty_metadata

    # when
    plans = build_evolution_plans(loaded_ddls, mock_local_catalog, mock_target_catalog)

    # then
    assert len(plans) == 1
    assert plans[0].identifier.db == "old_db"
    assert plans[0].action == PlanAction.DROP


@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
@patch("iceberg_schema_evolution.plan.plan.calculate_database_diff")
@patch("iceberg_schema_evolution.plan.plan.calculate_table_diff")
def test_sync_tables_drops_unknown_remote_tables(
    mock_tbl_diff, mock_db_diff, mock_extract, mock_local_catalog, mock_target_catalog, empty_metadata
):
    """
    Scenario:
      - Local YAML has table 'users'.
      - Target Catalog has tables 'users' AND 'legacy_data'.
    Expected:
      - 'users': NO_OP (step 2)
      - 'legacy_data': DROP (step 3)
    """
    # given
    loaded_ddls = create_loaded_ddls("marketing", ["users"])

    mock_target_catalog.list_namespaces.return_value = [("marketing",)]
    # Target has an EXTRA table "legacy_data"
    mock_target_catalog.list_tables.return_value = [("marketing", "users"), ("marketing", "legacy_data")]

    mock_extract.return_value = empty_metadata
    # Ensure explicit matching says NO changes
    mock_db_diff.return_value.has_changes = False
    mock_tbl_diff.return_value = TableDiff()

    # when
    plans = build_evolution_plans(loaded_ddls, mock_local_catalog, mock_target_catalog)

    # then
    table_plans = [p for p in plans if p.identifier.type == IcebergSupportedObjectType.TABLE]
    assert len(table_plans) == 2

    # 1. Users -> NO_OP
    users_plan = next(p for p in table_plans if p.identifier.table == "users")
    assert users_plan.action == PlanAction.NO_OP

    # 2. Legacy Data -> DROP
    drop_plan = next(p for p in table_plans if p.identifier.table == "legacy_data")
    assert drop_plan.action == PlanAction.DROP
    assert drop_plan.desired_metadata is None


def _table_meta(format_version, properties):
    return IcebergMetadata(
        resource_type=IcebergSupportedObjectType.TABLE,
        schema=None,
        properties=properties,
        format_version=format_version,
    )


def test_as_declared_keeps_only_declared_engine_defaults_and_format_version():
    # given: what the local Spark run produced
    desired = _table_meta(2, {"write.parquet.compression-codec": "zstd", "team": "x"})

    # when: nothing engine-related declared
    view = _as_declared(desired, {"team": "x"})

    # then
    assert view.properties == {"team": "x"}
    assert view.format_version is None
    assert desired.format_version == 2  # the original (used for CREATE) is untouched

    # when: both declared
    view = _as_declared(desired, {"team": "x", "format-version": "2", "write.parquet.compression-codec": "zstd"})

    # then
    assert view.properties == {"write.parquet.compression-codec": "zstd", "team": "x"}
    assert view.format_version == 2


@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
def test_plan_fails_when_target_cannot_write_format_version(mock_extract, mock_local_catalog, mock_target_catalog):
    """
    Scenario: The local run materialized a format version PyIceberg cannot write (e.g. after a runtime bump to v3).
    Expected: Planning fails with a clear error instead of creating the table with a different version.
    """
    # given
    mock_target_catalog.list_namespaces.return_value = []
    mock_extract.side_effect = lambda catalog, ident: (
        _table_meta(3, {}) if ident.type == IcebergSupportedObjectType.TABLE else _table_meta(None, {})
    )

    # then
    with pytest.raises(ValueError, match=r"db1\.t1: format version 3 cannot be written to the target"):
        build_evolution_plans(create_loaded_ddls(), mock_local_catalog, mock_target_catalog)


def _format_guard_ddls(declared_properties: dict[str, str]) -> LoadedDDLs:
    ddls = create_loaded_ddls()
    ddls.databases["db1"].tables[0].declared_properties.update(declared_properties)
    return ddls


@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
def test_max_format_version_rejects_creating_a_table_above_it(mock_extract, mock_local_catalog, mock_target_catalog):
    """
    Scenario: --max-format-version 1 and a new table whose file declares no version (the local run made it v2).
    Expected: Planning fails, pointing at the declaration that would fix it.
    """
    mock_target_catalog.list_namespaces.return_value = []

    mock_target_catalog.load_table.side_effect = NoSuchTableError("t1")

    def extract(catalog, ident):
        if ident.type == IcebergSupportedObjectType.NAMESPACE:
            return _table_meta(None, {})
        return _table_meta(2, {})

    mock_extract.side_effect = extract

    expected = r"db1\.t1: format version 2 is above --max-format-version 1.*'format-version'"
    with pytest.raises(ValueError, match=expected):
        build_evolution_plans(create_loaded_ddls(), mock_local_catalog, mock_target_catalog, max_format_version=1)

    # within the limit
    plans = build_evolution_plans(create_loaded_ddls(), mock_local_catalog, mock_target_catalog, max_format_version=2)
    assert [p.action for p in plans] == [PlanAction.CREATE, PlanAction.CREATE]


@patch("iceberg_schema_evolution.plan.plan.calculate_table_diff")
@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
def test_max_format_version_checks_only_declared_versions_of_existing_tables(
    mock_extract, mock_table_diff, mock_local_catalog, mock_target_catalog
):
    """
    Scenario: The table exists at v1 in the target, --max-format-version 1.
    Expected: Undeclared, the local v2 is never applied, so planning passes; a declared upgrade to v2 fails.
    """
    mock_target_catalog.list_namespaces.return_value = [("db1",)]
    mock_target_catalog.list_tables.return_value = [("db1", "t1")]

    def extract(catalog, ident):
        if ident.type == IcebergSupportedObjectType.NAMESPACE:
            return _table_meta(None, {})
        return _table_meta(2 if catalog is mock_local_catalog else 1, {})

    mock_extract.side_effect = extract
    mock_table_diff.return_value = TableDiff()

    plans = build_evolution_plans(create_loaded_ddls(), mock_local_catalog, mock_target_catalog, max_format_version=1)
    assert plans[1].action == PlanAction.NO_OP
    assert mock_table_diff.call_args.args[1].format_version is None  # undeclared: not diffed

    with pytest.raises(ValueError, match="above --max-format-version 1"):
        build_evolution_plans(
            _format_guard_ddls({"format-version": "2"}), mock_local_catalog, mock_target_catalog, max_format_version=1
        )


@patch("iceberg_schema_evolution.plan.plan.calculate_table_diff")
@patch("iceberg_schema_evolution.plan.plan.extract_full_metadata")
def test_unsupported_schema_change_fails_the_plan(
    mock_extract, mock_table_diff, mock_local_catalog, mock_target_catalog
):
    """
    Scenario: The diff of an existing table holds a change Iceberg cannot make (a struct column turned into a string).
    Expected: Planning fails, so dry-run exits 1 too and apply touches no table.
    """
    mock_target_catalog.list_namespaces.return_value = [("db1",)]
    mock_target_catalog.list_tables.return_value = [("db1", "t1")]
    mock_extract.return_value = _table_meta(None, {})
    mock_table_diff.return_value = TableDiff(
        has_changes=True,
        schema_diff=SchemaDiff(unsupported_changes=["device: cannot change type struct<os: string> -> string"]),
    )

    with pytest.raises(ValueError, match=r"db1\.t1: schema changes Iceberg cannot make in place: device: cannot"):
        build_evolution_plans(create_loaded_ddls(), mock_local_catalog, mock_target_catalog)
