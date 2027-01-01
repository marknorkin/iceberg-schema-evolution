import pytest
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import NullOrder, SortDirection, SortField, SortOrder
from pyiceberg.transforms import IdentityTransform, VoidTransform
from pyiceberg.types import IntegerType, ListType, LongType, MapType, NestedField, StringType, StructType

from iceberg_schema_evolution.models import REFUSED_TABLE_PROPERTIES, IcebergMetadata, IcebergSupportedObjectType
from iceberg_schema_evolution.plan.diff.table_diff import calculate_table_diff, describe_type


def create_table_meta(
    schema: Schema, properties: dict = None, partition_spec: PartitionSpec = None, sort_order: SortOrder = None
) -> IcebergMetadata:
    return IcebergMetadata(
        resource_type=IcebergSupportedObjectType.TABLE,
        schema=schema,
        properties=properties or {},
        partition_spec=partition_spec or PartitionSpec(),
        sort_order=sort_order or SortOrder(fields=[]),
    )


def test_table_no_changes():
    """
    Scenario: Current and Desired table states are identical.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()), NestedField(2, "data", StringType()))
    props = {"owner": "me", "location": "s3://bucket/t1"}

    current = create_table_meta(schema=schema, properties=props)
    desired = create_table_meta(schema=schema, properties=props)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is False
    assert diff.schema_diff.has_changes() is False
    assert diff.properties_to_set == {}


def test_schema_add_column():
    """
    Scenario: Desired schema has a new column.
    """
    # given
    current_schema = Schema(NestedField(1, "id", IntegerType()))
    desired_schema = Schema(NestedField(1, "id", IntegerType()), NestedField(2, "new_col", StringType()))

    current = create_table_meta(schema=current_schema)
    desired = create_table_meta(schema=desired_schema)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert len(diff.schema_diff.columns_to_add) == 1
    assert diff.schema_diff.columns_to_add[0].name == "new_col"
    assert diff.schema_diff.columns_to_add[0].field_type == StringType()


def test_schema_drop_column():
    """
    Scenario: Desired schema is missing an existing column.
    """
    # given
    current_schema = Schema(NestedField(1, "keep_me", IntegerType()), NestedField(2, "drop_me", StringType()))
    desired_schema = Schema(NestedField(1, "keep_me", IntegerType()))

    current = create_table_meta(schema=current_schema)
    desired = create_table_meta(schema=desired_schema)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.schema_diff.columns_to_drop == ["drop_me"]


def test_schema_alter_column_type_and_doc():
    """
    Scenario: Existing column changes type (int -> long) and adds a comment.
    """
    # given
    # ID matches (1), name matches ("val"), but details differ
    current_schema = Schema(NestedField(1, "val", IntegerType(), doc="old"))
    desired_schema = Schema(NestedField(1, "val", LongType(), doc="new"))

    current = create_table_meta(schema=current_schema)
    desired = create_table_meta(schema=desired_schema)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert len(diff.schema_diff.columns_to_alter) == 1

    change = diff.schema_diff.columns_to_alter[0]
    assert change["column"] == "val"
    assert change["desired"] == LongType()
    assert change["doc"] == "new"


def test_schema_alter_column_nullability():
    """
    Scenario: Column changes from optional (required=False) to required (required=True).
    """
    # given
    current_schema = Schema(NestedField(1, "req_col", StringType(), required=False))
    desired_schema = Schema(NestedField(1, "req_col", StringType(), required=True))

    current = create_table_meta(schema=current_schema)
    desired = create_table_meta(schema=desired_schema)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    change = diff.schema_diff.columns_to_alter[0]
    assert change["column"] == "req_col"
    assert change["required"] is True


def test_property_changes():
    """
    Scenario: Adding custom properties and updating 'comment'.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))

    # Current has one custom prop + location (catalog-managed, ignored)
    current_props = {"custom": "old", "location": "s3://bucket"}

    # Desired updates custom, adds unified comment
    desired_props = {"custom": "new", "location": "s3://bucket", "comment": "Table Comment"}

    current = create_table_meta(schema=schema, properties=current_props)
    desired = create_table_meta(schema=schema, properties=desired_props)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.properties_to_set == {"custom": "new", "comment": "Table Comment"}
    assert diff.properties_to_remove == []


