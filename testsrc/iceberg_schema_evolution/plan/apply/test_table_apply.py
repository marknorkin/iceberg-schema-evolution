import logging

import pytest
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortOrder
from pyiceberg.transforms import BucketTransform, DayTransform, IdentityTransform
from pyiceberg.types import (
    IntegerType,
    ListType,
    LongType,
    MapType,
    NestedField,
    StringType,
    StructType,
    TimestampType,
)

from iceberg_schema_evolution.models import IcebergMetadata, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.apply.table_apply import apply_diff_to_table
from iceberg_schema_evolution.plan.diff.table_diff import SchemaDiff, TableDiff, calculate_table_diff


def create_target_table(catalog, db, table_name, schema, properties=None):
    """Helper to create a fresh table in the target catalog."""
    catalog.create_namespace(db)
    return catalog.create_table(identifier=f"{db}.{table_name}", schema=schema, properties=properties or {})


def test_apply_schema_changes_add_drop_alter(target_ice_catalog, unique_db_name):
    """
    Scenario:
    1. Add a new column 'email'.
    2. Drop an existing column 'temp_col'.
    3. Promote 'count' from Integer to Long (Type Evolution).
    4. Update doc string for 'id'.
    """
    # given
    table_name = "schema_test"
    initial_schema = Schema(
        NestedField(1, "id", IntegerType(), doc="original doc"),
        NestedField(2, "count", IntegerType()),
        NestedField(3, "temp_col", StringType()),
    )
    table = create_target_table(target_ice_catalog, unique_db_name, table_name, initial_schema)

    # Construct SchemaDiff
    # Note: field IDs in diff objects come from the "Desired" (Source) state.
    # In a real run, IDs might differ, but names match.
    diff = TableDiff(
        has_changes=True,
        schema_diff=SchemaDiff(
            columns_to_add=[NestedField(4, "email", StringType(), doc="new column")],
            columns_to_drop=["temp_col"],
            columns_to_alter=[{"column": "count", "desired": LongType()}, {"column": "id", "doc": "updated doc"}],
        ),
    )

    # when
    apply_diff_to_table(table, diff, allow_drops=True)

    # then
    updated_table = target_ice_catalog.load_table(f"{unique_db_name}.{table_name}")
    new_schema = updated_table.schema()

    # 1. Check Add
    assert new_schema.find_field("email").field_type == StringType()

    # 2. Check Drop
    with pytest.raises(ValueError):
        new_schema.find_field("temp_col")

    # 3. Check Alter Type (Int -> Long is safe)
    assert new_schema.find_field("count").field_type == LongType()

    # 4. Check Alter Doc
    assert new_schema.find_field("id").doc == "updated doc"


def test_apply_property_changes(target_ice_catalog, unique_db_name):
    """
    Scenario: Add new properties, update existing ones, and remove obsolete ones.
    """
    # given
    table_name = "prop_test"
    table = create_target_table(
        target_ice_catalog,
        unique_db_name,
        table_name,
        schema=Schema(NestedField(1, "id", IntegerType())),
        properties={"keep": "yes", "update_me": "old", "remove_me": "bye"},
    )

    diff = TableDiff(
        has_changes=True,
        properties_to_set={"update_me": "new", "new_prop": "hello"},
        properties_to_remove=["remove_me"],
    )

    # when
    apply_diff_to_table(table, diff, allow_drops=False)

    # then
    updated_table = target_ice_catalog.load_table(f"{unique_db_name}.{table_name}")
    props = updated_table.properties

    assert props["keep"] == "yes"
    assert props["update_me"] == "new"
    assert props["new_prop"] == "hello"
    assert "remove_me" not in props


