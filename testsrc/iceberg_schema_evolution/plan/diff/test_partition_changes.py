import pytest
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import BucketTransform, DayTransform, IdentityTransform, VoidTransform
from pyiceberg.types import LongType, NestedField, StringType, TimestampType

from iceberg_schema_evolution.plan.diff.partition_changes import PartitionChanges, calculate_partition_changes

SCHEMA = Schema(
    NestedField(1, "id", LongType()), NestedField(2, "ts", TimestampType()), NestedField(3, "region", StringType())
)
# The same columns with other ids: the local run numbers them itself.
DESIRED = Schema(
    NestedField(7, "region", StringType()), NestedField(8, "id", LongType()), NestedField(9, "ts", TimestampType())
)
DAY, BUCKET, SAME, VOID = DayTransform(), BucketTransform(16), IdentityTransform(), VoidTransform()


def _spec(schema, *fields):
    return PartitionSpec(
        *(
            PartitionField(schema.find_field(column).field_id, 1000 + i, transform, name)
            for i, (column, transform, name) in enumerate(fields)
        )
    )


@pytest.mark.parametrize(
    ("current", "desired", "expected"),
    [
        ([], [], PartitionChanges()),
        ([("ts", DAY, "d")], [("ts", DAY, "d")], PartitionChanges(kept=1)),
        ([("ts", DAY, "d")], [("ts", DAY, "day")], PartitionChanges(kept=1, renames={"d": "day"})),
        ([("ts", DAY, "d"), ("id", BUCKET, "b")], [("id", BUCKET, "b")], PartitionChanges(kept=1, to_remove=["d"])),
        (
            [("ts", DAY, "d")],
            [("ts", DAY, "d"), ("region", SAME, "region")],
            PartitionChanges(kept=1, to_add=[("region", SAME, "region")]),
        ),
        # a swap of two names: the first name is in the spec, so nothing is renamed
        (
            [("ts", DAY, "a"), ("id", BUCKET, "b")],
            [("ts", DAY, "b"), ("id", BUCKET, "a")],
            PartitionChanges(to_remove=["a", "b"], to_add=[("ts", DAY, "b"), ("id", BUCKET, "a")]),
        ),
        # a void field is no change, but its name is taken
        ([("ts", VOID, "old")], [], PartitionChanges()),
        (
            [("ts", VOID, "day"), ("ts", DAY, "d")],
            [("ts", DAY, "day")],
            PartitionChanges(to_remove=["d"], to_add=[("ts", DAY, "day")]),
        ),
    ],
)
def test_partition_changes(current, desired, expected):
    current_spec, desired_spec = _spec(SCHEMA, *current), _spec(DESIRED, *desired)
    assert calculate_partition_changes(SCHEMA, current_spec, DESIRED, desired_spec) == expected


def test_a_partition_field_without_its_column_is_an_error():
    spec = PartitionSpec(PartitionField(99, 1000, SAME, "gone"))
    with pytest.raises(ValueError, match="'gone': no column with field id 99"):
        calculate_partition_changes(SCHEMA, PartitionSpec(), DESIRED, spec)