def test_property_removal_skips_app_managed():
    """
    Scenario: Removing user properties but ignoring app-managed ones.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current_props = {"user_prop": "foo", "app-managed-id": "123"}
    desired_props = {}  # removing user_prop

    current = create_table_meta(schema=schema, properties=current_props)
    desired = create_table_meta(schema=schema, properties=desired_props)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.properties_to_remove == ["user_prop"]  # app-managed-id is IGNORED
    assert diff.properties_to_set == {}


def test_catalog_managed_properties_differ_but_table_is_in_sync():
    """
    Scenario: Right after `apply`, the desired side (local Spark staging) and the target disagree only on
    catalog-managed properties: the run-specific staging location vs the warehouse location, and the session user.
    Result: No changes; these are not user-managed properties.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(
        schema=schema,
        properties={"location": "s3://warehouse/sales/orders", "owner": "ci-runner", "custom": "x"},
    )
    desired = create_table_meta(
        schema=schema,
        properties={
            "location": "/tmp/iceberg_warehouse/run_id_0123abcd/sales/orders",
            "owner": "mnork",
            "custom": "x",
        },
    )

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is False
    assert diff.properties_to_set == {}
    assert diff.properties_to_remove == []


def test_catalog_managed_properties_only_on_target_are_not_removed():
    """
    Scenario: The target still carries a stray `location`/`owner` table property (e.g. written by an older
    version that copied the local staging location on create); the desired side has none.
    Result: They are not planned for removal.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(
        schema=schema, properties={"location": "/tmp/iceberg_warehouse/run_id_old/sales/orders", "owner": "mnork"}
    )
    desired = create_table_meta(schema=schema, properties={})

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is False
    assert diff.properties_to_remove == []


@pytest.mark.parametrize("prop", [*REFUSED_TABLE_PROPERTIES, "Py-IO-Impl", "S3.Endpoint", "demo.password"])
def test_hidden_properties_are_never_set_changed_or_removed(prop):
    schema = Schema(NestedField(1, "id", IntegerType()))
    without = create_table_meta(schema=schema)
    with_a = create_table_meta(schema=schema, properties={prop: "a"})
    with_b = create_table_meta(schema=schema, properties={prop: "b"})

    for current, desired in ((without, with_a), (with_a, with_b), (with_a, without)):
        diff = calculate_table_diff(current, desired)
        assert (diff.has_changes, diff.properties_to_set, diff.properties_to_remove) == (False, {}, [])


def test_partitioning_change():
    """
    Scenario: Partition spec changes from Unpartitioned to Partitioned by 'id'.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))

    spec_unpartitioned = PartitionSpec()
    spec_partitioned = PartitionSpec(
        PartitionField(source_id=1, field_id=1000, transform=IdentityTransform(), name="id")
    )

    current = create_table_meta(schema=schema, partition_spec=spec_unpartitioned)
    desired = create_table_meta(schema=schema, partition_spec=spec_partitioned)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.partition_spec_changed is True
    assert diff.desired_partition_spec == spec_partitioned