def test_apply_partition_evolution(target_ice_catalog, unique_db_name):
    """
    Scenario: Change partitioning from Unpartitioned -> Partitioned by 'ts' (Day).
    """
    # given
    table_name = "part_test"

    initial_schema = Schema(NestedField(1, "id", IntegerType()), NestedField(2, "ts", TimestampType()))
    table = create_target_table(target_ice_catalog, unique_db_name, table_name, initial_schema)

    # Desired State (Source)
    desired_schema = Schema(NestedField(1001, "id", IntegerType()), NestedField(1002, "ts", TimestampType()))

    desired_spec = PartitionSpec(PartitionField(source_id=1002, field_id=1000, transform=DayTransform(), name="ts_day"))

    diff = TableDiff(
        has_changes=True,
        partition_spec_changed=True,
        desired_partition_spec=desired_spec,
        desired_schema=desired_schema,
    )

    # when
    apply_diff_to_table(table, diff, allow_drops=False)

    # then
    updated_table = target_ice_catalog.load_table(f"{unique_db_name}.{table_name}")
    spec = updated_table.spec()

    assert len(spec.fields) == 1
    field = spec.fields[0]

    assert field.name == "ts_day"
    assert str(field.transform) == "day"
    # Verify it bound to the correct column in the TARGET schema (ID=2, not 1002)
    assert field.source_id == 2


def test_apply_sort_order_logs_warning(target_ice_catalog, unique_db_name, caplog):
    """
    Scenario: Sort order changes are detected.
    Expected: Warning log is emitted (since we skipped implementation), no crash.
    """
    # given
    table_name = "sort_test"
    table = create_target_table(
        target_ice_catalog, unique_db_name, table_name, Schema(NestedField(1, "id", IntegerType()))
    )

    diff = TableDiff(
        has_changes=True,
        sort_order_changed=True,  # Trigger the logic
    )

    # when
    with caplog.at_level(logging.WARNING):
        apply_diff_to_table(table, diff, allow_drops=False)

    # then
    assert "SKIPPING Sort Order update" in caplog.text
    assert "apply leaves the target order unchanged" in caplog.text
    assert "WRITE ORDERED BY" not in caplog.text


def test_no_changes_returns_early(target_ice_catalog, unique_db_name, caplog):
    """
    Scenario: Diff has no changes.
    Expected: Info log, no transaction started.
    """
    # given
    table_name = "no_change_test"
    table = create_target_table(
        target_ice_catalog, unique_db_name, table_name, Schema(NestedField(1, "id", IntegerType()))
    )

    diff = TableDiff(has_changes=False)

    # when
    with caplog.at_level(logging.INFO):
        apply_diff_to_table(table, diff, allow_drops=False)

    # then
    assert "No changes detected" in caplog.text
    assert "Starting transaction" not in caplog.text


def _create_v1_table(catalog, db, table_name):
    return create_target_table(
        catalog, db, table_name, Schema(NestedField(1, "id", IntegerType())), properties={"format-version": "1"}
    )


def _upgrade_and_add_column_diff():
    return TableDiff(
        has_changes=True,
        schema_diff=SchemaDiff(columns_to_add=[NestedField(2, "email", StringType())]),
        current_format_version=1,
        desired_format_version=2,
    )


def test_apply_format_upgrade_with_ddl_change_is_one_commit(target_ice_catalog, unique_db_name):
    """
    Scenario: v1 table; the plan upgrades to v2 and adds a column, with --allow-format-upgrade.
    Result: Both changes land, as ONE new metadata version (single atomic commit).
    """
    # given
    table = _create_v1_table(target_ice_catalog, unique_db_name, "upgrade_me")
    versions_before = len(table.metadata.metadata_log)

    # when
    apply_diff_to_table(table, _upgrade_and_add_column_diff(), allow_drops=False, allow_format_upgrade=True)

    # then
    updated = target_ice_catalog.load_table(f"{unique_db_name}.upgrade_me")
    assert updated.metadata.format_version == 2
    assert updated.schema().find_field("email").field_type == StringType()
    assert len(updated.metadata.metadata_log) == versions_before + 1


def test_apply_format_upgrade_without_flag_changes_nothing(target_ice_catalog, unique_db_name):
    """
    Scenario: Same plan, without --allow-format-upgrade.
    Result: Fails before the transaction; neither the upgrade nor the column is applied.
    """
    # given
    table = _create_v1_table(target_ice_catalog, unique_db_name, "keep_v1")

    # then
    with pytest.raises(RuntimeError, match="--allow-format-upgrade"):
        apply_diff_to_table(table, _upgrade_and_add_column_diff(), allow_drops=False)

    unchanged = target_ice_catalog.load_table(f"{unique_db_name}.keep_v1")
    assert unchanged.metadata.format_version == 1
    assert [f.name for f in unchanged.schema().fields] == ["id"]


def test_apply_format_downgrade_always_fails(target_ice_catalog, unique_db_name):
    # given
    table = create_target_table(
        target_ice_catalog, unique_db_name, "v2_table", Schema(NestedField(1, "id", IntegerType()))
    )
    diff = TableDiff(has_changes=True, current_format_version=2, desired_format_version=1)

    # then: even with the upgrade flag
    with pytest.raises(RuntimeError, match="cannot be downgraded"):
        apply_diff_to_table(table, diff, allow_drops=False, allow_format_upgrade=True)
    assert target_ice_catalog.load_table(f"{unique_db_name}.v2_table").metadata.format_version == 2


def _nested_schema(qty_type, *device_fields: NestedField, lon: bool = False) -> Schema:
    geo_value = [NestedField(40, "lat", StringType())] + ([NestedField(41, "lon", StringType())] if lon else [])
    return Schema(
        NestedField(1, "device", StructType(*device_fields)),
        NestedField(2, "items", ListType(20, StructType(NestedField(21, "qty", qty_type)), element_required=False)),
        NestedField(3, "geo", MapType(30, StringType(), 31, StructType(*geo_value), value_required=False)),
    )


def test_apply_nested_changes_by_path(target_ice_catalog, unique_db_name):
    """
    Scenario: Diff two schemas whose nested ids differ, then apply: a field added to a struct and to a map value's
              struct, a struct field dropped, a list element's struct field promoted int -> long.
    Result: The target matches the desired schema; diffing again finds nothing.
    """
    # given
    current_schema = _nested_schema(
        IntegerType(), NestedField(10, "os", StringType()), NestedField(11, "legacy", StringType())
    )
    table = create_target_table(target_ice_catalog, unique_db_name, "nested", current_schema)
    desired = create_table_meta(
        schema=_nested_schema(
            LongType(), NestedField(50, "os", StringType()), NestedField(51, "browser", StringType()), lon=True
        )
    )
    diff = calculate_table_diff(create_table_meta(schema=table.schema()), desired)

    # when
    apply_diff_to_table(table, diff, allow_drops=True)

    # then
    new_schema = target_ice_catalog.load_table(f"{unique_db_name}.nested").schema()
    assert new_schema.find_field("device.browser").field_type == StringType()
    assert new_schema.find_field("geo.value.lon").field_type == StringType()
    assert new_schema.find_field("items.element.qty").field_type == LongType()
    with pytest.raises(ValueError):
        new_schema.find_field("device.legacy")
    assert calculate_table_diff(create_table_meta(schema=new_schema), desired).has_changes is False


def test_apply_nested_drop_requires_allow_drops(target_ice_catalog, unique_db_name):
    # given
    schema = _nested_schema(IntegerType(), NestedField(10, "os", StringType()), NestedField(11, "legacy", StringType()))
    table = create_target_table(target_ice_catalog, unique_db_name, "nested_drop", schema)
    desired = create_table_meta(schema=_nested_schema(IntegerType(), NestedField(50, "os", StringType())))
    diff = calculate_table_diff(create_table_meta(schema=table.schema()), desired)

    # then
    with pytest.raises(RuntimeError, match=r"dropping columns \['device.legacy'\]"):
        apply_diff_to_table(table, diff, allow_drops=False)
    assert target_ice_catalog.load_table(f"{unique_db_name}.nested_drop").schema().find_field("device.legacy")


def test_apply_unsupported_schema_change_fails_before_any_change(target_ice_catalog, unique_db_name):
    # given
    schema = Schema(NestedField(1, "device", StructType(NestedField(2, "os", StringType()))))
    table = create_target_table(target_ice_catalog, unique_db_name, "kind_change", schema)
    desired = create_table_meta(
        schema=Schema(NestedField(1, "device", StringType()), NestedField(2, "country", StringType()))
    )
    diff = calculate_table_diff(create_table_meta(schema=table.schema()), desired)

    # then
    with pytest.raises(RuntimeError, match=r"device: cannot change type struct<os: string> -> string"):
        apply_diff_to_table(table, diff, allow_drops=True)
    unchanged = target_ice_catalog.load_table(f"{unique_db_name}.kind_change")
    assert [f.name for f in unchanged.schema().fields] == ["device"]