def test_sort_order_change():
    """
    Scenario: Sort order changes.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))

    sort_none = SortOrder(fields=[])
    sort_asc = SortOrder(
        fields=[
            SortField(
                source_id=1,
                transform=IdentityTransform(),
                direction=SortDirection.ASC,
                null_order=NullOrder.NULLS_FIRST,
            )
        ]
    )

    current = create_table_meta(schema=schema, sort_order=sort_none)
    desired = create_table_meta(schema=schema, sort_order=sort_asc)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.sort_order_changed is True
    assert diff.desired_sort_order == sort_asc


def test_complex_mixed_changes():
    """
    Scenario: Mixed changes involving schema, properties, and partitioning simultaneously.
    """
    # given
    # Schema change: Add column
    curr_schema = Schema(NestedField(1, "id", IntegerType()))
    des_schema = Schema(NestedField(1, "id", IntegerType()), NestedField(2, "new", StringType()))

    # Property change: Update
    curr_props = {"p1": "v1"}
    des_props = {"p1": "v2"}

    # Partition change
    spec_1 = PartitionSpec()
    spec_2 = PartitionSpec(PartitionField(source_id=1, field_id=1000, transform=IdentityTransform(), name="id"))

    current = create_table_meta(schema=curr_schema, properties=curr_props, partition_spec=spec_1)
    desired = create_table_meta(schema=des_schema, properties=des_props, partition_spec=spec_2)

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True

    # 1. Schema
    assert len(diff.schema_diff.columns_to_add) == 1

    # 2. Properties
    assert diff.properties_to_set == {"p1": "v2"}

    # 3. Partition
    assert diff.partition_spec_changed is True


def test_format_version_declared_higher_is_an_upgrade():
    """
    Scenario: The schema files declare format-version 2; the target table is v1.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(schema=schema)
    current.format_version = 1
    desired = create_table_meta(schema=schema)
    desired.format_version = 2

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.format_version_changed is True
    assert diff.is_format_downgrade is False
    assert (diff.current_format_version, diff.desired_format_version) == (1, 2)


def test_format_version_declared_lower_is_a_downgrade():
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(schema=schema)
    current.format_version = 2
    desired = create_table_meta(schema=schema)
    desired.format_version = 1

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.is_format_downgrade is True