def create_table_meta(schema: Schema, partition_spec: PartitionSpec | None = None) -> IcebergMetadata:
    return IcebergMetadata(
        resource_type=IcebergSupportedObjectType.TABLE,
        schema=schema,
        properties={},
        partition_spec=partition_spec or PartitionSpec(),
        sort_order=SortOrder(fields=[]),
    )


def test_apply_stores_an_empty_string_for_a_removed_comment(target_ice_catalog, unique_db_name):
    """
    PyIceberg reads doc=None as "not given", so apply writes "". The plan output says so
    (diff_print._print_column_changes): change that text too if this behavior changes.
    """
    # given
    current_schema = Schema(
        NestedField(1, "id", IntegerType(), doc="Primary key"), NestedField(2, "name", StringType(), doc="old")
    )
    table = create_target_table(target_ice_catalog, unique_db_name, "removed_comment", current_schema)
    desired_schema = Schema(NestedField(1, "id", LongType()), NestedField(2, "name", StringType(), doc="new"))
    diff = calculate_table_diff(create_table_meta(table.schema()), create_table_meta(desired_schema))

    # when
    apply_diff_to_table(table, diff, allow_drops=False)

    # then
    updated = target_ice_catalog.load_table((unique_db_name, "removed_comment")).schema()
    assert updated.find_field("id").field_type == LongType()
    assert updated.find_field("id").doc == ""
    assert updated.find_field("name").doc == "new"
    assert not calculate_table_diff(create_table_meta(updated), create_table_meta(desired_schema)).has_changes


def test_apply_partition_on_nested_field_resolves_the_full_path(target_ice_catalog, unique_db_name):
    """
    Scenario: Partition an unpartitioned table by identity(device.os). The desired spec's source id is the local
              run's, and only the dotted name 'device.os' (not the leaf 'os') finds the column in the target.
    Result: The target is partitioned by device.os, and diffing again finds nothing.
    """
    # given
    table = create_target_table(
        target_ice_catalog,
        unique_db_name,
        "nested_partition",
        Schema(
            NestedField(1, "a", IntegerType()), NestedField(2, "device", StructType(NestedField(3, "os", StringType())))
        ),
    )
    desired_schema = Schema(
        NestedField(1, "a", IntegerType()), NestedField(2, "device", StructType(NestedField(5, "os", StringType())))
    )
    desired = create_table_meta(
        desired_schema,
        PartitionSpec(PartitionField(source_id=5, field_id=1000, transform=IdentityTransform(), name="device_os")),
    )
    current = create_table_meta(table.schema())
    diff = calculate_table_diff(current, desired)
    assert diff.partition_spec_changed is True

    # when
    apply_diff_to_table(table, diff, allow_drops=False)

    # then
    updated = target_ice_catalog.load_table(f"{unique_db_name}.nested_partition")
    assert [(updated.schema().find_column_name(f.source_id), f.name) for f in updated.spec().fields] == [
        ("device.os", "device_os")
    ]
    assert calculate_table_diff(create_table_meta(updated.schema(), updated.spec()), desired).has_changes is False


# Partition evolution on format v1 and v2. In v1 a removed partition field stays in the spec as a 'void' transform
# under its old name, so re-adding that name in the same update collided ('Cannot add duplicate partition field name').


def _partition_schema(first_id: int) -> Schema:
    return Schema(
        NestedField(first_id, "a", IntegerType()),
        NestedField(first_id + 1, "b", StringType()),
        NestedField(first_id + 2, "ts", TimestampType()),
    )


def _spec(schema: Schema, *fields: tuple[str, str, str]) -> PartitionSpec:
    transforms = {"identity": IdentityTransform(), "day": DayTransform(), "bucket[4]": BucketTransform(4)}
    return PartitionSpec(
        *[
            PartitionField(
                source_id=schema.find_field(column).field_id, field_id=1000 + i, transform=transforms[t], name=n
            )
            for i, (column, t, n) in enumerate(fields)
        ]
    )


def _spec_fields(table, include_void: bool = False) -> list[tuple[str, str, str]]:
    return [
        (table.schema().find_column_name(f.source_id), str(f.transform), f.name)
        for f in table.spec().fields
        if include_void or str(f.transform) != "void"
    ]


def _create_partitioned_table(catalog, db, format_version, *fields):
    catalog.create_namespace(db)
    schema = _partition_schema(1)
    return catalog.create_table(
        identifier=f"{db}.partitioned",
        schema=schema,
        partition_spec=_spec(schema, *fields),
        properties={"format-version": str(format_version)},
    )


def _evolve_partitioning(catalog, table, *desired_fields):
    """Diffs the table against a local-run-like desired state (other field ids), applies, and checks convergence."""
    desired_schema = _partition_schema(101)
    desired = create_table_meta(desired_schema, _spec(desired_schema, *desired_fields))
    diff = calculate_table_diff(create_table_meta(table.schema(), table.spec()), desired)
    assert diff.partition_spec_changed is True

    versions_before = len(table.metadata.metadata_log)

    apply_diff_to_table(table, diff, allow_drops=False)

    updated = catalog.load_table(table.name())
    assert len(updated.metadata.metadata_log) == versions_before + 1  # one commit, also when the spec updates twice
    assert _spec_fields(updated) == list(desired_fields)
    assert calculate_table_diff(create_table_meta(updated.schema(), updated.spec()), desired).has_changes is False
    return updated


@pytest.mark.parametrize("format_version", [1, 2])
def test_apply_partition_change_to_another_column(target_ice_catalog, unique_db_name, format_version):
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, format_version, ("a", "identity", "a"))

    # when
    updated = _evolve_partitioning(target_ice_catalog, table, ("b", "identity", "b"))

    # then
    expected = [("a", "void", "a"), ("b", "identity", "b")] if format_version == 1 else [("b", "identity", "b")]
    assert _spec_fields(updated, include_void=True) == expected


@pytest.mark.parametrize("format_version", [1, 2])
def test_apply_partition_field_added_keeps_the_existing_one(target_ice_catalog, unique_db_name, format_version):
    """Result: 'a' is kept as it is (same partition field id), not removed and re-added."""
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, format_version, ("a", "identity", "a"))
    a_field_id = table.spec().fields[0].field_id

    # when
    updated = _evolve_partitioning(target_ice_catalog, table, ("a", "identity", "a"), ("b", "identity", "b"))

    # then
    assert _spec_fields(updated, include_void=True) == [("a", "identity", "a"), ("b", "identity", "b")]
    assert updated.spec().fields[0].field_id == a_field_id


@pytest.mark.parametrize("format_version", [1, 2])
@pytest.mark.parametrize(
    "current, desired, v1_voids",
    [
        # same name, another source column
        ([("a", "identity", "p")], [("b", "identity", "p")], 1),
        # same name and column, another transform
        ([("ts", "day", "p")], [("a", "identity", "a"), ("ts", "bucket[4]", "p")], 1),
        # same fields, another order: the order is part of the spec
        ([("a", "identity", "a"), ("b", "identity", "b")], [("b", "identity", "b"), ("a", "identity", "a")], 1),
        # names swapped: renaming either one onto the other's name would collide
        ([("a", "identity", "p"), ("b", "identity", "q")], [("a", "identity", "q"), ("b", "identity", "p")], 2),
    ],
    ids=["other-column", "other-transform", "reordered", "names-swapped"],
)
def test_apply_partition_change_reusing_a_removed_name(
    target_ice_catalog, unique_db_name, format_version, current, desired, v1_voids
):
    """Result: The removed field's name is free for the new field (on v1, the void field left behind is renamed)."""
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, format_version, *current)

    # when
    updated = _evolve_partitioning(target_ice_catalog, table, *desired)

    # then
    voids = [f for f in _spec_fields(updated, include_void=True) if f[1] == "void"]
    assert len(voids) == (v1_voids if format_version == 1 else 0)
    assert all(name not in {n for _, _, n in desired} for _, _, name in voids)