def test_format_version_not_declared_is_not_compared():
    """
    Scenario: Adopting a v1 table whose schema file doesn't declare a format version (desired version is None).
    Result: No upgrade is planned.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(schema=schema)
    current.format_version = 1
    desired = create_table_meta(schema=schema)  # format_version=None: not declared

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is False
    assert diff.format_version_changed is False


def test_format_version_equal_is_no_change():
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(schema=schema)
    current.format_version = 2
    desired = create_table_meta(schema=schema)
    desired.format_version = 2

    # then
    assert calculate_table_diff(current, desired).has_changes is False


def test_engine_default_property_only_on_target_is_not_removed():
    """
    Scenario: The target has the codec Iceberg pins on create; the desired view (not declaring it) doesn't.
    Result: It is left as it is.
    """
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(schema=schema, properties={"write.parquet.compression-codec": "zstd"})
    desired = create_table_meta(schema=schema, properties={})

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is False
    assert diff.properties_to_remove == []


def test_engine_default_property_declared_is_set():
    # given
    schema = Schema(NestedField(1, "id", IntegerType()))
    current = create_table_meta(schema=schema, properties={"write.parquet.compression-codec": "zstd"})
    desired = create_table_meta(schema=schema, properties={"write.parquet.compression-codec": "snappy"})

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.properties_to_set == {"write.parquet.compression-codec": "snappy"}


def _user_events_schema(device_ids: tuple[int, int], *extra: NestedField) -> Schema:
    return Schema(
        NestedField(1, "event_id", StringType(), required=True),
        NestedField(
            2,
            "device",
            StructType(
                NestedField(device_ids[0], "os", StringType()), NestedField(device_ids[1], "version", StringType())
            ),
        ),
        *extra,
    )


def test_struct_column_with_renumbered_nested_ids_is_unchanged():
    """
    Scenario: The same struct column on both sides, but Spark numbered its nested fields differently (6,7 vs 7,8),
              and a top-level column was added. Nested types are compared by name, not field id.
    """
    # given
    current = create_table_meta(schema=_user_events_schema((6, 7)))
    desired = create_table_meta(schema=_user_events_schema((7, 8), NestedField(3, "country", StringType())))

    # when
    diff = calculate_table_diff(current, desired)

    # then: only the top-level ADD
    assert [c.name for c in diff.schema_diff.columns_to_add] == ["country"]
    assert diff.schema_diff.columns_to_alter == []
    assert diff.schema_diff.nested_columns_to_add == []
    assert diff.schema_diff.columns_to_drop == []
    assert diff.schema_diff.unsupported_changes == []


def test_list_and_map_with_renumbered_ids_are_unchanged():
    # given
    current = create_table_meta(
        schema=Schema(
            NestedField(1, "tags", ListType(10, StringType(), element_required=False)),
            NestedField(2, "attrs", MapType(11, StringType(), 12, IntegerType(), value_required=False)),
        )
    )
    desired = create_table_meta(
        schema=Schema(
            NestedField(1, "tags", ListType(20, StringType(), element_required=False)),
            NestedField(2, "attrs", MapType(21, StringType(), 22, IntegerType(), value_required=False)),
        )
    )

    # then
    assert calculate_table_diff(current, desired).has_changes is False


def test_nested_field_changes_are_planned_by_path():
    """
    Scenario: Inside struct columns (top-level, list element, map value): one field added, one dropped,
              one promoted int -> long with a new doc, one made optional.
    """
    # given
    current = create_table_meta(
        schema=Schema(
            NestedField(
                1,
                "device",
                StructType(NestedField(10, "os", StringType()), NestedField(11, "legacy", StringType())),
            ),
            NestedField(
                2,
                "items",
                ListType(12, StructType(NestedField(13, "qty", IntegerType(), doc="old")), element_required=False),
            ),
            NestedField(
                3,
                "geo",
                MapType(
                    14,
                    StringType(),
                    15,
                    StructType(NestedField(16, "lat", StringType(), required=True)),
                    value_required=False,
                ),
            ),
        )
    )
    desired = create_table_meta(
        schema=Schema(
            NestedField(
                1, "device", StructType(NestedField(20, "os", StringType()), NestedField(21, "browser", StringType()))
            ),
            NestedField(
                2,
                "items",
                ListType(22, StructType(NestedField(23, "qty", LongType(), doc="new")), element_required=False),
            ),
            NestedField(
                3,
                "geo",
                MapType(
                    24,
                    StringType(),
                    25,
                    StructType(NestedField(26, "lat", StringType()), NestedField(27, "lon", StringType())),
                    value_required=False,
                ),
            ),
        )
    )

    # when
    schema_diff = calculate_table_diff(current, desired).schema_diff

    # then
    assert schema_diff.columns_to_add == []
    assert [(path, f.name) for path, f in schema_diff.nested_columns_to_add] == [
        (("device", "browser"), "browser"),
        (("geo", "value", "lon"), "lon"),
    ]
    assert schema_diff.columns_to_drop == ["device.legacy"]
    assert schema_diff.columns_to_alter == [
        {"column": "items.element.qty", "desired": LongType(), "doc": "new"},
        {"column": "geo.value.lat", "required": False},
    ]
    assert schema_diff.unsupported_changes == []


def test_changing_the_kind_of_a_nested_type_is_unsupported():
    """
    Scenario: A struct becomes a string, a list becomes a map, and a map's key type changes.
    Result: Each is an unsupported change (apply fails), never a type ALTER that PyIceberg rejects later.
    """
    # given
    current = create_table_meta(
        schema=Schema(
            NestedField(1, "device", StructType(NestedField(10, "os", StringType()))),
            NestedField(2, "tags", ListType(11, StringType())),
            NestedField(3, "attrs", MapType(12, IntegerType(), 13, StringType())),
        )
    )
    desired = create_table_meta(
        schema=Schema(
            NestedField(1, "device", StringType()),
            NestedField(2, "tags", MapType(20, StringType(), 21, StringType())),
            NestedField(3, "attrs", MapType(22, LongType(), 23, StringType())),
        )
    )

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.has_changes is True
    assert diff.schema_diff.columns_to_alter == []
    assert diff.schema_diff.unsupported_changes == [
        "device: cannot change type struct<os: string> -> string",
        "tags: cannot change type list<string> -> map<string, string>",
        "attrs: cannot change map key int -> long",
    ]


def test_describe_type_omits_field_ids():
    nested = StructType(
        NestedField(7, "os", StringType()),
        NestedField(8, "tags", ListType(9, MapType(10, StringType(), 11, IntegerType()))),
    )
    assert describe_type(nested) == "struct<os: string, tags: list<map<string, int>>>"


def _reordered_ids_metas(partition: str, sort: str):
    """
    The target got 'country' later (id 4, after device's nested 'os' 3); Spark numbers top-level columns first
    (country 3, os 4). Partition/sort on the given column on both sides, with different spec and order ids.
    """
    current_schema = Schema(
        NestedField(1, "id", IntegerType()),
        NestedField(2, "device", StructType(NestedField(3, "os", StringType()))),
        NestedField(4, "country", StringType()),
    )
    desired_schema = Schema(
        NestedField(1, "id", IntegerType()),
        NestedField(2, "device", StructType(NestedField(4, "os", StringType()))),
        NestedField(3, "country", StringType()),
    )

    def meta(schema: Schema, spec_id: int, field_id: int, order_id: int) -> IcebergMetadata:
        source = schema.find_field(partition).field_id
        sort_source = schema.find_field(sort).field_id
        return create_table_meta(
            schema=schema,
            partition_spec=PartitionSpec(
                PartitionField(source_id=source, field_id=field_id, transform=IdentityTransform(), name="p"),
                spec_id=spec_id,
            ),
            sort_order=SortOrder(
                SortField(sort_source, IdentityTransform(), SortDirection.ASC, NullOrder.NULLS_FIRST),
                order_id=order_id,
            ),
        )

    return meta(current_schema, 1, 1001, 2), meta(desired_schema, 0, 1000, 1), desired_schema


def test_partition_and_sort_on_renumbered_columns_are_unchanged():
    """
    Scenario: Same partition and sort columns on both sides, but source, partition field, spec and order ids differ.
    Result: No change: specs and orders are compared by source column name.
    """
    # given
    for column in ("country", "device.os"):
        current, desired, _ = _reordered_ids_metas(partition=column, sort=column)

        # when
        diff = calculate_table_diff(current, desired)

        # then
        assert diff.partition_spec_changed is False, column
        assert diff.sort_order_changed is False, column
        assert diff.has_changes is False, column


def test_partition_and_sort_on_another_column_are_changes():
    # given
    current, _, _ = _reordered_ids_metas(partition="country", sort="country")
    _, desired, _ = _reordered_ids_metas(partition="device.os", sort="device.os")

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.partition_spec_changed is True
    assert diff.desired_partition_spec == desired.partition_spec
    assert diff.sort_order_changed is True


def test_void_partition_fields_are_not_a_change():
    """
    Scenario: A format v1 target keeps a removed partition field as a 'void' transform ('country' here).
    Result: Not a change: the void field partitions nothing, and apply could never remove it.
    """
    # given
    current, desired, _ = _reordered_ids_metas(partition="device.os", sort="device.os")
    country = current.schema.find_field("country").field_id
    current.partition_spec = PartitionSpec(
        PartitionField(source_id=country, field_id=1000, transform=VoidTransform(), name="p_1000"),
        *[PartitionField(f.source_id, 1001, f.transform, f.name) for f in current.partition_spec.fields],
    )

    # when
    diff = calculate_table_diff(current, desired)

    # then
    assert diff.partition_spec_changed is False