def test_apply_v1_partition_round_trip_re_adds_a_removed_field(target_ice_catalog, unique_db_name):
    """
    Scenario: v1 table: identity(a) -> identity(b) -> identity(a). After the first change 'a' is a void field.
    Result: 'a' is partitioned by again (the void field is renamed out of the way), and no diff is left.
    """
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, 1, ("a", "identity", "a"))
    table = _evolve_partitioning(target_ice_catalog, table, ("b", "identity", "b"))

    # when
    updated = _evolve_partitioning(target_ice_catalog, table, ("a", "identity", "a"))

    # then
    assert [f for f in _spec_fields(updated, include_void=True) if f[2] == "a"] == [("a", "identity", "a")]
    assert ("b", "void", "b") in _spec_fields(updated, include_void=True)


def test_apply_partition_field_on_unknown_desired_column_fails(target_ice_catalog, unique_db_name):
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, 2, ("a", "identity", "a"))
    diff = TableDiff(
        has_changes=True,
        partition_spec_changed=True,
        desired_partition_spec=PartitionSpec(PartitionField(999, 1000, IdentityTransform(), "x")),
        desired_schema=_partition_schema(101),
    )

    # when / then
    with pytest.raises(ValueError, match="Partition field 'x': no column with field id 999"):
        apply_diff_to_table(table, diff, allow_drops=False)
    assert _spec_fields(target_ice_catalog.load_table(table.name())) == [("a", "identity", "a")]


@pytest.mark.parametrize("format_version", [1, 2])
def test_apply_partition_rename_keeps_the_field(target_ice_catalog, unique_db_name, format_version):
    """
    Scenario: identity(a) 'p' -> identity(a) 'q', plus a new identity(b) that takes the old name 'p'.
    Result: The field is renamed (same field id, no void field left on v1); 'p' is free for the new field.
    """
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, format_version, ("a", "identity", "p"))
    field_id = table.spec().fields[0].field_id

    # when
    updated = _evolve_partitioning(target_ice_catalog, table, ("a", "identity", "q"), ("b", "identity", "p"))

    # then
    assert _spec_fields(updated, include_void=True) == [("a", "identity", "q"), ("b", "identity", "p")]
    assert updated.spec().fields[0].field_id == field_id


def test_apply_v1_partition_rename_onto_a_void_name_falls_back_to_remove_and_add(target_ice_catalog, unique_db_name):
    """
    Scenario: v1 table holding a void field 'q' (identity(b) 'q' was replaced by identity(a) 'p'); then 'p' -> 'q'.
    Result: No rename onto the void name (PyIceberg would rename the field to 'p_<id>' instead): 'p' is removed and
            'q' added, the old void 'q' moved out of the way, and no diff is left.
    """
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, 1, ("b", "identity", "q"))
    table = _evolve_partitioning(target_ice_catalog, table, ("a", "identity", "p"))

    # when
    updated = _evolve_partitioning(target_ice_catalog, table, ("a", "identity", "q"))

    # then
    fields = _spec_fields(updated, include_void=True)
    assert ("a", "void", "p") in fields
    assert [f for f in fields if f[2] == "q"] == [("a", "identity", "q")]


@pytest.mark.parametrize("format_version", [1, 2])
def test_apply_partition_on_a_column_added_in_the_same_transaction(target_ice_catalog, unique_db_name, format_version):
    """Result: The new column is found: the spec change reads the schema from the transaction, not the loaded table."""
    # given
    table = _create_partitioned_table(target_ice_catalog, unique_db_name, format_version, ("a", "identity", "a"))
    desired_schema = Schema(*_partition_schema(101).fields, NestedField(104, "c", StringType()))
    desired = create_table_meta(desired_schema, _spec(desired_schema, ("a", "identity", "a"), ("c", "identity", "c")))
    diff = calculate_table_diff(create_table_meta(table.schema(), table.spec()), desired)

    # when
    apply_diff_to_table(table, diff, allow_drops=False)

    # then
    updated = target_ice_catalog.load_table(table.name())
    assert _spec_fields(updated, include_void=True) == [("a", "identity", "a"), ("c", "identity", "c")]
    assert calculate_table_diff(create_table_meta(updated.schema(), updated.spec()), desired).has_changes is False
